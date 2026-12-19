# src/gnostr/ui/dm_recipient_view.py
"""New Message recipient picker (spec: docs/specs/
dm-initiation-and-feed-freshness.md Phase A2).

Layout: back row -> Gtk.SearchEntry ("Search follows, or paste npub /
hex") -> ScrolledWindow -> AdwClamp(720/504) -> Gtk.ListBox (boxed-list,
single-click activate). Rows are Adw.ActionRow (64px, 40px avatar,
name + short npub) built from db.get_following_list(own pubkey); each
row kicks client.fetch_profile so names/avatars fill in live.

Filter (view-local, no relay search — NIP-50 is out of scope):
case-insensitive substring on display name / npub. A pasted Nostr
identifier (hex / npub / nprofile / nevent-author) resolves via
nostr_utils.resolve_profile_identifier and pins a synthetic first row
"Message <npub…>" -> show_dm_thread(pk). An nsec is NOT a recipient
(DM-to-self is a no-op): the resolver maps it to our own pubkey and we
drop it. A NIP-05 address (local@domain, GNOSTR-NIP05-LOOKUP) resolves
through profile_nips.lookup_nip05 on a worker thread once typing
settles (debounce: a domain is typed one character at a time; only the
settled address hits the network). Success pins the same synthetic row
plus a ✓ — but only after the round-trip: the directory AND the key's
own kind-0 must both name the address, never trust one side alone.
Failure/offline shows one inline row (vocab copy), never a spinner
hang. Settled lookups are cached per address; a result whose input
moved on is dropped by token.

Empty follows: Adw.StatusPage prompting to follow people or paste an
npub. Row tap -> main_window.show_dm_thread(pk); the picker stays under
the thread in the NavigationView stack.

A5 contract: no reachability gating here — the async kind-10050 lookup
inside client.publish_dm is the single decision point; protocol logic
stays out of widgets.
"""

import re
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk, Pango

from .. import profile_nips, vocab
from ..nostr_utils import hex_to_npub, resolve_profile_identifier
from .icons import resolve_icon
from .peer_actions import PeerActions, make_identity_button

ROW_MIN_HEIGHT = 64
AVATAR_SIZE = 40
DM_ICON_CANDIDATES = (
    "mail-message-new-symbolic",
    "chat-message-new-symbolic",
    "list-add-symbolic",
)

# GNOSTR-NIP05-LOOKUP (NIP-05 reverse direction, address -> pubkey).
# Shape gate for the recipient entry: '@' already excludes hex/npub/
# nprofile/nevent (they never contain one); the charset mirrors
# profile_nips._LOCAL_PART_RE and an optional :port keeps local test
# stubs honest. A dotted domain is required so "bob@localhost" junk
# never reaches the network. profile_nips re-validates normatively
# before any request — this gate only drives the UI state machine.
_NIP05_ADDR_RE = re.compile(r"^[a-z0-9\-_.]+@[a-z0-9.\-]+(:[0-9]+)?$")
# Only query once typing settles (per-keystroke GETs to half-typed
# hosts would be a network storm against arbitrary domains).
_NIP05_SETTLE_MS = 450
# Bounded wait for the forced kind-0 refetch used by the round-trip
# confirm (worker thread only — never the UI thread).
_NIP05_ROUNDTRIP_POLL_S = 3.0


def _nip05_candidate(text):
    """Lowercased NIP-05 address if `text` is an address attempt, else None."""
    if not text:
        return None
    text = text.strip().lower()
    if "@" not in text or not _NIP05_ADDR_RE.match(text):
        return None
    if "." not in text.rpartition("@")[2]:
        return None  # bare host: junk, not worth a network hit
    return text


class DmRecipientView(Gtk.Box):
    def __init__(self, main_window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.main_window = main_window
        self._all_rows = []  # (pk, name, npub) dataset, filter source
        self._pinned_pk = None  # synthetic identifier row (paste hit)
        self.list_rows = []
        # GNOSTR-NIP05-LOOKUP async state (worker -> GLib.idle_add ->
        # repaint; same pattern as profile_view._verify_nip05_async).
        # Settled facts are cached per address so re-typing never re-hits
        # the network; the token drops results whose input moved on.
        self._nip05_ok = {}  # addr -> round-trip-confirmed pubkey
        self._nip05_error = {}  # addr -> inline error copy
        self._nip05_pending = None  # (addr, token) while a lookup is in flight
        self._nip05_token = 0
        self._nip05_timer = None  # GLib source id of the typing debounce

        # NAV-BACKBUTTON: no manual back — MainWindow._push_page wraps the
        # page so the NavigationView injects the automatic back (DM-2
        # two-backs discipline).

        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text(vocab.text("dm_placeholder"))
        self.search_entry.connect("search-changed", self._on_search_changed)
        self.search_entry.connect("activate", self._on_entry_activate)
        self.append(self.search_entry)

        self.list_box = Gtk.ListBox()
        self.list_box.set_selection_mode(Gtk.SelectionMode.NONE)
        self.list_box.set_activate_on_single_click(True)
        self.list_box.add_css_class("boxed-list")
        self.list_box.connect("row-activated", self._on_row_activated)

        self.clamp = Adw.Clamp()
        self.clamp.set_maximum_size(720)
        self.clamp.set_tightening_threshold(504)
        self.clamp.set_child(self.list_box)

        self.scroll = Gtk.ScrolledWindow()
        self.scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scroll.set_vexpand(True)
        self.scroll.set_child(self.clamp)
        self.append(self.scroll)

        self.empty_page = None  # Adw.StatusPage when the follows list is empty

        self.reload()

    # ------------------------------------------------------------------
    # data
    # ------------------------------------------------------------------

    def reload(self):
        """Build the dataset from the owner's follows table."""
        pk = self.main_window.pub_key
        self._all_rows = []
        if pk:
            for peer in self.main_window.db.get_following_list(pk):
                prof = self.main_window.db.get_profile(peer) or {}
                name = prof.get("display_name") or prof.get("name") or peer[:8]
                npub = hex_to_npub(peer) or peer
                self._all_rows.append((peer, name, npub))
                # Kick off metadata fetch (TTL-cached) so names fill in live.
                self.main_window.client.fetch_profile(peer)
        self._render()

    def _resolve_paste(self, text):
        """Identifier paste -> recipient pubkey, or None.

        Decision table (spec A2): hex / npub / nprofile / nevent-author
        resolve via resolve_profile_identifier; nsec resolves to OUR OWN
        pubkey and is rejected (DM-to-self is a no-op); anything else —
        including a NIP-05 address — is None here (addresses settle
        through the async lookup path below, never this sync paste path).
        """
        pk = resolve_profile_identifier(text)
        if pk and pk == self.main_window.pub_key:
            return None  # nsec / own npub: never a recipient
        return pk

    def _matches(self, entry, query):
        _pk, name, npub = entry
        return query in name.lower() or query in npub.lower()

    # ------------------------------------------------------------------
    # rendering
    # ------------------------------------------------------------------

    def _render(self):
        for r in self.list_rows:
            self.list_box.remove(r)
        self.list_rows = []

        if self.empty_page is not None:
            self.scroll.set_child(self.clamp)
            self.empty_page = None

        query = (self.search_entry.get_text() or "").strip().lower()
        pinned = None
        pinned_verified = False
        nip05_note = None  # one inline status/error row for the address path
        if query:
            pinned = self._resolve_paste(query)
            if not pinned:
                addr = _nip05_candidate(query)
                if addr in self._nip05_ok:
                    pinned = self._nip05_ok[addr]
                    pinned_verified = True
                elif addr in self._nip05_error:
                    nip05_note = self._nip05_error[addr]
                elif addr:
                    if self._nip05_pending is None or self._nip05_pending[0] != addr:
                        self._schedule_nip05_lookup(addr)
                    nip05_note = vocab.text("dm_nip05_lookup", addr=addr)
        if pinned:
            row = self._make_pinned_row(pinned, verified=pinned_verified)
            self.list_box.append(row)
            self.list_rows.append(row)
        elif nip05_note:
            # Doubles as the spinner stand-in while the lookup is in flight,
            # and suppresses the follows-list "No matches" row (the address
            # note is the honest answer for this query, not "No matches").
            self._append_status_row(nip05_note)

        visible = [e for e in self._all_rows if not query or self._matches(e, query)]
        for pk, name, npub in visible:
            if pinned and pk == pinned:
                continue  # pinned row already represents this peer
            row = self._make_row(pk, name, npub)
            self.list_box.append(row)
            self.list_rows.append(row)

        if not self.list_rows:
            if not self._all_rows:
                self._show_empty_follows()
            else:
                empty = Adw.ActionRow(title="No matches", activatable=False)
                empty.add_css_class("dim-label")
                self.list_box.append(empty)
                self.list_rows.append(empty)

    def _show_empty_follows(self):
        self.empty_page = Adw.StatusPage(
            icon_name="system-users-symbolic",
            title="No follows yet",
            description=vocab.text("dm_empty_desc"),
        )
        self.scroll.set_child(self.empty_page)

    def _make_row(self, pk, name, npub):
        row = Adw.ActionRow()
        row.set_activatable(True)
        row.set_size_request(-1, ROW_MIN_HEIGHT)
        row.pubkey = pk

        # GNOSTR-DMNAV: identity block is a button -> the peer's profile
        # (same contract as the inbox); long-press / right-click opens the
        # peer menu (View Profile / Copy npub / Copy pubkey). Row tap
        # elsewhere still starts the thread (unchanged).
        pa = PeerActions(self.main_window, pk)
        prof = self.main_window.db.get_profile(pk) or {}
        pic = prof.get("picture")
        if pic:
            from ..renderer import ContentRenderer

            if ContentRenderer.is_video_url(pic):
                pic = None
        row.add_prefix(make_identity_button(pa, name, npub, pic))
        pa.attach(row)
        row._peer_actions = pa
        return row

    def _make_pinned_row(self, pk, verified=False):
        npub = hex_to_npub(pk) or pk
        row = self._make_row(pk, f"Message {npub[:16]}…", npub)
        if verified:
            # Same '✓' success idiom as the profile-view badge: the pin
            # came from a confirmed NIP-05 round-trip, not a raw paste.
            check = Gtk.Label(label="✓")
            check.add_css_class("success")
            row.add_suffix(check)
        row.add_suffix(Gtk.Image.new_from_icon_name(resolve_icon(DM_ICON_CANDIDATES)))
        return row

    def _append_status_row(self, text):
        row = Adw.ActionRow(title=text, activatable=False)
        row.add_css_class("dim-label")
        self.list_box.append(row)
        self.list_rows.append(row)

    # ------------------------------------------------------------------
    # NIP-05 address -> pubkey (GNOSTR-NIP05-LOOKUP)
    # ------------------------------------------------------------------

    def _schedule_nip05_lookup(self, addr):
        """Debounce: only query after typing settles on this exact address."""
        if self._nip05_timer is not None:
            GLib.source_remove(self._nip05_timer)
        self._nip05_timer = GLib.timeout_add(
            _NIP05_SETTLE_MS, self._fire_nip05_lookup, addr
        )

    def _fire_nip05_lookup(self, addr):
        self._nip05_timer = None
        if (self.search_entry.get_text() or "").strip().lower() == addr:
            self._start_nip05_lookup(addr)
        return False  # one-shot timeout

    def _start_nip05_lookup(self, addr):
        """Resolve off the UI thread (profile_view._verify_nip05_async
        pattern). Each new lookup bumps the token so a result whose input
        moved on is dropped, never displayed."""
        self._nip05_token += 1
        token = self._nip05_token
        self._nip05_pending = (addr, token)

        def work():
            pk, error = self._lookup_nip05_sync(addr)
            GLib.idle_add(self._on_nip05_result, token, addr, pk, error)

        threading.Thread(target=work, daemon=True).start()

    def _lookup_nip05_sync(self, addr):
        """Worker-thread body: directory lookup + round-trip confirm.
        Returns (pubkey, None) or (None, inline error copy). Never raises
        (profile_nips.lookup_nip05 absorbs the whole network side)."""
        res = profile_nips.lookup_nip05(addr)
        if not res:
            return None, vocab.text("dm_nip05_notfound", addr=addr)
        pk, _hints = res
        if not self._confirm_nip05_roundtrip(pk, addr):
            return None, vocab.text("dm_nip05_mismatch", addr=addr)
        return pk, None

    def _confirm_nip05_roundtrip(self, pk, addr):
        """True iff the key's own kind-0 lists `addr` — the contract the
        profile-view verify path enforces for the ✓ badge, applied in the
        reverse direction: directory and account must agree, the directory
        alone is never trusted. Stale/missing local kind-0: one forced
        refetch (ttl=0) then a bounded poll — worker thread only."""
        prof = self.main_window.db.get_profile(pk) or {}
        if not prof.get("nip05"):
            fetch = getattr(self.main_window.client, "fetch_profile", None)
            if callable(fetch):
                fetch(pk, ttl=0)
                deadline = time.monotonic() + _NIP05_ROUNDTRIP_POLL_S
                while time.monotonic() < deadline:
                    prof = self.main_window.db.get_profile(pk) or {}
                    if prof.get("nip05"):
                        break
                    time.sleep(0.05)
        claimed = str(prof.get("nip05") or "").strip().lower()
        return bool(claimed) and claimed == addr

    def _on_nip05_result(self, token, addr, pk, error):
        """Main-thread landing (GLib.idle_add). Settled facts are cached
        either way — re-typing an address must not re-hit the network —
        but the repaint only runs for the lookup that is still live."""
        if pk:
            self._nip05_ok[addr] = pk
        else:
            self._nip05_error[addr] = error
        if self._nip05_pending == (addr, token):
            self._nip05_pending = None
            self._render()
        return False  # one-shot idle

    # ------------------------------------------------------------------
    # signals
    # ------------------------------------------------------------------

    def _on_search_changed(self, entry):
        self._render()

    def _on_entry_activate(self, entry):
        """Enter with a resolved identifier in the box goes straight to the
        thread (the pinned row is the same target). A NIP-05 address only
        counts once its lookup has settled confirmed."""
        text = entry.get_text() or ""
        pk = self._resolve_paste(text)
        if not pk:
            pk = self._nip05_ok.get(_nip05_candidate(text))
        if pk:
            self.main_window.show_dm_thread(pk)

    def _on_row_activated(self, list_box, row):
        pa = getattr(row, "_peer_actions", None)
        if pa is not None and pa.long_pressed():
            # Release right after a long-press: the peer menu owns this tap.
            return
        pk = getattr(row, "pubkey", None)
        if pk:
            self.main_window.show_dm_thread(pk)

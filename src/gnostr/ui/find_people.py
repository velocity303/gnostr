# Find your people (spec nipw-find-your-people-v1)
#
# One page, three paths: (a) share card — QR + name/avatar/handle, never a
# bare npub on the face (§5.6); (b) add a friend — paste feeds
# resolve_profile_identifier UNCHANGED (§5.7); (c) interest packs — strictly
# opt-in kind-39089 People lists with a provenance view that renders from
# pack data alone (§6.2). Invite links are deferred (§8): no key custody
# anywhere in this module.
#
# Phosh posture (house rule): every surface here is a NavigationPage pushed
# on MainWindow.content_nav — never a modal.

import json
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk, Pango  # noqa: E402

try:
    import segno
except ImportError:  # pragma: no cover — flatpak ships segno; degraded UX only
    segno = None

from .. import packs, vocab  # noqa: E402
from ..nostr_utils import hex_to_npub, resolve_profile_identifier  # noqa: E402
from ..renderer import ImageLoader  # noqa: E402


def _profile_name(prof):
    """kind-0 display_name -> name fallback (spec §5.6)."""
    if not prof:
        return ""
    return (prof.get("display_name") or prof.get("name") or "").strip()


def _load_avatar(avatar, picture_url):
    if not picture_url:
        return
    try:
        ImageLoader.load_avatars(picture_url, lambda t: avatar.set_custom_image(t))
    except Exception:
        pass


class _QRArea(Gtk.DrawingArea):
    """segno matrix -> cairo via set_draw_func. GTK4's snapshot renderers
    NEVER call the draw vfunc on a DrawingArea (measured on the Librem 5
    GL renderer: do_draw never fires; the area allocates but paints
    nothing). set_draw_func is the only drawing path that runs."""

    def __init__(self, payload):
        super().__init__()
        self.set_size_request(220, 220)
        self.set_halign(Gtk.Align.CENTER)
        self._matrix = None
        if segno is not None:
            try:
                qr = segno.make(payload, error="M")
                self._matrix = qr.matrix() if callable(qr.matrix) else qr.matrix
            except Exception:
                self._matrix = None
        if self._matrix is None:
            # degraded state label reused verbatim from dialogs.py
            self._fallback = Gtk.Label(
                label="QR unavailable (segno not installed)",
                wrap=True,
                css_classes=["dim-label", "caption"],
            )
        else:
            self.set_draw_func(self._draw)

    def _draw(self, _area, cr, width, height):
        m = self._matrix
        if not m:
            return
        n = len(m)
        side = min(width, height)
        cell = max(1, side // (n + 2))  # quiet zone of 1 cell
        ox = (width - cell * n) // 2
        oy = (height - cell * n) // 2
        cr.set_source_rgb(1, 1, 1)
        cr.rectangle(0, 0, width, height)
        cr.fill()
        cr.set_source_rgb(0, 0, 0)
        for y, row in enumerate(m):
            for x, dark in enumerate(row):
                if dark:
                    cr.rectangle(ox + x * cell, oy + y * cell, cell, cell)
        cr.fill()


class FindPeopleView(Gtk.Box):
    """The three-path page (spec §9 AC1 paths a+b+c-packs)."""

    def __init__(self, main_window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.main_window = main_window
        self.client = main_window.client
        self._packs = {}  # coord -> {"event":…, "relay":…}
        self._pending_pk = None
        self._pending_profile_id = None
        self._pack_timeout_id = None
        self._pack_refresh_pending = False

        scroller = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.append(scroller)

        page = Adw.PreferencesPage()
        scroller.set_child(page)

        self._build_share_group(page)
        self._build_add_group(page)
        self._build_packs_group(page)

        self._pack_handler = self.client.connect(
            "pack-event-received", self._on_pack_event
        )
        self._profile_handler = self.client.connect(
            "profile-updated", self._on_profile_updated
        )
        self.connect("destroy", self._cleanup)
        # WW-FYP-1 (James 2026-12-16): first boot must GUIDE, not ask — a
        # brand-new account lands on packs already populating. Runs after
        # the pack-event handler is connected so a fast relay answer still
        # lands in this view; the manual Load button stays as the retry.
        self._maybe_autoload_packs()

    def _maybe_autoload_packs(self):
        """Auto-fetch packs exactly when the page would otherwise be empty:
        zero follows AND zero applied packs. Every other account keeps the
        manual Load button as the retry affordance and sees no behavior
        change. Probe failure == unknown state: stay conservative, leave
        the manual affordance alone."""
        try:
            follows = []
            if self.client.db and self.client.my_pubkey:
                follows = self.client.db.get_following_list(self.client.my_pubkey) or []
            applied = self.client.get_applied_packs() or {}
        except Exception:
            return
        if follows or applied:
            return
        self._on_load_packs()

    def _cleanup(self, *_):
        for h in (self._pack_handler, self._profile_handler):
            try:
                self.client.disconnect(h)
            except Exception:
                pass
        if self._pack_timeout_id:
            GLib.source_remove(self._pack_timeout_id)
            self._pack_timeout_id = None

    # ------------------------------------------------------------- share card

    def _build_share_group(self, page):
        group = Adw.PreferencesGroup(title=vocab.text("fyp_share_group"))
        vocab.attach(group, "fyp_share_group")
        page.add(group)

        mw = self.main_window
        pk = getattr(mw, "pub_key", "") or ""
        prof = self.client.db.get_profile(pk) if (self.client.db and pk) else None
        name = _profile_name(prof) or "…"
        npub = hex_to_npub(pk) or pk
        relays = self.client.share_card_relays()
        payload = packs.share_card_payload(pk, relays) if pk else ""

        # Card face: avatar + display name + handle line (§5.6 normative).
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        card.set_margin_top(12)
        card.set_margin_bottom(12)
        card.set_halign(Gtk.Align.CENTER)
        self.avatar = Adw.Avatar(
            size=72, show_initials=True, text=name, halign=Gtk.Align.CENTER
        )
        card.append(self.avatar)
        if prof and prof.get("picture"):
            _load_avatar(self.avatar, prof["picture"])
        lbl_name = Gtk.Label(label=name, css_classes=["heading", "title-3"])
        lbl_name.set_wrap(True)
        card.append(lbl_name)
        # Handle line: friendly shows the shortened form — NEVER a bare npub
        # on the card face; technical mode shows the full npub (UA-VOCAB rule:
        # technical name behind the toggle).
        if vocab.show_technical_names():
            handle_line = npub
        else:
            handle_line = packs.shortened_handle(pk) if pk else "…"
        row_lbl = Gtk.Label(
            label=f"{vocab.text('fyp_handle_row')}: {handle_line}",
            css_classes=["caption", "dim-label"],
        )
        row_lbl.set_selectable(True)
        row_lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        row_lbl.set_max_width_chars(32)
        card.append(row_lbl)
        group.add(card)

        # QR (nprofile payload with relay TLVs) or the degraded label.
        if payload:
            qr = _QRArea(payload)
            if getattr(qr, "_matrix", None) is None:
                group.add(qr._fallback)
            else:
                group.add(qr)
            # Plain-text fallback beside the QR (§5.6, for no-camera humans).
            fb = Gtk.Label(
                label=f"{vocab.text('fyp_fallback_row')}: nostr:{npub}",
                css_classes=["caption", "dim-label"],
                wrap=True,
                justify=Gtk.Justification.CENTER,
            )
            fb.set_selectable(True)
            vocab.attach(fb, "fyp_fallback_row")
            group.add(fb)
        # Server line: NIP-65 read relays max 4 (fallback default pool).
        if relays:
            srv = Gtk.Label(
                label=vocab.text("relays_page_title") + ": " + ", ".join(relays),
                css_classes=["caption", "dim-label"],
                wrap=True,
                justify=Gtk.Justification.CENTER,
            )
            srv.set_margin_top(6)
            group.add(srv)

        copy_btn = Gtk.Button(label=vocab.text("fyp_copy_id"), halign=Gtk.Align.CENTER)
        copy_btn.set_margin_top(8)
        copy_btn.connect(
            "clicked", lambda *_: self._copy(f"nostr:{npub}" if pk else "")
        )
        group.add(copy_btn)

    def _copy(self, text):
        if not text:
            return
        # house clipboard pattern (profile_view.copy_to_clipboard)
        display = Gdk.Display.get_default()
        if display is None:
            return
        clipboard = display.get_clipboard()
        if clipboard is None:
            return
        clipboard.set_content(Gdk.ContentProvider.new_for_value(text))
        self.main_window.add_toast(Adw.Toast(title=vocab.text("copied_npub_toast")))

    # ------------------------------------------------------------- add friend

    def _build_add_group(self, page):
        group = Adw.PreferencesGroup(title=vocab.text("fyp_add_group"))
        page.add(group)
        self.add_row = Adw.EntryRow(title=vocab.text("fyp_add_placeholder"))
        self.add_row.set_show_apply_button(True)
        self.add_row.connect("apply", self._on_add_apply)
        group.add(self.add_row)

        self.add_status = Gtk.Label(label="", wrap=True, css_classes=["error-label"])
        self.add_status.set_margin_start(12)
        group.add(self.add_status)

        # confirmed_preview: avatar + name + sample posts + explicit confirm
        # (§5.7: a resolved profile is an async state, NEVER a followed state).
        self.preview = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.preview.set_margin_top(6)
        self.preview.set_margin_bottom(12)
        self.preview.set_margin_start(12)
        self.preview.set_margin_end(12)
        self.preview.set_visible(False)
        self._preview_avatar = Adw.Avatar(size=48, show_initials=True, text="?")
        self._preview_name = Gtk.Label(label="", xalign=0, css_classes=["heading"])
        self._preview_name.set_wrap(True)
        self._preview_samples = Gtk.Label(
            label="", xalign=0, css_classes=["caption", "dim-label"]
        )
        self._preview_samples.set_wrap(True)
        self._preview_samples.set_max_width_chars(48)
        btns = Gtk.Box(spacing=8)
        self.confirm_btn = Gtk.Button(
            label=vocab.text("fyp_add_preview", name="…"),
            css_classes=["pill", "suggested-action"],
        )
        self.confirm_btn.connect("clicked", self._on_add_confirm)
        cancel_btn = Gtk.Button(label="Cancel")
        cancel_btn.connect("clicked", lambda *_: self._reset_add())
        btns.append(self.confirm_btn)
        btns.append(cancel_btn)
        head = Gtk.Box(spacing=10)
        head.append(self._preview_avatar)
        names = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        names.append(self._preview_name)
        head.append(names)
        self.preview.append(head)
        self.preview.append(self._preview_samples)
        self.preview.append(btns)
        group.add(self.preview)

    def _reset_add(self):
        self._pending_pk = None
        self.preview.set_visible(False)
        self.add_status.set_text("")

    def _on_add_apply(self, *_):
        """§5.7: the pasted/scanned string feeds resolve_profile_identifier
        UNCHANGED — no pre-processing, no normalization here."""
        raw = self.add_row.get_text()
        pk = resolve_profile_identifier(raw)
        if not pk:
            self.add_status.set_text(vocab.text("fyp_add_bad"))
            self.preview.set_visible(False)
            return
        self.add_status.set_text("")
        self._pending_pk = pk
        self._render_preview(pk)
        # pending_profile_fetch: fresh kind-0 in the background; the
        # profile-updated signal re-renders the preview when it lands.
        try:
            self.client.fetch_profile(pk)
        except Exception:
            pass

    def _render_preview(self, pk):
        prof = self.client.db.get_profile(pk) if self.client.db else None
        name = _profile_name(prof) or packs.shortened_handle(pk)
        self._preview_avatar.set_text(name[:1] or "?")
        if prof and prof.get("picture"):
            _load_avatar(self._preview_avatar, prof["picture"])
        self._preview_name.set_text(name)
        self.confirm_btn.set_label(vocab.text("fyp_add_preview", name=name))
        # sample posts: local cache only (spec preview; no blocking fetch)
        samples = ""
        try:
            notes = self.client.db.get_feed_global(limit=2, pubkey=pk)
            bits = []
            for ev in notes or []:
                txt = (ev.get("content") or "").strip().replace("\n", " ")
                if txt:
                    bits.append(txt[:80] + ("…" if len(txt) > 80 else ""))
            samples = " · ".join(bits)
        except Exception:
            pass
        self._preview_samples.set_text(samples)
        self.preview.set_visible(True)

    def _on_profile_updated(self, _client, pubkey):
        if pubkey == self._pending_pk and self._pending_pk:
            self._render_preview(self._pending_pk)

    def _on_add_confirm(self, *_):
        if not self._pending_pk:
            return
        result = self.client.add_friend(self._pending_pk)
        if result == "added":
            prof = self.client.db.get_profile(self._pending_pk) or {}
            name = _profile_name(prof) or packs.shortened_handle(self._pending_pk)
            self.main_window.add_toast(
                Adw.Toast(title=vocab.text("fyp_added", name=name))
            )
        elif result == "already":
            self.main_window.add_toast(Adw.Toast(title=vocab.text("fyp_already")))
        else:
            self.add_status.set_text(vocab.text("fyp_packs_failed"))
        self.add_row.set_text("")
        self._reset_add()

    # ----------------------------------------------------------- interest packs

    def _build_packs_group(self, page):
        group = Adw.PreferencesGroup(title=vocab.text("fyp_packs_group"))
        page.add(group)
        self.packs_status = Gtk.Label(label="", wrap=True, css_classes=["dim-label"])
        self.packs_status.set_margin_top(6)
        group.add(self.packs_status)
        self.packs_list = Gtk.ListBox()
        self.packs_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.packs_list.connect("row-activated", self._on_pack_row)
        group.add(self.packs_list)
        load_btn = Gtk.Button(
            label=vocab.text("fyp_packs_load"), halign=Gtk.Align.CENTER
        )
        load_btn.set_margin_top(8)
        load_btn.connect("clicked", self._on_load_packs)
        group.add(load_btn)
        self._refresh_pack_rows()

    def _on_load_packs(self, *_):
        self.packs_status.set_text(vocab.text("fyp_packs_loading"))
        self.client.fetch_interest_packs()
        # legible failure after a quiet window (EOSE closes the one-shot REQ;
        # no events + timeout => tell the user instead of spinning forever)
        if self._pack_timeout_id:
            GLib.source_remove(self._pack_timeout_id)

        def _timeout():
            self._pack_timeout_id = None
            if not self._packs:
                self.packs_status.set_text(vocab.text("fyp_packs_empty"))
            return False

        self._pack_timeout_id = GLib.timeout_add_seconds(8, _timeout)

    def _on_pack_event(self, _client, event_json, source_relay):
        # client already ran the §7 gate (id recompute + BIP-340) before
        # emitting; provenance is coord-keyed so a relay cannot smuggle a
        # different-author pack under a requested coordinate.
        try:
            ev = json.loads(event_json)
        except Exception:
            return
        coord = packs.pack_coord(ev)
        if not coord:
            return
        self._packs[coord] = {"event": ev, "relay": source_relay}
        self.packs_status.set_text("")
        # One REQ fans out to every active relay, so the same pack lands N
        # times and packs arrive one per event — rebuilding the list per
        # event is O(N^2) widget churn and froze the main loop for tens of
        # seconds on mobile (FLX1 report). Coalesce into one rebuild.
        self._schedule_pack_refresh()

    def _schedule_pack_refresh(self):
        if self._pack_refresh_pending:
            return
        self._pack_refresh_pending = True

        def _rebuild():
            self._pack_refresh_pending = False
            self._refresh_pack_rows()
            return False

        GLib.idle_add(_rebuild)

    def _refresh_pack_rows(self):
        child = self.packs_list.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            if isinstance(child, Gtk.ListBoxRow):
                self.packs_list.remove(child)
            child = nxt
        applied = self.client.get_applied_packs()
        for coord, entry in sorted(
            self._packs.items(),
            key=lambda kv: kv[1]["event"].get("created_at", 0),
            reverse=True,
        ):
            ev = entry["event"]
            curator_prof = (
                self.client.db.get_profile(ev.get("pubkey", ""))
                if self.client.db
                else None
            )
            curator = _profile_name(curator_prof) or packs.shortened_handle(
                ev.get("pubkey", "")
            )
            row = Adw.ActionRow(
                title=packs.pack_title(ev),
                # subtitle is Pango markup — a curator display name with
                # a bare '&' must not reach it raw.
                subtitle=GLib.markup_escape_text(
                    f"{vocab.text('fyp_pack_curated', name=curator)} · "
                    f"{vocab.text('fyp_pack_members', n=len(packs.pack_members(ev)))}"
                ),
            )
            row.set_activatable(True)
            if coord in applied:
                row.add_suffix(Gtk.Label(label="✓", css_classes=["success", "heading"]))
            row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            row.coord = coord
            self.packs_list.append(row)

    def _on_pack_row(self, _list, row):
        coord = getattr(row, "coord", None)
        if not coord or coord not in self._packs:
            return
        entry = self._packs[coord]
        view = PackProvenanceView(
            self.main_window, entry["event"], entry["relay"], coord
        )
        page = Adw.NavigationPage(title=packs.pack_title(entry["event"]), child=view)
        self.main_window.content_nav.push(page)


class PackProvenanceView(Gtk.Box):
    """§6.2: title + FULL description + curator identity + COMPLETE member
    list + naddr + created_at, rendered from pack data alone — member kind-0
    profiles may be unavailable (measured: 407-member pack, 0 profiles on 4
    relays) and that is NOT an error state."""

    def __init__(self, main_window, pack_event, source_relay, coord):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.main_window = main_window
        self.client = main_window.client
        self.pack_event = pack_event
        self.source_relay = source_relay
        self.coord = coord
        self._profile_handler = None

        scroller = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.append(scroller)
        page = Adw.PreferencesPage()
        scroller.set_child(page)

        curator = pack_event.get("pubkey", "")
        members = packs.pack_members(pack_event)
        applied = coord in self.client.get_applied_packs()

        # --- identity group ------------------------------------------------
        group = Adw.PreferencesGroup(title=packs.pack_title(pack_event))
        page.add(group)
        desc = packs.pack_description(pack_event)
        if desc:
            dl = Gtk.Label(
                label=desc,
                xalign=0,
                wrap=True,
                margin_top=6,
                margin_bottom=6,
                margin_start=6,
                margin_end=6,
            )
            dl.set_max_width_chars(64)
            group.add(dl)
        cur_prof = self.client.db.get_profile(curator) if self.client.db else None
        cur_name = _profile_name(cur_prof) or packs.shortened_handle(curator)
        cur_row = Adw.ActionRow(
            title=vocab.text("fyp_pack_curated", name=cur_name),
            subtitle=GLib.markup_escape_text(packs.shortened_handle(curator)),
        )
        self._cur_row = cur_row
        cur_avatar = Adw.Avatar(size=32, show_initials=True, text=cur_name)
        self._cur_avatar = cur_avatar
        if cur_prof and cur_prof.get("picture"):
            _load_avatar(cur_avatar, cur_prof["picture"])
        cur_row.add_prefix(cur_avatar)
        group.add(cur_row)
        try:
            self.client.fetch_profile(curator)
            self._profile_handler = self.client.connect(
                "profile-updated", self._on_curator_profile
            )
            self.connect("destroy", self._cleanup)
        except Exception:
            pass
        naddr = packs.pack_naddr(pack_event)
        if naddr:
            na_row = Adw.ActionRow(
                title=vocab.text("fyp_pack_naddr_row"), subtitle=naddr
            )
            copy_btn = Gtk.Button.new_from_icon_name("edit-copy-symbolic")
            copy_btn.set_valign(Gtk.Align.CENTER)
            copy_btn.connect("clicked", lambda *_: self._copy(naddr))
            na_row.add_suffix(copy_btn)
            group.add(na_row)
        when = pack_event.get("created_at", 0)
        if when:
            group.add(
                Adw.ActionRow(
                    title=time.strftime("%Y-%m-%d", time.gmtime(when)),
                    subtitle="created_at",
                )
            )
        warn = packs.pack_size_warning(pack_event)
        if warn:
            wl = Gtk.Label(
                label=vocab.text("fyp_pack_size", n=len(members)),
                wrap=True,
                css_classes=["warning", "caption"],
                margin_top=6,
            )
            group.add(wl)

        # --- apply / remove ------------------------------------------------
        self.action_btn = Gtk.Button(
            label=vocab.text("fyp_pack_remove" if applied else "fyp_pack_apply"),
            halign=Gtk.Align.CENTER,
            css_classes=["pill", "suggested-action"],
            margin_top=12,
        )
        self.action_btn.connect("clicked", self._on_apply_remove)
        group.add(self.action_btn)
        self.applied = applied

        # --- COMPLETE member list (§6.2: hiding any member is a violation) -
        mgroup = Adw.PreferencesGroup(
            title=vocab.text("fyp_pack_members", n=len(members))
        )
        page.add(mgroup)
        following = (
            set(self.client.db.get_following_list(self.client.my_pubkey))
            if (self.client.db and self.client.my_pubkey)
            else set()
        )
        for pk in members:
            prof = self.client.db.get_profile(pk) if self.client.db else None
            name = _profile_name(prof) or packs.shortened_handle(pk)
            row = Adw.ActionRow(
                title=name,
                # subtitle is Pango markup — curator handles can contain &
                subtitle=GLib.markup_escape_text(packs.shortened_handle(pk)),
            )
            av = Adw.Avatar(size=24, show_initials=True, text=name)
            if prof and prof.get("picture"):
                _load_avatar(av, prof["picture"])
            row.add_prefix(av)
            if pk in following:
                row.add_suffix(Gtk.Label(label="✓", css_classes=["success"]))
            mgroup.add(row)

    def _copy(self, text):
        display = Gdk.Display.get_default()
        if display is None:
            return
        clipboard = display.get_clipboard()
        if clipboard is None:
            return
        clipboard.set_content(Gdk.ContentProvider.new_for_value(text))

    def _cleanup(self, *_):
        if self._profile_handler:
            try:
                self.client.disconnect(self._profile_handler)
            except Exception:
                pass

    def _on_curator_profile(self, _client, pubkey):
        """Curator kind-0 landed: update the row IN PLACE (no rebuild — the
        member list and apply state stay untouched)."""
        if pubkey != self.pack_event.get("pubkey"):
            return
        prof = self.client.db.get_profile(pubkey)
        if not prof:
            return
        name = _profile_name(prof)
        if not name:
            return
        self._cur_row.set_title(vocab.text("fyp_pack_curated", name=name))
        self._cur_avatar.set_text(name[:1])
        if prof.get("picture"):
            _load_avatar(self._cur_avatar, prof["picture"])

    def _on_apply_remove(self, *_):
        if self.applied:
            if self.client.remove_interest_pack(self.coord):
                self.main_window.add_toast(
                    Adw.Toast(title=vocab.text("fyp_pack_removed_toast"))
                )
                self.action_btn.set_label(vocab.text("fyp_pack_apply"))
                self.applied = False
            return
        added = self.client.apply_interest_pack(self.pack_event, self.source_relay)
        if added < 0:
            self.main_window.add_toast(Adw.Toast(title=vocab.text("fyp_packs_failed")))
            return
        self.main_window.add_toast(
            Adw.Toast(title=vocab.text("fyp_pack_applied_toast", n=added))
        )
        self.action_btn.set_label(vocab.text("fyp_pack_remove"))
        self.applied = True

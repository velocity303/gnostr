"""GoalsPage — the opt-in NIP-75 goals section (kind 9041).

Card G of nipw2026-11-zap-goals-v1. The sibling of ArticlesPage
(articles_page.py) with the same opt-in posture: opening this row IS the
opt-in — a dedicated 9041 live REQ opens on map, CLOSEs on unmap, and the
kind-1 feed subs are never broadened (agentic-flood posture).

Row states (spec §GoalCard + live-probe posture):
  * well-formed open goal  -> summary, author, target sats, Zap button
  * closed goal            -> 'closed' chip, no Zap button
  * malformed goal (~12% live: missing amount/relays tags) -> 'goal
    malformed' degraded chip, no Zap button, NEVER a crash — the parser
    (goals.parse_goal) never raises on live junk.
  * multi-beneficiary goal (a 'zap' tag; needs NIP-57 App. G split that
    gnostr's single-recipient ZapFlow does not implement) -> read-only
    chip, no Zap button. Recorded in the spec report.

Progress tally: gated behind goals.tally_enabled() (GNOSTR_GOALS_TALLY)
until the live goal-zap E2E settles. Candidate source is the VERIFIED-zap
table (db.zaps_for_event(card.id)) — gate decision F1: kind 9735 never
reaches the events feed table (NostrClient._handle_event routes every
9735 to the verification queue and the verified receipt persists only in
`zaps`), so the old get_feed_kind(9735) query was provably empty and the
bar could never move. The tally itself (goals.tally_verified_zaps,
closed_at cutoff on the stored 9735 created_at) is unit-tested
unconditionally.

Zap-to-goal: the reader-page pattern (start_zap -> ZapFlow) with the
goal's relays tag copied VERBATIM via start_zap(goal_relays=...) — the
9734 request and its publish fan-out both use that list (zaps/send.py
relays_override).
"""

import json

from gi.repository import Adw, GObject, Gtk

from .. import goals, nostr_utils, vocab
from ..service.feed_model import FeedModel
from ..service.feed_pagination import backfill_filter, make_source

# Shared dim helpers — same rendering idiom as ArticlesPage (import-guard
# mirrors articles_page.py:67-71 so a leaner checkout still imports).
try:
    from ..longform import _ago, _short_pk
except Exception:  # pragma: no cover

    def _ago(ts):
        return ""

    def _short_pk(pk):
        return (pk or "")[:8]


class GoalsPage(Gtk.Box):
    """Kind-9041 section: FeedModel-backed infinite scroll + live arrivals
    on the all-kinds quote signal, section-bounded to kind 9041 from
    followed authors (plus the owner)."""

    GOAL_LIMIT = goals.GOAL_FEED_LIMIT  # 30/page/relay (spec)
    GOAL_LIVE_CAP = 500  # bounded in-memory buffer (house)
    GOAL_SCAN_LIMIT = 1000  # local scan window cap
    FEED_ID = goals.goal_sub_id()  # "nipw1123_goals"

    def __init__(self, main_window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.main_window = main_window
        self.client = main_window.client
        self.db = main_window.db
        # The section follows the same social set as the main feed: people
        # the user follows (+ the owner). Resolved lazily — the following
        # table is only populated after CONNECTED.
        self._owner = getattr(main_window, "pub_key", None)
        self._model_authors_locked = False
        self._section_open = False

        self.model = FeedModel(
            make_source("goals", self.db, self._owner),
            page_size=self.GOAL_LIMIT,
            live_limit=self.GOAL_LIVE_CAP,
        )

        self._cards = {}  # goal_id -> GoalCard
        self._row_by_id = {}  # goal_id -> Gtk.ListBoxRow
        self._live_events = {}  # goal_id -> raw 9041 event
        self._rows_pooled = 0

        clamp = Adw.Clamp(maximum_size=680)
        clamp.set_hexpand(True)
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.connect("notify::vadjustment", self._on_scroll_adjustments)
        clamp.set_child(scroll)
        self.append(clamp)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        scroll.set_child(box)

        bar = Gtk.Box(spacing=6)
        bar.set_margin_top(10)
        bar.set_margin_start(12)
        bar.set_margin_end(12)
        title = Gtk.Label(label="Goals")
        title.add_css_class("title-2")
        bar.append(title)
        refresh = Gtk.Button(label="Refresh")
        refresh.add_css_class("flat")
        refresh.connect("clicked", self._on_refresh)
        bar.append(refresh)
        box.append(bar)

        self.empty_hint = Gtk.Label(label="No goals from people you follow yet.")
        self.empty_hint.add_css_class("dim-label")
        self.empty_hint.set_margin_top(24)
        self.empty_hint.set_wrap(True)

        self.list_box = Gtk.ListBox()
        self.list_box.add_css_class("boxed-list")
        self.list_box.set_margin_top(8)
        self.list_box.set_margin_start(12)
        self.list_box.set_margin_end(12)
        self.list_box.set_selection_mode(Gtk.SelectionMode.NONE)
        self.list_box.connect("row-activated", self._on_row_activated)

        self._load()
        self._wire_history_watcher()

        self.connect("map", self._on_map)
        self.connect("unmap", self._on_unmap)
        if self.client is not None:
            self.client.connect("quote-event-received", self._on_quote_event)

    # ------------------------------------------------------------------
    # Section subscription — opening this row IS the opt-in
    # ------------------------------------------------------------------

    def _on_map(self, *_args):
        self._section_open = True
        self._ensure_follow_reveal()
        self._recheck_and_follow_up()
        self._follow_up()

    def _on_unmap(self, *_args):
        self._section_open = False
        close = getattr(self.client, "close_goal_section", None)
        if close is not None:
            try:
                close()
            except Exception:
                pass

    def _ensure_follow_reveal(self):
        """Open the live 9041 sub with the resolved follow set. Re-runs
        once the following table populates; stable afterward."""
        client = self.client
        if client is None:
            return
        open_sub = getattr(client, "open_goal_section", None)
        if open_sub is None:
            return
        authors = self._follow_authors()
        if not authors:
            return
        try:
            open_sub(authors, self.GOAL_LIMIT)
        except Exception:
            return
        self._model_authors_locked = True

    def _follow_authors(self):
        if self.db is None or not self._owner:
            return []
        try:
            following = self.db.get_following_list(self._owner) or []
        except Exception:
            return []
        if not following:
            return []
        authors = list(dict.fromkeys(list(following) + [self._owner]))
        return authors

    def _section_authors(self):
        """Section boundary: the followed set (+ owner). Kept for the live
        quote boundary — non-followed arrivals never enter the section."""
        if not self._owner:
            return None  # anonymous session: no boundary computable
        authors = set(self._follow_authors())
        if not authors and not self._model_authors_locked:
            return None  # following table not populated yet: stay inert
        return authors

    # ------------------------------------------------------------------
    # Load / pagination
    # ------------------------------------------------------------------

    def _load(self):
        """Render the newest goals for the section out of the local DB
        (capped window). A 30-cap first paint (the section's own page
        size) so the Librem5 has something readable before pagination."""
        self._cards.clear()
        self._row_by_id.clear()
        self._rows_pooled = 0
        for child in self.list_box.get_last_child():
            if child is not None:
                self.list_box.remove(child)

        events = []
        if self.db is not None:
            try:
                events = (
                    self.db.get_feed_kind(goals.KIND_GOAL, limit=self.GOAL_SCAN_LIMIT)
                    or []
                )
            except Exception:
                events = []

        visible = events[: self.GOAL_LIMIT]
        self._render_cards(visible)
        self._prime_model(events)
        self.empty_hint.set_visible(not visible)

    def _reload(self):
        self._load()
        self._follow_up()

    def _render_cards(self, events):
        # The DB page arrives newest-first; render oldest -> newest so
        # append order matches every other feed.
        rendered = 0
        for ev in reversed(events or []):
            card = goals.parse_goal(ev)
            if card is None:
                continue  # kind guard + total failure only (malformed stays)
            self._render_card(card)
            rendered += 1
            if rendered >= self.GOAL_LIVE_CAP:
                break

    def _render_card(self, card, at_top=False):
        """Append one goal row (or re-render a live arrival at the head).

        Goals are non-addressable: no edit-replacement — newest-only by
        event id (dedupe via _row_by_id)."""
        if card.id in self._row_by_id:
            return
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)

        # Malformed goals render the DEGRADED state on purpose (spec): the
        # user sees that the author posted a broken goal, and the row is
        # dimmed with no action.
        if card.malformed:
            head = Gtk.Label(label="⚠ goal malformed")
            head.add_css_class("heading")
            head.add_css_class("dim-label")
            box.add_css_class("dim-label")
        else:
            head = Gtk.Label(label=card.summary or "goal")
            head.add_css_class("heading")
        head.set_wrap(True)
        head.set_xalign(0)
        box.append(head)

        prof = self.db.get_profile(card.pubkey) if self.db is not None else None
        prof = prof or {}
        name = (
            prof.get("display_name")
            or prof.get("name")
            or nostr_utils.hex_to_npub(card.pubkey)
            or _short_pk(card.pubkey)
        )
        meta_text = f"{name} · {_ago(card.created_at)}"
        if card.amount_msat:
            meta_text += f" · ⚡{card.amount_msat // 1000:,} sats goal"
        if card.closed_at:
            meta_text += f" · closes {_ago(card.closed_at)}"
        meta = Gtk.Label(label=meta_text)
        meta.add_css_class("dim-label")
        meta.set_xalign(0)
        box.append(meta)

        # Progress tally — behind the spec flag (GNOSTR_GOALS_TALLY) until
        # the live goal-zap E2E settles (report §3). Gate decision F1: the
        # candidates are the VERIFIED zap rows of THIS goal from the `zaps`
        # table (db.zaps_for_event) — kind 9735 never reaches the feed
        # table (NostrClient._handle_event routes every 9735 to the
        # verification queue), so a get_feed_kind(9735) query is provably
        # empty. The zaps rows are already signature-verified, relay-echo
        # deduped (event_id PK + bolt11), and carry the amount decoded
        # from the invoice at ingest; ts is the 9735's created_at, so the
        # closed_at cutoff applies unchanged. tally/cutoff logic is
        # unit-tested regardless (goals.tally_verified_zaps).
        if goals.tally_enabled() and not card.malformed:
            progress = None
            try:
                rows = self.db.zaps_for_event(card.id) if self.db is not None else []
                progress = goals.tally_verified_zaps(card, rows or [])
            except Exception:
                progress = None
            if progress is not None:
                bar = Gtk.ProgressBar()
                bar.set_fraction(progress.progress_pct / 100.0)
                bar.set_show_text(True)
                bar.set_text(
                    f"{progress.sum_msat // 1000:,} / "
                    f"{progress.amount_msat // 1000:,} sats"
                )
                box.append(bar)
                if progress.skipped:
                    skip = Gtk.Label(
                        label=f"{progress.skipped} receipt(s) with no readable amount"
                    )
                    skip.add_css_class("dim-label")
                    skip.set_xalign(0)
                    box.append(skip)

        actions = Gtk.Box(spacing=8)
        actions.set_halign(Gtk.Align.END)
        if card.malformed:
            chip = Gtk.Label(label="goal malformed")
            chip.add_css_class("dim-label")
            actions.append(chip)
        elif card.multi_beneficiary:
            # ZapFlow is single-recipient: no NIP-57 App. G zap-tag split.
            # Multi-beneficiary goals are READ-ONLY in gnostr (recorded in
            # the spec report as the §Open-questions answer).
            chip = Gtk.Label(label="multi-beneficiary · read-only")
            chip.add_css_class("dim-label")
            actions.append(chip)
        elif card.closed:
            chip = Gtk.Label(label="closed")
            chip.add_css_class("dim-label")
            actions.append(chip)
        elif card.zappable:
            zap = Gtk.Button(label=vocab.text("zap_btn_label"))
            vocab.attach(zap, "zap_btn_label")
            zap.add_css_class("pill")
            zap.connect("clicked", lambda _b, c=card: self._on_zap(c))
            actions.append(zap)
        box.append(actions)

        row = Gtk.ListBoxRow()
        row.set_child(box)
        row.card = card
        if at_top:
            self.list_box.insert(row, 0)
        else:
            self.list_box.append(row)
        self._cards[card.id] = card
        self._row_by_id[card.id] = row
        self._rows_pooled = min(self._rows_pooled + 1, self.GOAL_LIVE_CAP)

    def _on_row_activated(self, _listbox, row):
        """Rows are not readers — activating a goal opens the author's
        ProfileView (the goal itself is fully described on the row)."""
        card = getattr(row, "card", None)
        show = getattr(self.main_window, "show_profile", None)
        if card is not None and show is not None:
            show(card.pubkey)

    def _on_zap(self, card):
        """Zap-to-goal (spec §Zap-to-goal): the SAME entry point the feed /
        article reader use (zaps.ui.start_zap -> ZapFlow). The event pointer
        carries this goal's id and kind 9041; goal_relays carries the
        goal's relays tag VERBATIM — ZapFlow builds the 9734 (never itself
        published) with it as the relays tag, so the recipient publishes the
        9735 receipt on the goal's own relays. start_zap owns every toast
        and dialog (recipient-has-no-lnurl included); this page signs
        nothing."""
        from ..zaps.ui import start_zap

        start_zap(
            self.main_window,
            card.pubkey,
            event=(card.id, goals.KIND_GOAL),
            goal_relays=goals.goal_zap_relays(card),
        )

    def _on_refresh(self, _btn):
        self._reload()
        if self._section_open:
            self._ensure_follow_reveal()

    # ------------------------------------------------------------------
    # Live arrivals (section boundary on the all-kinds quote signal)
    # ------------------------------------------------------------------

    def _on_quote_event(self, _client, event_json):
        if not self._section_open:
            return
        try:
            ev = json.loads(event_json)
        except (ValueError, TypeError):
            return
        if not isinstance(ev, dict) or ev.get("kind") != goals.KIND_GOAL:
            return
        boundary = self._section_authors()
        if boundary is not None and ev.get("pubkey") not in boundary:
            return  # non-followed author: never enters the section
        card = goals.parse_goal(ev)
        if card is None or card.id in self._cards:
            return
        self._live_events[card.id] = ev
        if self.model is not None:
            self.model.prepend_new([ev])
            self.model.flush_new_at_top()
        self._render_card(card, at_top=True)
        self.empty_hint.set_visible(False)
        if self._rows_pooled > self.GOAL_LIVE_CAP:
            for child in self.list_box.get_last_child():
                if child is not None:
                    self.list_box.remove(child)
            self._rows_pooled = self.GOAL_LIVE_CAP

    # ------------------------------------------------------------------
    # Infinite scroll (mirror of ArticlesPage; kind-1 feeds never touched)
    # ------------------------------------------------------------------

    def _on_scroll_adjustments(self, _scroll, _pspec):
        adj = _scroll.get_vadjustment()
        if adj is None:
            return
        if adj.get_value() + adj.get_page_size() >= adj.get_upper() - 240:
            if self._request_history():
                return
            if self.model is not None:
                try:
                    ids = self.model.load_older(self.GOAL_LIMIT) or []
                except Exception:
                    ids = []
                for eid in ids:
                    row = self.db.get_event_by_id(eid) if self.db else None
                    if not row:
                        continue
                    card = goals.parse_goal(row)
                    if card is not None:
                        self._render_card(card)
        if adj.get_value() <= 240 and self.model is not None:
            try:
                ids = self.model.load_newer(self.GOAL_LIMIT) or []
            except Exception:
                ids = []
            for eid in ids:
                row = self.db.get_event_by_id(eid) if self.db else None
                if not row:
                    continue
                card = goals.parse_goal(row)
                if card is not None:
                    self._render_card(card, at_top=True)

    def _request_history(self):
        """NIP-01 history REQ when the DB tier is exhausted (mirrors
        ArticlesPage._request_history; goals filter from backfill_filter)."""
        client = self.client
        if client is None:
            return False
        if getattr(self, "_history_req_in_flight", False):
            return False
        if not hasattr(client, "request_backfill"):
            return False
        if self.model is None or not self.model.exhausted:
            return False
        cursor = self.model.cursor
        try:
            filt = backfill_filter(
                self.FEED_ID, self._owner, cursor, self.GOAL_LIMIT, self.db
            )
        except Exception:
            return False
        if filt is None:
            return False
        self._history_req_in_flight = True
        try:
            client.request_backfill(self.FEED_ID, filt)
        except Exception:
            self._history_req_in_flight = False
            return False
        return True

    def _wire_history_watcher(self):
        client = self.client
        if client is None:
            return
        if getattr(self, "_history_backfill_connected", False):
            return
        if not hasattr(client, "backfill_done"):
            return
        try:
            client.connect("backfill_done", self._on_backfill_done)
            self._history_backfill_connected = True
        except Exception:
            pass

    def _on_backfill_done(self, _client, feed_id, count):
        if feed_id != self.FEED_ID:
            return
        self._history_req_in_flight = False
        if count and self._section_open:
            # Landed rows are already persisted; re-run the bounded load so
            # they page in immediately (DB-tier posture, same as articles).
            self._load()

    def _recheck_and_follow_up(self):
        if self.model is None:
            return
        if self.model.at_top or self.model.exhausted:
            self._follow_up()

    def _follow_up(self):
        """Re-pull the DB tier newer than the window (live rows that
        arrived while the page was detached)."""
        if self.model is None:
            return
        try:
            ids = self.model.load_newer(self.GOAL_LIMIT) or []
        except Exception:
            return
        if not ids:
            return
        for eid in ids:
            row = self.db.get_event_by_id(eid) if self.db else None
            if not row:
                continue
            card = goals.parse_goal(row)
            if card is not None and card.id not in self._row_by_id:
                self._render_card(card, at_top=True)

    def _prime_model(self, events):
        if self.model is None:
            return
        self.model.reset()
        self.model.append([ev.get("id") for ev in events if ev.get("id")])
        self.model.follow_up()

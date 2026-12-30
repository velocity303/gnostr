# src/ui/feed_view.py
"""Feed page — thin GTK glue over service.feed_model.FeedModel.

Workstream #0. All the hard behavior (bounded window, keyset cursor,
eviction, live-prepend buffer, end-of-DB sentinel) lives in FeedModel,
which is GTK-free and unit-tested headless. This view only:

  * owns the ScrolledWindow + vadjustment scroll plumbing
  * maps model.event_ids -> PostWidget instances (reusing widgets by
    event id so content is never re-rendered)
  * reacts to scroll position:
      near-bottom -> evict posts that scrolled out the top, load older
      near-top    -> re-pull evicted newer posts (or auto-flush the
                     new-posts buffer when already at the top)

The feed page is model-driven for every feed kind (infinite-scroll
phase 1). Every feed kind (following/global/me) is model-driven
via `start_model_feed(kind)` — the FeedSource picks the DB query; the
scroll wiring is inert only when ``self.feed_model`` is None (no feed
started).
"""
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw, GLib

from ..util.scroll_gate import ScrollGate

# Scroll thresholds in pixels. NEAR_BOTTOM_PX triggers load-older when
# the user is within this distance of the end of the feed. NEAR_TOP_PX
# triggers the re-pull / buffer flush when the user is within this
# distance of the top of the feed.
NEAR_BOTTOM_PX = 300
NEAR_TOP_PX = 120
# Max consecutive auto-continuation loads while pinned at the bottom of the
# feed (one scroll gesture). Bounds the work a single gesture can trigger;
# the counter resets on the next genuine value-changing scroll.
_BOTTOM_AUTO_CAP = 8
# VID-2: viewport-pause settle delay (ms). The scan runs this long after the
# last scroll tick, so a fast flick past a video never pauses it — consistent
# with ScrollGate semantics (grace starts at motion stop, not finger-up).
SCROLL_SETTLE_MS = 200


class FeedView(Adw.NavigationPage):
    def __init__(self, main_window):
        super().__init__(title="Feed", tag="feed")
        self.main_window = main_window
        # Set by MainWindow for the "following" feed (None otherwise).
        self.feed_model = None
        self._loading_older = False
        # VID-FLX1-FREEZE: generation counter for chunked hydration — a
        # newer _sync_window invalidates any pending _hydrate_chunk tick.
        self._hydrate_gen = 0
        # GNOSTR-FLX2 C: adaptive per-tick widget budget — starts at
        # HYDRATE_BATCH and shrinks when a build tick overruns the budget
        # (phone), grows back when ticks are cheap (laptop). See
        # _hydrate_chunk/flush_new.
        self._hydrate_batch = self.HYDRATE_BATCH
        # sub_id of the in-flight relay backfill REQ (phase 2), else None.
        self._backfill_inflight = None
        # DB-SEEDED-METRICS: monotonic timestamp of the last engagement
        # backfill attempt (throttle for the window-sync trigger).
        self._engagement_backfill_at = 0.0
        # UX-STABILITY: live-flush metrics gate. While a good-faith
        # engagement REQ for the buffered ids is in flight, _gate_sub holds
        # its sub_id (matched against 'backfill-done') and _gate_timer the
        # timeout source; the flush is deferred until one of them fires.
        self._gate_sub = None
        self._gate_timer = None
        self._gate_scroll_to_top = False
        # UX-STABILITY: pending viewport anchor (event_id, offset) re-applied
        # after every hydration chunk — flush_new inserts above the viewport
        # while widgets are still streaming in, and each insertion moves the
        # anchor's y.
        self._pending_anchor = None
        self._syncing = False
        # Scroll-trigger state: the last scroll value seen. A zone fires
        # only when the value actually changes — i.e. a real user scroll.
        # A page load grows the content (upper) without moving value, so an
        # at-rest scroll can't cascade; the next real scroll re-fires.
        # Programmatic moves (anchor restore, scroll-to-top) run under
        # _syncing and never count.
        self._last_value = None
        # Consecutive auto-continuation loads since the last genuine
        # scroll (capped at _BOTTOM_AUTO_CAP to bound one gesture's work).
        # Reset whenever a genuine value-changing scroll arrives.
        self._bottom_auto = 0
        self._top_auto = 0
        # GNOSTR-EMPTYFEED-PULL (t_cc5753e9): one-shot auto-pull state for
        # a feed page that opens rendering zero posts. MainWindow.switch_feed
        # arms it per user-initiated open (suppressed on the pull's own
        # re-entry); the timer fires the check after the open's own REQ has
        # had a grace window to deliver. See arm_empty_autopull.
        self._autopull_armed = False
        self._autopull_timer = None
        self._autopull_restore_timer = None

        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_child(self.box)

        # Header bar with refresh button.
        hb = Adw.HeaderBar()
        btn_refresh = Gtk.Button(icon_name="view-refresh-symbolic")
        btn_refresh.set_tooltip_text("Refresh Feed")
        btn_refresh.connect("clicked", self.on_refresh_clicked)
        hb.pack_end(btn_refresh)
        # GNOSTR-CURATE-P1 (spec §5 S2): raw/filtered toggle for the Global
        # Feed. Client-side only — flips the rank-collapse gate and rebuilds
        # widgets from the FeedModel window; zero REQs, no resubscribe.
        # Hidden unless the global feed is up AND rank scoring is active
        # (nothing to un-filter otherwise). MainWindow owns the flag.
        self._raw_pill = Gtk.Button(label="Show raw", css_classes=["flat", "pill"])
        self._raw_pill.set_visible(False)
        self._raw_pill.connect("clicked", self._on_raw_pill_clicked)
        hb.pack_start(self._raw_pill)
        # FILTER-ICON (keyword-filter-v1 §8): the reveal chip that lived here
        # crowded the mobile status bar. The affordance moved to the sidebar
        # footer network status area (Sidebar.filter_button); FeedView still
        # computes the per-feed count and pushes it there via
        # update_filter_toggle().
        self.box.append(hb)

        # "N new posts" pill — fixed above the scroll area (not
        # scrolling), hidden until the FeedModel buffers live events.
        self._pill = Gtk.Button(label="New posts", css_classes=["flat", "pill"])
        self._pill.set_halign(Gtk.Align.CENTER)
        self._pill.set_margin_top(6)
        self._pill.set_visible(False)
        self._pill.connect("clicked", self.on_pill_clicked)
        self.box.append(self._pill)

        # Content area.
        self._scrolled = Gtk.ScrolledWindow(vexpand=True)
        self._scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        c = Adw.Clamp(maximum_size=600)
        self.posts_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        # End-of-feed sentinel — permanent last child of posts_box, hidden
        # until the FeedModel reports end-of-DB.
        self._sentinel = Gtk.Label(
            label="You're all caught up",
            css_classes=["caption", "dim-label"],
        )
        self._sentinel.set_margin_top(12)
        self._sentinel.set_visible(False)
        self.posts_box.append(self._sentinel)
        c.set_child(self.posts_box)
        self._scrolled.set_child(c)
        self.box.append(self._scrolled)

        # GNOSTR-EMPTYFEED (t_7d656db9): in-place discovery swap slot. The
        # MainWindow decides WHEN (empty follow set — widgets don't decide
        # what to show) and hands a built view to show_discovery; the view
        # instance stays MainWindow-owned so it survives detach/reattach.
        self._discovery_view = None

        # Scroll plumbing.
        self._vadj = self._scrolled.get_vadjustment()
        # "value-changed", NOT "changed": Gtk.Adjustment.set_value() emits
        # value-changed only — "changed" fires solely for upper/page_size/
        # step changes. Connecting the pagination trigger to "changed" (the
        # old wiring) meant scrolling never paged: the handler never ran.
        self._vadj.connect("value-changed", self.on_scroll_changed)
        # Touch-activation cooldown after scroll momentum. Stamped on the vadj's
        # "value-changed" (not "changed") so the kinetic glide phase naturally
        # starts the grace window at motion stop, not finger-up. A separate
        # handler from on_scroll_changed: programmatic anchor moves fire neither
        # and must never cool down an at-rest feed.
        self._scroll_gate = ScrollGate()
        self._scroll_gate.reset()
        self._vadj.connect(
            "value-changed",
            lambda adj: self._mark_scroll_stamp(adj),
        )
        # VID-2: viewport-aware video pause/resume. Debounced timer restarted
        # on every scroll tick, so the sweep only runs SCROLL_SETTLE_MS after
        # motion stops — a fast flick past a video never pauses it. Unmapping
        # (page switch/tab hide) pauses immediately; the next mapped scan
        # resumes whatever this paused.
        self._viewport_scan_id = None
        self.connect("unmap", self._on_unmap_pause_videos)

    # ------------------------------------------------------------------
    # VID-2: viewport-aware video pause/resume
    # ------------------------------------------------------------------

    def _on_unmap_pause_videos(self, *_args):
        """Page left the screen: pause everything still playing now, no
        debounce (there will be no further scroll tick to settle on)."""
        try:
            from ..renderer import VideoPlayer

            VideoPlayer.pause_all_playing()
        except Exception:
            pass  # video stack unavailable — nothing playing to pause

    def _schedule_viewport_scan(self):
        """Restart the settle timer: fires SCROLL_SETTLE_MS after the LAST
        scroll tick of a gesture (same restart-on-tick pattern as a debounce)."""
        if self._viewport_scan_id is not None:
            GLib.source_remove(self._viewport_scan_id)
        self._viewport_scan_id = GLib.timeout_add(
            SCROLL_SETTLE_MS, self._run_viewport_scan
        )

    def _run_viewport_scan(self):
        self._viewport_scan_id = None
        try:
            from ..renderer import VideoPlayer

            VideoPlayer.scan_viewport(self._scrolled)
        except Exception:
            pass  # video stack unavailable — nothing to sweep
        return False  # one-shot; the next scroll tick re-arms it

    def _mark_scroll_stamp(self, adjustment):
        """Stamp the scroll gate on a genuine value-changing scroll.

        Skip while syncing: programmatic anchor moves (restore, scroll-to-top)
        move the vadjustment but are not user gestures — they must not cool down
        activations so a deliberate tap right after auto-scroll still works.
        """
        if self._syncing:
            return
        self._schedule_viewport_scan()
        # Record whether this scroll was a touch drag or a wheel/pointer scroll
        # so pointer activation can bypass the cooldown (desktop edge case).
        is_touch = self._last_scroll_was_touch()
        self._scroll_gate.mark_scroll(is_touch=is_touch)

    def _last_scroll_was_touch(self):
        """Return whether the last scroll was touch-originated.

        Peek at the ScrolledWindow's last event to classify the scroll: a touch
        drag vs a wheel tick. Falls back to True (gate it) when unknown so a
        touch device stays protected; slice 1 measures on-device before tuning.
        """
        try:
            last = self._scrolled.get_last_event()
            if last is None:
                return True
            device = last.get_device()
            source = device.get_source_device() if device else None
            if source is None:
                # No device info yet (e.g. very first event) — assume touch so a
                # touch device stays gated rather than un-gated by accident.
                return True
            return ScrollGate.is_touch_source(source)
        except Exception:
            return True

    # ------------------------------------------------------------------
    # Scroll plumbing
    # ------------------------------------------------------------------

    def on_scroll_changed(self, adjustment):
        """React to scroll position. No-op for non-model feeds."""
        if self.feed_model is None or self._syncing:
            return
        upper = adjustment.get_upper()
        page = adjustment.get_page_size()
        value = adjustment.get_value()
        # Distances are only meaningful when content overflows the viewport.
        if upper <= page:
            return
        dist_top = value
        dist_bottom = (upper - page) - value
        # Fire only on a genuine value change (real user scroll). A page
        # load changes upper, not value, so an at-rest feed can't cascade;
        # the next real scroll re-fires. Programmatic moves run under
        # _syncing and are ignored. Both zones are checked (not elif): a
        # short feed at value=0 is legitimately near BOTH top and bottom.
        if self._last_value == value:
            return
        self._last_value = value
        # A genuine scroll (value actually moved) is a new gesture — reset
        # the auto-continuation counters so one gesture's work is bounded.
        self._bottom_auto = 0
        self._top_auto = 0
        if dist_bottom <= NEAR_BOTTOM_PX:
            self._on_near_bottom()
        if dist_top <= NEAR_TOP_PX:
            self._on_near_top()

    def _on_near_bottom(self):
        """Load the next (older) page and keep the viewport pinned at the
        bottom while there's still more history.

        With a bounded window the content height is ~constant, so once the
        user reaches the absolute bottom the scroll value is clamped and
        can't move — a value-change trigger alone could never page to
        end-of-DB. So after each page we re-check: if the user is still at
        the bottom and the feed isn't exhausted, load the next page (via an
        idle hop, to avoid deep recursion). A consecutive-load cap stops a
        single scroll gesture from draining an unbounded feed; the cap
        resets whenever a genuine (value-changing) scroll arrives."""
        if self._loading_older:
            return
        m = self.feed_model
        if m is None:
            return
        if m.exhausted:
            # Two-tier backfill (phase 2): the DB has nothing older, so
            # ask the relays for history and re-query when they answer.
            self._begin_backfill()
            return
        self._loading_older = True
        try:
            added = m.load_older()
        finally:
            self._loading_older = False
        # Sync on new rows, or when we just hit the end-of-DB (empty page)
        # so the "caught up" sentinel can appear. The model self-bounds the
        # window (evicting the newest overflow off the top); the view just
        # re-syncs the box and restores the scroll anchor.
        if added or m.exhausted:
            # FEED-WHEEL: mutate the box in place when the delta is a
            # plain scroll-down page (older page appended below the
            # viewport + off-screen head eviction); the full rebuild
            # stays for everything else. Rebuilding the whole box on
            # every wheel tick is the "refresh!" UX this replaces.
            if not self._try_incremental_sync():
                self._sync_window(anchor_id=self._topmost_visible_id())
        self._maybe_continue_bottom()

    def _maybe_continue_bottom(self):
        """Continue paging to end-of-DB while the user stays at the bottom."""
        m = self.feed_model
        if (
            m is None
            or m.exhausted
            or self._backfill_inflight
            or self._bottom_auto >= _BOTTOM_AUTO_CAP
        ):
            return
        upper = self._vadj.get_upper()
        page = self._vadj.get_page_size()
        value = self._vadj.get_value()
        at_bottom = (upper - page) - value <= NEAR_BOTTOM_PX
        if at_bottom:
            self._bottom_auto += 1
            GLib.idle_add(self._on_near_bottom)

    # ------------------------------------------------------------------
    # Two-tier backfill (infinite-scroll phase 2)
    # ------------------------------------------------------------------

    def _begin_backfill(self):
        """Ask the relays for history older than the window tail.

        The DB tier is exhausted; the relay tier pages in events that were
        never seen (older than the live subscription, pruned cache).
        Events land in the DB via the normal event-received path; the
        'backfill-done' signal (all relays EOSE'd) re-triggers the page
        load. One in flight per feed; the client throttles the REQ rate.
        """
        m = self.feed_model
        if m is None or self._backfill_inflight:
            return
        from ..service.feed_pagination import backfill_filter

        kind = m.source.kind if getattr(m, "source", None) else "following"
        mw = self.main_window
        filt = backfill_filter(kind, mw.pub_key, m.cursor, m.page_size, mw.db)
        if filt is None:
            return
        sub_id = f"backfill_{kind}_{int(time.time() * 1000)}"
        if not mw.client.request_backfill(sub_id, filt):
            return  # throttled or no relays — next scroll re-arms
        self._backfill_inflight = sub_id
        self._sentinel.set_label("Loading more…")
        self._sentinel.set_visible(True)

    ENGAGEMENT_BACKFILL_INTERVAL = 30.0  # s between engagement REQs

    def _maybe_engagement_backfill(self, ids):
        """Throttled engagement backfill for the current window
        (DB-SEEDED-METRICS). The attempt timestamp is set whether or not the
        REQ went out (client-side courtesy may also throttle) so scrolling
        cannot turn this into a REQ storm."""
        now = time.monotonic()
        if now - self._engagement_backfill_at < self.ENGAGEMENT_BACKFILL_INTERVAL:
            return
        self._engagement_backfill_at = now
        try:
            self.main_window.client.request_engagement_backfill(ids)
        except Exception:
            pass  # no relays / no client (tests) — next sync re-arms

    def on_backfill_done(self, client, sub_id):
        """A backfill REQ finished (all relays EOSE'd). The events it
        carried are already in the DB — retry the page load if the user
        is still parked at the bottom; otherwise the next scroll re-fires
        the trigger naturally."""
        if self._gate_sub is not None and sub_id == self._gate_sub:
            # UX-STABILITY: the flush gate's engagement REQ settled — every
            # count the relays have for the buffered ids is now in the DB.
            # Release the deferred flush immediately.
            self._gate_release()
            return
        if self._backfill_inflight != sub_id:
            return  # stale (feed switched mid-flight)
        self._backfill_inflight = None
        self._sentinel.set_label("You're all caught up")
        m = self.feed_model
        if m is None:
            return
        m.exhausted = False  # relays may have produced older rows
        upper = self._vadj.get_upper()
        page = self._vadj.get_page_size()
        value = self._vadj.get_value()
        if (upper - page) - value <= NEAR_BOTTOM_PX:
            GLib.idle_add(self._on_near_bottom)
        else:
            self._sync_window()

    def _on_near_top(self):
        """At the top edge: re-pull the evicted newer posts, or auto-flush
        the new-posts buffer when we're already at the absolute top."""
        m = self.feed_model
        if m is None:
            return
        if not m.at_top and m.can_load_newer():
            anchor = self._topmost_visible_id()
            added = m.load_newer()
            # The model self-bounds the window (evicting the oldest overflow
            # off the bottom); the view re-syncs the box and restores the
            # scroll anchor, then auto-continues if still pinned at the top.
            if added or len(m.event_ids) != 0:
                # FEED-WHEEL: incremental prepend (mirror of the
                # scroll-down path); full rebuild only when the delta
                # shape doesn't match.
                if not self._try_incremental_sync():
                    self._sync_window(anchor_id=anchor)
            self._maybe_continue_top()
        elif m.new_ids:
            self.flush_new()

    def _maybe_continue_top(self):
        """Continue re-pulling to the true top while the user stays pinned at
        the top. Symmetric to the bottom continuation: with a bounded window
        the scroll value is clamped at the top, so a value-change trigger
        alone could not re-pull a multi-page evicted span back."""
        m = self.feed_model
        if m is None or m.at_top or self._top_auto >= _BOTTOM_AUTO_CAP:
            return
        value = self._vadj.get_value()
        if value <= NEAR_TOP_PX:
            self._top_auto += 1
            GLib.idle_add(self._on_near_top)

    # ------------------------------------------------------------------
    # Widget <-> model sync
    # ------------------------------------------------------------------

    def _content_y(self, child):
        """Y of `child`'s top edge in scroll-content space (0 = top of
        the feed), or None when it can't be resolved (not mapped yet).
        The ScrolledWindow's viewport is a SIBLING of the scrolled
        widget, so the translation runs viewport -> child (the target
        must be a descendant of the source)."""
        viewport = self._scrolled.get_first_child()
        if viewport is None:
            return None
        # GTK4 translate_coordinates -> (x, y) on success, None when the
        # widgets are not in a common tree (unmapped / detached).
        r = viewport.translate_coordinates(child, 0, 0)
        return r[1] if r is not None else None

    def _topmost_visible_id(self):
        """event_id of the first post whose top edge is at/below the
        viewport top, or None. Used as the scroll anchor after a
        rebuild."""
        value = self._vadj.get_value()
        child = self.posts_box.get_first_child()
        while child is not None:
            if child is self._sentinel:
                child = child.get_next_sibling()
                continue
            y = self._content_y(child)
            if y is not None and y >= value:
                return getattr(child, "event_id", None)
            child = child.get_next_sibling()
        return None

    def _scroll_to_top(self):
        self._syncing = True
        try:
            self._vadj.set_value(0.0)
        finally:
            self._syncing = False

    def _restore_anchor(self, anchor_id):
        """Scroll so the anchored post sits at the viewport top again
        (best-effort across widget reuse).

        The rebuild invalidates allocations, so the offset is computed in
        a GLib.idle callback — after the next layout pass — using
        translate_coordinates (content-space, margin/clamp safe)."""
        mw = self.main_window
        w = mw.event_widgets.get(anchor_id)
        if w is None:
            return
        GLib.idle_add(self._do_restore_anchor, w)

    # -- UX-STABILITY: zero-movement anchor (flush prepend) --------------

    def _capture_anchor(self):
        """(event_id, offset) of the post straddling the viewport top, where
        offset is how far its top edge sits ABOVE the viewport top. Restoring
        value = y - offset reproduces the exact pre-insertion viewport, so
        prepending above the anchor moves nothing the user is reading."""
        value = self._vadj.get_value()
        best = None
        child = self.posts_box.get_first_child()
        while child is not None:
            if child is self._sentinel:
                child = child.get_next_sibling()
                continue
            y = self._content_y(child)
            if y is not None:
                if y > value:
                    break
                best = (getattr(child, "event_id", None), value - y)
            child = child.get_next_sibling()
        if best is None or best[0] is None:
            eid = self._topmost_visible_id()
            return (eid, 0.0) if eid else None
        return best

    def _apply_anchor(self, anchor):
        """Schedule the viewport correction for a captured anchor (runs
        after the next layout pass, like _restore_anchor)."""
        if anchor is None:
            return
        eid, offset = anchor
        w = self.main_window.event_widgets.get(eid)
        if w is None:
            self._pending_anchor = None
            return
        GLib.idle_add(self._do_apply_anchor, w, offset)

    def _do_apply_anchor(self, w, offset):
        if self.feed_model is None or not w.get_visible():
            return
        y = self._content_y(w)
        if y is None or y < 0:
            return
        self._syncing = True
        try:
            self._vadj.set_value(max(0.0, float(y) - offset))
        finally:
            self._syncing = False

    def _do_restore_anchor(self, w):
        if self.feed_model is None or not w.get_visible():
            return
        y = self._content_y(w)
        if y is None or y < 0:
            return
        self._syncing = True
        try:
            self._vadj.set_value(float(y))
        finally:
            self._syncing = False

    # ------------------------------------------------------------------
    # FEED-WHEEL: incremental window sync (scroll never rebuilds the box)
    # ------------------------------------------------------------------

    def _box_children(self):
        """(event_id, widget) pairs currently in posts_box, in box order
        (newest-first); the sentinel is excluded."""
        out = []
        child = self.posts_box.get_first_child()
        while child is not None:
            if child is not self._sentinel:
                ceid = getattr(child, "event_id", None)
                if ceid is not None:
                    out.append((ceid, child))
            child = child.get_next_sibling()
        return out

    def _try_incremental_sync(self):
        """Mutate posts_box in place when the model window differs from
        it only by one scroll delta. Returns True when the box was
        updated incrementally; False means the caller must run the full
        _sync_window rebuild (filter change, refresh, reset, or any
        other divergence).

        Scrolled down: the model appended an older page at the tail and
        (once the window is full) evicted the newest overflow off the
        head — the box keeps its overlap, drops the head, appends the
        tail. Scrolled up is the mirror image: a newer page prepended at
        the head, the oldest overflow evicted off the tail.
        """
        m = self.feed_model
        if m is None:
            return False
        box = self._box_children()
        model = list(m.event_ids)
        lb, lm = len(box), len(model)
        if not box or not model:
            return False
        bids = [eid for eid, _ in box]
        if bids == model:
            self._update_chrome()
            return True
        # Scrolled down: box keeps its tail (minus k evicted newest at
        # the head); the model appended the older page after it.
        for k in range(0, min(lb, lm) + 1):
            keep = lb - k
            if keep >= 1 and model[:keep] == bids[k:]:
                self._apply_scroll_delta(head_remove=box[:k], tail_add=model[keep:])
                return True
        # Scrolled up: box keeps its head (minus j evicted oldest at the
        # tail); the model prepended the newer page before it.
        for j in range(0, min(lb, lm) + 1):
            keep = lb - j
            if 1 <= keep <= lm and model[lm - keep :] == bids[:keep]:
                self._apply_scroll_delta(
                    tail_remove=box[keep:], head_add=model[: lm - keep]
                )
                return True
        return False

    def _apply_scroll_delta(
        self, head_remove=(), tail_add=(), tail_remove=(), head_add=()
    ):
        """Mutate posts_box for one scroll delta (see
        _try_incremental_sync). head_remove/tail_remove are
        (event_id, widget) pairs taken from the box; tail_add/head_add
        are model ids to hydrate.

        A pure tail-append grows the content BELOW the viewport: the
        scroll value is untouched and the viewport stays put by
        construction — no anchor needed. Any mutation ABOVE the viewport
        (head eviction on scroll-down, head prepend on scroll-up)
        shifts the content, so the viewport is captured zero-movement
        style (UX-STABILITY) before the mutation and restored after."""
        mw = self.main_window
        anchor = self._capture_anchor() if (head_remove or head_add) else None
        for _eid, w in head_remove:
            self.posts_box.remove(w)
        for _eid, w in tail_remove:
            self.posts_box.remove(w)
        for eid, w in list(head_remove) + list(tail_remove):
            # Drop the registry entry only while it still points at OUR
            # widget — a thread/profile page may have re-registered the
            # same id meanwhile (cross-page registry, FLX1 rule).
            if mw.event_widgets.get(eid) is w:
                mw.event_widgets.pop(eid, None)
        added = list(head_add) + list(tail_add)
        if added:
            self._hydrate_added(added, anchor)
        if anchor is not None:
            self._apply_anchor(anchor)
        self._update_chrome()

    def _hydrate_added(self, added, anchor):
        """Build widgets for the delta ids at the unchanged
        VID-FLX1-FREEZE budget: first batch inline, the remainder on
        idle ticks via _hydrate_chunk (same adaptive budget as the full
        rebuild — a page of 12 never builds more than `batch` widgets
        in one tick)."""
        mw = self.main_window
        missing = [e for e in added if e not in mw.event_widgets]
        if not missing:
            return
        batch = getattr(self, "_hydrate_batch", self.HYDRATE_BATCH)
        first = missing[:batch]
        rest = missing[batch:]
        prefetched = mw.db.get_events_by_ids(first)
        try:
            profiles = mw.db.get_profiles_bulk(
                [ev["pubkey"] for ev in prefetched.values() if ev]
            )
        except Exception:
            profiles = {}
        for eid in first:
            mw.make_post_widget(eid, event=prefetched.get(eid), profiles=profiles)
        ids = list(self.feed_model.event_ids)
        for eid in first:
            w = mw.event_widgets.get(eid)
            if w is None or w.get_parent() is not None:
                continue
            self._place_in_box(w, eid, ids)
        if rest:
            self._pending_anchor = anchor
            GLib.idle_add(self._hydrate_chunk, self._hydrate_gen, rest)

    def _place_in_box(self, w, eid, ids):
        """Insert w at its model-order position: after the nearest
        already-boxed predecessor (head of the box when none; the
        sentinel always trails). Shared by the full rebuild's hydration
        chunks and the FEED-WHEEL delta path."""
        prev = None
        for peid in ids[: ids.index(eid)]:
            pw = self.main_window.event_widgets.get(peid)
            if pw is not None and pw.get_parent() is self.posts_box:
                prev = pw
        self.posts_box.insert_child_after(w, prev)

    def _update_chrome(self, backfill=True):
        """Pill + sentinel state and the throttled engagement backfill
        (steps 4/4b of _sync_window, shared with the delta path)."""
        m = self.feed_model
        if m is None:
            return
        if m.new_ids:
            n = len(m.new_ids)
            self._pill.set_label("1 new post" if n == 1 else "%d new posts" % n)
            self._pill.set_visible(True)
        else:
            self._pill.set_visible(False)
        # GNOSTR-FEEDFIX (t_db2e0171): an exhausted feed with ZERO events
        # must show the empty state, never a dead blank box. The pre-fix
        # guard (``and bool(m.event_ids)``) hid the sentinel for an empty
        # window, so a feed that loaded nothing — relays erroring, fresh
        # sync, empty follow set that still passes the discovery gate —
        # rendered nothing at all (the reported blank feed). The sentinel
        # is the feed's only empty affordance; show it whenever the model
        # has settled at end-of-DB, empty or not. The autopull's "Loading…"
        # and backfill's "Loading more…" are set AFTER this point (and
        # backfill only ever runs on a non-empty window), so neither is
        # clobbered here.
        if m.exhausted and not m.event_ids:
            self._sentinel.set_label("You're all caught up")
            self._sentinel.set_visible(True)
        else:
            self._sentinel.set_visible(bool(m.exhausted) and bool(m.event_ids))
        # 4b. Engagement backfill (DB-SEEDED-METRICS, audit Q3): the feed REQ
        # is kinds:[1] only, so historical likes/reposts for the visible
        # window exist on relays but were never fetched. One throttled REQ
        # per window; arrivals land via the normal path and tick the cards.
        # GNOSTR-CURATE-P1: refilter() passes backfill=False — the raw/
        # filtered toggle is client-side, zero new REQs (P1 acceptance).
        if backfill:
            self._maybe_engagement_backfill(m.event_ids)

    def sync_window(self):
        """Full sync after load_first(): build the box to match the
        model window and scroll to the top (newest)."""
        self._sync_window(anchor_id=None, scroll_to_top=True)

    # ------------------------------------------------------------------
    # GNOSTR-CURATE-P1: raw/filtered toggle (Global Feed, spec §5 S2)
    # ------------------------------------------------------------------

    def _on_raw_pill_clicked(self, _btn):
        handler = getattr(self.main_window, "on_raw_toggle", None)
        if callable(handler):
            handler()

    def set_raw_mode(self, raw):
        """Pill label mirrors the mode it switches TO."""
        self._raw_pill.set_label("Show filtered" if raw else "Show raw")

    def update_raw_pill(self):
        """Show the toggle only on the Global Feed with scoring active —
        with the shield off nothing is filtered, so a toggle would be a
        no-op control. Call on feed switch and trust-setting change."""
        mw = self.main_window
        try:
            active = bool(
                getattr(mw, "active_feed_type", None) == "global"
                and mw.client.trust_shield_active()
            )
        except Exception:
            active = False
        self._raw_pill.set_visible(active)
        self.set_raw_mode(bool(getattr(mw, "_global_raw", False)))

    # ------------------------------------------------------------------
    # keyword-filter-v1 §8: word-filter reveal toggle (FILTER-ICON)
    # ------------------------------------------------------------------

    def _reveal_scope_kwargs(self):
        """Count scope for the active feed kind; None = no toggle (feeds whose
        query scope we cannot mirror cheaply)."""
        mw = self.main_window
        kind = getattr(mw, "active_feed_type", None)
        if kind == "global":
            return {}
        if kind == "me" and getattr(mw, "pub_key", None):
            return {"pubkey": mw.pub_key}
        if kind == "following" and getattr(mw, "pub_key", None):
            return {"owner_pubkey": mw.pub_key}
        return None

    def update_filter_toggle(self):
        """Push the word-filter count to the sidebar network status area
        (FILTER-ICON: replaced the feed status-bar chip). Hidden when the
        mute filter itself is off (nothing is hidden), the feed scope is
        unsupported, or the newest window has no word-hit rows. Count is
        the newest-200 window, so it is stable across pagination — refresh
        on feed switch and on toggle."""
        try:
            from gnostr import shield_settings as cs

            sidebar = getattr(self.main_window, "sidebar", None)
            push = getattr(sidebar, "update_filter_toggle", None)
            if not callable(push):
                return
            kwargs = self._reveal_scope_kwargs()
            if kwargs is None or not cs.shield_get("feed-hide-muted"):
                push(0, False)
                return
            count = self.main_window.db.count_word_muted_recent(**kwargs)
            push(count, bool(cs.get_word_reveal()))
        except Exception:
            try:
                push(0, False)
            except Exception:
                pass

    def refilter(self):
        """Rebuild the visible widgets from the current model window —
        zero network. Every widget is dropped and re-hydrated, so
        make_post_widget re-runs the trust decision per post under the
        (possibly flipped) MainWindow._global_raw flag: stubs become posts
        and vice versa. Engagement backfill is skipped: a toggle must not
        fire a single REQ (P1 acceptance)."""
        if self.feed_model is None:
            return
        mw = self.main_window
        mw.event_widgets.clear()
        self.clear_posts()
        self._sync_window(backfill=False)

    def _sync_window(self, anchor_id=None, scroll_to_top=False, backfill=True):
        """Rebuild posts_box to match feed_model.event_ids (newest-first),
        reusing PostWidgets by event id so content is never re-rendered.

        Evicted ids are dropped from the box and from mw.event_widgets.
        The sentinel toggles on the end-of-DB flag; the pill reflects the
        new-posts buffer.
        """
        m = self.feed_model
        if m is None:
            return
        # UX-STABILITY: a full re-sync owns its own anchor; a stale flush
        # prepend anchor must not leak into this rebuild's hydration chunks.
        self._pending_anchor = None
        mw = self.main_window
        ids = m.event_ids
        id_set = set(ids)

        # 1. Hydrate: ensure a widget exists for every in-window id.
        # VID-FLX1-FREEZE: hydrating all 50-100 widgets in one batch froze
        # the FLX1 main loop for 20-45 s (stall watchdog dumps caught
        # PostWidget construction mid-batch). Build the first batch
        # synchronously so the viewport fills immediately; the rest stream
        # in on idle ticks via _hydrate_chunk.
        missing = [eid for eid in ids if eid not in mw.event_widgets]
        # One batch query instead of one per widget (VID-FLX1-FREEZE).
        prefetched = mw.db.get_events_by_ids(missing)
        # GNOSTR-FLX2 B: one chunked IN query for the batch's author
        # profiles (same pattern as the event prefetch above). A db without
        # the method (old fakes) just means no prefetch — the widget falls
        # back to the now-cached get_profile.
        try:
            profiles = mw.db.get_profiles_bulk(
                [ev["pubkey"] for ev in prefetched.values() if ev]
            )
        except Exception:
            profiles = {}
        # GNOSTR-FLX2 C: adaptive budget (see TICK_BUDGET_S).
        batch = getattr(self, "_hydrate_batch", self.HYDRATE_BATCH)
        for eid in missing[:batch]:
            mw.make_post_widget(eid, event=prefetched.get(eid), profiles=profiles)
        self._hydrate_gen += 1
        if len(missing) > batch:
            GLib.idle_add(
                self._hydrate_chunk,
                self._hydrate_gen,
                missing[batch:],
            )

        # 2. Drop widgets evicted out of the window (either end).
        for eid in list(mw.event_widgets):
            if eid not in id_set:
                mw.event_widgets.pop(eid, None)

        # 3. Rebuild the box in model order (sentinel stays last).
        #    Cross-page guard (FLX1 gtk_box_append CRITICAL, 2026-12-26):
        #    event_widgets is shared with the thread/profile pages —
        #    PostWidget.__init__ re-registers the same event id there, so
        #    the registered widget may be parented on ANOTHER page when
        #    this rebuild runs (open a thread, return to the feed, scroll
        #    -> sync). Appending a parented child trips gtk_box_append's
        #    'gtk_widget_get_parent (child) == NULL' assertion and leaves
        #    the feed slot empty. Never steal a widget from another parent:
        #    for a clobbered id the feed's own in-place child is kept as
        #    the feed copy (the rebuild below would otherwise destroy it).
        feed_copy = {}
        child = self.posts_box.get_first_child()
        while child is not None:
            ceid = getattr(child, "event_id", None)
            if ceid is not None and child is not self._sentinel:
                feed_copy.setdefault(ceid, child)
            child = child.get_next_sibling()
        ordered = []
        for eid in ids:
            w = mw.event_widgets.get(eid)
            if w is None:
                continue
            parent = w.get_parent()
            if parent is None or parent is self.posts_box:
                ordered.append(w)
            else:
                fc = feed_copy.get(eid)
                if fc is not None:
                    ordered.append(fc)
        #    Walk with get_next_sibling: removing the first child while
        #    re-reading get_first_child() would re-yield a surviving
        #    child (the sentinel) forever.
        child = self.posts_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            if child is not self._sentinel:
                self.posts_box.remove(child)
            child = nxt
        for w in ordered:
            self.posts_box.append(w)
        # The sentinel survived in its original slot (index 0); posts are
        # appended AFTER it — push it back to the tail.
        self.posts_box.remove(self._sentinel)
        self.posts_box.append(self._sentinel)

        # 4. Pill + sentinel visibility + engagement backfill (shared
        # with the FEED-WHEEL delta path).
        self._update_chrome(backfill=backfill)

        # 5. Restore scroll position.
        if scroll_to_top:
            self._scroll_to_top()
        elif anchor_id is not None:
            self._restore_anchor(anchor_id)

    HYDRATE_BATCH = 6
    # GNOSTR-FLX2 C: per-tick widget-build budget. A tick that overruns it
    # halves the batch (floor 1); a tick under a fifth of it grows the batch
    # back toward HYDRATE_BATCH. Read via getattr in the batch paths so
    # duck-typed test fakes keep working.
    TICK_BUDGET_S = 0.050

    def _hydrate_chunk(self, gen, remaining):
        """VID-FLX1-FREEZE: build one hydration batch on an idle tick and
        insert each new widget at its model-order position. A newer
        _sync_window bumps _hydrate_gen, which retires pending chunks.
        Returns True while more batches remain."""
        if gen != self._hydrate_gen or self.feed_model is None:
            return False
        mw = self.main_window
        ids = self.feed_model.event_ids
        window = set(ids)
        remaining = [
            e for e in remaining if e in window and e not in mw.event_widgets
        ]
        if not remaining:
            return False
        batch = remaining[: getattr(self, "_hydrate_batch", self.HYDRATE_BATCH)]
        rest = remaining[len(batch) :]
        prefetched = mw.db.get_events_by_ids(batch)
        # GNOSTR-FLX2 B: one profile IN query per batch (see _sync_window).
        try:
            profiles = mw.db.get_profiles_bulk(
                [ev["pubkey"] for ev in prefetched.values() if ev]
            )
        except Exception:
            profiles = {}
        # GNOSTR-FLX2 C: measure the build tick, adapt the budget after it.
        _t0 = time.monotonic()
        for eid in batch:
            mw.make_post_widget(eid, event=prefetched.get(eid), profiles=profiles)
        for eid in batch:
            w = mw.event_widgets.get(eid)
            if w is None or w.get_parent() is not None:
                continue
            # Insert after the nearest already-boxed predecessor in model
            # order (None -> front of the box; the sentinel always trails).
            self._place_in_box(w, eid, ids)
        _elapsed = time.monotonic() - _t0
        _budget = getattr(self, "TICK_BUDGET_S", 0.050)
        _b = getattr(self, "_hydrate_batch", self.HYDRATE_BATCH)
        if _elapsed > _budget:
            self._hydrate_batch = max(1, _b // 2)
        elif _elapsed < _budget / 5 and _b < self.HYDRATE_BATCH:
            self._hydrate_batch = _b + 1
        if self._pending_anchor is not None:
            # UX-STABILITY: a flush prepend is streaming in above the
            # viewport; re-apply the zero-movement correction after this
            # tick (each insertion moved the anchor's y). Cleared on the
            # final tick — the scheduled idle apply already captured the
            # widget/offset, so clearing here is safe.
            self._apply_anchor(self._pending_anchor)
            if not rest:
                self._pending_anchor = None
        return bool(rest)

    # ------------------------------------------------------------------
    # Feed lifecycle (called by MainWindow)
    # ------------------------------------------------------------------

    def start_model_feed(self, kind="following"):
        """Build a FeedModel for `kind` ('following'|'global'|'me') and
        load the first page. Called by MainWindow.switch_feed for every
        feed type — one pagination state machine serves them all
        (infinite-scroll phase 1)."""
        mw = self.main_window
        from ..service.feed_model import FeedModel
        from ..service.feed_pagination import make_source

        # Community Shield (proposal P1): MainWindow supplies the row->bool
        # hidden-filter; None when the community-shield flag is off, which
        # keeps the model byte-for-byte the pre-feature feed.
        # GNOSTR-CWFILTER: the feed kind rides along so MainWindow can gate
        # the own mute tier on the GLOBAL feed via feed-hide-muted
        # (following/me keep the unconditional §4.3 behaviour).
        shield_filter = getattr(mw, "shield_feed_filter", None)
        # algofeed-v1 §10: the Global feed's ordering algorithm is a user
        # choice (feed-ranking GSettings). Read at bind time; the settings
        # dialog rebinds the feed on change, so no live re-sourcing here.
        ranking = None
        if kind == "global":
            try:
                from ..shield_settings import shield_get

                ranking = shield_get("feed-ranking")
            except Exception:
                ranking = None
        # FEED-WHEEL: page_size decoupled from max_window (was 50/100 —
        # a page nearly the size of the window meant every load_older
        # replaced most of the window and _sync_window rebuilt the whole
        # box: the "refresh flash"). A small page trickles older posts in
        # below the viewport; the window keeps a large buffer above and
        # below so eviction is always off-screen.
        self.feed_model = FeedModel(
            owner_pubkey=mw.pub_key,
            database=mw.db,
            page_size=12,
            max_window=150,
            source=make_source(kind, mw.db, mw.pub_key, ranking=ranking),
            mute_filter=shield_filter(kind) if callable(shield_filter) else None,
        )
        self.feed_model.load_first()
        self.sync_window()
        # GNOSTR-EMPTYFEED-PULL (t_cc5753e9): the page just opened; give
        # the open's own REQ EMPTY_PULL_DELAY_MS to deliver, then pull ONCE
        # if the rendered list is still empty (see _autopull_check).
        if self._autopull_armed and self._autopull_timer is None:
            self._autopull_timer = GLib.timeout_add(
                self.EMPTY_PULL_DELAY_MS, self._autopull_check
            )

    def end_feed(self):
        """Tear down a model-driven feed (switching to another feed type)."""
        # GNOSTR-EMPTYFEED (t_7d656db9): tearing down a feed ALWAYS restores
        # the scrolled feed area — a discovery swap is detached (the view
        # instance stays MainWindow-owned for a later reattach).
        self._detach_discovery()
        self._scrolled.set_visible(True)
        if self.feed_model is not None:
            self.feed_model.reset()
            self.feed_model = None
        self._backfill_inflight = None
        # UX-STABILITY: a pending metrics-gate flush dies with the feed.
        if self._gate_timer is not None:
            try:
                GLib.source_remove(self._gate_timer)
            except Exception:
                pass
            self._gate_timer = None
        self._gate_sub = None
        self._gate_scroll_to_top = False
        self._pending_anchor = None
        for eid in list(self.main_window.event_widgets):
            self.main_window.event_widgets.pop(eid, None)
        self.clear_posts()
        self._pill.set_visible(False)
        self._sentinel.set_visible(False)
        # GNOSTR-EMPTYFEED-PULL (t_cc5753e9): a pending auto-pull dies with
        # the feed it was armed for (the next switch_feed re-arms). The
        # sentinel label resets too so a "Loading…" left by a killed pull
        # (or a killed backfill) never leaks into the next feed's sentinel.
        self._autopull_armed = False
        for _tid_attr in ("_autopull_timer", "_autopull_restore_timer"):
            _tid = getattr(self, _tid_attr, None)
            if _tid is not None:
                try:
                    GLib.source_remove(_tid)
                except Exception:
                    pass
                setattr(self, _tid_attr, None)
        self._sentinel.set_label("You're all caught up")

    def show_discovery(self, view):
        """GNOSTR-EMPTYFEED (t_7d656db9): in-place feed-state swap — show
        `view` instead of the scrolled feed, inside the feed ROOT page. This
        is a feed state, not a modal: it is navigable-away like the feed
        itself (any feed switch runs end_feed, which restores the scroll
        area), and MainWindow re-checks the follow-set predicate on every
        load. The view stays MainWindow-owned; FeedView only parents it for
        display — widgets render state, they don't decide it."""
        if self._discovery_view is view:
            view.set_visible(True)
            return
        self._detach_discovery()
        view.set_vexpand(True)
        self.box.append(view)
        self._discovery_view = view
        self._scrolled.set_visible(False)
        self._pill.set_visible(False)

    def discovery_active(self):
        """True while the feed area is swapped for the discovery view."""
        return self._discovery_view is not None

    def _detach_discovery(self):
        if self._discovery_view is not None:
            self.box.remove(self._discovery_view)
            self._discovery_view = None

    def clear_posts(self):
        """Remove all rendered posts from the box (sentinel stays)."""
        child = self.posts_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            if child is not self._sentinel:
                self.posts_box.remove(child)
            child = nxt

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def on_pill_clicked(self, btn):
        """User tapped 'N new posts' -> flush the buffered events to the top.
        An explicit request for the new content, so the viewport moves to
        them (scroll to top) instead of sliding them in above."""
        self.flush_new(scroll_to_top=True)

    METRICS_GATE_MS = 2500  # good-faith engagement-fetch grace

    def flush_new(self, scroll_to_top=False):
        """Surface the buffered live events at the top of the feed.

        UX-STABILITY metrics gate: posts are not shown until a good-faith
        engagement fetch (replies/reposts/reactions/zaps for the buffered
        ids, client.request_engagement_fetch) has SETTLED — EOSE from all
        relays, so every count they hold is in the DB — or the gate times
        out (METRICS_GATE_MS). Posts then appear once, fully populated,
        instead of trickling in with zeros that mutate under the reader's
        eyes. When the REQ cannot go out (throttled / no relays) the flush
        proceeds immediately — the effort was attempted.
        """
        m = self.feed_model
        if m is None or not m.new_ids:
            return
        if self._gate_sub is not None:
            # A gate fetch is already in flight; honour the latest intent.
            if scroll_to_top:
                self._gate_scroll_to_top = True
            return
        sub = None
        client = getattr(self.main_window, "client", None)
        if client is not None:
            try:
                sub = client.request_engagement_fetch(list(m.new_ids))
            except Exception:
                sub = None
        if sub:
            self._gate_sub = sub
            self._gate_scroll_to_top = scroll_to_top
            self._pill.set_label("Loading…")
            self._pill.set_visible(True)
            self._gate_timer = GLib.timeout_add(
                self.METRICS_GATE_MS, self._gate_timeout
            )
            return
        self._do_flush(scroll_to_top)

    def _gate_release(self):
        """Gate settled by EOSE: cancel the timeout and flush now."""
        if self._gate_timer is not None:
            try:
                GLib.source_remove(self._gate_timer)
            except Exception:
                pass
            self._gate_timer = None
        self._gate_sub = None
        stt = self._gate_scroll_to_top
        self._gate_scroll_to_top = False
        self._do_flush(stt)

    def _gate_timeout(self):
        """Relays never settled the fetch in time — the good-faith effort
        was made; show the posts with whatever counts we have."""
        self._gate_sub = None
        self._gate_timer = None
        stt = self._gate_scroll_to_top
        self._gate_scroll_to_top = False
        self._do_flush(stt)
        return False

    def _do_flush(self, scroll_to_top=False):
        """Prepend the buffered live events to the top of the feed.

        VID-FLX1-FREEZE: surgical prepend — build only the new widgets
        and insert them at the box head. The previous full _sync_window
        here rebuilt every child (remove + re-append ~100 widgets) once
        PER live event during the startup relay burst, which is where
        the stall watchdog caught the main loop.

        UX-STABILITY: the viewport is anchored to the post straddling the
        top edge before insertion, so prepending above it never moves the
        content the user is reading (new posts slide in just above the
        viewport). scroll_to_top (pill tap) is an explicit jump instead.
        """
        m = self.feed_model
        if m is None or not m.new_ids:
            return
        anchor = None if scroll_to_top else self._capture_anchor()
        top = m.flush_new_at_top()
        if not top:
            return
        mw = self.main_window
        id_set = set(m.event_ids)
        # Evict widgets the window trim pushed out (model dropped the tail).
        for eid in list(mw.event_widgets):
            if eid not in id_set:
                w = mw.event_widgets.pop(eid)
                parent = w.get_parent()
                if parent is not None:
                    parent.remove(w)
        # top is newest-first; the box is newest-first too, so build
        # oldest-first and insert each at the head. Chunk like _sync_window
        # so a huge pill-tap flush can't block the loop either.
        fresh = [eid for eid in reversed(top) if eid not in mw.event_widgets]
        # GNOSTR-FLX2 B+C: one profile IN query per batch; adaptive sync
        # budget (this path held the worst 8.8 s STALL dump).
        batch = getattr(self, "_hydrate_batch", self.HYDRATE_BATCH)
        prefetched = mw.db.get_events_by_ids(fresh[:batch])
        try:
            profiles = mw.db.get_profiles_bulk(
                [ev["pubkey"] for ev in prefetched.values() if ev]
            )
        except Exception:
            profiles = {}
        _t0 = time.monotonic()
        for eid in fresh[:batch]:
            mw.make_post_widget(eid, event=prefetched.get(eid), profiles=profiles)
            w = mw.event_widgets.get(eid)
            if w is not None and w.get_parent() is None:
                self.posts_box.insert_child_after(w, None)
        _elapsed = time.monotonic() - _t0
        _budget = getattr(self, "TICK_BUDGET_S", 0.050)
        if _elapsed > _budget:
            self._hydrate_batch = max(1, batch // 2)
        elif _elapsed < _budget / 5 and batch < self.HYDRATE_BATCH:
            self._hydrate_batch = batch + 1
        self._hydrate_gen += 1
        if len(fresh) > batch:
            GLib.idle_add(
                self._hydrate_chunk,
                self._hydrate_gen,
                fresh[batch:],
            )
        self._pill.set_visible(False)
        if scroll_to_top:
            self._scroll_to_top()
        elif anchor is not None:
            # Re-apply after every hydration chunk: widgets still streaming
            # in above the anchor each move its y until the last one lands.
            self._pending_anchor = anchor
            self._apply_anchor(anchor)
            if len(fresh) <= batch:
                self._pending_anchor = None

    def buffered_new(self, inserted_ids):
        """Live events were buffered while the user is mid-feed: refresh
        the pill count only — the posts render when the user scrolls to
        the top or taps the pill (no box rebuild)."""
        m = self.feed_model
        if m is None or not m.new_ids:
            return
        n = len(m.new_ids)
        self._pill.set_label("1 new post" if n == 1 else "%d new posts" % n)
        self._pill.set_visible(True)

    def on_refresh_clicked(self, btn):
        self.main_window.on_refresh_clicked()

    # ------------------------------------------------------------------
    # GNOSTR-EMPTYFEED-PULL (t_cc5753e9): a feed page (My or Global) that
    # opens rendering ZERO posts pulls once by itself instead of staying
    # blank until the user finds the refresh button (the "badge says 28
    # new posts, viewport empty" landing state).
    # ------------------------------------------------------------------

    EMPTY_PULL_DELAY_MS = 2000  # grace for the open's own REQ before re-pulling
    EMPTY_PULL_RESTORE_MS = 10000  # blank-after-pull sentinel watchdog

    def arm_empty_autopull(self, arm=True):
        """MainWindow.switch_feed arms exactly one automatic pull per
        user-initiated feed open. ``arm=False`` suppresses it — the pull
        itself re-enters switch_feed and must not re-arm (loop guard)."""
        if self._autopull_timer is not None:
            try:
                GLib.source_remove(self._autopull_timer)
            except Exception:
                pass
            self._autopull_timer = None
        self._autopull_armed = bool(arm)

    def _rendered_post_count(self):
        """Post widgets currently in posts_box (sentinel excluded)."""
        n = 0
        child = self.posts_box.get_first_child()
        while child is not None:
            if child is not self._sentinel:
                n += 1
            child = child.get_next_sibling()
        return n

    def _autopull_check(self):
        """Timer body of the one-shot empty pull. Posts arrived (or the
        feed was torn down) -> the arm simply retires. Still blank -> fire
        the manual-refresh pull path exactly once for this open; the arm
        is consumed BEFORE the pull, so a still-empty result after it can
        never re-trigger (no relay hammering)."""
        self._autopull_timer = None
        if not self._autopull_armed:
            return False
        self._autopull_armed = False
        if self.feed_model is None or self._rendered_post_count() > 0:
            return False
        mw = self.main_window
        handler = getattr(mw, "on_empty_feed_autopull", None)
        if not callable(handler):
            # older fakes / hosts without the dedicated hook: the manual
            # refresh button's own handler IS the pull path
            handler = getattr(mw, "on_refresh_clicked", None)
        if not callable(handler):
            return False
        try:
            handler()
        except Exception:
            # GNOSTR-FEEDFIX (t_db2e0171): a pull that throws (a relay
            # error surfacing through check_connections/switch_feed) must
            # not abort the sentinel path — fall through so the loading
            # state + watchdog below still arm and the page never sticks
            # in a dead state.
            pass
        # The pull re-rendered synchronously. Still blank means the DB has
        # nothing yet and the re-fired REQ is in flight: show the sentinel's
        # existing loading state (same affordance the backfill path uses)
        # so the page reads as loading, not dead — with a watchdog restore
        # in case the relays answer nothing at all.
        if self.feed_model is not None and self._rendered_post_count() == 0:
            self._sentinel.set_label("Loading…")
            self._sentinel.set_visible(True)
            if self._autopull_restore_timer is not None:
                try:
                    GLib.source_remove(self._autopull_restore_timer)
                except Exception:
                    pass
            self._autopull_restore_timer = GLib.timeout_add(
                self.EMPTY_PULL_RESTORE_MS, self._autopull_restore
            )
        return False

    def _autopull_restore(self):
        """Watchdog: a pull that answered nothing must not leave a fake
        'Loading…' on screen forever — hand the chrome back to the model
        (pill + sentinel state per _update_chrome, no new REQs)."""
        self._autopull_restore_timer = None
        if self.feed_model is not None and self._rendered_post_count() == 0:
            self._sentinel.set_label("You're all caught up")
            self._update_chrome(backfill=False)
        return False

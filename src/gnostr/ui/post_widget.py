# src/gnostr/ui/post_widget.py
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw, GLib, Pango, Gdk, Gio
from .. import vocab
from ..renderer import ContentRenderer, ImageLoader
from ..util.scroll_gate import ScrollGate
from ..util import collapse as collapse_util
from .. import nip36

# NIP-30 emoji palette (engagement audit t_f330cafe item 6): long-press the
# like button to pick one. content = the emoji char (every client and our own
# tally read content; reaction_bucket/normalize_reaction_emoji strip VS16 so
# authored and received ❤/❤️ share one bucket); the colon-wrapped shortcode
# goes in the emj tag per NIP-30. Shortcodes are the common emoji-cheatsheet
# names so other clients render them. Emoji reactions are ADDITIVE: NIP-30
# has no retraction semantics, unlike the +/- heart toggle.
REACTION_PALETTE = (
    ("❤️", ":heart:"),
    ("👍", ":+1:"),
    ("😂", ":laughing:"),
    ("🔥", ":fire:"),
    ("🎉", ":tada:"),
    ("👀", ":eyes:"),
    ("👏", ":clap:"),
    ("😢", ":cry:"),
)


class PostWidget(Adw.Bin):
    def __init__(
        self,
        main_window,
        pubkey,
        content,
        event_id,
        tags=[],
        is_hero=False,
        created_at=None,
        root_id=None,
        root_pk=None,
        collapse_cap=0,
        full_content=None,
        profile=None,
        seed_tallies=None,
        seed_zap_totals=None,
    ):
        super().__init__(css_classes=["card"])
        self.main_window = main_window
        self.pubkey = pubkey
        self.event_id = event_id
        # FEED-TRUNC: feed cards pass collapse_cap>0 and render a token-safe
        # cut of the post behind a 'Show more' row. The FULL content is kept
        # on the widget: copy and open-thread must never see the truncated
        # string (a truncated open-thread would persist the cut as the
        # thread hero). full_content lets a caller that pre-truncates the
        # DISPLAY text (the thread hero, THREAD-TRUNC) still keep the full
        # post on the widget so long-press copy matches the feed contract.
        self._full_content = full_content if full_content is not None else content
        self._collapsed = False
        display_content = content
        cap = collapse_util.normalize_cap(collapse_cap) if collapse_cap else 0
        if cap and len(content) > cap:
            display_content = collapse_util.safe_truncate(content, cap)
            self._collapsed = True
        self.content = display_content
        self._root_id = root_id or event_id  # thread root (self if root post)
        self._root_pk = root_pk or pubkey  # thread root author

        # Resolve the post's timestamp from the DB when the caller didn't provide
        # it (e.g. live event-received posts). Unobtrusive relative-time caption.
        if created_at is None:
            ev = main_window.db.get_event_by_id(event_id)
            created_at = ev.get("created_at") if ev else None
        self.created_at = created_at

        if is_hero:
            self.add_css_class("hero")

        # Store reference for metrics updates
        self.main_window.event_widgets[event_id] = self

        self.main_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        self.set_child(self.main_box)

        # Header: Avatar + Name
        hb = Gtk.Box(spacing=12)

        # GNOSTR-FLX2: `profile` lets a batch caller hand in the author's
        # profile prefetched in one IN query (see Database.get_profiles_bulk);
        # without it this falls back to the (now LRU-cached) get_profile.
        prof = profile if profile is not None else self.main_window.db.get_profile(
            pubkey
        )
        name = pubkey[:8]
        if not prof:
            # Unknown author — fetch their metadata so the name/avatar resolves once
            # the kind-0 arrives (TTL-cached, deduped). Covers feed, replies, quotes.
            self.main_window.client.fetch_profile(pubkey)
        else:
            name = prof.get("display_name") or prof.get("name") or name

        self.avatar = Adw.Avatar(
            size=48 if is_hero else 40, show_initials=True, text=name
        )
        if prof and prof.get("picture"):
            # Fix: use load_avatars (plural) not load_avatar
            ImageLoader.load_avatars(
                prof["picture"], lambda t: self.avatar.set_custom_image(t)
            )

        btn_av = Gtk.Button(css_classes=["flat"])
        btn_av.set_child(self.avatar)
        btn_av.connect("clicked", lambda b: self.main_window.show_profile(pubkey))
        hb.append(btn_av)

        nb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        nb.set_hexpand(True)
        self.lbl_name = Gtk.Label(label=name, xalign=0, css_classes=["heading"])
        nb.append(self.lbl_name)

        lbl_npub = Gtk.Label(
            label=pubkey[:12] + "...", xalign=0, css_classes=["caption", "dim-label"]
        )
        nb.append(lbl_npub)
        hb.append(nb)

        # GNOSTR-CURATE-P1 §8.5: why-chip — the active rank provider's
        # score for this author, so a visible post explains itself
        # ('⚖︎ <rank> · <provider short name>'; tooltip attributes the
        # score: provider npub + relay). Data-driven: scoring inactive or
        # no rank known => no chip (flag-off = byte-identical).
        try:
            rank_info = self.main_window.client.rank_display(pubkey)
        except Exception:
            rank_info = None
        if isinstance(rank_info, dict) and isinstance(rank_info.get("rank"), int):
            chip = Gtk.Label(
                label="⚖︎ %d · %s" % (rank_info["rank"], rank_info["name"]),
                css_classes=["caption", "dim-label"],
            )
            chip.set_valign(Gtk.Align.CENTER)
            chip.set_tooltip_text(
                "ranked by %s\n%s\nvia %s"
                % (rank_info["name"], rank_info["npub"], rank_info["relay"])
            )
            hb.append(chip)

        # Unobtrusive relative timestamp at the top-right of the header
        self.lbl_time = Gtk.Label(
            label=self._format_time(created_at),
            xalign=1,
            css_classes=["caption", "dim-label"],
        )
        self.lbl_time.set_halign(Gtk.Align.END)
        hb.append(self.lbl_time)
        self.main_box.append(hb)

        # Content
        try:
            rendered_content = ContentRenderer.render(
                display_content, self.main_window, self
            )
            self.main_box.append(rendered_content)
        except Exception:
            self.main_box.append(Gtk.Label(label="[Content Error]"))

        # Footer: Metrics + social actions (like/repost/reply).
        # Each is a Gtk.Button holding an icon + count label. The card-wide
        # open-thread GestureClick must NOT fire when a footer button is tapped,
        # so each button gets its own GestureClick that CLAIMS the sequence on
        # press (same pattern as the video frame) — GTK4's cooperative
        # sequence-state check then DENIES the card's gesture for that press.
        footer = Gtk.Box(spacing=20, margin_top=8)

        def mk_met(icon, fallbacks, label):
            btn = Gtk.Button()
            b = Gtk.Box(spacing=6)
            # Resolve against the active theme so the icon never renders
            # blank on a fresh install (chat-bubble-symbolic is absent from
            # Adwaita/Phosh — that's the "broken icon" bug). The like button
            # already did this via _update_like_icon; do it here for ALL three
            # so a missing theme glyph falls back to a theme-present icon.
            img = Gtk.Image.new_from_icon_name(
                self._resolve_icon_name(icon, fallbacks)
            )
            b.append(img)
            lbl = Gtk.Label(label=label, css_classes=["caption", "dim-label"])
            b.append(lbl)
            btn.set_child(b)
            btn.set_css_classes(["flat"])
            btn.icon_img = img
            return lbl, btn

        # Reply: mail-reply-sender-symbolic is the classic curved reply arrow
        # (present in Adwaita). chat-bubble-symbolic is absent from the
        # GNOME runtime (GNOSTR-ICON pass 2026-12, tests/test_icons.py) —
        # the chain is verified-first so it never renders blank.
        self.lbl_replies, self.btn_reply = mk_met(
            "mail-reply-sender-symbolic",
            ("chat-message-new-symbolic",),
            "0",
        )
        self.lbl_reposts, self.btn_repost = mk_met(
            "media-playlist-repeat-symbolic",
            ("view-refresh-symbolic",),
            "0",
        )
        # Unliked = non-starred (outline star). star-symbolic does not exist
        # in the GNOME runtime, so unliked used to fall through to
        # starred-symbolic — making liked and unliked states identical.
        self.lbl_likes, self.btn_like = mk_met(
            "non-starred-symbolic", ("starred-symbolic",), "0"
        )

        # EMOJI-TALLY (audit t_f330cafe item 3): compact per-emoji tally chip
        # ('👀 2  ❤ 1') for emoji reactions, which in the wild OUTNUMBER
        # plain '+' likes (710 vs 678 in the 24h probe) but used to hide
        # inside the heart integer. Display-only label (no button, no touch
        # gating): the who-reacted list lives in the thread view's reactions
        # dialog. Created empty + hidden; set_reactions() fills and shows it.
        self.lbl_reactions = Gtk.Label(
            label="", xalign=0, css_classes=["caption", "dim-label"]
        )
        self.lbl_reactions.set_visible(False)

        # algofeed-v1 §11: the why-label — one transparency line in the
        # metrics row explaining WHY a ranked feed placed this post here
        # ("5 zaps - 2 from people you follow"). Set by main.py from the
        # _rank_* fields only when the active ranking is pulse/liked/circle;
        # hidden otherwise. Same style as lbl_reactions.
        self.lbl_rank_why = Gtk.Label(
            label="", xalign=0, css_classes=["caption", "dim-label"]
        )
        self.lbl_rank_why.set_visible(False)

        # Zap (spec zaps-payments-v1 §2.1): hidden unless the author's cached
        # kind-0 carries an LNURL candidate AND it isn't my own post. The
        # authoritative §1.2 gate runs at click (fetch_metadata).
        my_pk = getattr(self.main_window, "pub_key", None)
        self.btn_zap = None
        try:
            from ..zaps.lnurl import zapable_profile

            # GNOSTR-FLX2: reuse the header's resolved profile — same pubkey,
            # and nothing between the two sites can change it (fetch_profile
            # is async). Saves a second lookup per widget.
            author = prof
            # is_hero is NOT excluded: the thread view renders the root post
            # as a hero, and the root note is the PRIMARY zap target on Nostr.
            # Excluding it made the zap icon vanish when opening a thread
            # (regression found in feed-vs-thread parity check).
            if my_pk and pubkey != my_pk and zapable_profile(author):
                self.lbl_zap, self.btn_zap = mk_met(
                    "thunderbolt-symbolic",
                    ("battery-full-symbolic", "gnostr-zap-symbolic"),
                    "",
                )
        except Exception:
            self.btn_zap = None

        # Consolidated zap button (UX request 2026-12): ONE button per post —
        # the zap button itself carries the Σ-sats total (set_zap_total) and
        # gains the .zap-active highlight once the current user has a verified
        # receipt for this event. The old separate total chip survives ONLY as
        # a read-only fallback for posts that can't be zapped from here (own
        # posts / LNURL not yet cached) but already have known totals.
        # Created lazily by set_zap_total() — absent at zero, so an
        # unverified zap is indistinguishable from absent (the zaps table
        # only ever holds verified rows).
        if self.btn_zap is None:
            self.lbl_zap = None
        self.btn_zap_total = None

        footer.append(self.btn_reply)
        footer.append(self.btn_repost)
        footer.append(self.btn_like)
        footer.append(self.lbl_reactions)
        footer.append(self.lbl_rank_why)
        if self.btn_zap is not None:
            footer.append(self.btn_zap)
        self._footer_box = footer
        try:
            # GNOSTR-FLX3 D: batch callers (profile open, feed hydration)
            # hand over the whole {event_id: msat} map so the batch costs
            # ONE query instead of one per widget (device stall dump:
            # 3.4 s tally aggregation on profile open). None = not
            # prefetched -> the shipped per-widget query (unchanged).
            if seed_zap_totals is not None:
                _z = seed_zap_totals.get(event_id, 0)
            else:
                _z = self.main_window.db.zap_totals_for_events([event_id]).get(
                    event_id, 0
                )
            if _z:
                self.set_zap_total(_z // 1000)
        except Exception:
            pass

        # DB-SEEDED-METRICS (audit t_f330cafe Q3): like/repost/reply tallies
        # computed from stored kind-6/7/1 events — same lazy-seed pattern as
        # the zap chip above. Without this a boot-loaded post with 50 stored
        # likes shows 0 until its thread is opened, and counts vanish on
        # restart (client.metrics is session memory). The client base is
        # seeded with the same tallies so live metrics-updated totals ride
        # on top instead of clobbering the durable base.
        try:
            # GNOSTR-FLX3 D: seeded map wins when the batch prefetched it
            # (see the zap chip above); None keeps the per-widget query.
            if seed_tallies is not None:
                _t = seed_tallies.get(event_id)
            else:
                _t = self.main_window.db.engagement_tallies_for_events([event_id]).get(
                    event_id
                )
            if _t:
                self.lbl_likes.set_label(str(_t["likes"]))
                self.lbl_reposts.set_label(str(_t["reposts"]))
                self.lbl_replies.set_label(str(_t["replies"]))
                # EMOJI-TALLY (item 3): per-emoji chip rides the same seed
                # (key present only when the post has stored emoji reactions).
                self.set_reactions(_t.get("reactions"))
                _client = getattr(self.main_window, "client", None)
                if _client is not None and hasattr(_client, "seed_engagement_base"):
                    _client.seed_engagement_base([event_id], tallies={event_id: _t})
        except Exception:
            pass

        self.main_box.append(footer)

        # FEED-TRUNC: 'Show more' row for collapsed cards, below the footer so
        # the action buttons stay visible in the collapsed state. Flat style +
        # start alignment mirror thread_view._hero_toggle; the 44px min height
        # is the touch-target floor (Librem 5). set_content keeps widget
        # identity, so expanding never re-runs the header/footer or the
        # open-thread gesture wiring.
        self._collapse_toggle = None
        if self._collapsed:
            btn = Gtk.Button(label="Show more", css_classes=["flat"])
            btn.set_halign(Gtk.Align.START)
            btn.set_size_request(-1, 44)
            btn.connect("clicked", self._on_collapse_toggle)
            self._collapse_toggle = btn
            self.main_box.append(btn)

        # Wire the social actions (only when logged in). The hero card in a
        # thread gets its like button wired + state applied too — the thread
        # view's hero is a PostWidget(is_hero=True) and previously never
        # reflected liked state nor had a working like button. Repost/reply
        # are wired for the hero as well (THREAD-HERO-ACTIONS): the hero
        # renders the footer buttons unconditionally and the thread view has
        # no repost/reply controls of its own, so the old `if not is_hero`
        # guard left those two buttons dead on the only post the thread view
        # shows by default.
        my_pk = getattr(self.main_window, "pub_key", None)
        if my_pk:
            self._liked = bool(self.main_window.db.user_reaction(event_id, my_pk))
            self._update_like_icon()
            self.btn_like.connect("clicked", self._on_like)
            # NIP-30 (audit item 6): long-press the like button for the emoji
            # palette. Same click+long-press coexistence on one button is
            # already proven by btn_zap above; the tap keeps the +/- heart
            # toggle. Built lazily in the handler (same contract as
            # _card_menu: __init__ stays gesture-only for tier-1 mock-gi).
            like_lp = Gtk.GestureLongPress()
            like_lp.set_delay_factor(1.5)
            like_lp.connect("pressed", lambda g, x, y: self._open_emoji_palette())
            self.btn_like.add_controller(like_lp)
            if self.btn_zap is not None:
                # Zap is wired for the hero too (see creation note above):
                # the thread root must be zappable from the thread view.
                self.btn_zap.connect("clicked", self._on_zap)
                # Highlight if this user already has a verified receipt for
                # this post (consolidated-button UX: tap = zap again, the
                # highlight is the "already zapped" affordance).
                try:
                    if self.main_window.db.user_zapped_event(event_id, my_pk):
                        self._set_zapped_style(True)
                except Exception:
                    pass
                # Long-press keeps the zapper-list entry point that the old
                # separate total chip provided (tap stays = zap flow).
                lp = Gtk.GestureLongPress()
                lp.connect("pressed", lambda *a: self._on_zap_total(None))
                self.btn_zap.add_controller(lp)
            self.btn_repost.connect("clicked", self._on_repost)
            self.btn_reply.connect("clicked", self._on_reply)
        else:
            # not logged in: disable actions
            for b in (self.btn_like, self.btn_repost, self.btn_reply):
                b.set_sensitive(False)

        # Interaction
        ctrl = None
        if not is_hero:
            ctrl = Gtk.GestureClick()
            # Slice 3 (issue #22): record the press origin so _on_card_clicked
            # can tell a swipe from a tap by travel distance. The cooldown gate
            # alone misses swipes that start where the feed can't scroll (top
            # of feed: no value-changed, no stamp, gate never engages).
            ctrl.connect(
                "pressed",
                lambda g, n, x, y: self._note_press_for_gate(x, y),
            )
            ctrl.connect(
                "released",
                # GNOSTR-EVI: the default GestureClick button (0) accepts every
                # button, so a desktop right-click release lands here too.
                # Route the secondary button to the card action menu (the
                # desktop counterpart of the mobile long-press) instead of
                # opening the thread — right-click is never a swipe and never
                # wants the thread view.
                lambda c, n, x, y: self._on_card_long_press(x, y)
                if c.get_current_button() == 3
                else self._on_card_clicked(
                    event_id, pubkey, content, tags, x, y, n
                ),
            )
            self.add_controller(ctrl)

        # Long-press copies the whole post — on feed cards AND the thread hero
        # alike. This block used to live inside the `if not is_hero` guard, so
        # the thread view's hero had NO long-press gesture at all and copying
        # a post from a thread silently did nothing (fix/thread-copy-longpress).
        lp = Gtk.GestureLongPress()
        # Lengthen the long-press timeout a bit: delay-factor multiplies the
        # gtk-long-press-time setting (~500ms default -> ~750ms), so a casual
        # tap doesn't trigger a copy.
        lp.set_delay_factor(1.5)
        # GNOSTR-EVI: long-press opens the card action menu (Copy post +
        # Explain this event) instead of copying directly — copy stays one
        # tap deep for people who only wanted the clipboard.
        lp.connect("pressed", lambda g, x, y: self._on_card_long_press(x, y))
        # Attach to the same widget BEFORE grouping — gtk_gesture_group()
        # asserts both gestures share a widget (gtk_gesture.c:1587), and
        # lp's widget is only set once it's added to a controller host.
        self.add_controller(lp)
        if ctrl is not None:
            # Group it with the click gesture so a long-press doesn't also
            # open the thread on release (feed cards only — the hero has no
            # open-thread click gesture to conflict with).
            ctrl.group(lp)

    def _note_press_for_gate(self, x, y):
        """Record the press origin on the feed's ScrollGate so the release
        handler can measure travel distance (slice 3, issue #22). No-op when
        no gate is wired (thread hero, tests)."""
        gate = getattr(self.main_window, "scroll_gate", None)
        if gate is not None:
            gate.note_press(x, y)

    def _activation_gated(self, gesture_node=None):
        """Return True if this card tap is inside the post-scroll cooldown AND
        originated from a touch source.

        Unlike the renderer's static helper (which only has the window ref), we
        can inspect the real click here: ``gesture_node.get_current_event_device``
        gives the device that fired the sequence, so we classify it directly
        instead of guessing off the scroll stamp. Falls back to the touch-origin
        scroll stamp when no device info is available (keeps touch devices gated).
        """
        gate = getattr(self.main_window, "scroll_gate", None)
        if gate is None or not gate.in_cooldown():
            return False
        # Prefer the actual click device; fall back to the last-scroll class.
        source = None
        try:
            if gesture_node is not None and gesture_node.get_current_event_device():
                dev = gesture_node.get_current_event_device()
                src = dev.get_source_device() if dev else None
                if src is not None:
                    source = ScrollGate.is_touch_source(src)
        except Exception:
            source = None
        if source is not None:
            return bool(source)
        # No device info — trust the scroll's recorded class so a touch feed stays
        # protected even before the last event was classified.
        return gate.last_scroll_was_touch

    def _on_card_clicked(self, event_id, pubkey, content, tags, x, y, n=None):
        # Touch-activation cooldown: during the post-scroll glide window a press
        # on the card is almost certainly a swipe, not a deliberate tap. Swallow
        # it so an incidental flick doesn't open the thread. The gate records the
        # last-scroll device class, so only touch-originated scrolls cool down
        # (a desktop wheel scroll must not block a mouse click). First statement
        # because opening the thread is cheap but spurious here.
        if self._activation_gated(n):
            print("[scroll-gate] swallowed card activation")
            return
        # Slice 3 (issue #22): geometric swipe guard. The cooldown above is
        # temporal and misses swipes that start where the feed cannot scroll
        # (top of feed, rubber-band) — no value-changed, no stamp, gate inert.
        # Travel distance is position-independent: a release >30 logical px
        # from the press is a swipe no matter what the adjustment did.
        gate = getattr(self.main_window, "scroll_gate", None)
        if gate is not None and gate.swipe_since_press(x, y):
            print("[scroll-gate] swallowed card activation (swipe travel)")
            return
        # Open the thread on a normal click, UNLESS the click landed on one of
        # the footer action buttons (like/repost/reply). Those buttons have
        # their own clicked handlers; opening the thread too would be wrong.
        # The old code added a CLAIM gesture to each action button to deny the
        # card's gesture, but that also blocked the button's own clicked signal
        # (Gtk.Button's internal click gesture lost the sequence) — so the like
        # button never fired. Checking the click target here is the fix.
        try:
            target = self.get_widget_at_coords(x, y)
        except Exception:
            target = None
        if target is not None:
            # Walk up from the target to see if it's inside an action button.
            w = target
            while w is not None:
                if w in (
                    self.btn_like,
                    self.btn_repost,
                    self.btn_reply,
                    self.btn_zap,
                    getattr(self, "btn_zap_total", None),
                    # FEED-TRUNC: the Show-more row expands in place; it must
                    # never open the thread (same skip rule as the footer
                    # buttons — do NOT add a CLAIM gesture here, it would
                    # kill the button's own clicked signal).
                    getattr(self, "_collapse_toggle", None),
                ):
                    return
                w = w.get_parent()
        # Open with the FULL content, never the collapsed display string —
        # a truncated hero would persist the cut into the thread view.
        self.main_window.show_thread(
            event_id, pubkey, self._full_content, tags
        )

    @staticmethod
    def _resolve_icon_name(name, fallbacks=(), _cache={}):
        """Confirm an icon resolves in the active icon theme; if not, walk a
        caller-supplied fallback list (then the generic star list) so a footer
        button never renders blank. GTK4 Gtk.IconTheme exposes has_icon();
        has_icon_pixbuf is GTK2/3.

        `fallbacks` is a tuple of theme-safe alternates, in preference order —
        each footer button passes its own (the like button relies on the
        default star list below).

        VID-FLX1-FREEZE: memoized — theme availability is static for the
        process lifetime, and the FLX1 watchdog caught has_icon() lookups
        stalling the main loop during batch feed hydration. The memo rides
        in a default arg (not a module global) because source-extraction
        tests exec this function standalone.
        """
        key = (name, tuple(fallbacks))
        cached = _cache.get(key)
        if cached is not None:
            return cached
        theme = (
            Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
            if Gdk.Display.get_default()
            else None
        )
        if theme is None:
            result = name
        elif theme.has_icon(name):
            result = name
        else:
            generic = (
                "starred-symbolic",
                "non-starred-symbolic",
                "image-missing-symbolic",
            )
            result = name
            for alt in (*fallbacks, *generic):
                if theme.has_icon(alt):
                    result = alt
                    break
        _cache[key] = result
        return result

    def _update_like_icon(self):
        self._liked = bool(getattr(self, "_liked", False))
        icon = self._resolve_icon_name(
            "starred-symbolic" if self._liked else "non-starred-symbolic"
        )
        self.btn_like.icon_img.set_from_icon_name(icon)
        # Clear accent class toggles (no-op if class not present).
        self.btn_like.remove_css_class("liked")
        if self._liked:
            self.btn_like.add_css_class("liked")

    def _on_like(self, btn):
        # Touch-activation cooldown (slice 2): footer buttons have no gesture
        # device, so _activation_gated(None) falls back to the touch-origin
        # scroll stamp — a flick during the glide can't fire a reaction.
        if self._activation_gated(None):
            print("[scroll-gate] swallowed like activation")
            return
        client = self.main_window.client
        my_pk = self.main_window.pub_key
        if not my_pk:
            return
        # NIP-25: publish '+' to like, '-' to undo; flip state optimistically.
        action = "-" if self._liked else "+"
        ok = client.publish_reaction(self.event_id, self.pubkey, action)
        if not ok:
            self.main_window.add_toast(Adw.Toast(title="Failed to react"))
            return
        self._liked = not self._liked
        self._update_like_icon()
        cur = int(self.lbl_likes.get_label() or 0)
        self.lbl_likes.set_label(str(max(0, cur + (1 if self._liked else -1))))

    # ------------------------------------------------------------------ #
    # NIP-30 emoji palette (engagement audit t_f330cafe item 6)          #
    # ------------------------------------------------------------------ #

    def _open_emoji_palette(self):
        """Long-press on the like button: popover palette anchored to it.
        Built lazily on first use (same contract as _card_menu: __init__
        stays gesture-only so tier-1 mock-gi tests never build popover
        machinery). Emoji reactions are additive — no unlike path here."""
        if getattr(self, "_emoji_palette", None) is None:
            pop = Gtk.Popover()
            pop.set_parent(self.btn_like)
            grid = Gtk.Grid(column_spacing=4, row_spacing=0)
            for i, (emoji, shortcode) in enumerate(REACTION_PALETTE):
                btn = Gtk.Button(label=emoji, css_classes=["flat"])
                btn.set_tooltip_text(shortcode)
                btn.connect(
                    "clicked",
                    lambda _b, e=emoji, s=shortcode: self._publish_emoji_reaction(e, s),
                )
                grid.attach(btn, i % 4, i // 4, 1, 1)
            pop.set_child(grid)
            self._emoji_palette = pop
        self._emoji_palette.popup()

    def _publish_emoji_reaction(self, emoji, shortcode):
        """Publish a NIP-30 kind-7: content = the emoji char, emj tag = the
        colon-wrapped :shortcode:. The relay echo rides the live
        reactions-updated path (client._handle_event) to refresh the card's
        tally chip, so no optimistic local counter here (emoji never touch
        the heart integer — EMOJI-TALLY decision)."""
        client = self.main_window.client
        ok = client.publish_reaction(self.event_id, self.pubkey, emoji, emj=shortcode)
        self._emoji_palette.popdown()
        if not ok:
            self.main_window.add_toast(Adw.Toast(title="Failed to react"))
            return
        self.main_window.add_toast(Adw.Toast(title="Reacted %s" % emoji))

    def _on_repost(self, btn):
        if self._activation_gated(None):
            print("[scroll-gate] swallowed repost activation")
            return
        client = self.main_window.client
        if client.publish_repost(
            self.event_id, self.pubkey, target_kind=1, original_event=None
        ):
            self.main_window.add_toast(Adw.Toast(title="Reposted"))
        else:
            self.main_window.add_toast(Adw.Toast(title="Failed to repost"))

    def _on_reply(self, btn):
        if self._activation_gated(None):
            print("[scroll-gate] swallowed reply activation")
            return
        from gnostr.dialogs import ComposeWindow

        def handle_post(text, media_tags=None):
            # Reply to this post: root = thread root, parent = this post.
            root = self._root_id or self.event_id
            root_pk = self._root_pk or self.pubkey
            ok = self.main_window.client.publish_post(
                text,
                reply_to={
                    "root": root,
                    "root_pk": root_pk,
                    "parent": self.event_id,
                    "parent_pk": self.pubkey,
                },
                extra_tags=media_tags,
            )
            if ok:
                self.main_window.add_toast(Adw.Toast(title="Reply Published"))
            else:
                self.main_window.add_toast(Adw.Toast(title="Failed to Publish Reply"))

        win = ComposeWindow(self.main_window, handle_post)
        win.present()

    def _on_zap(self, btn):
        if self._activation_gated(None):
            print("[scroll-gate] swallowed zap activation")
            return
        # Note-zap: e + k tags from this post's kind (spec §1.3).
        ev = self.main_window.db.get_event_by_id(self.event_id)
        kind = ev.get("kind", 1) if ev else 1
        from ..zaps.ui import start_zap

        start_zap(
            self.main_window,
            self.pubkey,
            event=(self.event_id, kind),
            on_zapped=self.mark_zapped,
        )

    def _set_zapped_style(self, on):
        """Toggle the .zap-active highlight on the consolidated zap button.
        'flat' is re-asserted because set_css_classes replaces the list."""
        if getattr(self, "btn_zap", None) is None:
            return
        classes = [c for c in self.btn_zap.get_css_classes()
                   if c not in ("zap-active", "flat")]
        classes.append("flat")
        if on:
            classes.append("zap-active")
        self.btn_zap.set_css_classes(classes)

    def mark_zapped(self):
        """Public: this user's zap for this post succeeded (called from the
        zap flow on payment success, and from main.on_zap_received when our
        own verified receipt lands). Highlight + refresh the total."""
        self._set_zapped_style(True)
        try:
            totals = self.main_window.db.zap_totals_for_events([self.event_id])
            self.set_zap_total(totals.get(self.event_id, 0) // 1000)
        except Exception:
            pass

    def set_reactions(self, rx):
        """EMOJI-TALLY (audit t_f330cafe item 3): render the compact
        per-emoji chip ('👀 2  ❤ 1') from {normalized emoji: count}.
        Top 3 by count (ties broken by the emoji key itself so the render
        is deterministic); the chip hides when empty. Display-only — the
        who-reacted list is the thread view's dialog. rx is display data:
        this widget never decides what a reaction means (nostr_utils.
        reaction_bucket / database.engagement_tallies_for_events bucket it).
        """
        if not rx:
            self.lbl_reactions.set_visible(False)
            self.lbl_reactions.set_label("")
            return
        top = sorted(rx.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
        self.lbl_reactions.set_label("  ".join(f"{em} {n}" for em, n in top))
        self.lbl_reactions.set_visible(True)

    def set_filtered_note(self, text):
        """keyword-filter-v1 §8: thin 'filtered' marker strip for revealed
        word-hit rows. The reveal chip relaxes the word rung only; the
        marker keeps the provenance visible ('Filtered — <set title>').
        Prepended above the post header; caption+dim-label = the house
        'thin' idiom."""
        note = getattr(self, "_filtered_note", None)
        if note is not None:
            note.set_text(text)
            return
        note = Gtk.Label(label=text, xalign=0.0)
        note.add_css_class("caption")
        note.add_css_class("dim-label")
        self._filtered_note = note
        self.main_box.prepend(note)

    def set_rank_why(self, text):
        """algofeed-v1 §11: show the transparency line for this post in the
        metrics row ("5 zaps - 2 from people you follow"). main.py builds
        the text from the _rank_* fields only for ranked feeds; None /
        empty hides the label (chronological feeds, live-prepended posts
        that have no stored aggregates yet)."""
        if not text:
            self.lbl_rank_why.set_visible(False)
            self.lbl_rank_why.set_label("")
            return
        self.lbl_rank_why.set_label(text)
        self.lbl_rank_why.set_visible(True)

    def set_zap_total(self, sats):
        """Show/refresh the Σ sats of verified receipts. Consolidated UX:
        the total renders INSIDE the zap button's label when one exists;
        the separate read-only chip is the fallback only for posts that
        aren't zappable from this card (own posts, LNURL uncached).
        sats<=0 clears it — no 'maybe zap' state."""
        if self.btn_zap is not None and getattr(self, "lbl_zap", None) is not None:
            self.lbl_zap.set_label(f"{sats:,}" if sats > 0 else "")
            return
        if sats <= 0:
            if getattr(self, "btn_zap_total", None) is not None:
                self._footer_box.remove(self.btn_zap_total)
                self.btn_zap_total = None
                self.lbl_zap = None
            return
        if getattr(self, "btn_zap_total", None) is None:
            btn = Gtk.Button()
            b = Gtk.Box(spacing=6)
            img = Gtk.Image.new_from_icon_name(
                self._resolve_icon_name(
                    "thunderbolt-symbolic",
                    ("battery-full-symbolic", "gnostr-zap-symbolic"),
                )
            )
            b.append(img)
            lbl = Gtk.Label(label="", css_classes=["caption", "dim-label"])
            b.append(lbl)
            btn.set_child(b)
            btn.set_css_classes(["flat"])
            btn.connect("clicked", self._on_zap_total)
            self.btn_zap_total = btn
            self.lbl_zap = lbl
            self._footer_box.append(btn)
        self.lbl_zap.set_label(f"{sats:,}")

    def _on_zap_total(self, _btn):
        """Tap the zap chip -> list of zappers + amounts (spec §1.4 v1)."""
        from ..zaps.ui import ZapReceiptsDialog

        rows = self.main_window.db.zaps_for_event(self.event_id)
        ZapReceiptsDialog(self.main_window, rows).present()

    def _copy_post(self):
        display = Gdk.Display.get_default()
        clipboard = display.get_clipboard() if display else None
        if clipboard is None:
            return
        # Copy the FULL post even while the card is collapsed (FEED-TRUNC).
        provider = Gdk.ContentProvider.new_for_value(self._full_content)
        clipboard.set_content(provider)
        self.main_window.add_toast(Adw.Toast(title="Copied post"))

    def _on_card_long_press(self, x=None, y=None):
        """Long-press (mobile) or right-click release (desktop) opens the card
        action menu (GNOSTR-EVI): Copy post (the classic action, one tap deep)
        + Explain this event (inspector). Built lazily so PostWidget.__init__
        stays gesture-only and mock-gi tier-1 tests never build menu machinery.
        The popover points at the press so the menu appears under the finger/
        cursor instead of centered on the whole card."""
        if not hasattr(self, "_card_menu"):
            self._card_menu = None
        if self._card_menu is None:
            menu = Gio.Menu()
            menu.append(vocab.text("copy_post_item"), "card.copy")
            menu.append(vocab.text("explain_event_title"), "card.explain")
            group = Gio.SimpleActionGroup()
            copy_act = Gio.SimpleAction.new("copy", None)
            copy_act.connect("activate", lambda *_: self._copy_post())
            group.add_action(copy_act)
            explain_act = Gio.SimpleAction.new("explain", None)
            explain_act.connect("activate", lambda *_: self._open_event_explainer())
            group.add_action(explain_act)
            self.insert_action_group("card", group)
            self._card_menu = Gtk.PopoverMenu(menu_model=menu)
            self._card_menu.set_parent(self)
        if x is not None and y is not None:
            # GtkPopover points at this rect; a 1x1 rect at the press is the
            # house way to drop a menu under the finger/cursor.
            rect = Gdk.Rectangle()
            rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
            self._card_menu.set_pointing_to(rect)
        self._card_menu.popup()

    def _open_event_explainer(self):
        """Open the inspector dialog for this card's stored event (pure
        local verdict — Database.get_event_by_id, no network round-trip)."""
        from .event_explain_dialog import EventExplainDialog

        row = None
        try:
            row = self.main_window.db.get_event_by_id(self.event_id)
        except Exception:
            row = None
        if row is None:
            self.main_window.add_toast(
                Adw.Toast(title="Couldn't load the post to explain")
            )
            return
        EventExplainDialog(self.main_window, row).present()

    def _on_collapse_toggle(self, _btn):
        """FEED-TRUNC: expand a collapsed feed card in place. Expanding swaps
        in the full content via set_content (widget identity kept — the same
        mechanism thread_view's hero toggle uses) and drops the row; the
        collapsed state is one-way per widget lifetime, matching the feed's
        never-re-render contract (widgets are reused by event id)."""
        if not self._collapsed:
            return
        self._collapsed = False
        self.set_content(self._full_content)
        btn = getattr(self, "_collapse_toggle", None)
        if btn is not None:
            self._collapse_toggle = None
            parent = btn.get_parent()
            if parent is not None:
                parent.remove(btn)

    def set_content(self, content):
        """Swap just the rendered content box (child 1, between header and
        footer). Unlike rebuilding the whole PostWidget, this keeps the same
        widget identity and avoids re-running the async render chain (image
        loads, video pipelines, profile/avatar fetch) — which is what made
        rapid Show-more/less toggles glitchy and orphan mid-load widgets.

        Gtk.Box has no index-based insert() in these bindings, so the content
        box is replaced by removing ALL children and re-appending them in
        order with the new rendered box in slot 1. Header/footer are re-appended
        as the SAME widget objects (no re-render); only the content box is new.
        """
        self.content = content
        children = []
        child = self.main_box.get_first_child()
        while child is not None:
            children.append(child)
            child = child.get_next_sibling()
        for c in children:
            self.main_box.remove(c)
        try:
            rendered = ContentRenderer.render(content, self.main_window, self)
        except Exception:
            rendered = Gtk.Label(label="[Content Error]")
        # Rebuild in order: header(0), rendered content(1), footer(2+).
        self.main_box.append(children[0])
        self.main_box.append(rendered)
        for c in children[2:]:
            self.main_box.append(c)

    @staticmethod
    def insert_time_sorted(box, widget):
        """Insert `widget` into `box` keeping newest-at-top order (descending
        created_at). Children must be PostWidgets. Used for LIVE insertions so
        a new/backfilled post slots into the correct time position instead of
        blindly appending.

        GTK4 Gtk.Box exposes no index-based insert (Gtk3's gtk_box_insert and
        gtk_box_reorder_child don't exist here), so this rebuilds the box using
        only the guaranteed append/remove primitives: collect current children,
        splice the new widget at the right index, then re-append in order.
        """
        created_at = getattr(widget, "created_at", None)
        # Collect current children in display order (newest-at-top).
        ordered = []
        child = box.get_first_child()
        while child is not None:
            ordered.append(child)
            child = child.get_next_sibling()

        if created_at is not None:
            # Find the first child older than the new post — insert before it.
            insert_idx = len(ordered)
            for i, c in enumerate(ordered):
                ca = getattr(c, "created_at", None)
                if ca is not None and ca < created_at:
                    insert_idx = i
                    break
            ordered.insert(insert_idx, widget)
        else:
            ordered.append(widget)

        # Remove all (only actual children — the new widget isn't a child yet,
        # and removing a non-child raises gtk_box_remove's parent assertion),
        # then re-append in the new sorted order.
        for c in ordered:
            if c.get_parent() is box:
                box.remove(c)
        for c in ordered:
            box.append(c)

    @staticmethod
    def _format_time(ts):
        """Compact, unobtrusive relative timestamp: now / Nm / Nh / Nd, then a date."""
        if not ts:
            return ""
        try:
            import time as _time

            diff = _time.time() - float(ts)
            if diff < 60:
                return "now"
            mins = int(diff / 60)
            if mins < 60:
                return f"{mins}m"
            hours = int(diff / 3600)
            if hours < 24:
                return f"{hours}h"
            days = int(diff / 86400)
            if days < 30:
                return f"{days}d"
            import datetime as _dt

            return _dt.datetime.fromtimestamp(int(ts), _dt.timezone.utc).strftime(
                "%b %d"
            )
        except Exception:
            return ""


class TrustStubWidget(Adw.Bin):
    """trust-shield-v1 §3.1: collapsed card for a low-rank author.

    Identity stays visible (avatar + name — no shadow-banning), content is
    replaced by the first line only, a 'Low rank' pill explains why, and
    'Show post' reveals instantly (content is already hydrated). Deliberately
    NOT a PostWidget: no gestures, no footer, no media — the point is a
    visually quieter card. Registers in main_window.event_widgets like
    PostWidget so feed bookkeeping (dedupe, eviction, time-sorted insert)
    treats both uniformly; the metrics/zap handlers skip it via hasattr.
    """

    def __init__(
        self, main_window, pubkey, content, event_id, created_at=None, profile=None
    ):
        super().__init__(css_classes=["card"])
        self.main_window = main_window
        self.pubkey = pubkey
        self.event_id = event_id
        self.is_trust_stub = True
        if created_at is None:
            ev = main_window.db.get_event_by_id(event_id)
            created_at = ev.get("created_at") if ev else None
        self.created_at = created_at
        main_window.event_widgets[event_id] = self

        self.main_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        self.set_child(self.main_box)

        # Identity row: avatar + name + Low-rank pill
        hb = Gtk.Box(spacing=12)
        prof = (
            profile
            if profile is not None
            else main_window.db.get_profile(pubkey)
        )
        if not prof:
            main_window.client.fetch_profile(pubkey)
        name = (prof or {}).get("display_name") or (prof or {}).get("name") or pubkey[:8]
        self.avatar = Adw.Avatar(size=40, show_initials=True, text=name)
        if prof and prof.get("picture"):
            ImageLoader.load_avatars(
                prof["picture"], lambda t: self.avatar.set_custom_image(t)
            )
        hb.append(self.avatar)
        nb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        nb.set_hexpand(True)
        self.lbl_name = Gtk.Label(label=name, xalign=0, css_classes=["heading"])
        nb.append(self.lbl_name)
        hb.append(nb)
        hb.append(
            Gtk.Label(label="Low rank", css_classes=["caption", "pill-low-trust"])
        )
        self.main_box.append(hb)

        # First line of content only (§3.1), single-line ellipsized.
        first = (content or "").splitlines()[0] if content else ""
        first = collapse_util.safe_truncate(first, 120) if first else ""
        lbl = Gtk.Label(label=first or "[hidden]", xalign=0)
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
        lbl.set_max_width_chars(48)
        lbl.add_css_class("dim-label")
        self.main_box.append(lbl)

        show = Gtk.Button(label="Show post", css_classes=["flat"])
        show.set_halign(Gtk.Align.START)
        show.connect(
            "clicked", lambda _b: self.main_window.trust_reveal(self.pubkey)
        )
        self.main_box.append(show)


class CWStubWidget(Adw.Bin):
    """GNOSTR-CWFILTER: collapsed card for a 'content-warning'/'spoiler'
    tagged note on the global feed (NIP-36/cw convention; decision logic in
    nip36.should_collapse).

    Identity stays visible (avatar + name — the user hid the BODY, not the
    author), the warning text from the tag replaces the post content
    (readable without revealing anything), and a 44px 'Reveal' button (tux
    Q1 touch floor, FEED-TRUNC 'Show more' idiom) expands it instantly via
    main_window.cw_reveal — revealed ids stay expanded for the session.
    Deliberately NOT a PostWidget: no gestures, no footer, no media (a
    CW card must not risk a tap opening the thread of a post the user has
    not seen yet). Registers in main_window.event_widgets like every feed
    card so dedupe/eviction/time-sort treat all three uniformly.
    """

    def __init__(
        self,
        main_window,
        pubkey,
        content,
        event_id,
        tags=None,
        created_at=None,
        profile=None,
    ):
        super().__init__(css_classes=["card"])
        self.main_window = main_window
        self.pubkey = pubkey
        self.event_id = event_id
        self.is_cw_stub = True
        if created_at is None:
            ev = main_window.db.get_event_by_id(event_id)
            created_at = ev.get("created_at") if ev else None
        self.created_at = created_at
        main_window.event_widgets[event_id] = self

        cw_text = nip36.content_warning_text(tags or []) or nip36.GENERIC_CW_LABEL

        self.main_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        self.set_child(self.main_box)

        # Identity row: avatar + name + Content-warning pill
        hb = Gtk.Box(spacing=12)
        prof = (
            profile
            if profile is not None
            else main_window.db.get_profile(pubkey)
        )
        if not prof:
            main_window.client.fetch_profile(pubkey)
        name = (
            (prof or {}).get("display_name") or (prof or {}).get("name") or pubkey[:8]
        )
        self.avatar = Adw.Avatar(size=40, show_initials=True, text=name)
        if prof and prof.get("picture"):
            ImageLoader.load_avatars(
                prof["picture"], lambda t: self.avatar.set_custom_image(t)
            )
        hb.append(self.avatar)
        nb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        nb.set_hexpand(True)
        self.lbl_name = Gtk.Label(label=name, xalign=0, css_classes=["heading"])
        nb.append(self.lbl_name)
        hb.append(nb)
        hb.append(
            Gtk.Label(
                label="Content warning", css_classes=["caption", "pill-low-trust"]
            )
        )
        self.main_box.append(hb)

        # The warning text itself — the whole point of the collapsed card.
        # The post body is NOT shown, not even a first line.
        cw_lbl = Gtk.Label(label=cw_text, xalign=0)
        cw_lbl.set_wrap(True)
        cw_lbl.set_max_width_chars(48)
        cw_lbl.add_css_class("dim-label")
        self.main_box.append(cw_lbl)

        reveal = Gtk.Button(label="Reveal", css_classes=["flat"])
        reveal.set_halign(Gtk.Align.START)
        # tux Q1: 44px min-height fingertip target (Librem 5) — same floor
        # as the FEED-TRUNC 'Show more' row.
        reveal.set_size_request(-1, 44)
        reveal.connect("clicked", lambda _b: self.main_window.cw_reveal(self.event_id))
        self.main_box.append(reveal)

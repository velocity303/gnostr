import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from .. import profile_nips, reputation, vocab
from ..nostr_utils import hex_to_npub
from ..renderer import ContentRenderer, ImageLoader, VideoPlayer
from ..util import collapse as collapse_util
from .badge_dialog import BadgeDialog, BadgeListDialog, badge_visual
from .post_widget import PostWidget, TrustStubWidget

# Spec badges-ux-v1 §Q6: cap the profile chip strip; '+N' opens the rest.
BADGE_STRIP_CAP = 16


class ProfileView(Adw.Bin):
    def __init__(self, main_window, pubkey):
        super().__init__(css_classes=["card"])
        self.main_window = main_window
        self.pubkey = pubkey

        # kind-0 usually lands AFTER this page is built (the REQ is async), and
        # the old page never rebuilt — a valid NIP-05 stayed invisible until
        # navigation. Rebuild once when OUR pubkey's profile arrives.
        self._prof_sig = main_window.client.connect(
            "profile-updated", self._on_profile_updated
        )
        # One-shot: if NIP-05 verification fails, our cached kind-0 may be
        # stale (nip05 field fixed after first fetch). Force one ttl=0
        # re-fetch; the profile-updated rebuild re-verifies against fresh data.
        self._nip05_refetched = False
        self.connect(
            "destroy", lambda *_: main_window.client.disconnect(self._prof_sig)
        )

        # The WHOLE page scrolls (banner, header, follow button, posts) in one
        # ScrolledWindow — field bug: a large banner inside a non-scrolling
        # header pushed the Follow button and posts off-screen on portrait
        # phones with no way to reach them.
        self._scroll = Gtk.ScrolledWindow()
        # set_policy covers BOTH axes — GTK4 removed the GTK3 per-axis
        # set_hscrollbar_policy, and calling it raised AttributeError in
        # __init__, so ProfileView never opened (whole profile nav dead).
        self._scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.set_child(self._scroll)

        self.layout = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        self._scroll.set_child(self.layout)

        # Header with avatar, npub
        header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        header.set_halign(Gtk.Align.CENTER)

        # Action row. NAV-BACKBUTTON: no manual back button — the page is
        # pushed via MainWindow._push_page, so the NavigationView injects the
        # automatic back into the toolbar header (DM-2 two-backs discipline).
        back_row = Gtk.Box(spacing=12, halign=Gtk.Align.START)

        btn_refresh = Gtk.Button(
            icon_name="view-refresh-symbolic", css_classes=["flat"]
        )
        btn_refresh.set_tooltip_text("Refresh Profile")
        btn_refresh.connect(
            "clicked", lambda b: self.main_window.refresh_profile(self.pubkey)
        )
        back_row.append(btn_refresh)
        # Longform authorship: this author's published 30023 list
        # (AuthorArticlesPage via the shared main-window push helper).
        btn_articles = Gtk.Button(label="Articles", css_classes=["flat"])
        btn_articles.set_tooltip_text("Long-form articles by this author")
        btn_articles.connect(
            "clicked",
            lambda b: self.main_window.show_author_articles(self.pubkey),
        )
        back_row.append(btn_articles)
        # Toolbar row lives at the top of the layout (upper-left), not inside the
        # centered header, so back/refresh align with the app header.
        self.layout.append(back_row)

        prof = self.main_window.db.get_profile(pubkey)
        name = (
            prof.get("display_name") or prof.get("name") or pubkey[:8]
            if prof
            else pubkey[:8]
        )

        # Banner — wide background image at the top (NIP-24 `banner`, ~1024x768).
        # Height-capped: portrait/oversized banners used to eat the whole screen
        # and bury the Follow button below the fold. COVER crops to fill the
        # capped slot instead of scaling the full image down the page.
        if prof and prof.get("banner"):
            self.banner_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            self.banner_container.set_size_request(-1, 160)
            self.banner_container.set_halign(Gtk.Align.FILL)
            self.layout.append(self.banner_container)
            ImageLoader.load_image_into_widget(
                prof["banner"], self.banner_container, None, max_height=200
            )

        # Avatar - supports animated GIFs/videos
        self.avatar_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.avatar_container.set_size_request(120, 120)
        self.avatar_container.set_halign(Gtk.Align.CENTER)

        # Default: show avatar
        self.avatar = Adw.Avatar(size=120, show_initials=True, text=name)
        self.avatar_container.append(self.avatar)
        header.append(self.avatar_container)

        if prof and prof.get("picture"):
            picture_url = prof["picture"]
            # Check if it's animated (gif/webm)
            if ContentRenderer.is_video_url(picture_url):
                # Show video player for animated media
                self.avatar_container.remove(self.avatar)
                VideoPlayer.load_and_play(
                    picture_url, self.avatar_container, None, autoplay=True
                )
            else:
                # Show static image via avatar
                ImageLoader.load_avatars(
                    picture_url, lambda t: self.avatar.set_custom_image(t)
                )

        # Username (big bold). CHAR wrap so a long emoji/ZWJ run — which
        # Pango measures as one unbreakable "word" — wraps instead of
        # forcing the whole page wider than the window.
        lbl_name = Gtk.Label(label=name, xalign=0.5, css_classes=["heading", "large"])
        lbl_name.set_wrap(True)
        lbl_name.set_wrap_mode(Pango.WrapMode.CHAR)
        lbl_name.set_max_width_chars(16)
        header.append(lbl_name)

        # Npub with copy button
        npub = hex_to_npub(pubkey) or pubkey
        npub_box = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
        lbl_npub = Gtk.Label(label=npub, xalign=0, css_classes=["caption", "dim-label"])
        # 63-char unbroken base32: cap natural width and ellipsize rather
        # than widen the header (hexpand can't shrink a center-aligned box).
        lbl_npub.set_ellipsize(Pango.EllipsizeMode.END)
        lbl_npub.set_max_width_chars(20)
        npub_box.append(lbl_npub)

        btn_copy = Gtk.Button(icon_name="edit-copy-symbolic", css_classes=["flat"])
        btn_copy.set_tooltip_text(vocab.text("copy_npub_tip"))
        btn_copy.connect("clicked", lambda b: self.copy_to_clipboard(npub))
        npub_box.append(btn_copy)

        header.append(npub_box)

        # NIP-05 identity verification (async — never blocks the UI)
        if prof and prof.get("nip05"):
            self.nip05_label = Gtk.Label(label="", css_classes=["caption", "dim-label"])
            self.nip05_label.set_halign(Gtk.Align.CENTER)
            header.append(self.nip05_label)
            self._verify_nip05_async(prof["nip05"])

        # Bio / about (NIP-01 `about`). CHAR wrap: emoji runs have no word
        # boundaries and would otherwise widen the page.
        if prof and prof.get("about"):
            lbl_about = Gtk.Label(
                label=prof["about"], xalign=0.5, wrap=True, css_classes=["body"]
            )
            lbl_about.set_wrap_mode(Pango.WrapMode.CHAR)
            lbl_about.set_max_width_chars(24)
            lbl_about.set_halign(Gtk.Align.CENTER)
            header.append(lbl_about)

        # Website link (NIP-24 `website`)
        if prof and prof.get("website"):
            website = prof["website"]
            btn_website = Gtk.Button(label=website, css_classes=["flat", "accent"])
            btn_website.set_halign(Gtk.Align.CENTER)
            site_lbl = btn_website.get_child()
            site_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            site_lbl.set_max_width_chars(24)
            btn_website.connect("clicked", lambda b: self._open_url(website))
            header.append(btn_website)

        # Lightning address (LUD-16 `lud16`)
        if prof and prof.get("lud16"):
            lud16 = prof["lud16"]
            lud16_row = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER)
            bolt = Gtk.Label(label="⚡")
            lud16_row.append(bolt)
            lbl_lud16 = Gtk.Label(label=lud16, css_classes=["caption", "dim-label"])
            lbl_lud16.set_ellipsize(Pango.EllipsizeMode.END)
            lbl_lud16.set_max_width_chars(24)
            lud16_row.append(lbl_lud16)
            header.append(lud16_row)

        # NIP-39 external identities (GitHub/Twitter/etc.) — FlowBox so a
        # long identity list wraps instead of widening the page.
        self.identities_box = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            column_spacing=8,
            row_spacing=4,
            halign=Gtk.Align.CENTER,
            max_children_per_line=16,
        )
        header.append(self.identities_box)
        self._render_external_identities()

        # NIP-58 badges row
        # FlowBox: badge rows can be dozens of chips; a plain Box would
        # request the full row width and blow the page past the screen.
        self.badges_box = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            column_spacing=8,
            row_spacing=4,
            halign=Gtk.Align.CENTER,
            max_children_per_line=32,
        )
        header.append(self.badges_box)
        # Live refresh: 10008 arrival or a late 30009 definition re-renders
        # the chips in place (spec badges-ux-v1 §Q5, no page reload).
        # Handler ids are disconnected on destroy — same leak discipline as
        # _prof_sig above: a popped page must not keep receiving signals.
        self._badge_sigs = (
            self.main_window.client.connect("badges-updated", self._on_badges_updated),
            self.main_window.client.connect(
                "badge-definition-updated", self._on_badge_def_updated
            ),
        )
        self.connect(
            "destroy",
            lambda *_: [
                self.main_window.client.disconnect(h) for h in self._badge_sigs
            ],
        )
        self._render_badges()

        # GNOSTR-REP chip row (Miku proposal P3), directly under the NIP-58
        # badge row: addressable feedback (Mostro 38384 snapshots +
        # gnostr-native 38386 endorsements, `d` = this profile's pubkey)
        # aggregated with source attribution. Same live-refresh + leak
        # discipline as the badge chips above.
        self.rep_box = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
        header.append(self.rep_box)
        self._rep_sig = self.main_window.client.connect(
            "reputation-updated", self._on_reputation_updated
        )
        self.connect(
            "destroy", lambda *_: self.main_window.client.disconnect(self._rep_sig)
        )
        self._render_reputation()

        # Following count — tappable, opens the Follows list for this pubkey
        # (own or foreign — the list is owner-keyed).
        following = self.main_window.db.get_following_list(pubkey)
        btn_following = Gtk.Button(
            label=f"Following {len(following)}", css_classes=["flat"]
        )
        btn_following.set_halign(Gtk.Align.CENTER)
        btn_following.connect(
            "clicked", lambda b: self.main_window.show_follows(pubkey)
        )
        header.append(btn_following)

        # Follow/Unfollow toggle — hidden on your own profile
        my_pubkey = self.main_window.pub_key
        if my_pubkey and pubkey != my_pubkey:
            self._following = pubkey in self.main_window.db.get_following_list(
                my_pubkey
            )
            # Follow + Mute + Zap in one FlowBox (mute-ux-v1 §2.1): wraps on
            # narrow phone widths instead of clipping (a homogeneous Gtk.Box
            # overflowed once a third pill joined).
            btn_row = Gtk.FlowBox(
                selection_mode=Gtk.SelectionMode.NONE,
                homogeneous=True,
                halign=Gtk.Align.CENTER,
                column_spacing=8,
                max_children_per_line=3,
            )
            self.btn_follow = Gtk.Button(
                label="Unfollow" if self._following else "Follow",
                css_classes=["pill", "suggested-action"],
            )
            self.btn_follow.connect("clicked", lambda b: self.toggle_follow())
            btn_row.append(self.btn_follow)
            # Mute/Unmute pill (mute-ux-v1 §2.1): one tap, no confirm, Undo
            # toast. Neutral pill — destructive red is reserved for 'Unmute
            # all' in the manager (§3). This branch is foreign-only, so no
            # self-mute guard is needed here (§5).
            self._muted = pubkey in self.main_window.db.get_mute_state()["p"]
            self.btn_mute = Gtk.Button(
                label=vocab.text(
                    "unmute_btn_label" if self._muted else "mute_btn_label"
                ),
                css_classes=["pill"],
            )
            vocab.attach(self.btn_mute, "mute_btn_label")
            self.btn_mute.connect("clicked", lambda b: self.toggle_mute())
            btn_row.append(self.btn_mute)
            # Zap (spec §2.1 profile zap): hidden unless the kind-0 carries an
            # LNURL candidate; §1.2 gate runs at click.
            self.btn_zap = None
            try:
                from ..zaps.lnurl import zapable_profile

                if zapable_profile(prof):
                    self.btn_zap = Gtk.Button(
                        label=vocab.text("zap_btn_label"), css_classes=["pill"]
                    )
                    vocab.attach(self.btn_zap, "zap_btn_label")
                    self.btn_zap.connect(
                        "clicked",
                        lambda b: self._on_zap(),
                    )
                    btn_row.append(self.btn_zap)
            except Exception:
                self.btn_zap = None
            header.append(btn_row)
        elif my_pubkey and pubkey == my_pubkey:
            # Own profile — Edit Profile + Sync Follows instead of Follow
            # toggle. Sync re-publishes the DB following list (kind-3) —
            # the behavior the old sidebar 'Follow Sync' row had.
            btn_edit = Gtk.Button(
                label="Edit Profile", css_classes=["pill", "suggested-action"]
            )
            btn_edit.set_halign(Gtk.Align.CENTER)
            btn_edit.connect("clicked", lambda b: self.open_edit_dialog())
            header.append(btn_edit)

            btn_sync = Gtk.Button(label="Sync Follows", css_classes=["pill"])
            btn_sync.set_halign(Gtk.Align.CENTER)
            btn_sync.set_tooltip_text(vocab.text("sync_follows_tip"))
            btn_sync.connect("clicked", lambda b: self.main_window.sync_follows())
            header.append(btn_sync)

        self.layout.append(header)

        # Posts List — plain box; the whole page already scrolls in _scroll.
        # (A nested ScrolledWindow here fought the outer one for touch events.)
        self.posts_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        c = Adw.Clamp(maximum_size=600)
        c.set_child(self.posts_box)
        self.layout.append(c)

        # Load posts from DB
        posts = self.main_window.db.get_feed_for_user(pubkey)
        # GNOSTR-FLX3 D: ONE engagement + ONE zap-totals query for the
        # whole profile instead of two per widget (device stall dump:
        # 3.4 s synchronous tally aggregation on profile open). The maps
        # ride into PostWidget as seeds; a db without the batch methods
        # leaves them None and every widget keeps the shipped per-widget
        # query.
        seed_tallies = seed_zaps = None
        try:
            _ids = [ev["id"] for ev in posts]
            if _ids:
                seed_tallies = self.main_window.db.engagement_tallies_for_events(_ids)
                seed_zaps = self.main_window.db.zap_totals_for_events(_ids)
        except Exception:
            seed_tallies = seed_zaps = None
        for ev in posts:
            # trust-shield-v1 §3.2: profile posts collapse per policy (same
            # ladder as the feed; flag off => always normal). The event rides
            # along for the nipw-bot-guard-v1 + spam-rungs-v1 rungs.
            if self.main_window.client.trust_shield_decide(
                ev["pubkey"], event=ev
            ) == "collapse":
                w = TrustStubWidget(
                    self.main_window,
                    ev["pubkey"],
                    ev["content"],
                    ev["id"],
                    created_at=ev.get("created_at"),
                )
            else:
                # FEED-TRUNC (#81): profile posts are the author's timeline —
                # same collapse ladder as the feed, so one long spam post
                # cannot make the whole profile page unscrollable.
                w = PostWidget(
                    self.main_window,
                    ev["pubkey"],
                    ev["content"],
                    ev["id"],
                    ev.get("tags", []),
                    is_hero=False,
                    collapse_cap=collapse_util.collapse_chars(),
                    seed_tallies=seed_tallies,
                    seed_zap_totals=seed_zaps,
                )
            self.posts_box.append(w)

        # Fetch missing NIP-39/58 data on open
        self.main_window.client.fetch_external_identities(pubkey)
        self.main_window.client.fetch_badges(pubkey)
        # GNOSTR-REP (Miku proposal P3): addressable reputation REQ (#d).
        self.main_window.client.fetch_reputation(pubkey)

    def _on_profile_updated(self, client, pubkey):
        if pubkey != self.pubkey:
            return
        mw = self.main_window
        # Rebuild WITHOUT re-fetching (show_profile's fetch is TTL-blocked
        # here) — fetching in response to our own event would loop.
        if mw.content_nav.get_visible_page() is self:
            mw.content_nav.pop()
            mw.show_profile(pubkey)

    def _verify_nip05_async(self, nip05):
        """Verify a NIP-05 identifier off the UI thread, then update the label."""
        import threading

        def work():
            ok = profile_nips.verify_nip05(self.pubkey, nip05)
            GLib.idle_add(self._set_nip05_result, ok, nip05)

        threading.Thread(target=work, daemon=True).start()

    def _set_nip05_result(self, ok, nip05):
        if ok:
            self.nip05_label.set_label(f"✓ {nip05}")
            self.nip05_label.set_css_classes(["caption", "success"])
        else:
            self.nip05_label.set_label(f"{nip05} (unverified)")
            # Stale-cache recovery: a kind-0 fetched before the NIP-05 was
            # fixed (or before the well-known file existed) fails forever on
            # main because nothing re-fetches. One forced ttl=0 re-fetch;
            # profile-updated rebuilds the page and re-verifies fresh data.
            if not self._nip05_refetched:
                self._nip05_refetched = True
                self.main_window.client.fetch_profile(self.pubkey, ttl=0)
        return False

    def _render_external_identities(self):
        """Render NIP-39 external identities as small link buttons."""
        ids = self.main_window.db.get_external_identities(self.pubkey)
        for ident in ids:
            if not isinstance(ident, dict):
                continue
            platform = ident.get("platform", "")
            identity = ident.get("identity", "")
            url = ident.get("url")
            label = f"{platform}:{identity}" if identity else platform
            btn = Gtk.Button(label=label, css_classes=["flat", "caption"])
            if url:
                btn.connect("clicked", lambda b, u=url: self._open_url(u))
            self.identities_box.insert(btn, -1)

    def _render_badges(self):
        """Render the NIP-58 badge chip strip (spec badges-ux-v1 §Q4).
        Ladder: kind-30009 thumb/image → monogram chip; never a bare 🏅.
        Beyond BADGE_STRIP_CAP the rest collapses into a '+N' button that
        opens the full list (§Q6). Definitions and award dates are pulled
        here too — TTL-deduped inside the client, so repeat renders (and
        the badges-updated re-renders) issue no duplicate REQs."""
        while True:
            child = self.badges_box.get_first_child()
            if child is None:
                break
            self.badges_box.remove(child)
        pairs = [
            p
            for p in self.main_window.db.get_profile_badges(self.pubkey)
            if isinstance(p, list) and len(p) >= 2
        ]
        if not pairs:
            return
        missing = [
            p[0] for p in pairs if not self.main_window.db.get_badge_definition(p[0])
        ]
        if missing:
            self.main_window.client.fetch_badge_definitions(missing)
        self.main_window.client.fetch_badge_awards(self.pubkey, [p[1] for p in pairs])
        for coord, _award_id in pairs[:BADGE_STRIP_CAP]:
            self.badges_box.append(self._make_badge_chip(coord))
        extra = len(pairs) - BADGE_STRIP_CAP
        if extra > 0:
            more = Gtk.Button(label=f"+{extra}", css_classes=["flat", "pill"])
            more.connect("clicked", lambda b: self._open_badge_list(pairs))
            self.badges_box.append(more)

    def _make_badge_chip(self, coord):
        definition = self.main_window.db.get_badge_definition(coord) or {}
        name = definition.get("name") or ""
        chip = Gtk.Button(css_classes=["flat"])
        # Tooltip is a desktop nicety only — the tap dialog is the detail
        # path (tooltips are dead on touch, spec §Q5).
        chip.set_tooltip_text(name or "Badge")
        row = Gtk.Box(spacing=6)
        row.append(badge_visual(definition, coord, 40))
        if name:
            lbl = Gtk.Label(label=name, css_classes=["caption"])
            lbl.set_max_width_chars(14)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            row.append(lbl)
        chip.set_child(row)
        chip.connect("clicked", lambda b: self._open_badge_dialog(coord))
        return chip

    def _open_badge_dialog(self, coord):
        definition = self.main_window.db.get_badge_definition(coord) or {}
        award = self.main_window.db.get_badge_award(self.pubkey, coord)
        BadgeDialog(self.main_window, definition, coord, award).present()

    def _open_badge_list(self, pairs):
        BadgeListDialog(self.main_window, self.pubkey, pairs).present()

    def _on_badges_updated(self, _client, pubkey):
        # Refresh in place — no page reload (spec §Q5). Skip when popped
        # from the nav stack (dm_inbox unrealized-guard pattern).
        if pubkey == self.pubkey and self.get_realized():
            self._render_badges()

    def _on_badge_def_updated(self, _client, coordinate):
        if not self.get_realized():
            return
        for p in self.main_window.db.get_profile_badges(self.pubkey):
            if isinstance(p, list) and p and p[0] == coordinate:
                self._render_badges()
                break

    # --- GNOSTR-REP (Miku proposal P3) ---

    def _on_reputation_updated(self, _client, subject):
        # Live refresh like the badge chips: an event landing after the page
        # opened re-renders in place; popped pages skip (get_realized guard).
        if subject == self.pubkey and self.get_realized():
            self._render_reputation()

    def _render_reputation(self):
        """Draw the reputation chip under the badge row (GNOSTR-REP).

        trust_shield composition: a feedback SOURCE whose pubkey the ladder
        would collapse contributes nothing — the exact ladder already used
        for the posts below (flag off/default => every source counts).
        No rows (or every source collapsed) => no chip: unverified/absent
        reputation is indistinguishable from absent by design."""
        child = self.rep_box.get_first_child()
        while child:
            self.rep_box.remove(child)
            child = self.rep_box.get_first_child()
        rows = self.main_window.db.get_reputation_events(self.pubkey)
        if not rows:
            return
        keep = [
            r
            for r in rows
            if self.main_window.client.trust_shield_decide(r["source"]) != "collapse"
        ]
        agg = reputation.aggregate(keep)
        label = reputation.chip_label(agg)
        if not label:
            return
        chip = Gtk.Button(label=label, css_classes=["flat"])
        chip.set_halign(Gtk.Align.CENTER)
        chip.connect("clicked", lambda b: self._open_reputation_dialog(agg))
        self.rep_box.append(chip)

    def _reputation_source_name(self, source_pk):
        """Source attribution label: the provider/rater's profile name when
        known, else its handle (vocab: 'handle' == npub), else a hex shard."""
        prof = self.main_window.db.get_profile(source_pk) or {}
        name = prof.get("display_name") or prof.get("name")
        if name:
            return name
        try:
            return hex_to_npub(source_pk)[:16] + "…"
        except Exception:
            return source_pk[:8]

    def _open_reputation_dialog(self, agg):
        """Tap the chip -> source-attribution dialog: one line per source
        with its own tally (Mostro snapshot stars/review count; gnostr-native
        endorsement type/rating). Reader-only display, no actions."""
        lines = []
        for s in agg["sources"]:
            who = self._reputation_source_name(s["source"])
            if s["kind"] == reputation.MOSTRO_RATING_KIND:
                avg = f"★{s['avg']:.1f} " if s["avg"] is not None else ""
                lines.append(f"{who}: {avg}{s['reviews']} ratings")
            else:
                star = f" ★{s['last_rating']}" if s["last_rating"] else ""
                word = s["etype"] if s["etype"] else "endorsement"
                lines.append(f"{who}: {word}{star}")
        dialog = Adw.AlertDialog(
            heading=reputation.chip_label(agg),
            body="\n".join(lines) if lines else "No feedback to show.",
        )
        dialog.add_response("close", "Close")
        dialog.set_response_appearance("close", Adw.ResponseAppearance.SUGGESTED)
        dialog.present(self.main_window)
        return dialog

    def _open_url(self, url):
        try:
            Gtk.show_uri(self.main_window, url, 0)
        except Exception:
            pass

    def copy_to_clipboard(self, text):
        display = Gdk.Display.get_default()
        if display is None:
            return
        clipboard = display.get_clipboard()
        if clipboard is None:
            return
        provider = Gdk.ContentProvider.new_for_value(text)
        clipboard.set_content(provider)
        toast = Adw.Toast(title=vocab.text("copied_npub_toast"))
        self.main_window.add_toast(toast)

    def _on_zap(self):
        """Profile zap (no e/k tags — recipient-only 9734, spec §1.3)."""
        from ..zaps.ui import start_zap

        start_zap(self.main_window, self.pubkey, event=None)

    def toggle_follow(self):
        self._following = not self._following
        self.btn_follow.set_label("Unfollow" if self._following else "Follow")
        self.main_window.db.set_following(
            self.main_window.pub_key, self.pubkey, self._following
        )
        self.main_window.client.publish_contacts()
        self.main_window.add_toast(
            Adw.Toast(title="Following" if self._following else "Unfollowed")
        )

    def toggle_mute(self):
        """One-tap mute (mute-ux-v1 §2.1): optimistic write + publish via
        client.mute_user/unmute_user, label swap, Undo toast. NO confirm
        dialog — mute must not be harder than Follow (the spec's explicit
        anti-goal). The generic 'Mute list ✓' publish toast is suppressed
        for this label (main.on_publish_result, Q3) so one mute = one toast."""
        mw = self.main_window
        snapshot = mw.db.get_mute_state()  # exact prior dict of sets (Undo)
        was_muted = self.pubkey in snapshot["p"]
        prof = mw.db.get_profile(self.pubkey) or {}
        name = (
            prof.get("display_name")
            or prof.get("name")
            or (hex_to_npub(self.pubkey) or self.pubkey[:8])
        )
        if was_muted:
            if not mw.client.unmute_user(self.pubkey):
                return
            self._muted = False
            self.btn_mute.set_label(vocab.text("mute_btn_label"))
            mw.add_toast(Adw.Toast(title=vocab.text("unmuted_toast", name=name)))
            return
        if not mw.client.mute_user(self.pubkey):
            return
        self._muted = True
        self.btn_mute.set_label(vocab.text("unmute_btn_label"))
        toast = Adw.Toast(title=vocab.text("muted_toast", name=name))
        toast.set_button_label(vocab.text("mute_undo_label"))
        toast.set_timeout(5)
        toast.set_priority(Adw.ToastPriority.HIGH)

        def _undo(_toast):
            # Restore the exact pre-mute snapshot and republish (§2.1);
            # set_mute_state prunes the meta entry the mute just stamped.
            mw.db.set_mute_state(snapshot)
            mw.client.publish_mute_list()
            self._muted = False
            self.btn_mute.set_label(vocab.text("mute_btn_label"))

        toast.connect("button-clicked", _undo)
        mw.add_toast(toast)
        # §5 edge case: a DM thread with this peer open under the profile
        # contradicts the hide — pop back to the inbox.
        mw.pop_past_dm_thread(self.pubkey)

    def open_edit_dialog(self):
        """Open the Edit Profile dialog for the user's own profile."""
        from ..dialogs import EditProfileDialog

        prof = self.main_window.db.get_profile(self.pubkey) or {}
        dialog = EditProfileDialog(self.main_window.client, self.main_window, prof)
        dialog.present()

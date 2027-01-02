# src/gnostr/ui/articles_page.py
"""NIPW P1 long-form UI (spec nipw2026-11-longform-v1 §P1 UI scope).

ArticlesPage: the opt-in 30023 section. Opening it (sidebar row) is the
opt-in; the live sub opens when the page maps and CLOSEs when it detaches
(unmap) — 30023 never enters the kind-1 feed models (agentic-flood
posture, enforced in service/feed_pagination: the 'articles' source
accepts kind 30023 only). Pagination rides the shared FeedModel with
make_source("articles", ...); live arrivals are upserted in time order.
Compact row = title + dim author/updated meta line + a ⚡sats chip when
verified 9735 zap receipts exist (C2 row spec "zap count if available").
Sidebar gating: the Articles row starts hidden and MainWindow reveals it
once the user follows at least one 30023 author (DB evidence / live
arrival). Cover images are https-only (longform.parse_article_event
already drops anything else — None means render skip). Edit-replacement
is transparent: newest wins per (pubkey, d) — the list defers to
longform.dedupe_articles on reload and the _render_card rank guard on
live arrivals (same rule as db.get_event_by_a).

ArticleReaderPage: title/summary/markdown-as-plaintext (emphasis via
markup.emphasis_to_pango, selectable), cover, author line. Comments thread
under the reader: DB rows render offline-first, client.fetch_article_comments
merges in by event id (dedupe), OLDEST-first (reply order, card C3). The
composer row (Adw.EntryRow + Post, house composer idiom, brief §2.2.8)
renders only for a signed-in window: posting
builds the unsigned 1111 template (longform.build_comment_event: e/a/k
parent + E/A/K/P root pointers) and hands it to
client.publish_article_comment — the signing happens there
(signed-then-gated, group-composer pattern), which fans to the article's
known relays ∪ default write relays; the optimistic row keyed on the
template id dedups the relay echo by id. The noisy fallback set
(meta fallback_used — relay-side tag filtering broken, spec Q1) shows each
comment's UPPERCASE root binding (NIP-26: A/K/P are root pointers) so the
user can see why a loosely-matched comment is there; the precise primary
chain renders no caption. Every async step carries a watchdog + visible
Retry (GroupDetailPage reliability house rule).

DraftsPage (card C4): NIP-37 kind-31234 list (title, kind, updated, word
count) via client.fetch_drafts + per-row View / Publish / Delete actions.
Publish rebuilds the unsigned 30023 template (longform.build_article_from_draft)
and hands it to client.publish_draft_article; delete hands the wrap id to
client.delete_draft — the client signs once and fans to seen ∪ write relays,
and supersede-after-accept removes the wrap (signed-then-gated boundary;
the UI never signs and has no editor widgets — resume-into-editor is a
follow-on for a later wave, kind-1234 checkpoints stay out).

30024 legacy drafts (card C4 decision): now surfaced, labelled 'legacy'.
The REQ includes kind 30024 so relays that carry the user's own old
plaintext drafts answer with them (parse-side parse_draft_event flags
legacy=True); the 2026-11-23 probe audit found 0 self-authored 30024 rows
on our accounts (7 on nos.lol belong to OTHER authors and stay out via the
authors=[self] filter), so in practice the list is 31234 wraps.
"""

import json
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk, Pango

from .. import goals, longform, markup, nostr_utils, vocab
from ..util import bididir
from ..util import blocks as blocks_util
from ..util.linkmeta import classify

AdwClamp = Adw.Clamp

# House reading measure (brief nipw2026-11-longform-theming-v1 §1.2/§3.4):
# every content column in the app is clamped to 600 px, so the same view is
# one full-width column on a 360 px Librem5 and a centred 600 px document on
# desktop — same app, same measure (feed_view.py:94 sets the same cap).
_READING_CLAMP_MAX = 600

# UI watchdog deadlines: the client settles every longform fetch at
# LONGFORM_FETCH_TIMEOUT_MS (12s) by construction; the page must show a
# user-visible failure shortly after, never stall silently.
COMMENTS_DEADLINE_MS = 20_000
DRAFTS_DEADLINE_MS = 20_000
# longform-fanin-fix: page deadline must stay ABOVE the client's 12 s
# LONGFORM_FETCH_TIMEOUT_MS backstop (armed at fetch-call time, so slow
# relay connects eat into it) — at 14 s the page gave up before the client
# settled and the late result was dropped as post-settle (empty My Posts /
# author lists after an account switch, live miss 2026-12-31).
AUTHOR_FETCH_DEADLINE_MS = 20_000

ARTICLE_PAGE_SIZE = 20
ARTICLE_WINDOW_MAX = longform.ARTICLE_FEED_LIMIT  # spec: 30 cards per section


def _ago(ts):
    """Relative timestamp (phone-friendly, same helper shape as groups_page)."""
    d = max(0, int(time.time()) - int(ts))
    if d < 60:
        return "just now"
    if d < 3600:
        return f"{d // 60}m ago"
    if d < 86400:
        return f"{d // 3600}h ago"
    return f"{d // 86400}d ago"


def _short_pk(pk):
    return f"{pk[:8]}…{pk[-8:]}" if pk and len(pk) > 16 else (pk or "")


def _rank(card):
    """Recency rank identical to longform.dedupe_articles (published_at wins)."""
    return (card.published_at or card.created_at, card.id)


def _zap_sats_from_db(db, event_id):
    """Verified 9735 zap total in whole sats for one event (0 = no chip).

    NB: deliberately NOT named `_zap_sats` — the tier-1 AST-extract harness
    (tests/test_longform_ui.py) compiles ArticlesPage methods into a flat
    namespace, where a module helper with the same name as the calling
    method resolves to the method itself and recurses forever. Module
    helpers in this file (`_rank`, `_short_pk`, `_ago`) are distinct names
    for the same reason.

    db.zap_totals_for_events sums only VERIFIED split receipts, so an
    unverified zap is indistinguishable from absent, and a DB blowup yields
    no chip rather than a broken row or a blank hero. Reads only what the DB
    already holds — never a network peek. Single home for the lookup so the
    list-row meta tail and the reader hero chip cannot disagree (brief
    §1.4/§2.1.2/§2.2.4).
    """
    try:
        totals = db.zap_totals_for_events([event_id]) or {}
        msat = int(totals.get(event_id, 0) or 0)
    except Exception:
        return 0
    return msat // 1000


class ArticlesPage(Gtk.Box):
    """The opt-in Articles section: kind-30023 cards, live while mapped."""

    def __init__(self, main_window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.main_window = main_window
        self.client = main_window.client
        self.db = main_window.db

        self._section_open = False
        self._cards = {}  # event id -> ArticleCard (rendered)
        self._row_by_id = {}  # event id -> Gtk.ListBoxRow
        self._row_by_addr = {}  # (pubkey, d) -> event id currently rendered
        self._live_events = {}  # id -> raw ev (DB buffer flush may lag)

        # Shared pagination state machine, 'articles' source (kind 30023
        # only — the main feed's kind-1 subs are never touched).
        from ..service.feed_model import FeedModel
        from ..service.feed_pagination import make_source

        owner = getattr(main_window, "pub_key", None)
        self.model = FeedModel(
            owner,
            self.db,
            page_size=ARTICLE_PAGE_SIZE,
            max_window=ARTICLE_WINDOW_MAX,
            source=make_source("articles", self.db, owner),
        )

        bar = Gtk.Box(spacing=12, halign=Gtk.Align.START, margin_top=6,
                      margin_bottom=6, margin_start=6)
        # NAV-BACKBUTTON: a toolbar-less page gets NO automatic back from
        # Adw.NavigationView — the chrome only lands on pages whose child is
        # an AdwToolbarView. MainWindow._push_page wraps this view in one, so
        # the automatic back + title appear there and no manual button is
        # needed here (and none must be added: DM-2 two-backs discipline).
        btn_refresh = Gtk.Button(icon_name="view-refresh-symbolic",
                                 css_classes=["flat"])
        btn_refresh.set_tooltip_text("Reload articles")
        btn_refresh.connect("clicked", self._on_refresh)
        bar.append(btn_refresh)
        btn_drafts = Gtk.Button(label="Drafts",
                                css_classes=["suggested-action"])
        btn_drafts.connect("clicked", lambda b: main_window.show_drafts())
        bar.append(btn_drafts)
        # Longform authorship: My Posts = the signed-in user's own 30023
        # list (needs a key -> insensitive when signed out); Tracked = the
        # curated merged feed (management lives on that page).
        btn_mine = Gtk.Button(label="My Posts")
        btn_mine.connect("clicked", lambda b: main_window.show_my_posts())
        if not getattr(main_window, "pub_key", None):
            btn_mine.set_sensitive(False)
        bar.append(btn_mine)
        btn_tracked = Gtk.Button(label="Tracked")
        btn_tracked.connect("clicked", lambda b: main_window.show_tracked_articles())
        bar.append(btn_tracked)
        self.append(bar)

        # House reading measure, stated explicitly (feed_view.py:94 precedent):
        # one column on a 360 px Librem5, a centred 600 px column on desktop,
        # so the list and the reader share the app's single measure.
        clamp = AdwClamp(maximum_size=_READING_CLAMP_MAX)
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.list_box = Gtk.ListBox()
        self.list_box.set_selection_mode(Gtk.SelectionMode.NONE)
        self.list_box.connect("row-activated", self._on_row_activated)
        clamp.set_child(self.list_box)
        scroll.set_child(clamp)
        self.append(scroll)

        self.load_more_btn = Gtk.Button(label="Load older")
        self.load_more_btn.add_css_class("flat")
        self.load_more_btn.set_margin_bottom(12)
        self.load_more_btn.connect("clicked", self._on_load_more)
        self.load_more_btn.set_visible(False)
        self.append(self.load_more_btn)

        self._empty = Gtk.Label(label="No long-form articles yet.\n"
                                      "Open articles will appear here.")
        self._empty.set_justify(Gtk.Justification.CENTER)
        self._empty.add_css_class("dim-label")
        self._empty.set_wrap(True)
        self._empty.set_margin_top(48)
        self._empty.set_visible(False)
        self.append(self._empty)

        # Live route: 30023 arrivals already reach quote-event-received
        # (fires for EVERY kind after the client persists them). The kind
        # filter here is the section boundary — kind-1 events pass through
        # untouched, and this page never widens any feed subscription.
        self.client.connect("quote-event-received", self._on_quote_event)

        # Opt-in lifecycle: sub opens when the section is on screen,
        # CLOSES when it detaches. A popped page stays connected (house
        # dm_inbox pattern) and is inert while _section_open is False.
        self.connect("map", self._on_map)
        self.connect("unmap", self._on_unmap)

        self._reload()

    # ------------------------------------------------------------------
    # Section lifecycle (opt-in)
    # ------------------------------------------------------------------

    def _on_map(self, *_args):
        if not self._section_open:
            self.client.open_article_section()
            self._section_open = True

    def _on_unmap(self, *_args):
        if self._section_open:
            self.client.close_article_section()
            self._section_open = False

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------

    def _reload(self):
        """Fresh first page from the model + re-render the whole list."""
        self.model.load_first()
        self._clear_rows()
        cards = []
        for eid in self.model.event_ids:
            ev = self.db.get_event_by_id(eid) or self._live_events.get(eid)
            card = longform.parse_article_event(ev)
            if card is not None:
                cards.append(card)
        # Newest-only edit-replacement defers to the data layer's ONE rule
        # (longform.dedupe_articles): newest wins per (pubkey, d), newest-
        # first output. The _render_card rank guard covers live arrivals.
        for card in longform.dedupe_articles(cards):
            self._render_card(card)
        self._sync_footer()

    def _on_load_more(self, _btn):
        added = self.model.load_older()
        for eid in added or []:
            ev = self.db.get_event_by_id(eid) or self._live_events.get(eid)
            card = longform.parse_article_event(ev)
            if card is not None:
                self._render_card(card)
        self._sync_footer()

    def _sync_footer(self):
        self._load_more_visible(self.model and not self.model.exhausted)
        self._empty.set_visible(not self._cards)

    def _load_more_visible(self, show):
        self.load_more_btn.set_visible(bool(show))

    def _clear_rows(self):
        row = self.list_box.get_first_child()
        while row is not None:
            nxt = row.get_next_sibling()
            self.list_box.remove(row)
            row = nxt
        self._cards = {}
        self._row_by_id = {}
        self._row_by_addr = {}

    def _zap_sats(self, event_id):
        """Row zap tail (C2 row spec: "zap count if available") — delegates
        to the module helper the reader hero also uses."""
        return _zap_sats_from_db(self.db, event_id)

    def _render_card(self, card, at_top=False):
        """Append one article row (or replace an older edit in place).

        at_top=True (live arrivals): insert at the row-list head — they
        are the newest known. Reload/page renders append in page order.
        """
        addr = (card.pubkey, card.d)
        prev_id = self._row_by_addr.get(addr)
        if prev_id is not None:
            prev = self._cards.get(prev_id)
            if prev is not None and _rank(prev) >= _rank(card):
                return  # newest-only per (pubkey, d): keep the newer edit
            self._remove_row(prev_id)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)
        # RTL base direction (mobile-articles-v1 §2.4): the SAME rule as the
        # reader — title + '\n' + markdown — so the list matches the reader.
        # GTK4 has no direction inheritance (gtkwidget.c: only set_direction
        # assigns priv->direction), so the resolved direction is applied
        # explicitly to the row box AND its title/meta/summary labels.
        doc_dir = (
            Gtk.TextDirection.RTL
            if bididir.detect_base_direction((card.title or "") + "\n" + card.markdown) == "rtl"
            else Gtk.TextDirection.LTR
        )
        box.set_direction(doc_dir)

        # G13 wrap contract (AW-G13, ui/AGENTS.md): WORD_CHAR breaks a
        # single over-long word (bare URL), max_width_chars=1 keeps the
        # natural width tiny so the row — not the label — sets the column.
        title = Gtk.Label(
            label=card.title or card.d,
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            max_width_chars=1,
            hexpand=True,
        )
        title.add_css_class("heading")
        title.set_xalign(0)
        title.set_direction(doc_dir)  # follows the document (no GTK4 inheritance)
        box.append(title)

        prof = self.db.get_profile(card.pubkey) or {}
        name = prof.get("display_name") or prof.get("name") or \
            nostr_utils.hex_to_npub(card.pubkey) or _short_pk(card.pubkey)
        meta_text = f"{name} · {_ago(card.published_at or card.created_at)}"
        zaps = self._zap_sats(card.id)
        if zaps:
            meta_text += f" · ⚡{zaps}"
        meta = Gtk.Label(label=meta_text)
        meta.add_css_class("dim-label")
        meta.set_xalign(0)
        meta.set_direction(doc_dir)
        box.append(meta)

        # https-only cover policy is enforced in the parser; None -> skip.
        if card.image:
            img_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            img_box.set_size_request(-1, 160)
            img_box.set_halign(Gtk.Align.FILL)
            box.append(img_box)
            from ..renderer import ImageLoader

            ImageLoader.load_image_into_widget(
                card.image, img_box, None, max_height=200,
                author_pk=card.pubkey,
            )

        if card.summary:
            summ = Gtk.Label(
                label=card.summary,
                wrap=True,
                wrap_mode=Pango.WrapMode.WORD_CHAR,
                max_width_chars=1,
                hexpand=True,
            )
            summ.set_xalign(0)
            summ.add_css_class("dim-label")
            summ.set_direction(doc_dir)
            box.append(summ)

        row = Gtk.ListBoxRow()
        row.set_child(box)
        row.card = card
        if at_top:
            self.list_box.insert(row, 0)
        else:
            self.list_box.append(row)
        self._cards[card.id] = card
        self._row_by_id[card.id] = row
        self._row_by_addr[addr] = card.id
        self._empty.set_visible(False)

    def _remove_row(self, eid):
        row = self._row_by_id.pop(eid, None)
        card = self._cards.pop(eid, None)
        if row is not None:
            self.list_box.remove(row)
        if card is not None:
            self._row_by_addr.pop((card.pubkey, card.d), None)

    def _on_row_activated(self, _listbox, row):
        card = getattr(row, "card", None)
        if card is not None:
            self.main_window.show_article_reader(card)

    # ------------------------------------------------------------------
    # Live arrivals
    # ------------------------------------------------------------------

    def _on_quote_event(self, _client, event_json):
        """Section boundary on the all-kinds quote signal: kind 30023 only.

        A popped page (_section_open False) is inert — its handler stays
        connected (house pattern) but must not mutate the live section.
        """
        if not self._section_open:
            return
        try:
            ev = json.loads(event_json)
        except (ValueError, TypeError):
            return
        if not isinstance(ev, dict) or ev.get("kind") != longform.KIND_ARTICLE:
            return
        card = longform.parse_article_event(ev)
        if card is None or card.id in self._cards:
            return
        self._live_events[card.id] = ev
        if self.model is not None:
            # Buffer into the pagination window, then flush at the top:
            # the section has no "N new posts" pill (max 30 cards) — the
            # card is visible immediately and stays in the window order.
            self.model.prepend_new([ev])
            self.model.flush_new_at_top()
        self._render_card(card, at_top=True)

    def _on_refresh(self, _btn):
        self._reload()
        if self._section_open:
            # Idempotent re-REQ of the section sub (client re-REQs the same
            # sub_id with the new limit).
            self.client.open_article_section()


def render_blocks(
    box,
    markdown_text,
    doc_direction=None,
    width_hint=600,
    main_window=None,
    thumb_scheduler=None,
    activate_link=None,
):
    """Paint util/blocks.split_blocks output into `box` — the shared
    markdown-lite block renderer (AW-BLOCKS Phase B, article-width strategy
    §4.2; extracted from ArticleReaderPage._build_blocks for lfcompose-v1
    §5.1 so the compose Preview page renders EXACTLY what the reader does).

    prose: one G13 label per run — WORD_CHAR breaks a single over-long
    word (bare URL, base64 blob), max_width_chars=1 keeps the natural
    width tiny so the clamp column decides the wrap (G13 contract,
    ui/AGENTS.md). linkify_to_pango (link-enrichment-v1 §4): bare http(s)
    URLs become tappable <a href> links, emphasis still applies to the
    non-URL runs only.
    code: ScrolledWindow(AUTOMATIC, NEVER) + non-wrapping monospace
    label capped at 300 px — the horizontal scroll lives HERE ONLY; the
    viewport absorbs the wide line's minimum so it never propagates to the
    NEVER-hpolicy reader viewport (util/width_audit.py prunes here).
    image: real picture through the shared loader at the clamp column
    (width_hint replaces the loader's hardcoded 600 fallback).
    link: LinkCard for a known service; a plain linkified label for a
    generic-service URL (link-enrichment-v1 §5.2, Q2 policy).

    doc_direction: base direction for prose (RTL docs pin code LTR);
    None = LTR. width_hint: the column the image loader sizes against.
    main_window / thumb_scheduler / activate_link: reader context for the
    link branch — LinkCard's parent window, the lazy ThumbScheduler
    (register on settle, §6.3), and the activate-link deferral handler.
    The compose preview omits them: cards render without lazy thumbs and
    GTK's default URI launcher handles activation."""
    from ..renderer import ImageLoader
    from .link_card import LinkCard

    if doc_direction is None:
        doc_direction = Gtk.TextDirection.LTR
    for kind, text in blocks_util.split_blocks(markdown_text):
        if kind == blocks_util.PROSE:
            content = Gtk.Label(
                wrap=True,
                wrap_mode=Pango.WrapMode.WORD_CHAR,
                max_width_chars=1,
                hexpand=True,
            )
            content.set_selectable(True)
            content.set_xalign(0)
            content.set_yalign(0)
            # Prose follows the document direction (no GTK4 inheritance
            # — see _render_page); the code branch below stays pinned.
            content.set_direction(doc_direction)
            # markdown-as-plaintext: escape, then linkify + map
            # **bold** / _italic_ to Pango markup (house markup module) and
            # hand it over via set_markup — a bare set_text does NOT parse
            # Pango markup in GTK4 and would render the <b>/<i> tags
            # literally (real-GTK harness test_longform_gtk_real.py caught
            # this).
            content.set_markup(
                markup.linkify_to_pango(GLib.markup_escape_text(text))
            )
            # Explicit pass-through: returning False lets GTK4's default
            # handler open the URI via Gtk.UriLauncher (desktop portal
            # under Flatpak) — link-enrichment-v1 §4 / open Q5.
            if activate_link is not None:
                content.connect("activate-link", activate_link)
            box.append(content)
        elif kind == blocks_util.CODE:
            scroll = Gtk.ScrolledWindow()
            scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
            scroll.set_max_content_height(300)
            scroll.set_hexpand(True)
            code = Gtk.Label(label=text, wrap=False)
            code.add_css_class("monospace")
            code.set_selectable(True)
            code.set_xalign(0)
            code.set_yalign(0)
            code.set_hexpand(True)
            # Code stays LTR inside an RTL document (mobile-articles-v1
            # §2.4): pin it explicitly so the body's RTL never flips it.
            code.set_direction(Gtk.TextDirection.LTR)
            scroll.set_child(code)
            box.append(scroll)
        elif kind == blocks_util.LINK:
            # link-enrichment-v1 §5.2/§5.3: a standalone service link is
            # a card. Q2 policy point: an UNKNOWN service (LinkMeta
            # service == 'generic') renders a plain linkified label
            # instead — a card with a generic icon and the URL as its own
            # title is noise, and the prose path already renders that
            # shape (slice B).
            url, link_title = blocks_util.split_link_payload(text)
            meta = classify(url)
            if meta.service == "generic":
                # The markdown title stays the link text when present
                # (linkify_to_pango only knows bare URLs); href is
                # attribute context, so quotes are escaped on top of
                # markup_escape_text (slice B rule: one stray quote breaks
                # the attribute and the whole label parse).
                href = GLib.markup_escape_text(url).replace('"', "&quot;")
                if link_title:
                    label = '<a href="%s">%s</a>' % (
                        href,
                        GLib.markup_escape_text(link_title),
                    )
                else:
                    label = markup.linkify_to_pango(GLib.markup_escape_text(url))
                plain = Gtk.Label(label=label)
                plain.set_use_markup(True)
                plain.set_wrap(True)
                # G13 width contract (ART-WIDTH): the link title is user
                # text — character wrap so a long token cannot take the
                # label's min width from it (audit: 748 px).
                plain.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                plain.set_selectable(True)
                plain.set_xalign(0)
                plain.set_max_width_chars(1)
                plain.set_hexpand(True)
                if activate_link is not None:
                    plain.connect("activate-link", activate_link)
                box.append(plain)
            else:
                card = LinkCard(url, link_title, main_window)
                if thumb_scheduler is not None:
                    thumb_scheduler.register(card)  # §6.3: fetch on settle
                box.append(card)
        else:  # blocks_util.IMAGE — text is the http(s) URL
            img_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            img_box.set_halign(Gtk.Align.FILL)
            img_box.set_hexpand(True)
            box.append(img_box)
            ImageLoader.load_image_into_widget(
                text, img_box, None, width_hint=width_hint
            )


class ArticleReaderPage(Gtk.Box):
    """One article: markdown-as-plaintext reader + NIP-22 comments thread."""

    def __init__(self, main_window, card, draft=False):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.main_window = main_window
        self.client = main_window.client
        self.db = main_window.db
        # Card C4 draft mode: synthetic card from a DraftEntry — banner +
        # no comments thread / composer (an unpublished draft has no
        # comment channel yet).
        self._draft = bool(draft)

        # Edit-replacement transparent: the address point-query already
        # returns newest-only (db.get_event_by_a, NIP-33 replaceable).
        self.card = self._resolve_card(card)
        self._render_page()

    def _render_page(self):
        """Build the full reader tree for self.card. Split from __init__ so
        the standalone harness can exercise the whole render path without
        instantiating a mocked Gtk.Box base (same reason the DM views keep
        their build step separate).

        Hero composition (brief nipw2026-11-longform-theming-v1 §2.2 — the
        reader is the app's only DOCUMENT surface: unframed, stock classes
        only, no new CSS): title-1 headline, optional draft banner, the house
        byline with an actionable name (flat button -> ProfileView), the hero
        zap line (verified-9735 chip + the gated zap action), the summary
        lede, the full-column natural-aspect https cover, the FULL
        markdown-lite body (ART-WIDTH 2026-12-31: no collapse, no "Show
        more" — a reader opened from the list is a document request), then
        the comments thread.
        Measure: clamp cap 600 (house measure — one column on a 360 px
        Librem5, centred 600 px on desktop) with 24 px gaps between hero,
        body and Comments. Nothing here changes behaviour: opt-in gating,
        subscriptions, watchdog/Retry and composer gating are untouched."""
        card = self.card

        clamp = AdwClamp(maximum_size=_READING_CLAMP_MAX)
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        body.set_margin_top(12)
        body.set_margin_bottom(24)
        body.set_margin_start(12)
        body.set_margin_end(12)
        # RTL base direction (mobile-articles-v1 §2.4): first strong bidi
        # character (L vs R/AL; AN/EN digits keep scanning) of title + '\n'
        # + markdown decides the document direction. GTK4 has NO direction
        # INHERITANCE (gtkwidget.c 4.20: only set_direction ever assigns
        # priv->direction; get_direction on an unset widget falls back to
        # the GLOBAL default) — so the resolved direction is applied
        # explicitly, both ways, to the content box AND to every label of
        # the document built below (each widget flips its own xalign and
        # Pango base direction); code labels stay pinned LTR in
        # _build_blocks (code is code in any document).
        doc_dir = (
            Gtk.TextDirection.RTL
            if bididir.detect_base_direction((card.title or "") + "\n" + card.markdown) == "rtl"
            else Gtk.TextDirection.LTR
        )
        body.set_direction(doc_dir)
        self._doc_direction = doc_dir  # _build_blocks / expand rebuild read this
        clamp.set_child(body)
        scroll.set_child(clamp)
        self.append(scroll)

        # link-enrichment-v1 §6.3: lazy near-viewport thumbs for this
        # reader's scroll window. The map handler feeds the same settle
        # debounce as scroll ticks — one sweep after the first frame is
        # laid out (page is short; the debounce never blocks the open).
        from .thumb_scheduler import ThumbScheduler

        self._thumb_scheduler = ThumbScheduler(scroll)
        self.connect("map", lambda *_a: self._thumb_scheduler.note_scroll())

        title = Gtk.Label(label=card.title or card.d)
        title.add_css_class("title-1")
        title.set_wrap(True)
        # G13 width contract (ART-WIDTH 2026-12-31): the title is user
        # text — in WORD mode a 120-char URL token takes the label's min
        # width from that token and pushes the whole phone column (audit:
        # 1446 px at a 360 px screen). Character wrap + one-char minimum
        # + hexpand keeps the COLUMN owning the width.
        title.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        title.set_max_width_chars(1)
        title.set_hexpand(True)
        title.set_xalign(0)
        title.set_direction(doc_dir)  # follows the document (no GTK4 inheritance)
        body.append(title)

        if getattr(self, "_draft", False) is True:
            banner = Gtk.Label(label="Draft preview — not yet published")
            banner.add_css_class("heading")
            banner.add_css_class("dim-label")
            banner.set_wrap(True)
            banner.set_xalign(0)
            body.append(banner)

        prof = self.db.get_profile(card.pubkey) or {}
        name = prof.get("display_name") or prof.get("name") or \
            nostr_utils.hex_to_npub(card.pubkey) or _short_pk(card.pubkey)
        updated = card.published_at or card.created_at

        # Byline (brief §2.2.3 delta): the house shape `{name} · {ago} ·
        # {short_pk}` as a dim-label, but the NAME segment is actionable — a
        # flat button into the author's ProfileView, mirroring the feed's
        # avatar/name buttons (post_widget.py:90-99). No new idiom: flat +
        # dim-label. A name with no cache entry is still the npub form, so
        # the button always carries something a human can read.
        byline = Gtk.Box(spacing=6)
        byline.set_halign(Gtk.Align.START)
        byline.set_direction(doc_dir)  # follows the document (no GTK4 inheritance)
        self.byline_btn = Gtk.Button(label=name)
        self.byline_btn.add_css_class("flat")
        self.byline_btn.add_css_class("dim-label")
        self.byline_btn.set_halign(Gtk.Align.START)
        self.byline_btn.set_direction(doc_dir)
        # G13 width contract (ART-WIDTH 2026-12-31): the byline name is a
        # BUTTON, and buttons do not wrap their label — an author with no
        # cached profile paints the 63-char npub form whose min width
        # blows the phone column (audit: 656 px). Wrap the internal label
        # with the same contract as every prose label.
        _bl_label = self.byline_btn.get_child()
        if isinstance(_bl_label, Gtk.Label):
            _bl_label.set_wrap(True)
            _bl_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            _bl_label.set_max_width_chars(1)
            _bl_label.set_hexpand(True)
            _bl_label.set_xalign(0)
        self.byline_btn.connect("clicked", self._on_open_author)
        byline.append(self.byline_btn)
        rest = Gtk.Label(label=f"· {_ago(updated)} · {_short_pk(card.pubkey)}")
        rest.add_css_class("dim-label")
        rest.set_wrap(True)
        rest.set_xalign(0)
        rest.set_valign(Gtk.Align.CENTER)
        rest.set_direction(doc_dir)
        byline.append(rest)
        body.append(byline)

        # Hero zap line (brief §2.2.4, new): the reaction moves into the
        # hero so an article's reception is visible without scrolling.
        # (a) chip — the house 3-widget idiom (post_widget.py:483-505: flat
        #     button > box > thunderbolt image + caption dim-label "{sats}
        #     sats"), built ONLY when the DB already holds verified 9735
        #     sats; the reader is rebuilt on every open, so "hidden at zero"
        #     is expressed by not building it.
        # (b) zap action — thunderbolt flat, gated EXACTLY like the feed
        #     button (post_widget.py:171-187): signed in, not my own article,
        #     and zapable_profile on the cached profile. A draft has no relay
        #     address to zap, so the whole line is skipped in draft mode.
        # Duplication check (brief open question 2): this is ~15 lines, under
        # the 25-line threshold, so the pattern is copied and PostWidget is
        # NOT refactored — no new dependency, no shared-helper move.
        zap_line = Gtk.Box(spacing=6)
        zap_line.set_halign(Gtk.Align.START)
        self.zap_chip = None
        self.zap_btn = None
        sats = _zap_sats_from_db(self.db, card.id)
        if sats:
            self.zap_chip = Gtk.Button()
            chip_box = Gtk.Box(spacing=6)
            chip_box.append(Gtk.Image.new_from_icon_name(
                "thunderbolt-symbolic"))
            chip_lbl = Gtk.Label(label=f"{sats} sats",
                                 css_classes=["caption", "dim-label"])
            chip_box.append(chip_lbl)
            self.zap_chip.set_child(chip_box)
            self.zap_chip.add_css_class("flat")
            self.zap_chip.set_halign(Gtk.Align.START)
            self.zap_chip.set_tooltip_text(vocab.text("zap_receipts_tip"))
            self.zap_chip.connect("clicked", self._on_zap_receipts)
            zap_line.append(self.zap_chip)
        if not getattr(self, "_draft", False):
            try:
                my_pk = getattr(self.main_window, "pub_key", None)
                if my_pk and card.pubkey != my_pk:
                    from ..zaps.lnurl import zapable_profile
                    if zapable_profile(prof):
                        self.zap_btn = Gtk.Button(
                            icon_name="thunderbolt-symbolic",
                            css_classes=["flat"])
                        self.zap_btn.set_tooltip_text(vocab.text("zap_article_tip"))
                        self.zap_btn.connect("clicked", self._on_zap_article)
                        zap_line.append(self.zap_btn)
            except Exception:
                # An optional affordance must never blank the article
                # (post_widget.py:186-187 precedent).
                self.zap_btn = None
        if self.zap_chip is not None or self.zap_btn is not None:
            body.append(zap_line)

        # Funding goal (nipw2026-1210-article-goals-v1): when a 9041 goal's
        # a-tag equals this article's address, a progress card renders here
        # (Gtk.LevelBar + "X / Y sats" + verified supporter count + "ends
        # <date>"). The author gets Add/Remove affordances instead of, or
        # under, the card. One tiny REQ per opened article
        # ({"kinds":[9041],"#a":[addr]}, joined across concurrent opens);
        # draft previews skip it — an unpublished article has no address
        # anyone else can fund yet. Optional affordance: nothing here may
        # blank the article (zap_btn precedent above).
        self.goal_box = None
        self._goal_card = None
        if not getattr(self, "_draft", False) and getattr(card, "address", ""):
            self.goal_box = Gtk.Box(
                orientation=Gtk.Orientation.VERTICAL, spacing=6
            )
            self.goal_box.set_visible(False)
            body.append(self.goal_box)
            self._fetch_goal()

        if card.summary:
            summ = Gtk.Label(label=card.summary)
            summ.set_wrap(True)
            # G13 width contract (ART-WIDTH): summary is user text — same
            # character-wrap treatment as the title.
            summ.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            summ.set_max_width_chars(1)
            summ.set_hexpand(True)
            summ.set_xalign(0)
            summ.add_css_class("dim-label")
            summ.set_direction(doc_dir)
            body.append(summ)

        # Cover (brief §2.2.5 delta): the reader cover spans the FULL clamped
        # column at its natural aspect — no fixed 200 px box and no
        # max_height cap (that fixed crop is the list row's idiom, §2.1.3).
        # Passing no max_height makes the loader CONTAIN-size the picture to
        # the column width (renderer.py:233-257). Unframed: no border, no
        # card class. https-only stays enforced by the parser, and no cover
        # means no box at all (never a placeholder).
        if card.image:
            img_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            img_box.set_halign(Gtk.Align.FILL)
            img_box.set_hexpand(True)
            body.append(img_box)
            from ..renderer import ImageLoader

            # AW-G13 cover fix: the loader's window_ref-less fallback
            # hardcodes 600 px, so on a 360 px phone the height request was
            # computed for a 600 px render and the CONTAIN picture
            # letterboxed. Pass the real clamp column (see _clamp_width).
            ImageLoader.load_image_into_widget(
                card.image,
                img_box,
                None,
                author_pk=card.pubkey,
                width_hint=self._clamp_width(),
            )

        # AW-BLOCKS Phase B (article-width strategy §4.2): the body is a
        # BLOCK STREAM, not one label. ART-WIDTH (2026-12-31): the reader
        # renders the FULL source markdown — no collapse, no "Show more"
        # (a reader opened from the article list is a document request; the
        # collapse row stays for short-form only — thread hero via
        # util/collapse.py, untouched). util/blocks.split_blocks cuts
        # fenced code and standalone image lines out of the prose stream:
        # a 200-char code line scrolls in its OWN horizontal viewport
        # (which exists there ONLY — the reader viewport keeps NEVER
        # hpolicy, G13 §4.1) instead of pushing the whole article sideways,
        # and a ![..](url) / <img> line paints as a clamp-width picture
        # instead of inert literal text. prose -> one G13 label per run
        # (emphasis_to_pango as today).
        self._full_markdown = card.markdown or ""
        self._blocks_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        # Hero -> body gap: 12 px margin on top of the container's 12 px
        # spacing = the 24 px section gap §3.2 sanctions (lists stay at 12).
        self._blocks_box.set_margin_top(12)
        self._blocks_box.set_hexpand(True)
        self._build_blocks(self._full_markdown)
        body.append(self._blocks_box)

        if getattr(self, "_draft", False) is True:
            # Card C4 draft mode: stop at the body. An unpublished draft has
            # no comment channel — no thread, no composer, no comment fetch.
            return

        # --- comments thread -------------------------------------------
        head = Gtk.Box(spacing=8, margin_top=12)
        comments_title = Gtk.Label(label="Comments")
        comments_title.add_css_class("heading")
        comments_title.set_xalign(0)
        head.append(comments_title)
        self.comments_count = Gtk.Label(label="")
        self.comments_count.add_css_class("dim-label")
        head.append(self.comments_count)
        self.comments_refresh = Gtk.Button(label="Refresh")
        self.comments_refresh.add_css_class("flat")
        self.comments_refresh.connect("clicked", self._on_comments_refresh)
        head.append(self.comments_refresh)
        self.comments_retry = Gtk.Button(label="Retry")
        self.comments_retry.connect("clicked", self._on_comments_refresh)
        self.comments_retry.set_visible(False)
        head.append(self.comments_retry)
        body.append(head)

        # --- comment composer (card C3): visible ONLY when signed in.
        # House composer idiom (brief §2.2.8, group precedent
        # groups_page.py:349-361): an Adw.EntryRow composer card —
        # "Add a comment…" carries the row's own title label (EntryRow has
        # no placeholder; the title IS its affordance text) — plus the
        # surface's single suggested-action verb. "apply" is EntryRow's
        # Enter signal (what Gtk.Entry's "activate" was): same handler,
        # same arity. EntryRow is the composer shape the phone (~360 px
        # column, brief §1.10) already ships on Groups/DMs. Signing lives
        # in the client (publish_article_comment, signed-then-gated) —
        # this page never touches keys, keeping the reader free of any
        # signer path.
        self.comment_composer = Gtk.Box(spacing=8)
        # Adw.EntryRow must live in a GtkListBox (libadwaita 1.10 warns on map
        # otherwise — FLX1 log 2026-12-12); same boxed-list pattern as the
        # group composer (groups_page) and onboarding.py:154.
        comment_list = Gtk.ListBox(css_classes=["boxed-list"])
        comment_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.comment_entry = Adw.EntryRow(title="Add a comment…")
        comment_list.append(self.comment_entry)
        comment_list.set_hexpand(True)
        self.comment_entry.connect("apply", self._on_comment_post)
        self.comment_post_btn = Gtk.Button(label="Post")
        self.comment_post_btn.add_css_class("suggested-action")
        self.comment_post_btn.set_valign(Gtk.Align.CENTER)  # groups_page.py:356
        self.comment_post_btn.connect("clicked", self._on_comment_post)
        self.comment_composer.append(comment_list)
        self.comment_composer.append(self.comment_post_btn)
        self.comment_composer.set_visible(False)  # _sync_composer_visibility decides
        body.append(self.comment_composer)

        self.comments_err = Gtk.Label(label="Comments did not load in time.")
        self.comments_err.add_css_class("error")
        self.comments_err.set_wrap(True)
        self.comments_err.set_xalign(0)
        self.comments_err.set_visible(False)
        body.append(self.comments_err)

        self.comments_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                    spacing=10)
        body.append(self.comments_box)

        self.comments_empty = Gtk.Label(label="No comments on this article yet.")
        self.comments_empty.add_css_class("dim-label")
        self.comments_empty.set_wrap(True)
        self.comments_empty.set_visible(False)
        body.append(self.comments_empty)

        self._comments_deadline_id = None
        self._comments_settled = False
        self._db_comment_events = []
        self._fallback_used = False
        self._fetched_events = None
        self._render_comments()  # offline first paint (DB rows)
        self._sync_composer_visibility()
        self._fetch_comments()

    # ------------------------------------------------------------------
    # Hero actions (composition only — no behaviour change anywhere)
    # ------------------------------------------------------------------

    def _on_open_author(self, _btn):
        """Byline name -> the author's ProfileView (brief §2.2.3). Same
        routing the feed's avatar/name buttons use (post_widget.py:90-99);
        the reader is a page in the Adw.NavigationView, so opening a profile
        pushes on top of it and one back returns to the article."""
        show = getattr(self.main_window, "show_profile", None)
        if show is not None:
            show(self.card.pubkey)

    def _on_zap_receipts(self, _btn):
        """Chip tap -> the house ZapReceiptsDialog over the VERIFIED 9735
        receipts for this article — same dialog and same DB read as the feed
        chip (post_widget.py:512-517). Nothing is fetched: an empty chip was
        never built, so an empty list here means the receipts went away."""
        from ..zaps.ui import ZapReceiptsDialog
        try:
            rows = self.db.zaps_for_event(self.card.id) or []
        except Exception:
            return
        if not rows:
            return
        ZapReceiptsDialog(self.main_window, rows).present()

    def _on_zap_article(self, _btn):
        """Zap action: the SAME entry point the feed button uses
        (zaps.ui.start_zap -> ZapFlow, 1000-sat default; the custom-amount
        sheet is deferred per brief §5). The event pointer carries THIS
        article's id and kind 30023 so the 9734 request and the 9735 receipt
        target the article, not a kind-1 post. start_zap owns every toast and
        dialog in the flow (spec zaps-payments-v1 §5) — this page adds none,
        and signs nothing."""
        from ..zaps.ui import start_zap
        start_zap(self.main_window, self.card.pubkey,
                  event=(self.card.id, longform.KIND_ARTICLE))

    # ----- funding goal (nipw2026-1210-article-goals-v1) -----

    def _fetch_goal(self):
        """One-shot {"kinds":[9041],"#a":[addr]} REQ via the client (tiny
        per-article filter, spec Librem-5 note). getattr-guarded: house
        fakes without the longform fetch surface render the author
        affordance immediately instead of hanging on a settle that never
        comes."""
        fetch = getattr(self.client, "fetch_article_goals", None)
        if fetch is None:
            self._render_goal_affordance(None)
            return
        try:
            fetch(self.card, self._on_goals_done)
        except Exception:
            self._render_goal_affordance(None)

    def _on_goals_done(self, events, meta=None):
        """Settle callback (client guarantees exactly-once on the main
        context). Newest well-formed goal for THIS address wins — one live
        goal per article (NIP-33-style posture); older a-tagged goals are
        superseded, never stacked."""
        best = None
        for ev in events or []:
            try:
                g = goals.parse_goal(ev)
            except Exception:
                g = None
            if g is None or g.article_address != self.card.address:
                continue
            if best is None or g.created_at > best.created_at:
                best = g
        self._render_goal_affordance(best)

    def _clear_goal_box(self):
        child = self.goal_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.goal_box.remove(child)
            child = nxt

    def _render_goal_affordance(self, goal):
        if self.goal_box is None:
            return
        self._clear_goal_box()
        self._goal_card = goal
        my_pk = getattr(self.main_window, "pub_key", None)
        mine = bool(my_pk) and self.card.pubkey == my_pk
        if goal is not None:
            if goals.tally_enabled():
                self._render_goal_progress(self.goal_box, goal)
            if mine:
                remove = Gtk.Button(label="Remove goal")
                remove.add_css_class("flat")
                remove.add_css_class("dim-label")
                remove.set_halign(Gtk.Align.START)
                remove.connect("clicked", self._on_goal_remove)
                self.goal_box.append(remove)
            self.goal_box.set_visible(True)
            return
        if mine:
            add = Gtk.Button(label="Add funding goal")
            add.add_css_class("flat")
            add.add_css_class("suggested-action")
            add.set_halign(Gtk.Align.START)
            add.connect("clicked", self._on_goal_add)
            self.goal_box.append(add)
            self.goal_box.set_visible(True)

    def _render_goal_progress(self, box, goal):
        """Progress card — VERIFIED receipts only (the zaps table holds
        signature-verified, bolt11-deduped rows; the same anti-fraud
        posture YakiHonne shipped for article totals). Local arithmetic
        over rows already fetched: no new network, no new decode."""
        try:
            rows = self.db.zaps_for_event(goal.id) or []
        except Exception:
            rows = []
        progress = goals.tally_verified_zaps(goal, rows)
        if progress is None:
            return
        senders = {
            r.get("sender")
            for r in rows
            if r.get("sender") and (r.get("msat") or 0) > 0
        }  # a 0-sat receipt is not a supporter
        supporters = len(senders) or progress.matched
        head = Gtk.Label(label=goal.summary or "Funding goal")
        head.add_css_class("heading")
        head.set_xalign(0)
        head.set_wrap(True)
        box.append(head)
        bar = Gtk.LevelBar()
        bar.set_min_value(0)
        bar.set_max_value(goal.amount_msat)
        bar.set_value(min(progress.sum_msat, goal.amount_msat))
        bar.set_hexpand(True)
        box.append(bar)
        line = (
            f"{progress.sum_msat // 1000:,} / {goal.amount_msat // 1000:,} sats"
            f" · {supporters} supporter"
            f"{'s' if supporters != 1 else ''}"
        )
        if goal.closed_at:
            line += " · ends " + time.strftime(
                "%Y-%m-%d", time.gmtime(goal.closed_at)
            )
        if goal.closed:
            line += " · closed"
        lbl = Gtk.Label(label=line)
        lbl.add_css_class("caption")
        lbl.add_css_class("dim-label")
        lbl.set_xalign(0)
        lbl.set_wrap(True)
        box.append(lbl)

    def _on_goal_add(self, _btn):
        from ..zaps.ui import ArticleGoalDialog
        ArticleGoalDialog(self.main_window, self._create_goal).present()

    def _create_goal(self, sats, closed_at):
        """Composer callback: build the unsigned 9041 (a-tag = this
        article's address, relays tag = the author's write relays) and hand
        it to client.publish_article_goal — the client signs once
        (sign-then-gate) and fans to write relays ∪ goal relays. This page
        signs nothing. On accept, render optimistically (comment-composer
        precedent); the relay echo + later kind-5 delete handle the rest."""
        try:
            relays = sorted(self.client._goal_write_relays())
        except Exception:
            relays = []
        if not relays:
            return False
        event = goals.build_goal_event(
            self.card.pubkey,
            sats * 1000,
            relays,
            content="Fund this article",
            closed_at=closed_at,
            a=self.card.address,
        )
        publish = getattr(self.client, "publish_article_goal", None)
        if publish is None or not publish(event):
            return False
        self._render_goal_affordance(goals.parse_goal(event))
        return True

    def _on_goal_remove(self, _btn):
        goal = getattr(self, "_goal_card", None)
        if goal is None:
            return
        delete = getattr(self.client, "delete_article_goal", None)
        if delete is None or not delete(goal.id, goal.goal_relays):
            return
        self._render_goal_affordance(None)

    def _clamp_width(self):
        """The reader's content column in px: the clamp caps at
        _READING_CLAMP_MAX and the body box carries 12 px side margins. An
        unmapped or mocked window (width <= 0 / non-int) falls back to the
        clamp max. Cover and body images both size against this (AW-G13
        cover fix / AW-BLOCKS image blocks)."""
        try:
            win_w = int(self.main_window.get_width())
        except (TypeError, ValueError, AttributeError):
            win_w = 0
        column = min(_READING_CLAMP_MAX, win_w) if win_w > 0 else _READING_CLAMP_MAX
        return column - 24

    def _build_blocks(self, markdown_text):
        """Paint the block stream into self._blocks_box via the shared
        render_blocks helper (S6 extraction, lfcompose-v1 §5.1: the compose
        Preview page paints the same stream into its own box). The reader
        passes its link context so the LFLINKS behavior is preserved:
        activate-link deferral, LinkCard parent window, lazy thumbs (§6.3).
        """
        render_blocks(
            self._blocks_box,
            markdown_text,
            doc_direction=getattr(self, "_doc_direction", Gtk.TextDirection.LTR),
            width_hint=self._clamp_width(),
            main_window=self.main_window,
            thumb_scheduler=getattr(self, "_thumb_scheduler", None),
            activate_link=self._on_prose_activate_link,
        )

    @staticmethod
    def _on_prose_activate_link(_label, _uri):
        """Prose link activation: return False so GTK4's default handler
        opens the URI via Gtk.UriLauncher (the desktop portal under Flatpak)
        — link-enrichment-v1 §4 / open Q5. Connected explicitly so the
        deferral is greppable and testable, not an accident of no handler."""
        return False

    # ------------------------------------------------------------------
    # Edit replacement
    # ------------------------------------------------------------------

    def _resolve_card(self, card):
        """Swap in the newest edit for the same (pubkey, d) address if the
        DB has one newer than the card the list rendered (transparent)."""
        if getattr(self, "_draft", False) is True:
            return card  # synthetic draft card: no relay address to resolve
        try:
            row = self.db.get_event_by_a(
                longform.KIND_ARTICLE, card.pubkey, card.d)
        except Exception:
            return card
        fresh = longform.parse_article_event(row) if row else None
        if fresh is not None and _rank(fresh) > _rank(card):
            return fresh
        return card

    # ------------------------------------------------------------------
    # Comments
    # ------------------------------------------------------------------

    def _fetch_comments(self):
        self._comments_settled = False
        self.comments_err.set_visible(False)
        self.comments_retry.set_visible(False)
        try:
            self._db_comment_events = list(self.db.get_article_comments(
                self.card.id, self.card.address))
        except Exception:
            self._db_comment_events = []
        self._render_comments()
        self.client.fetch_article_comments(self.card, self._on_comments_done)
        self._arm_comments_deadline()

    def _on_comments_refresh(self, _btn):
        self._fetch_comments()

    def _sync_composer_visibility(self):
        """Card C3: the composer renders only for a signed-in window. The
        reader is a transient NavigationPage rebuilt on every open, and
        login/logout re-push the stack, so evaluating at render time is
        enough — no live login signal needed here. Duck-typed test windows
        without pub_key read as signed-out (getattr house rule)."""
        signed_in = bool(getattr(self.main_window, "pub_key", None))
        self.comment_composer.set_visible(signed_in)

    def _on_comment_post(self, _source):
        """Post click / EntryRow apply (signed-then-gated like the group
        composer, test_group_join_race conventions): build the unsigned 1111
        template (longform.build_comment_event — e/a/k parent pointers +
        E/A/K/P root pointers), hand it to client.publish_article_comment,
        which signs once through the active backend and publishes to the
        article's known relays ∪ default write relays. The page never signs.

        compute_event_id(template) == id(signed) (id is signature-independent
        over the canonical serialization), so the optimistic row we insert
        under that id dedups against the relay echo on the next
        fetch/refresh — no double render, no race, no phantom on failure
        (we only insert after the client accepted the dispatch)."""
        text = (self.comment_entry.get_text() or "").strip()
        pk = getattr(self.main_window, "pub_key", None)
        if not text or not pk:
            return
        ev = longform.build_comment_event(pk, self.card, text)
        if ev is None:
            return
        if not self.client.publish_article_comment(ev, self.card.id):
            toast = getattr(self.main_window, "add_toast", None)
            if toast is not None:
                toast(Adw.Toast(title="Could not post comment"))
            return
        self.comment_entry.set_text("")
        pending = dict(ev)
        pending["id"] = nostr_utils.compute_event_id(ev)
        self._db_comment_events.append(pending)
        # Merged re-paint riding the SAME path as a settle (captions kept if
        # fallback was used). A later fetch settle re-merges the same set;
        # the id dedup absorbs the relay echo.
        self._render_comments(getattr(self, "_fetched_events", None),
                              self._fallback_used)

    def _arm_comments_deadline(self):
        self._disarm_comments_deadline()
        self._comments_deadline_id = GLib.timeout_add(
            COMMENTS_DEADLINE_MS, self._on_comments_deadline)

    def _disarm_comments_deadline(self):
        if self._comments_deadline_id is not None:
            GLib.source_remove(self._comments_deadline_id)
            self._comments_deadline_id = None

    def _on_comments_deadline(self):
        self._comments_deadline_id = None
        if self._comments_settled:
            return False
        self._comments_settled = True
        self.comments_err.set_visible(True)
        self.comments_retry.set_visible(True)
        return False  # one-shot

    def _on_comments_done(self, events, meta):
        if self._comments_settled:
            return  # watchdog already surfaced the failure
        self._comments_settled = True
        self._disarm_comments_deadline()
        self._fallback_used = bool((meta or {}).get("fallback_used"))
        self._fetched_events = events  # kept for post-merge re-paints (C3)
        self._render_comments(events, self._fallback_used)

    @staticmethod
    def _merge_comments(db_events, fetched_events):
        """CommentInfo rows merged by event id, OLDEST-first (card C3: a
        comment thread reads top-down in reply order).

        (created_at, id) ASC with a stable id tie-break keeps the render
        order deterministic against the offline-first paint.
        """
        by_id = {}
        for ev in list(db_events) + list(fetched_events or []):
            info = longform.parse_comment_event(ev)
            if info is not None:
                by_id[info.id] = info
        return sorted(by_id.values(),
                      key=lambda c: (c.created_at, c.id))

    @staticmethod
    def _binding_caption(info):
        """UPPERCASE root binding of a fallback-matched comment (NIP-26:
        A/K/P are ROOT pointers; lowercase parent pointers stay private —
        the caption explains why the comment is HERE, not what it replies
        to). None for the precise primary-chain set."""
        if info.root_address:
            return f"binds {info.root_address}"
        if info.root_id:
            kind = f"kind {info.root_kind} " if info.root_kind else ""
            return f"binds {kind}{info.root_id[:12]}…"
        if info.root_pubkey:
            return f"binds P {_short_pk(info.root_pubkey)}"
        return "binds (no root tag)"

    def _render_comments(self, fetched_events=None, fallback_used=False):
        child = self.comments_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.comments_box.remove(child)
            child = nxt
        infos = self._merge_comments(self._db_comment_events, fetched_events)
        for info in infos:
            prof = self.db.get_profile(info.pubkey) or {}
            name = prof.get("display_name") or prof.get("name") or \
                nostr_utils.hex_to_npub(info.pubkey) or _short_pk(info.pubkey)
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            line = Gtk.Label(label=f"{name} · {_ago(info.created_at)}")
            line.add_css_class("dim-label")
            # G13 width contract (ART-WIDTH 2026-12-31): the comment name
            # row is user text — the npub fallback is 63 chars in one token
            # (audit: 658 px at a 360 px screen). Character wrap keeps the
            # column owning the width.
            line.set_wrap(True)
            line.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            line.set_max_width_chars(1)
            line.set_hexpand(True)
            line.set_xalign(0)
            box.append(line)
            text = Gtk.Label(
                wrap=True,
                wrap_mode=Pango.WrapMode.WORD_CHAR,
                max_width_chars=1,
                hexpand=True,
            )
            text.set_selectable(True)
            text.set_xalign(0)
            # Same rule as the body label: markup only via set_markup.
            text.set_markup(markup.emphasis_to_pango(
                GLib.markup_escape_text(info.content or "")))
            box.append(text)
            # Fallback set only: show the ROOT binding that matched (the
            # noisy relay-ignored-tags half of the fetch).
            if fallback_used:
                cap = Gtk.Label(label=self._binding_caption(info))
                cap.add_css_class("dim-label")
                cap.add_css_class("caption")
                cap.set_wrap(True)
                # G13 width contract (ART-WIDTH): the binding caption can
                # carry long root pointers — character wrap.
                cap.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                cap.set_max_width_chars(1)
                cap.set_hexpand(True)
                cap.set_xalign(0)
                box.append(cap)
            self.comments_box.append(box)
        self.comments_count.set_text(f"({len(infos)})" if infos else "")
        self.comments_empty.set_visible(not infos)


class DraftsPage(Gtk.Box):
    """Draft management list (card C4): read NIP-37 kind-31234 wraps (and
    legacy kind-30024 drafts when relays carry them, labelled 'legacy').
    Per-row View / Publish / Delete: the row hands an UNSIGNED 30023
    template or the wrap id to the client — signing + relay fan stay
    client-side (house signed-then-gated boundary, C3 precedent). No editor
    widgets here; confirmation toasts use the window's ToastOverlay."""

    def __init__(self, main_window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.main_window = main_window
        self.client = main_window.client
        self.db = main_window.db
        self._rows_by_wrap = {}  # wrap id -> Adw.ActionRow (action targets)

        bar = Gtk.Box(spacing=12, halign=Gtk.Align.START, margin_top=6,
                      margin_bottom=6, margin_start=6)
        btn_refresh = Gtk.Button(icon_name="view-refresh-symbolic",
                                 css_classes=["flat"])
        btn_refresh.set_tooltip_text("Reload drafts")
        btn_refresh.connect("clicked", self._on_refresh)
        bar.append(btn_refresh)
        # LFCompose S3 (§5.2): compose entry point beside Refresh.
        btn_new = Gtk.Button(label="New Draft")
        btn_new.set_tooltip_text("Write a new long-form article")
        btn_new.connect("clicked", self._on_new_draft)
        # §2.2 local-key gate: draft wraps are NIP-44 encrypted to self,
        # which needs the local secret key — a Bunker session has none, so
        # the entry point is hidden there (Publish on existing rows still
        # works: signing goes through the Bunker worker). The predicate
        # lives on the client so this file never names key material (C4).
        btn_new.set_visible(self.client.has_local_key())
        if not self.client.has_local_key():
            btn_new.set_tooltip_text(
                "Drafts need a local key — publishing still works"
            )
        bar.append(btn_new)
        self.btn_new_draft = btn_new
        self.append(bar)

        clamp = AdwClamp()
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.list_box = Gtk.ListBox()
        self.list_box.set_selection_mode(Gtk.SelectionMode.NONE)
        clamp.set_child(self.list_box)
        scroll.set_child(clamp)
        self.append(scroll)

        self.err_lbl = Gtk.Label(label="Drafts did not load in time.")
        self.err_lbl.add_css_class("error")
        self.err_lbl.set_wrap(True)
        self.err_lbl.set_visible(False)
        self.append(self.err_lbl)
        self.retry_btn = Gtk.Button(label="Retry")
        self.retry_btn.set_visible(False)
        self.retry_btn.connect("clicked", self._on_refresh)
        self.append(self.retry_btn)

        self._empty = Gtk.Label(label="No drafts.")
        self._empty.add_css_class("dim-label")
        self._empty.set_visible(False)
        self.append(self._empty)

        self._deadline_id = None
        self._settled = False
        self._fetch()

    def _on_refresh(self, _btn):
        self._fetch()

    def _on_new_draft(self, _btn):
        """LFCompose S3 (§5.2): open the empty ArticleComposeWindow. Lazy
        import — house pattern for UI->UI windows; it also keeps this
        module's import surface unchanged for the standalone harnesses.
        S4 (§5.5): the window re-fetches this list after an accepted save
        (new row) and after a publish (the wrap is kind-5'd)."""
        from .article_compose import ArticleComposeWindow

        win = ArticleComposeWindow(
            self.main_window,
            on_saved=self._fetch,
            on_published=self._fetch,
        )
        win.present()

    def _on_edit(self, _btn, entry, _row):
        """LFCompose S5 (§5.2): open the compose window prefilled from the
        already-decrypted DraftEntry (title, body, t tags, slug=entry.d,
        edited_wrap_id=entry.wrap_id). slug + edited_wrap_id give d-tag
        continuity + supersede chaining (§2.3): re-saving keeps the same d
        and kind-5's the old wrap. Legacy 30024 drafts take this same path
        — re-saving writes a 31234 wrap and kind-5's the old plaintext
        draft (silent upgrade)."""
        from .article_compose import ArticleComposeWindow

        win = ArticleComposeWindow(
            self.main_window,
            title=entry.title or "",
            slug=entry.d or "",
            body=entry.content,
            tags=longform.draft_t_tags(entry),
            edited_wrap_id=entry.wrap_id,
            on_saved=self._fetch,
            on_published=self._fetch,
        )
        win.present()

    def _fetch(self):
        self._settled = False
        self.err_lbl.set_visible(False)
        self.retry_btn.set_visible(False)
        self.client.fetch_drafts(self._on_drafts_done)
        self._arm_deadline()

    def _arm_deadline(self):
        self._disarm_deadline()
        self._deadline_id = GLib.timeout_add(
            DRAFTS_DEADLINE_MS, self._on_deadline)

    def _disarm_deadline(self):
        if self._deadline_id is not None:
            GLib.source_remove(self._deadline_id)
            self._deadline_id = None

    def _on_deadline(self):
        self._deadline_id = None
        if self._settled:
            return False
        self._settled = True
        self.err_lbl.set_visible(True)
        self.retry_btn.set_visible(True)
        return False

    def _on_drafts_done(self, entries, meta):
        if self._settled:
            return
        self._settled = True
        self._disarm_deadline()
        self._render_drafts(entries, meta)

    @staticmethod
    def _edit_available(entry, has_local_key):
        """§5.2 + §2.2 + §6: Edit is offered only when the draft's body is
        readable (empty content = nevent-pointer row or undecryptable wrap —
        nothing to prefill) and the session holds a local key (re-saving
        re-encrypts the wrap with NIP-44 self↔self; Bunker never gives us
        the key)."""
        return bool(getattr(entry, "content", "")) and bool(has_local_key)

    @staticmethod
    def _draft_rows(entries):
        """(title, subtitle) pairs, newest-first. Card C4: title prefers the
        draft's own title tag; subtitle carries kind, age, word count (when
        the body is readable), the 'legacy' label for kind-30024 rows, and
        the encrypted marker for undecryptable wraps."""
        rows = sorted(entries or [], key=lambda e: (e.created_at, e.wrap_id),
                      reverse=True)
        out = []
        for e in rows:
            title = e.title or e.d or "(untitled draft)"
            kind = e.target_kind if e.target_kind is not None else 30024
            sub = f"kind {kind} · {_ago(e.created_at)}"
            if e.word_count:
                sub += f" · {e.word_count} words"
            if e.legacy:
                sub += " · legacy"
            if e.nevent_id is None:
                sub += " · encrypted"
            out.append((title, sub))
        return out

    def _render_drafts(self, entries, meta):
        row = self.list_box.get_first_child()
        while row is not None:
            nxt = row.get_next_sibling()
            self.list_box.remove(row)
            row = nxt
        self._rows_by_wrap.clear()
        if meta and meta.get("settled_by") == "no-key":
            self._empty.set_text("Sign in with a key to read your drafts.")
            self._empty.set_visible(True)
            return
        ordered = sorted(entries or [],
                         key=lambda e: (e.created_at, e.wrap_id), reverse=True)
        pairs = self._draft_rows(entries)
        for entry, (title, sub) in zip(ordered, pairs):
            # subtitle is Pango markup — draft previews are user text
            r = Adw.ActionRow(title=title, subtitle=GLib.markup_escape_text(sub))
            r.set_activatable(False)  # actions are the explicit buttons
            actions = Gtk.Box(spacing=6)
            btn_view = Gtk.Button(label="View")
            btn_view.connect("clicked",
                             lambda b, en=entry, ro=r: self._on_view(b, en, ro))
            btn_edit = Gtk.Button(label="Edit")
            btn_edit.connect(
                "clicked", lambda b, en=entry, ro=r: self._on_edit(b, en, ro)
            )
            # §5.2/§2.2: hidden for nevent-pointer rows, undecryptable wraps,
            # and under Bunker (see _edit_available). Plain flat like View —
            # Publish stays the cluster's only suggested-action verb.
            btn_edit.set_visible(
                self._edit_available(entry, self.client.has_local_key())
            )
            if not self.client.has_local_key():
                btn_edit.set_tooltip_text(
                    "Drafts need a local key — publishing still works"
                )
            btn_pub = Gtk.Button(label="Publish")
            # NIPW-LFUX-3 + brief amendment A1 (card t_9ed68254): Publish is
            # the Drafts surface's single affirmative verb -> suggested-action,
            # the same verb language as Join (group detail) and Post (group +
            # comment composers). The Phosh device check FAILED the original
            # flat+suggested-action combo: on the GNOME 50 runtime's compiled
            # adw.css, button.flat{background:transparent} sits later than
            # button.suggested-action{background-color:accent-bg} at equal
            # specificity, so flat wins the background while the white
            # accent-fg label survives -> INVISIBLE button (device-verified
            # FAIL on rig .236; reproduced on desktop GTK 4.20.4). Amendment
            # A1 ruling: Publish keeps suggested-action but is NOT flat (a
            # filled accent verb like Join/Post) + valign CENTER to sit level
            # in the row cluster. Delete keeps flat+destructive-action
            # (device PASS); View stays plain flat.
            btn_pub.add_css_class("suggested-action")
            btn_pub.set_valign(Gtk.Align.CENTER)
            btn_pub.connect("clicked",
                            lambda b, en=entry, ro=r: self._on_publish(b, en,
                                                                       ro))
            btn_del = Gtk.Button(label="Delete")
            btn_del.add_css_class("destructive-action")
            btn_del.connect("clicked",
                            lambda b, en=entry, ro=r: self._on_delete(b, en,
                                                                      ro))
            for b in (btn_view, btn_edit, btn_del):
                b.add_css_class("flat")
            actions.append(btn_view)
            actions.append(btn_edit)
            actions.append(btn_pub)
            actions.append(btn_del)
            r.add_suffix(actions)
            self._rows_by_wrap[entry.wrap_id] = r
            self.list_box.append(r)
        self._empty.set_text("No drafts.")
        self._empty.set_visible(not pairs)

    # ------------------------------------------------------------------
    # Row actions (card C4): hand unsigned templates / wrap ids to the
    # client — signing + relay fan stay client-side (house boundary).
    # ------------------------------------------------------------------

    def _toast(self, title):
        """Confirmation via the window's Adw.ToastOverlay (house snackbar).
        Duck-typed test windows without add_toast stay silent (getattr rule,
        C3 window-gating precedent)."""
        add = getattr(self.main_window, "add_toast", None)
        if callable(add):
            add(Adw.Toast(title=title))

    def _remove_row(self, wrap_id, row):
        self._rows_by_wrap.pop(wrap_id, None)
        try:
            self.list_box.remove(row)
        except (TypeError, RuntimeError):
            pass  # already detached (list was re-rendered meanwhile)

    def _on_view(self, _btn, entry, _row):
        """Open the C1 reader in draft mode (banner, no comments thread)."""
        if not entry.content:
            self._toast("Encrypted draft — needs your key to preview")
            return
        pub_key = getattr(self.main_window, "pub_key", None) or ""
        card = longform.draft_card(entry, pub_key)
        view = ArticleReaderPage(self.main_window, card, draft=True)
        page = Adw.NavigationPage(title=entry.title or "Draft preview",
                                  child=view)
        self.main_window.content_nav.push(page)

    def _on_publish(self, _btn, entry, row):
        if not getattr(self.main_window, "pub_key", None):
            self._toast("Sign in to publish drafts")
            return
        template = longform.build_article_from_draft(
            entry, self.main_window.pub_key)
        if template is None:
            self._toast("Draft body is encrypted — cannot publish it")
            return
        # UNSIGNED handoff: client signs once + fans + supersedes the wrap.
        ok = self.client.publish_draft_article(template, entry.wrap_id)
        if ok:
            self._remove_row(entry.wrap_id, row)
            self._toast("Draft published — article sent")
        else:
            self._toast(vocab.text("draft_fail_toast"))

    def _on_delete(self, _btn, entry, row):
        ok = self.client.delete_draft(entry.wrap_id)
        if ok:
            self._remove_row(entry.wrap_id, row)
            self._toast("Draft deleted")  # confirmation snackbar (exit crit)
        else:
            self._toast("Could not delete draft")


class AuthorArticlesPage(Gtk.Box):
    """Longform authorship lists: My Posts / profile Articles / Tracked.

    One-shot fetches only (client.fetch_articles_by_author /
    fetch_articles_tracked — fan-in + timeout live client-side), never a
    live section sub. Rows mirror the ArticlesPage compact row (title +
    author/age meta + verified-9735 ⚡ chip), row activation opens the
    same ArticleReaderPage path as ArticlesPage._on_row_activated.
    Tracked mode (tracked_list given) adds the management bar: an
    add-author entry (npub or hex) and per-author removal rows; the page
    hands the list to the window's set_tracked_authors accessor and never
    names GSettings itself (widgets render, they don't decide). Watchdog
    + Retry mirror DraftsPage (AUTHOR_FETCH_DEADLINE_MS).
    NAV-BACKBUTTON: pushed via MainWindow._push_page — the automatic back
    is the only back; no manual button here (DM-2 discipline)."""

    def __init__(self, main_window, pubkey=None, title=None, tracked_list=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.main_window = main_window
        self.client = main_window.client
        self.db = main_window.db
        self.pubkey = str(pubkey or "").strip().lower() or None
        self.title_text = title or ""
        self.tracked = list(tracked_list) if tracked_list is not None else None
        self._settled = False
        self._deadline_id = None

        bar = Gtk.Box(spacing=12, halign=Gtk.Align.START, margin_top=6,
                      margin_bottom=6, margin_start=6)
        # NAV-BACKBUTTON: this page must stay chrome-less. MainWindow._push_page
        # wraps toolbar-less views in an AdwToolbarView + AdwHeaderBar so the
        # NavigationView injects exactly one back + title; an embedded
        # Gtk.HeaderBar here produced a second stacked header with duplicate
        # window controls (ART-DOUBLE-CHROME). No manual back button may be
        # added either (DM-2 two-backs discipline) — ArticlesPage precedent.
        btn_refresh = Gtk.Button(icon_name="view-refresh-symbolic",
                                 css_classes=["flat"])
        btn_refresh.set_tooltip_text("Reload articles")
        btn_refresh.connect("clicked", lambda b: self._fetch())
        bar.append(btn_refresh)
        self.append(bar)

        clamp = AdwClamp(maximum_size=_READING_CLAMP_MAX)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        clamp.set_child(box)
        scroll.set_child(clamp)
        self.append(scroll)

        if self.tracked is not None:
            self._build_manage_bar(box)

        self.err_lbl = Gtk.Label(label="Articles did not load in time.",
                                 visible=False)
        self.retry_btn = Gtk.Button(label="Retry", visible=False)
        self.retry_btn.connect("clicked", lambda b: self._fetch())
        self.list_box = Gtk.ListBox()
        self.list_box.set_selection_mode(Gtk.SelectionMode.NONE)
        self.list_box.connect("row-activated", self._on_row_activated)
        self._empty = Gtk.Label(label=self._empty_text())
        self._empty.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self._empty.set_justify(Gtk.Justification.CENTER)
        self._empty.set_margin_top(24)
        self._empty.set_margin_bottom(24)
        box.append(self.err_lbl)
        box.append(self.retry_btn)
        box.append(self.list_box)
        box.append(self._empty)
        self._fetch()

    # --- mode helpers -----------------------------------------------------

    def _empty_text(self):
        if self.tracked is not None:
            return ("Add authors to track their articles."
                    if not self.tracked
                    else "No articles from tracked authors yet.")
        if self.pubkey is None:
            return "Sign in to see your posts."
        return "No articles from this author yet."

    @staticmethod
    def _parse_author_input(raw):
        """Entry text -> hex pubkey, or None. Accepts 64-hex or npub1…
        (decoded with the app's one bech32 helper, nostr_utils.npub_to_hex,
        same path as trust_settings/search_core)."""
        s = str(raw or "").strip()
        if not s:
            return None
        if s.lower().startswith("npub1"):
            return nostr_utils.npub_to_hex(s)
        s = s.lower()
        if len(s) == 64 and all(c in "0123456789abcdef" for c in s):
            return s
        return None

    def _persist_tracked(self):
        # Duck-typed window accessor (house getattr rule): MainWindow owns
        # the GSettings key, this page only hands it the list.
        setter = getattr(self.main_window, "set_tracked_authors", None)
        if setter is not None:
            setter(list(self.tracked))

    # --- tracked management -------------------------------------------------

    def _build_manage_bar(self, box):
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.add_entry = Gtk.Entry()
        self.add_entry.set_placeholder_text("npub… or hex pubkey to track")
        self.add_entry.set_hexpand(True)
        self.add_entry.connect("activate", self._on_add_author)
        btn_add = Gtk.Button(label="Add author",
                             css_classes=["suggested-action"])
        btn_add.connect("clicked", self._on_add_author)
        row.append(self.add_entry)
        row.append(btn_add)
        box.append(row)
        self._tracked_rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                     spacing=0)
        box.append(self._tracked_rows)

    def _render_tracked_rows(self):
        while self._tracked_rows.get_first_child() is not None:
            self._tracked_rows.remove(self._tracked_rows.get_first_child())
        for pk in self.tracked:
            prof = self.db.get_profile(pk) if self.db is not None else None
            name = ((prof.get("display_name") or prof.get("name"))
                    if prof else None) or nostr_utils.hex_to_npub(pk) or _short_pk(pk)
            r = Adw.ActionRow(title=name,
                              subtitle=nostr_utils.hex_to_npub(pk) or _short_pk(pk))
            avatar = Adw.Avatar.new(32, name, True)
            r.add_prefix(avatar)
            btn = Gtk.Button(label="Remove", css_classes=["flat"])
            btn.set_valign(Gtk.Align.CENTER)
            btn.connect("clicked", lambda b, pk=pk: self._on_remove_author(pk))
            r.add_suffix(btn)
            r.set_activatable(False)
            self._tracked_rows.append(r)

    def _on_add_author(self, _btn):
        raw = self.add_entry.get_text()
        pk = self._parse_author_input(raw)
        if pk is None:
            self._toast("Not a valid npub or hex pubkey")
            return
        if pk not in self.tracked:
            self.tracked.append(pk)
            self._persist_tracked()
            self._render_tracked_rows()
        self.add_entry.set_text("")
        self._fetch()

    def _on_remove_author(self, pk):
        if pk in self.tracked:
            self.tracked.remove(pk)
            self._persist_tracked()
            self._render_tracked_rows()
        self._fetch()

    def _toast(self, msg):
        overlay = getattr(self.main_window, "toast_overlay", None)
        if overlay is not None and hasattr(overlay, "add_toast"):
            overlay.add_toast(Adw.Toast.new(msg))

    # --- fetch + render -----------------------------------------------------

    def _fetch(self):
        self._settled = False
        self.err_lbl.set_visible(False)
        self.retry_btn.set_visible(False)
        if self.tracked is not None:
            self.client.fetch_articles_tracked(self.tracked, self._on_done)
        else:
            self.client.fetch_articles_by_author(self.pubkey, self._on_done)
        self._arm_deadline()

    def _arm_deadline(self):
        self._disarm_deadline()
        self._deadline_id = GLib.timeout_add(
            AUTHOR_FETCH_DEADLINE_MS, self._on_deadline)

    def _disarm_deadline(self):
        if self._deadline_id is not None:
            GLib.source_remove(self._deadline_id)
            self._deadline_id = None

    def _on_deadline(self):
        self._deadline_id = None
        if self._settled:
            return False
        self._settled = True
        self.err_lbl.set_visible(True)
        self.retry_btn.set_visible(True)
        return False

    def _on_done(self, cards, meta):
        if self._settled:
            return
        self._settled = True
        self._disarm_deadline()
        self._render(cards or [])

    def _render(self, cards):
        while self.list_box.get_first_child() is not None:
            self.list_box.remove(self.list_box.get_first_child())
        self._empty.set_text(self._empty_text())
        self._empty.set_visible(not cards)
        for card in cards:
            row = Gtk.ListBoxRow()
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            box.set_margin_top(8)
            box.set_margin_bottom(8)
            box.set_margin_start(8)
            box.set_margin_end(8)
            title = Gtk.Label(label=card.title or "(untitled)")
            title.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            title.set_max_width_chars(1)
            title.set_hexpand(True)
            title.set_xalign(0.0)
            prof = self.db.get_profile(card.pubkey) if self.db is not None else None
            name = ((prof.get("display_name") or prof.get("name"))
                    if prof else None) or nostr_utils.hex_to_npub(card.pubkey) or _short_pk(card.pubkey)
            meta_text = f"{name} · {_ago(card.published_at or card.created_at)}"
            zaps = _zap_sats_from_db(self.db, card.id)
            if zaps:
                meta_text += f" · ⚡{zaps}"
            meta_lbl = Gtk.Label(label=meta_text)
            meta_lbl.add_css_class("dim-label")
            meta_lbl.add_css_class("caption")
            meta_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            meta_lbl.set_max_width_chars(1)
            meta_lbl.set_hexpand(True)
            meta_lbl.set_xalign(0.0)
            box.append(title)
            box.append(meta_lbl)
            row.set_child(box)
            row.card = card
            self.list_box.append(row)

    def _on_row_activated(self, _listbox, row):
        card = getattr(row, "card", None)
        if card is not None:
            self.main_window.show_article_reader(card)

# src/gnostr/ui/welcome.py
"""Welcome Wizard + reveal moment (spec nipw-welcome-wizard-v1).

Pure decision cores (wizard_should_show / reveal_eligible / persona_routing)
hold zero GTK state and touch no network; the windows render copy from
WELCOME_STRINGS only (V4 bans jargon there). Persistence is GSettings only,
same hard-fallback contract as proxy_settings: a missing schema must never
break the app — every read returns the safe default, every write returns
False. With the schema missing the wizard is treated as DISABLED (§2.3).

No wire/protocol logic lives here; the vocab layer is not consulted (the
wizard copy is jargon-free by construction, not by translation).
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

APP_ID = "tech.livingonlinux.gnostr"

# key -> (GVariant type code, schema default). Must match
# data/tech.livingonlinux.gnostr.gschema.xml.
#   welcome-stage: 0 = never offered, 1 = shown (crash marker),
#                  2 = completed/dismissed (spec §2.1)
_WELCOME_KEYS = {
    "welcome-stage": ("i", 0),
    "welcome-persona": ("s", ""),
    "welcome-wizard-enabled": ("b", True),
    "session-count": ("i", 0),
    "session-account": ("s", ""),
    "reveal-shown": ("b", False),
}

# Schema-missing fallbacks (§2.3: missing schema -> wizard treated as
# disabled). Everything else falls back to the schema default.
_MISSING_FALLBACK = {"welcome-wizard-enabled": False}


def _settings():
    """Gio.Settings for the app schema, or None when unavailable (dev run,
    unpackaged tree, missing compiled schema). Same probe as proxy_settings:
    lookup BEFORE Settings.new, which aborts on a missing schema."""
    try:
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio

        source = Gio.SettingsSchemaSource.get_default()
        if source is None or source.lookup(APP_ID, True) is None:
            return None
        return Gio.Settings.new(APP_ID)
    except Exception:
        return None


def welcome_get(key):
    """Typed read with hard fallback; never raises."""
    vtype, default = _WELCOME_KEYS[key]
    fallback = _MISSING_FALLBACK.get(key, default)
    s = _settings()
    if s is None:
        return fallback
    try:
        if vtype == "i":
            return s.get_int(key)
        if vtype == "b":
            return s.get_boolean(key)
        return s.get_string(key)
    except Exception:
        return fallback


def welcome_set(key, value):
    """Typed write with hard fallback; returns False when not persisted."""
    vtype, _default = _WELCOME_KEYS[key]
    s = _settings()
    if s is None:
        return False
    try:
        if vtype == "i":
            s.set_int(key, int(value))
        elif vtype == "b":
            s.set_boolean(key, bool(value))
        else:
            s.set_string(key, str(value))
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Pure decision cores (spec §5.2 test vectors V1–V3). No GSettings reads —
# callers pass the values in, so the cores are trivially unit-testable.
# ---------------------------------------------------------------------------


def wizard_should_show(stage, created_this_launch, enabled):
    """V1 truth table (spec §5.2): offer the wizard ONLY on the launch that
    created the account, only while stage is 0 (never offered), and only when
    the kill switch is on. Crash resume (stage 1) never re-offers."""
    return bool(enabled) and bool(created_this_launch) and int(stage) == 0


def reveal_eligible(session_count, follows, posts, replies, reveal_shown):
    """V2 truth table (spec §5.2). Client-side counters only; the sparse
    fallback covers relay delivery gaps (orchestrator Q3: reply counting is
    root-tolerant, generous counting accepted for a once-only card)."""
    if reveal_shown:
        return False
    if session_count < 5:
        return False
    branch_a = follows >= 2 and posts >= 1 and replies >= 1  # the §3.12 moment
    branch_b = follows >= 5 and posts >= 1  # graph-dense fallback, no reply
    return branch_a or branch_b


# W4 feature table (spec §1.3): one line flips per merge. `route` is a stable
# routing id resolved by the wizard against main-window methods / dialog
# classes (orchestrator Q2: never Settings group titles, which the vocab pass
# renames). `shipped` gates the row: unshipped features render as info rows,
# never dead links.
FEATURES = {
    # THE new-user action (James 2026-12-16): follow packs take a brand-new
    # account from 0 follows to a full feed in one tap, so it leads every
    # persona's recommended list and the W1 row.
    "find-people": {
        "label": "Find people to follow",
        "route": "find_people",
        "shipped": True,
    },
    "messages": {"label": "Messages", "route": "messages", "shipped": True},
    "follow-list": {"label": "Follow list", "route": "followers", "shipped": True},
    "backup-key": {
        "label": "Back up my recovery key",
        "route": "backup-key",
        "shipped": True,
    },
    "circles": {"label": "Circles", "route": None, "shipped": False},
    "auto-delete": {"label": "Auto-delete posts", "route": None, "shipped": False},
    "private-route": {"label": "Private route", "route": None, "shipped": False},
}

# Persona routing table (spec §3.2 W4). Unknown/unselected persona behaves
# like "skipped".
PERSONA_FEATURES = {
    "family": ["find-people", "messages", "follow-list", "circles"],
    "groups": ["find-people", "circles", "follow-list", "messages"],
    "private": [
        "find-people",
        "messages",
        "backup-key",
        "auto-delete",
        "private-route",
    ],
    "skipped": ["find-people", "messages", "backup-key"],
}

# W0 chips (spec §3 W0, verbatim): (persona id, chip label, description).
PERSONA_OPTIONS = [
    ("family", "Family & friends", "See what the people I know are up to."),
    ("groups", "Groups & clubs", "Talk with a team, class, church, or club."),
    ("private", "Private & careful", "I post and message with privacy in mind."),
]


def persona_routing(persona, capabilities):
    """V3 (spec §5.2): the persona's feature list filtered by capability.
    A feature stays hidden unless capabilities says it is available;
    unshipped features are filtered out here and rendered as info rows by
    the caller only when explicitly listed (spec: info card, never dead)."""
    feats = PERSONA_FEATURES.get(persona, PERSONA_FEATURES["skipped"])
    return [f for f in feats if capabilities.get(f, False)]


def persona_capabilities():
    """Runtime capability probe for the routing table. Circles and
    auto-delete are not shipped; private routing rides the opt-in Tor
    transport (proxy-enabled, default false -> info card)."""
    try:
        from ..proxy_settings import proxy_get

        tor_on = bool(proxy_get("proxy-enabled", False))
    except Exception:
        tor_on = False
    return {
        "messages": True,
        "follow-list": True,
        "backup-key": True,
        "find-people": True,
        "circles": False,
        "auto-delete": False,
        "private-route": tor_on,
    }


# ---------------------------------------------------------------------------
# Copy (spec §3 W0–W4 / §4 reveal, verbatim). V4: no banned jargon token may
# appear in any string here — tests/test_welcome.py scans this dict + the row
# labels + the persona chips.
# ---------------------------------------------------------------------------

WELCOME_STRINGS = {
    # W0 — persona picker
    "w0_title": "Who are you here for?",
    "w0_family": "Family & friends",
    "w0_family_tip": "See what the people I know are up to.",
    "w0_groups": "Groups & clubs",
    "w0_groups_tip": "Talk with a team, class, church, or club.",
    "w0_private": "Private & careful",
    "w0_private_tip": "I post and message with privacy in mind.",
    # W1 — your people
    "w1_title": "Your people",
    "w1_body": (
        "Your handle is your address — share it and friends can find you. "
        "Your follow list is saved automatically as you follow people."
    ),
    "w1_circles": (
        "Circles are small group spaces — family, a club, a class. Coming soon."
    ),
    # W2 — private by default
    "w2_title": "Private by default",
    "w2_body": (
        "Messages are scrambled so only you and the recipient can read them. "
        "Your recovery key is yours alone — this app can't reset it, which is "
        "why the written copy matters."
    ),
    # W3 — calm-feed teaser (copy only; HARD out of scope, spec §3 W3)
    "w3_title": "A calmer feed is coming",
    "w3_body": (
        "Soon you'll be able to quiet posts from people outside your circle — "
        "a feed you control, with a reason shown for every quieted post. "
        "Nothing changes today."
    ),
    # W4 — recommended for you
    "w4_title": "Recommended for you",
    "w4_closing": (
        "You can change everything later in Settings. These are just starting points."
    ),
    "w4_coming_soon": "{label} — coming soon",
    "w4_go": "Go",
    # footers (spec: Skip on any step; Continue on W0, Next on W1–W3)
    "footer_skip": "Skip the welcome",
    "footer_back": "Back",
    "footer_continue": "Continue",
    "footer_next": "Next",
    "footer_start": "Start using gnostr",
    # reveal (spec §4)
    "reveal_title": "About your account",
    "reveal_body": (
        "Your handle and your posts live on servers anyone can run. "
        "If this app ever closes, your people come with you — "
        "nothing is locked inside gnostr."
    ),
    "reveal_got_it": "Got it",
    "reveal_learn": "Learn how it works",
    # Settings rows (spec §2.3 / H5)
    "settings_rerun": "Re-run welcome",
    "settings_reveal": "About your account",
}


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------


def _page(title, body=None):
    """One wizard step: centered title, wrapped body, returns (box, content
    anchor) — content is appended after the body before the footer."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
    for attr, val in (
        ("set_margin_top", 24),
        ("set_margin_bottom", 24),
        ("set_margin_start", 24),
        ("set_margin_end", 24),
    ):
        getattr(box, attr)(val)
    t = Gtk.Label(label=title)
    t.add_css_class("title-2")
    t.set_wrap(True)
    t.set_justify(Gtk.Justification.CENTER)
    box.append(t)
    if body:
        b = Gtk.Label(label=body)
        b.set_wrap(True)
        b.set_justify(Gtk.Justification.LEFT)
        b.set_xalign(0.0)
        box.append(b)
    content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    # Phone screens (~438 px usable) are shorter than the tallest step's
    # content; scrolling the body keeps the footer buttons reachable.
    scroller = Gtk.ScrolledWindow()
    scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    scroller.set_vexpand(True)
    scroller.set_child(content)
    box.append(scroller)
    footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    footer.set_halign(Gtk.Align.CENTER)
    box.append(footer)
    return box, content, footer


class WelcomeWizard(Adw.Window):
    """5-step skippable wizard (spec §3). Presented only via the H2 hook
    (after the profile bootstrap dialog closes) or the Settings re-run row.
    Non-modal (§2.3: no modal blocking — the feed keeps loading behind it).
    Any close path — Skip, Start, window close, Esc — persists
    welcome-stage = 2 and the persona (unselected counts as skipped)."""

    def __init__(self, main_window):
        super().__init__()
        self.main_window = main_window
        self.persona = None
        self._closed = False
        self.set_transient_for(main_window)
        self.set_title("Welcome")
        self.set_default_size(420, 560)
        # Adw.Window.close() hides the window (no destroy), so persist on
        # close-request too: every close path (Skip/Go/Start/X/Esc) must
        # write stage=2 per spec §2.1, not only at app teardown.
        self.connect("close-request", self._persist_close)
        self.connect("destroy", self._persist_close)

        tb = Adw.ToolbarView()
        self.set_content(tb)
        tb.add_top_bar(Adw.HeaderBar())
        self.carousel = Adw.Carousel()
        # Swipe is off: every page carries interactive content (radios,
        # entries, buttons), and the carousel's capture-phase swipe gesture
        # claims any touch that drifts past the drag threshold — a real
        # finger always drifts, so taps on the persona radios were silently
        # cancelled (FLX1: options "appear to be nonselectable"; reproduced
        # on the Librem5 rig: clean synthetic tap selects, 25px drag does
        # not). The footer buttons are the only navigation; Back is provided
        # on every step after the first.
        self.carousel.set_interactive(False)
        tb.set_content(self.carousel)

        self.steps = [
            self._step_persona(),
            self._step_people(),
            self._step_private(),
            self._step_calm_feed(),
            self._step_actions(),
        ]
        for s in self.steps:
            self.carousel.append(s)

    # -- steps ---------------------------------------------------------------

    def _footer(self, footer, label="footer_continue", last=False, back=False):
        if back:
            prev = Gtk.Button(label=WELCOME_STRINGS["footer_back"])
            prev.connect("clicked", self._on_back)
            footer.append(prev)
        skip = Gtk.Button(label=WELCOME_STRINGS["footer_skip"])
        skip.connect("clicked", self._on_skip)
        footer.append(skip)
        if not last:
            nxt = Gtk.Button(label=WELCOME_STRINGS[label])
            nxt.add_css_class("suggested-action")
            nxt.connect("clicked", self._on_next)
            footer.append(nxt)

    def _step_persona(self):
        """W0 — persona picker. Selection NOT required: Continue works
        unselected (unselected behaves like 'skipped' in W4)."""
        box, content, footer = _page(WELCOME_STRINGS["w0_title"])
        group = None
        for key, label, tip in PERSONA_OPTIONS:
            rb = Gtk.CheckButton(label=label)
            rb.set_tooltip_text(tip)
            # Full-width target: on a phone the bare radio+label cluster is
            # a tiny touch target; filling the row makes the whole line hit.
            rb.set_hexpand(True)
            rb.set_halign(Gtk.Align.FILL)
            if group is None:
                group = rb
            else:
                rb.set_group(group)
            rb.connect("toggled", self._on_persona, key)
            content.append(rb)
        self._footer(footer)
        return box

    def _step_people(self):
        """W1 — your people. THE new-user action first (James 2026-12-16):
        a Go row to the follow packs — 0 follows -> full feed quickly.
        Circles row: capability circles == False today -> renders as an
        info card (never a dead link)."""
        box, content, footer = _page(
            WELCOME_STRINGS["w1_title"], WELCOME_STRINGS["w1_body"]
        )
        # Adw.ActionRow only renders inside a GtkListBox (FLX1 lesson) —
        # same boxed Go pattern as the W4 rows.
        rows = Gtk.ListBox()
        rows.add_css_class("boxed-list")
        rows.set_selection_mode(Gtk.SelectionMode.NONE)
        row = Adw.ActionRow(title=FEATURES["find-people"]["label"])
        go = Gtk.Button(label=WELCOME_STRINGS["w4_go"])
        go.add_css_class("flat")
        go.set_valign(Gtk.Align.CENTER)
        go.connect("clicked", self._on_go, FEATURES["find-people"]["route"])
        row.add_suffix(go)
        row.set_activatable(False)
        rows.append(row)
        content.append(rows)
        if not FEATURES["circles"]["shipped"]:
            info = Gtk.Label(label=WELCOME_STRINGS["w1_circles"])
            info.set_wrap(True)
            info.set_xalign(0.0)
            info.add_css_class("dim-label")
            content.append(info)
        self._footer(footer, "footer_next", back=True)
        return box

    def _step_private(self):
        """W2 — private by default. Rows are capability-filtered: shipped
        features get a Go row, unshipped ones (auto-delete, private route)
        stay hidden here (spec §3 W2)."""
        box, content, footer = _page(
            WELCOME_STRINGS["w2_title"], WELCOME_STRINGS["w2_body"]
        )
        # Adw.ActionRow only renders inside a GtkListBox — placing it in a
        # plain box trips "can only be placed into GtkListBox" and loses the
        # row styling (FLX1 startup warnings).
        rows = Gtk.ListBox()
        rows.add_css_class("boxed-list")
        rows.set_selection_mode(Gtk.SelectionMode.NONE)
        content.append(rows)
        for feat in ("backup-key", "auto-delete", "private-route"):
            if not FEATURES[feat]["shipped"]:
                continue
            row = Adw.ActionRow(title=FEATURES[feat]["label"])
            go = Gtk.Button(label=WELCOME_STRINGS["w4_go"])
            go.add_css_class("flat")
            go.connect("clicked", self._on_go, FEATURES[feat]["route"])
            row.add_suffix(go)
            row.set_activatable(False)
            rows.append(row)
        self._footer(footer, "footer_next", back=True)
        return box

    def _step_calm_feed(self):
        """W3 — calm-feed teaser. Copy only: no toggle, no nav, no GSettings
        key, no feed-policy code (card mandate, spec §3 W3)."""
        box, _content, footer = _page(
            WELCOME_STRINGS["w3_title"], WELCOME_STRINGS["w3_body"]
        )
        self._footer(footer, "footer_next", back=True)
        return box

    def _step_actions(self):
        """W4 — recommended for you: persona rows filtered by capability get
        a Go button; unshipped persona features render as info rows."""
        box, content, footer = _page(WELCOME_STRINGS["w4_title"])
        persona = self.persona or "skipped"
        routes = persona_routing(persona, persona_capabilities())
        rows = Gtk.ListBox()
        rows.add_css_class("boxed-list")
        rows.set_selection_mode(Gtk.SelectionMode.NONE)
        content.append(rows)
        for feat in routes:
            info = FEATURES[feat]
            row = Adw.ActionRow(title=info["label"])
            go = Gtk.Button(label=WELCOME_STRINGS["w4_go"])
            go.add_css_class("flat")
            go.connect("clicked", self._on_go, info["route"])
            row.add_suffix(go)
            row.set_activatable(False)
            rows.append(row)
        for feat in PERSONA_FEATURES.get(persona, PERSONA_FEATURES["skipped"]):
            if feat in routes:
                continue
            row = Adw.ActionRow(
                title=WELCOME_STRINGS["w4_coming_soon"].format(
                    label=FEATURES[feat]["label"]
                )
            )
            row.set_activatable(False)
            rows.append(row)
        closing = Gtk.Label(label=WELCOME_STRINGS["w4_closing"])
        closing.set_wrap(True)
        closing.add_css_class("dim-label")
        content.append(closing)
        back = Gtk.Button(label=WELCOME_STRINGS["footer_back"])
        back.connect("clicked", self._on_back)
        footer.append(back)
        skip = Gtk.Button(label=WELCOME_STRINGS["footer_skip"])
        skip.connect("clicked", self._on_skip)
        footer.append(skip)
        done = Gtk.Button(label=WELCOME_STRINGS["footer_start"])
        done.add_css_class("suggested-action")
        done.connect("clicked", lambda *_a: self.close())
        footer.append(done)
        return box

    # -- actions -------------------------------------------------------------

    def _on_persona(self, btn, key):
        if btn.get_active():
            self.persona = key

    def _advance(self):
        i = self.carousel.get_position()
        self.carousel.scroll_to(self.steps[min(int(i) + 1, len(self.steps) - 1)], True)

    def _on_next(self, *_a):
        self._advance()

    def _on_back(self, *_a):
        i = self.carousel.get_position()
        self.carousel.scroll_to(self.steps[max(int(i) - 1, 0)], True)

    def _on_skip(self, *_a):
        self.persona = "skipped"
        self.close()

    def _on_go(self, _btn, route):
        """One-tap routing by stable route id (orchestrator Q2): main-window
        methods / dialog classes, never Settings group titles."""
        mw = self.main_window
        self.close()
        try:
            if route == "messages":
                mw.show_dm_inbox()
            elif route == "followers":
                pub_key = getattr(mw, "pub_key", None)
                if pub_key:
                    mw.show_follows(pub_key)
            elif route == "backup-key":
                from ..dialogs import ExportKeyDialog

                ExportKeyDialog(mw).present()
            elif route == "find_people":
                # Packs page pushes its own first-fetch (WW-FYP-1): the
                # new user lands on packs already populating.
                mw.show_find_people()
        except Exception:
            pass

    def _persist_close(self, *_a):
        if self._closed:
            return
        self._closed = True
        welcome_set("welcome-stage", 2)
        welcome_set("welcome-persona", self.persona or "skipped")


class RevealWindow(Adw.Window):
    """'About your account' reveal (spec §4). Non-modal, once per install:
    any close path sets reveal-shown = true. 'Learn how it works' opens
    Settings (the window instance, not a group title — orchestrator Q2)."""

    def __init__(self, client, main_window):
        super().__init__()
        self.client = client
        self.main_window = main_window
        self._closed = False
        self.set_transient_for(main_window)
        self.set_title(WELCOME_STRINGS["reveal_title"])
        self.set_default_size(420, 360)
        # Same close-request contract as WelcomeWizard: 'Got it'/X persists
        # reveal-shown immediately, not only at app teardown.
        self.connect("close-request", self._persist_close)
        self.connect("destroy", self._persist_close)

        tb = Adw.ToolbarView()
        self.set_content(tb)
        tb.add_top_bar(Adw.HeaderBar())
        box, _content, footer = _page(
            WELCOME_STRINGS["reveal_title"], WELCOME_STRINGS["reveal_body"]
        )
        got = Gtk.Button(label=WELCOME_STRINGS["reveal_got_it"])
        got.add_css_class("suggested-action")
        got.connect("clicked", lambda *_a: self.close())
        footer.append(got)
        learn = Gtk.Button(label=WELCOME_STRINGS["reveal_learn"])
        learn.connect("clicked", self._on_learn)
        footer.append(learn)
        tb.set_content(box)

    def _on_learn(self, *_a):
        try:
            from ..dialogs import RelayPreferencesWindow

            win = RelayPreferencesWindow(self.client, self.main_window)
            win.present()
        except Exception:
            pass
        self.close()

    def _persist_close(self, *_a):
        if self._closed:
            return
        self._closed = True
        welcome_set("reveal-shown", True)

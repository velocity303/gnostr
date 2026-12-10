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
    rich = follows >= 2 and posts >= 1 and replies >= 1
    sparse = follows >= 5 and posts >= 1  # relay delivery is sparse
    return rich or sparse


# W4 feature table. `route` is a stable routing id resolved by the wizard
# against main-window methods / dialog classes (orchestrator Q2: never
# Settings group titles, which the vocab pass renames). `shipped` gates the
# row: unshipped features render as info rows, never dead links.
FEATURES = {
    "messages": {"label": "Messages", "route": "messages", "shipped": True},
    "follow-list": {"label": "Follow list", "route": "followers", "shipped": True},
    "backup-key": {
        "label": "Back up my recovery key",
        "route": "backup-key",
        "shipped": True,
    },
    "circles": {"label": "Circles", "route": None, "shipped": False},
    "auto-delete": {"label": "Auto-delete", "route": None, "shipped": False},
    "private-route": {"label": "Private routing", "route": None, "shipped": False},
}

# Persona routing table (spec §3.2 W4). Unknown/unselected persona behaves
# like "skipped".
PERSONA_FEATURES = {
    "family": ["messages", "follow-list", "circles"],
    "groups": ["circles", "follow-list", "messages"],
    "private": ["messages", "backup-key", "auto-delete", "private-route"],
    "skipped": ["messages", "backup-key"],
}

PERSONA_OPTIONS = [
    ("family", "Staying in touch with family"),
    ("groups", "Groups and communities I'm part of"),
    ("private", "Private messaging with people I trust"),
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
        "circles": False,
        "auto-delete": False,
        "private-route": tor_on,
    }


# ---------------------------------------------------------------------------
# Copy (spec §3.1/§3.2, verbatim). V4: no banned jargon token may appear in
# any string here — tests/test_welcome.py scans this dict + the row labels.
# ---------------------------------------------------------------------------

WELCOME_STRINGS = {
    "w0_title": "Who are you here for?",
    "w0_family": "Staying in touch with family",
    "w0_groups": "Groups and communities I'm part of",
    "w0_private": "Private messaging with people I trust",
    "w1_title": "What gnostr is, in one paragraph",
    "w1_body": (
        "gnostr is a messaging app where your account belongs to you — "
        "not to a company. Messages are scrambled so only you and the "
        "recipient can read them. There are no ads, and nobody is "
        "building a profile of you to sell."
    ),
    "w2_title": "Your recovery key is yours alone",
    "w2_body": (
        "When your account was created, your device generated a recovery "
        "key. If you ever lose this device, that key is the only way back "
        "into your account — not a phone call, not an email, not a "
        "support desk. It takes two minutes to back it up now."
    ),
    "w2_backup": "Back it up now",
    "w2_later": "Remind me later",
    "w3_title": "A few things you can do",
    "w3_body": (
        "Messages stay between you and the people you talk to. You "
        "choose who you follow, and what you share."
    ),
    "w3_next": "Next",
    "w4_title": "Recommended for you",
    "w4_not_shipped": "{label} — not shipped yet",
    "footer_skip": "Skip the welcome",
    "footer_continue": "Continue",
    "footer_start": "Start using gnostr",
    "reveal_title": "About your account",
    "reveal_body": (
        "You're using gnostr the way it's meant to work. Your handle and "
        "your posts live on servers anyone can run. Your contacts list "
        "is yours — nothing is locked inside gnostr. If this app "
        "disappeared tomorrow, you could take your key and your contacts "
        "to another app and keep talking to the same people. That's not "
        "a demo feature; it's how the whole thing is built."
    ),
    "reveal_got_it": "Got it",
    "reveal_learn": "Learn how it works",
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
    box.append(content)
    footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    footer.set_halign(Gtk.Align.CENTER)
    box.append(footer)
    return box, content, footer


class WelcomeWizard(Adw.Window):
    """5-step skippable wizard (spec §3.1). Presented only via the H2 hook
    (after the profile bootstrap dialog closes) or the Settings re-run row.
    Any close path — Skip, Start, window close, Esc — persists
    welcome-stage = 2 and the persona (unselected counts as skipped)."""

    def __init__(self, main_window):
        super().__init__()
        self.main_window = main_window
        self.persona = None
        self._closed = False
        self.set_transient_for(main_window)
        self.set_modal(True)
        self.set_title("Welcome")
        self.set_default_size(520, 640)
        self.connect("destroy", self._persist_close)

        tb = Adw.ToolbarView()
        self.set_content(tb)
        tb.add_top_bar(Adw.HeaderBar())
        self.carousel = Adw.Carousel()
        # Advance only through the footer buttons: swipe would let users
        # skip the persona step without seeing the rows.
        self.carousel.set_interactive(False)
        tb.set_content(self.carousel)

        self.steps = [
            self._step_intro(),
            self._step_what(),
            self._step_backup(),
            self._step_privacy(),
            self._step_actions(),
        ]
        for s in self.steps:
            self.carousel.append(s)

    # -- steps ---------------------------------------------------------------

    def _footer(self, footer, last=False):
        skip = Gtk.Button(label=WELCOME_STRINGS["footer_skip"])
        skip.connect("clicked", self._on_skip)
        footer.append(skip)
        if not last:
            nxt = Gtk.Button(label=WELCOME_STRINGS["footer_continue"])
            nxt.add_css_class("suggested-action")
            nxt.connect("clicked", self._on_next)
            footer.append(nxt)

    def _step_intro(self):
        box, content, footer = _page(WELCOME_STRINGS["w0_title"])
        group = None
        for key, label in PERSONA_OPTIONS:
            rb = Gtk.CheckButton(label=label)
            if group is None:
                group = rb
            else:
                rb.set_group(group)
            rb.connect("toggled", self._on_persona, key)
            content.append(rb)
        self._footer(footer)
        return box

    def _step_what(self):
        box, _content, footer = _page(
            WELCOME_STRINGS["w1_title"], WELCOME_STRINGS["w1_body"]
        )
        self._footer(footer)
        return box

    def _step_backup(self):
        box, content, footer = _page(
            WELCOME_STRINGS["w2_title"], WELCOME_STRINGS["w2_body"]
        )
        now = Gtk.Button(label=WELCOME_STRINGS["w2_backup"])
        now.add_css_class("suggested-action")
        now.connect("clicked", self._on_backup_now)
        content.append(now)
        later = Gtk.Button(label=WELCOME_STRINGS["w2_later"])
        later.connect("clicked", self._on_next)
        content.append(later)
        self._footer(footer)
        return box

    def _step_privacy(self):
        box, _content, footer = _page(
            WELCOME_STRINGS["w3_title"], WELCOME_STRINGS["w3_body"]
        )
        self._footer(footer)
        return box

    def _step_actions(self):
        box, content, footer = _page(WELCOME_STRINGS["w4_title"])
        routes = persona_routing(self.persona, persona_capabilities())
        for feat in routes:
            info = FEATURES[feat]
            row = Adw.ActionRow(title=info["label"])
            go = Gtk.Button(label="Go")
            go.add_css_class("flat")
            go.connect("clicked", self._on_go, info["route"])
            row.add_suffix(go)
            row.set_activatable(False)
            content.append(row)
        for feat in PERSONA_FEATURES.get(self.persona, PERSONA_FEATURES["skipped"]):
            if feat in routes:
                continue
            info = FEATURES[feat]
            row = Adw.ActionRow(
                title=WELCOME_STRINGS["w4_not_shipped"].format(label=info["label"])
            )
            row.set_activatable(False)
            content.append(row)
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

    def _on_skip(self, *_a):
        self.persona = "skipped"
        self.close()

    def _on_backup_now(self, *_a):
        self.close()
        try:
            from ..dialogs import ExportKeyDialog

            ExportKeyDialog(self.main_window).present()
        except Exception:
            pass

    def _on_go(self, _btn, route):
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
        except Exception:
            pass

    def _persist_close(self, *_a):
        if self._closed:
            return
        self._closed = True
        welcome_set("welcome-stage", 2)
        welcome_set("welcome-persona", self.persona or "skipped")


class RevealWindow(Adw.Window):
    """'About your account' reveal (spec §3.2). Non-modal, once per install:
    any close path sets reveal-shown = true. 'Learn how it works' opens
    Settings (the window instance, not a group title — orchestrator Q2)."""

    def __init__(self, client, main_window):
        super().__init__()
        self.client = client
        self.main_window = main_window
        self._closed = False
        self.set_transient_for(main_window)
        self.set_title(WELCOME_STRINGS["reveal_title"])
        self.set_default_size(480, 520)
        self.connect("destroy", self._persist_close)

        tb = Adw.ToolbarView()
        self.set_content(tb)
        tb.add_top_bar(Adw.HeaderBar())
        box, content, footer = _page(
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
        del content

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

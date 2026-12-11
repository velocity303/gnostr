"""Welcome Wizard + reveal moment (spec nipw-welcome-wizard-v1 §5.2).

Tier-1: pure decision cores (V1–V3), banned-token scan (V4), schema table,
exact copy strings, and the §5.2 assertion that WelcomeWizard is never
constructed when wizard_should_show is False (ast-extracted hooks, mock-gi).
"""

import ast
import json
import os
import types
import xml.etree.ElementTree as ET

import pytest

from gnostr.ui import welcome

HERE = os.path.dirname(os.path.abspath(__file__))
MAIN_PY = os.path.normpath(os.path.join(HERE, "..", "src", "gnostr", "main.py"))
ONBOARDING_PY = os.path.normpath(
    os.path.join(HERE, "..", "src", "gnostr", "ui", "onboarding.py")
)
GSCHEMA = os.path.normpath(
    os.path.join(HERE, "..", "data", "tech.livingonlinux.gnostr.gschema.xml")
)


# ---------------------------------------------------------------------------
# V1 — wizard_should_show truth table (spec §5.2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stage,created_this_launch,enabled,expected",
    [
        (0, True, True, True),  # {0,true,true} fresh create
        (0, False, True, False),  # {0,false,true} existing key never
        (1, False, True, False),  # {1,false,true} crash resume never auto
        (0, True, False, False),  # {0,true,false} kill switch
        (2, True, True, False),  # {2,true,true} already done
    ],
)
def test_v1_wizard_should_show(stage, created_this_launch, enabled, expected):
    assert welcome.wizard_should_show(stage, created_this_launch, enabled) is expected


# ---------------------------------------------------------------------------
# V2 — reveal_eligible truth table (spec §5.2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "session_count,follows,posts,replies,reveal_shown,expected",
    [
        (5, 2, 1, 1, False, True),  # the §3.12 moment
        (4, 2, 1, 1, False, False),  # session floor
        (5, 5, 1, 0, False, True),  # sparse-relay fallback
        (5, 2, 1, 0, False, False),  # no reply, thin graph
        (5, 5, 0, 0, False, False),  # no post
        (5, 2, 1, 1, True, False),  # once-only
    ],
)
def test_v2_reveal_eligible(
    session_count, follows, posts, replies, reveal_shown, expected
):
    assert (
        welcome.reveal_eligible(session_count, follows, posts, replies, reveal_shown)
        is expected
    )


# ---------------------------------------------------------------------------
# V3 — persona_routing filtered lists (spec §5.2)
# ---------------------------------------------------------------------------


def test_v3_persona_routing_private_filtered():
    caps = {
        "messages": True,
        "backup-key": True,
        "auto-delete": False,
        "private-route": False,
    }
    assert welcome.persona_routing("private", caps) == ["messages", "backup-key"]


def test_v3_persona_routing_family_circles_unshipped():
    caps = {"messages": True, "follow-list": True, "circles": False}
    assert welcome.persona_routing("family", caps) == ["messages", "follow-list"]


def test_v3_unknown_or_unselected_persona_behaves_like_skipped():
    caps = {"messages": True, "backup-key": True}
    assert welcome.persona_routing("skipped", caps) == ["messages", "backup-key"]
    assert welcome.persona_routing("", caps) == ["messages", "backup-key"]


def test_v3_groups_persona_full_order_when_available():
    caps = {
        "messages": True,
        "follow-list": True,
        "circles": True,
    }
    assert welcome.persona_routing("groups", caps) == [
        "circles",
        "follow-list",
        "messages",
    ]


# ---------------------------------------------------------------------------
# V4 — banned-token substring scan over every welcome/reveal string
# ---------------------------------------------------------------------------

BANNED = [
    "relay",
    "npub",
    "nsec",
    "ncryptsec",
    "zap",
    "sovereignty",
    "censorship",
    "decentraliz",
    "protocol",
    "bitcoin",
]


def test_v4_no_banned_tokens_in_welcome_copy():
    strings = list(welcome.WELCOME_STRINGS.values())
    strings += [f["label"] for f in welcome.FEATURES.values()]
    strings += [label for _key, label, _tip in welcome.PERSONA_OPTIONS]
    strings += [tip for _key, _label, tip in welcome.PERSONA_OPTIONS]
    offenders = [
        (text, token) for text in strings for token in BANNED if token in text.lower()
    ]
    assert offenders == []


# ---------------------------------------------------------------------------
# Exact copy (spec §3.1/§3.2 verbatim strings)
# ---------------------------------------------------------------------------


def test_exact_copy_strings():
    """Spec §3 W0–W4 / §4 copy, verbatim."""
    s = welcome.WELCOME_STRINGS
    assert s["w0_title"] == "Who are you here for?"
    assert s["w0_family"] == "Family & friends"
    assert s["w0_family_tip"] == "See what the people I know are up to."
    assert s["w0_groups"] == "Groups & clubs"
    assert s["w0_groups_tip"] == "Talk with a team, class, church, or club."
    assert s["w0_private"] == "Private & careful"
    assert s["w0_private_tip"] == "I post and message with privacy in mind."
    assert s["w1_title"] == "Your people"
    assert s["w1_body"] == (
        "Your handle is your address — share it and friends can find you. "
        "Your follow list is saved automatically as you follow people."
    )
    assert s["w1_circles"] == (
        "Circles are small group spaces — family, a club, a class. Coming soon."
    )
    assert s["w2_title"] == "Private by default"
    assert s["w2_body"] == (
        "Messages are scrambled so only you and the recipient can read them. "
        "Your recovery key is yours alone — this app can't reset it, which is "
        "why the written copy matters."
    )
    assert s["w3_title"] == "A calmer feed is coming"
    assert s["w3_body"] == (
        "Soon you'll be able to quiet posts from people outside your circle — "
        "a feed you control, with a reason shown for every quieted post. "
        "Nothing changes today."
    )
    assert s["w4_title"] == "Recommended for you"
    assert s["w4_closing"] == (
        "You can change everything later in Settings. These are just starting points."
    )
    assert s["footer_skip"] == "Skip the welcome"
    assert s["footer_continue"] == "Continue"
    assert s["footer_next"] == "Next"
    assert s["footer_start"] == "Start using gnostr"
    assert s["reveal_title"] == "About your account"
    assert s["reveal_body"] == (
        "Your handle and your posts live on servers anyone can run. "
        "If this app ever closes, your people come with you — "
        "nothing is locked inside gnostr."
    )
    assert s["reveal_got_it"] == "Got it"
    assert s["reveal_learn"] == "Learn how it works"
    assert s["settings_rerun"] == "Re-run welcome"


def test_wizard_windows_are_non_modal():
    """§2.3 hard rule: no modal blocking — the feed keeps loading behind the
    wizard/reveal. Source-level guard: set_modal(True) may not appear."""
    src = open(
        os.path.join(
            os.path.dirname(welcome.__file__) or ".",
            "welcome.py",
        ),
        encoding="utf-8",
    ).read()
    assert "set_modal(True)" not in src


# ---------------------------------------------------------------------------
# GSettings table (spec §2.1) — schema file AND module table agree
# ---------------------------------------------------------------------------

_EXPECTED_KEYS = {
    "welcome-stage": ("i", "0"),
    "welcome-persona": ("s", "''"),
    "welcome-wizard-enabled": ("b", "true"),
    "session-count": ("i", "0"),
    "session-account": ("s", "''"),
    "reveal-shown": ("b", "false"),
}


def _schema_keys():
    root = ET.parse(GSCHEMA).getroot()
    return {
        k.get("name"): k for schema in root.iter("schema") for k in schema.iter("key")
    }


def test_gschema_has_welcome_keys_with_defaults():
    keys = _schema_keys()
    for name, (vtype, default) in _EXPECTED_KEYS.items():
        assert name in keys, f"missing GSettings key {name}"
        assert keys[name].get("type") == vtype
        assert keys[name].find("default").text == default


def test_module_key_table_matches_schema():
    keys = _schema_keys()
    assert set(welcome._WELCOME_KEYS) == set(_EXPECTED_KEYS)
    for name, (vtype, _default) in welcome._WELCOME_KEYS.items():
        assert keys[name].get("type") == vtype


def test_missing_schema_treats_wizard_as_disabled(monkeypatch):
    # §2.3: schema missing -> kill switch reads False (wizard disabled),
    # never a crash.
    monkeypatch.setattr(welcome, "_settings", lambda: None)
    assert welcome.welcome_get("welcome-wizard-enabled") is False
    assert welcome.welcome_get("welcome-stage") == 0
    assert welcome.welcome_get("welcome-persona") == ""
    assert welcome.welcome_set("welcome-stage", 2) is False


# ---------------------------------------------------------------------------
# §5.2 — WelcomeWizard is never constructed when wizard_should_show is False
# (ast-extract the MainWindow hooks; mock-gi cannot import main.py's class)
# ---------------------------------------------------------------------------


def _bind(method_name, fake):
    """Bind MainWindow.<method> from real source into a fake instance."""
    tree = ast.parse(open(MAIN_PY, encoding="utf-8").read())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MainWindow"
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    # PyGObject's Gtk.Window.list_toplevels() returns a plain Python list
    empty_tops = []
    ns = {
        "__name__": "gnostr.main",
        "__package__": "gnostr",
        "Gtk": types.SimpleNamespace(
            Window=types.SimpleNamespace(list_toplevels=lambda: empty_tops)
        ),
        # idle_add runs the callback inline and returns a truthy source id
        # exactly like real GLib, so close-request veto bugs are testable
        "GLib": types.SimpleNamespace(idle_add=lambda f: (f(), 1)[1]),
    }
    exec(compile(ast.Module(body=[fn], type_ignores=[]), MAIN_PY, "exec"), ns)
    return types.MethodType(ns[method_name], fake)


def _fake_window():
    fake = types.SimpleNamespace()
    for name in ("arm_welcome", "_find_profile_dialog", "_welcome_present"):
        setattr(fake, name, _bind(name, fake))
    return fake


def _stub_wizard(monkeypatch, log):
    class Stub:
        def __init__(self, *a, **k):
            log.append(self)

        def present(self):
            pass

    monkeypatch.setattr(welcome, "WelcomeWizard", Stub)
    return log


def test_kill_switch_off_no_wizard_but_stage_bookkeeping_runs(monkeypatch):
    sets = []
    monkeypatch.setattr(
        welcome,
        "welcome_get",
        lambda k: {"welcome-stage": 0, "welcome-wizard-enabled": False}[k],
    )
    monkeypatch.setattr(
        welcome, "welcome_set", lambda k, v: sets.append((k, v)) or True
    )
    constructed = _stub_wizard(monkeypatch, [])
    fake = _fake_window()
    fake.arm_welcome()
    assert fake.created_this_launch is True
    assert ("welcome-stage", 1) in sets  # H1 bookkeeping runs (§2.3)
    assert fake._welcome_pending is False
    # V1 row 5: kill switch -> nothing constructed
    fake._welcome_present()
    assert constructed == []


def test_existing_key_never_constructs_wizard(monkeypatch):
    # created_this_launch is only ever set by H1; the H2 predicate is
    # evaluated with created=False for every non-create login. The pure
    # core guarantees False; the wiring must not construct the window.
    monkeypatch.setattr(
        welcome,
        "welcome_get",
        lambda k: {"welcome-stage": 0, "welcome-wizard-enabled": True}[k],
    )
    monkeypatch.setattr(welcome, "welcome_set", lambda k, v: True)
    constructed = _stub_wizard(monkeypatch, [])
    fake = _fake_window()
    fake._welcome_pending = welcome.wizard_should_show(0, False, True)
    fake._welcome_present()
    assert constructed == []


def test_crash_resume_stage1_never_reconstructs(monkeypatch):
    monkeypatch.setattr(
        welcome,
        "welcome_get",
        lambda k: {"welcome-stage": 1, "welcome-wizard-enabled": True}[k],
    )
    monkeypatch.setattr(welcome, "welcome_set", lambda k, v: True)
    constructed = _stub_wizard(monkeypatch, [])
    fake = _fake_window()
    fake.arm_welcome()
    assert fake._welcome_pending is False  # V1 row 2: crash resume never auto
    assert constructed == []


def test_fresh_create_constructs_wizard_exactly_once(monkeypatch):
    monkeypatch.setattr(
        welcome,
        "welcome_get",
        lambda k: {"welcome-stage": 0, "welcome-wizard-enabled": True}[k],
    )
    monkeypatch.setattr(welcome, "welcome_set", lambda k, v: True)
    constructed = _stub_wizard(monkeypatch, [])
    fake = _fake_window()
    fake.arm_welcome()
    assert len(constructed) == 1
    fake._welcome_present()  # late/duplicate close must not re-open
    assert len(constructed) == 1


def test_h2_presents_on_profile_dialog_close_request(monkeypatch):
    # EditProfileDialog is an Adw.Window: its Save button calls close(),
    # which HIDES it — close-request fires, destroy NEVER does. A
    # destroy-only connect meant the wizard never presented in production
    # (device evidence phase A caught this). Both signals must be connected,
    # presentation must not happen while the dialog is still open, and the
    # pending flag must make the second signal a no-op.
    monkeypatch.setattr(
        welcome,
        "welcome_get",
        lambda k: {"welcome-stage": 0, "welcome-wizard-enabled": True}[k],
    )
    monkeypatch.setattr(welcome, "welcome_set", lambda k, v: True)
    constructed = _stub_wizard(monkeypatch, [])
    fake = _fake_window()
    handlers = {}

    class RecDialog:
        def connect(self, signal, handler):
            handlers[signal] = handler

    fake._find_profile_dialog = lambda: RecDialog()
    fake.arm_welcome()
    assert constructed == []  # deferred: dialog still open
    assert "close-request" in handlers
    assert "destroy" in handlers
    # a truthy close-request return would VETO the dialog close
    assert not handlers["close-request"](RecDialog())
    handlers["close-request"](RecDialog())  # the real Save/X path
    assert len(constructed) == 1
    handlers["destroy"](RecDialog())  # teardown later must not re-open
    assert len(constructed) == 1


# ---------------------------------------------------------------------------
# H4 — reveal wiring: RevealWindow only when V2-eligible
# ---------------------------------------------------------------------------


def _bind_reveal(fake):
    tree = ast.parse(open(MAIN_PY, encoding="utf-8").read())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MainWindow"
    )
    fn = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "_evaluate_reveal"
    )
    ns = {"__name__": "gnostr.main", "__package__": "gnostr"}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), MAIN_PY, "exec"), ns)
    fake._evaluate_reveal = types.MethodType(ns["_evaluate_reveal"], fake)
    return fake


class _FakeDb:
    def __init__(self, follows, posts, replies):
        self._f, self._p, self._r = follows, posts, replies

    def get_following_list(self, _pk):
        return ["x"] * self._f

    def count_own_posts(self, _pk):
        return self._p

    def count_replies_to_mine(self, _pk):
        return self._r


def _reveal_stub(monkeypatch, log):
    class Stub:
        def __init__(self, *a, **k):
            log.append(self)

        def present(self):
            pass

    monkeypatch.setattr(welcome, "RevealWindow", Stub)


def test_reveal_not_constructed_when_ineligible(monkeypatch):
    monkeypatch.setattr(
        welcome,
        "welcome_get",
        lambda k: {"reveal-shown": False, "session-count": 4}[k],
    )
    log = []
    _reveal_stub(monkeypatch, log)
    fake = types.SimpleNamespace(db=_FakeDb(10, 5, 5), pub_key="me", client=object())
    _bind_reveal(fake)
    assert fake._evaluate_reveal() is False
    assert log == []


def test_reveal_not_constructed_when_already_shown(monkeypatch):
    monkeypatch.setattr(
        welcome,
        "welcome_get",
        lambda k: {"reveal-shown": True, "session-count": 9}[k],
    )
    log = []
    _reveal_stub(monkeypatch, log)
    fake = types.SimpleNamespace(db=_FakeDb(5, 1, 1), pub_key="me", client=object())
    _bind_reveal(fake)
    fake._evaluate_reveal()
    assert log == []


def test_reveal_constructed_when_eligible(monkeypatch):
    monkeypatch.setattr(
        welcome,
        "welcome_get",
        lambda k: {"reveal-shown": False, "session-count": 5}[k],
    )
    log = []
    _reveal_stub(monkeypatch, log)
    fake = types.SimpleNamespace(db=_FakeDb(2, 1, 1), pub_key="me", client=object())
    _bind_reveal(fake)
    fake._evaluate_reveal()
    assert len(log) == 1


# ---------------------------------------------------------------------------
# H1 wiring: onboarding.py carries exactly the single appended hook line
# ---------------------------------------------------------------------------


def test_onboarding_single_hook_line():
    src = open(ONBOARDING_PY, encoding="utf-8").read()
    assert src.count("arm_welcome") == 1
    assert 'getattr(self.main_window, "arm_welcome", lambda: None)()' in src


# ---------------------------------------------------------------------------
# DB counters (spec §3.2 H4: client-side, events/following tables)
# ---------------------------------------------------------------------------


@pytest.fixture
def db(tmp_path, monkeypatch):
    from gi.repository import GLib

    monkeypatch.setattr(
        GLib, "get_user_data_dir", lambda: str(tmp_path / "data"), raising=False
    )
    from gnostr.database import Database

    return Database()


def _event(db, eid, pubkey, kind, tags):
    db.conn.execute(
        "INSERT INTO events (id, pubkey, created_at, kind, content, tags, sig) "
        "VALUES (?,?,?,?,?,?,?)",
        (eid, pubkey, 100, kind, "hi", json.dumps(tags), "s" * 64),
    )
    db.conn.commit()


def test_count_own_posts(db):
    _event(db, "a" * 64, "me", 1, [])
    _event(db, "b" * 64, "me", 1, [])
    _event(db, "c" * 64, "me", 0, [])
    _event(db, "d" * 64, "other", 1, [])
    assert db.count_own_posts("me") == 2


def test_count_replies_to_mine_root_tolerant(db):
    mine = "a" * 64
    _event(db, mine, "me", 1, [])
    # direct reply (e-tag first)
    _event(db, "r" * 64, "other", 1, [["e", mine]])
    # root-tolerant: e-tag anywhere, other tags around it
    _event(db, "s" * 64, "other", 1, [["p", "x"], ["e", mine]])
    # not a reply to me
    _event(db, "t" * 64, "other", 1, [["e", "f" * 64]])
    # p-tag that merely mentions my id must not count without the e-pair
    _event(db, "u" * 64, "other", 1, [["p", mine]])
    # my own reply to my own post does not count (pubkey != me)
    _event(db, "v" * 64, "me", 1, [["e", mine]])
    assert db.count_replies_to_mine("me") == 2


def test_counters_empty_store(db):
    assert db.count_own_posts("me") == 0
    assert db.count_replies_to_mine("me") == 0


# ---------------------------------------------------------------------------
# Close-path persistence (spec §2.1/§4): Adw.Window.close() HIDES the window
# (no destroy), so a destroy-only persist never runs mid-session — device
# evidence showed stage stuck at 1 after Go. Both windows must also connect
# close-request, and _persist_close must write stage=2 + persona idempotently.
# ---------------------------------------------------------------------------

WELCOME_PY = os.path.normpath(
    os.path.join(HERE, "..", "src", "gnostr", "ui", "welcome.py")
)


def _class_def(path, cls_name):
    tree = ast.parse(open(path, encoding="utf-8").read())
    return next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls_name
    )


def test_both_windows_connect_close_request():
    for cls_name in ("WelcomeWizard", "RevealWindow"):
        cls = _class_def(WELCOME_PY, cls_name)
        signals = [
            c.args[0].value
            for c in ast.walk(cls)
            if isinstance(c, ast.Call)
            and isinstance(c.func, ast.Attribute)
            and c.func.attr == "connect"
            and isinstance(c.func.value, ast.Name)
            and c.func.value.id == "self"
            and c.args
            and isinstance(c.args[0], ast.Constant)
            and isinstance(c.args[0].value, str)
        ]
        assert "close-request" in signals, f"{cls_name} must persist on close"
        assert "destroy" in signals, f"{cls_name} must persist on destroy"


def test_find_profile_dialog_iterates_plain_list():
    # PyGObject list_toplevels() returns a Python list; get_n_items() raised
    # AttributeError (swallowed by except) so H2 never deferred to the
    # profile dialog's close. Guard: no get_n_items inside _find_profile_dialog.
    cls = _class_def(MAIN_PY, "MainWindow")
    fn = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "_find_profile_dialog"
    )
    attrs = [n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute)]
    assert "get_n_items" not in attrs
    assert "get_item" not in attrs


def test_wizard_persist_close_writes_stage_and_persona(monkeypatch):
    writes = []
    monkeypatch.setattr(
        welcome, "welcome_set", lambda k, v: writes.append((k, v)) or True
    )
    fn = next(
        n
        for n in _class_def(WELCOME_PY, "WelcomeWizard").body
        if isinstance(n, ast.FunctionDef) and n.name == "_persist_close"
    )
    ns = {"welcome_set": welcome.welcome_set}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), WELCOME_PY, "exec"), ns)
    fake = types.SimpleNamespace(_closed=False, persona=None)
    ns["_persist_close"](fake)
    assert ("welcome-stage", 2) in writes
    assert ("welcome-persona", "skipped") in writes
    # idempotent: the second close path (destroy after close-request) no-ops
    writes.clear()
    ns["_persist_close"](fake)
    assert writes == []


def test_reveal_persist_close_sets_flag(monkeypatch):
    writes = []
    monkeypatch.setattr(
        welcome, "welcome_set", lambda k, v: writes.append((k, v)) or True
    )
    fn = next(
        n
        for n in _class_def(WELCOME_PY, "RevealWindow").body
        if isinstance(n, ast.FunctionDef) and n.name == "_persist_close"
    )
    ns = {"welcome_set": welcome.welcome_set}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), WELCOME_PY, "exec"), ns)
    fake = types.SimpleNamespace(_closed=False)
    ns["_persist_close"](fake)
    assert ("reveal-shown", True) in writes

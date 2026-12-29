"""KWV1-UI (keyword-filter-v1 §6.2/§8/§9 + curator-key-ops-v1 §1): first-run
auto-enable round-trip, reveal-toggle query semantics (FILTER-ICON: sidebar
icon, was a feed status-bar chip), and the B4 cap refusal.

The wizard mute page was REMOVED by curator-key-ops-v1 §1 — first-run
defaults are applied silently by keyword_presets.apply_first_run_defaults.
All preset fixtures here are SYNTHETIC (fake words only; §7 forbids real
profanity in tests).

Tier-1 (mock gi): widget-class methods are ast-extracted and bound to
fake selves (house pattern, cf. tests/test_onboarding_wizard.py).
"""

import ast
import hashlib
import json
import pathlib
import types
from unittest.mock import MagicMock, Mock

import pytest

from gnostr import keyword_presets as kp
from gnostr import shield_settings
from gnostr.database import Database

SRC = pathlib.Path(__file__).resolve().parent.parent / "src" / "gnostr"


def _class_method(path, cls, name, package="gnostr"):
    """ast-extract a real method from source (mock gi turns GTK-base
    classes into Mocks, so the class body never runs). `package` must be
    the module's own package so relative imports inside the body
    resolve (ui/onboarding.py methods live in 'gnostr.ui')."""
    tree = ast.parse(path.read_text())
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == cls:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == name:
                    item.decorator_list = []
                    ns = {"__package__": package}
                    exec(
                        compile(
                            ast.Module(body=[item], type_ignores=[]),
                            str(path),
                            "exec",
                        ),
                        ns,
                    )
                    return ns[name]
    raise KeyError(f"{cls}.{name} not found in {path}")


@pytest.fixture
def db(tmp_path, monkeypatch):
    class _GLib:
        @staticmethod
        def get_user_data_dir():
            return str(tmp_path)

    monkeypatch.setattr("gnostr.database.GLib", _GLib)
    return Database()


@pytest.fixture
def shield_store(monkeypatch):
    """Dict-backed stand-in for the gsettings layer (conftest's Gio mock
    cannot round-trip booleans)."""
    store = {}
    monkeypatch.setattr(
        shield_settings,
        "shield_get",
        lambda k: store.get(k, shield_settings._DEFAULTS.get(k)),
    )

    def _set(key, value):
        store[key] = bool(value)
        return True

    monkeypatch.setattr(shield_settings, "shield_set", _set)
    return store


def _write_fake_presets(tmp_path, monkeypatch, n=2):
    """Synthetic preset tree (fake words only) via GNOSTR_WORDLISTS_DIR."""
    words = {
        "slurs-v1": [f"fakebadword{i:03d}" for i in range(n)],
        "sexual-content-v1": [f"naughtyfake{i:03d}" for i in range(n)],
        "shock-content-v1": [f"shockfakegibberish{i:03d}" for i in range(n)],
    }
    manifest = []
    for slug, ws in words.items():
        payload = json.dumps(sorted(ws)).encode()
        (tmp_path / f"{slug}.json").write_bytes(payload)
        manifest.append(
            {
                "slug": slug,
                "title": slug.replace("-", " ").title(),
                "plain_language_desc": "Synthetic test list.",
                "curator_pubkey_hex": "0" * 64,
                "d": slug,
                "words_file": f"{slug}.json",
                "words_sha256": hashlib.sha256(payload).hexdigest(),
            }
        )
    (tmp_path / "presets.json").write_text(json.dumps(manifest))
    monkeypatch.setenv("GNOSTR_WORDLISTS_DIR", str(tmp_path))
    return words


# ---------------------------------------------------------------------------
# 1. First-run auto-enable (curator-key-ops-v1 §1)
# ---------------------------------------------------------------------------


def test_first_run_enables_defaults_once(db, shield_store, tmp_path, monkeypatch):
    _write_fake_presets(tmp_path, monkeypatch)
    enabled = kp.apply_first_run_defaults(db)
    assert enabled == ["slurs-v1", "sexual-content-v1"]
    presets = {p["d"]: p for p in kp.load_presets()}
    assert kp.preset_enabled(db, presets["slurs-v1"]) is True
    assert kp.preset_enabled(db, presets["sexual-content-v1"]) is True
    # shock stays OFF
    assert kp.preset_enabled(db, presets["shock-content-v1"]) is False
    assert shield_store.get("mute-wizard-seen") is True
    assert shield_store.get("community-shield") is True


def test_first_run_idempotent_never_reenables(db, shield_store, tmp_path, monkeypatch):
    _write_fake_presets(tmp_path, monkeypatch)
    assert kp.apply_first_run_defaults(db)
    presets = {p["d"]: p for p in kp.load_presets()}
    # user disables both
    assert kp.disable_preset(db, presets["slurs-v1"]) is True
    assert kp.disable_preset(db, presets["sexual-content-v1"]) is True
    # a later login must NOT re-enable (flag set)
    assert kp.apply_first_run_defaults(db) == []
    assert kp.preset_enabled(db, presets["slurs-v1"]) is False
    assert kp.preset_enabled(db, presets["sexual-content-v1"]) is False


def test_first_run_without_presets_leaves_flag(db, shield_store, tmp_path, monkeypatch):
    """Fresh clone without generated lists: nothing to enable, flag stays
    unset so a later `make wordlists` install still gets the defaults."""
    monkeypatch.setenv("GNOSTR_WORDLISTS_DIR", str(tmp_path / "nonexistent"))
    assert kp.apply_first_run_defaults(db) == []
    assert "mute-wizard-seen" not in shield_store


def test_wizard_has_no_mute_page():
    """curator-key-ops-v1 §1: the filter step is gone from the wizard."""
    src = (SRC / "ui/onboarding.py").read_text()
    for gone in ("_build_mute", "_goto_mute", "_skip_mute", "_apply_mute_choices"):
        assert gone not in src, f"{gone} must be removed from onboarding.py"


# ---------------------------------------------------------------------------
# 2. B4 cap refusal (own words ∪ enabled presets <= 2000)
# ---------------------------------------------------------------------------


def test_b4_cap_refusal_at_enable(db, monkeypatch, shield_store, tmp_path):
    _write_fake_presets(tmp_path, monkeypatch, n=30)
    monkeypatch.setattr(kp, "WORD_CAP_B4", 50)
    state = db.get_mute_state()
    state["word"] = [f"longword{i:02d}" for i in range(40)]
    db.set_mute_state(state)
    presets = kp.load_presets()
    ok, notice = kp.enable_preset(db, presets[0])
    assert ok is False
    assert "budget" in notice.lower()
    assert kp.preset_enabled(db, presets[0]) is False
    assert db.get_subscribed_mute_sets() == []

    # with room, the same enable succeeds
    monkeypatch.setattr(kp, "WORD_CAP_B4", 200)
    ok, notice = kp.enable_preset(db, presets[0])
    assert ok is True and notice == ""
    assert kp.preset_enabled(db, presets[0]) is True


def test_settings_preset_toggle_refusal_flips_row_back(
    db, monkeypatch, shield_store, tmp_path
):
    _write_fake_presets(tmp_path, monkeypatch, n=30)
    monkeypatch.setattr(kp, "WORD_CAP_B4", 10)
    state = db.get_mute_state()
    state["word"] = [f"longword{i:02d}" for i in range(5)]
    db.set_mute_state(state)
    preset = kp.load_presets()[0]
    row = MagicMock()
    row.get_active.return_value = True
    notices = []
    fake = types.SimpleNamespace(
        client=MagicMock(db=db),
        _cf_guard=False,
        _cf_show_notice=lambda t: notices.append(t),
        _cf_update_meter=lambda: None,
    )
    _class_method(
        SRC / "dialogs.py", "RelayPreferencesWindow", "_on_cf_preset_toggled"
    )(fake, row, None, preset)
    row.set_active.assert_called_with(False)
    assert notices and "budget" in notices[-1].lower()
    assert kp.preset_enabled(db, preset) is False


# ---------------------------------------------------------------------------
# 3. Reveal chip: query semantics (word hits revealable, p/e/t never)
# ---------------------------------------------------------------------------


def _seed_events(db):
    rows = [
        # id, mute_flag, mute_reason, machine_note
        ("id-word", 1, "own:word", 0),
        ("id-pubkey", 1, "own:pubkey", 0),
        ("id-hashtag", 1, "set:hashtag", 0),
        ("id-event", 1, "own:event", 0),
        ("id-machine", 1, "own:word", 1),
        ("id-clean", 0, "", 0),
    ]
    for i, (eid, flag, reason, machine) in enumerate(rows):
        db.conn.execute(
            "INSERT INTO events (id, pubkey, created_at, kind, content, tags,"
            " mute_flag, mute_reason, mute_ver, machine_note)"
            " VALUES (?, ?, ?, 1, ?, '[]', ?, ?, 7, ?)",
            (eid, f"pk{i}", 1000 + i, f"post {eid}", flag, reason, machine),
        )
    db.conn.commit()


def test_count_word_muted_recent_only_word_posts(db):
    _seed_events(db)
    assert db.count_word_muted_recent() == 1
    # scoped variants: single-author scope finds the word row (pk0)
    assert db.count_word_muted_recent(pubkey="pk0") == 1
    assert db.count_word_muted_recent(pubkey="pk1") == 0


def test_mute_sql_tri_state():
    from gnostr import database as dbmod

    assert dbmod._mute_sql(True) == "AND COALESCE(e.mute_flag, 0) = 0 "
    assert dbmod._mute_sql(False) == ""
    rev = dbmod._mute_sql("reveal-word")
    assert "LIKE '%:word'" in rev and "mute_flag" in rev


def test_feed_query_reveal_word_shows_word_rows_only(db):
    """The reveal-word clause keeps word hits and hard-excludes every
    other mute hit (p/e/t) — exactly what the feed queries splice in."""
    _seed_events(db)
    from gnostr import database as dbmod

    def ids(mode):
        cur = db.conn.execute(
            "SELECT e.id FROM events e WHERE 1=1 " + dbmod._mute_sql(mode)
        )
        return {r[0] for r in cur.fetchall()}

    hard = ids(True)
    reveal = ids("reveal-word")
    off = ids(False)
    assert hard == {"id-clean"}
    assert reveal == {"id-clean", "id-word", "id-machine"}
    assert "id-pubkey" not in reveal and "id-hashtag" not in reveal
    assert "id-event" not in reveal
    assert off == {
        "id-word",
        "id-pubkey",
        "id-hashtag",
        "id-event",
        "id-machine",
        "id-clean",
    }


def _filter_self():
    return types.SimpleNamespace(
        db=types.SimpleNamespace(
            get_mute_state=lambda: {
                "p": {"pk1"},
                "word": {"bad"},
                "t": set(),
                "e": set(),
            },
            get_mute_version=lambda: 7,
        ),
        _shield_active_sets=lambda: None,
    )


def test_shield_filter_reveal_relaxes_word_only(monkeypatch):
    word_row = {"id": "a", "mute_ver": 7, "mute_flag": 1, "mute_reason": "own:word"}
    p_row = {"id": "b", "mute_ver": 7, "mute_flag": 1, "mute_reason": "own:pubkey"}
    clean = {"id": "c", "mute_ver": 7, "mute_flag": 0, "mute_reason": ""}

    monkeypatch.setattr(shield_settings, "get_word_reveal", lambda: False)
    filt = _class_method(SRC / "main.py", "MainWindow", "shield_feed_filter")(
        _filter_self()
    )
    assert filt(word_row) is True
    assert filt(p_row) is True
    assert filt(clean) is False

    monkeypatch.setattr(shield_settings, "get_word_reveal", lambda: True)
    filt = _class_method(SRC / "main.py", "MainWindow", "shield_feed_filter")(
        _filter_self()
    )
    assert filt(word_row) is False  # revealed
    assert filt(p_row) is True  # p/e/t stay hard-excluded


# ---------------------------------------------------------------------------
# 4. Filter toggle icon (FILTER-ICON: replaced the status-bar chip)
# ---------------------------------------------------------------------------

_reveal_scope = _class_method(
    SRC / "ui/feed_view.py",
    "FeedView",
    "_reveal_scope_kwargs",
    package="gnostr.ui",
)


def test_feed_header_has_no_filter_chip():
    """FILTER-ICON: the KWV1-UI reveal chip is GONE from the feed status
    bar (mobile crowding). The affordance lives in the sidebar network
    status area instead."""
    text = (SRC / "ui" / "feed_view.py").read_text()
    assert "_filter_chip" not in text
    assert "posts hidden by your word filters" not in text


def test_sidebar_filter_toggle_in_status_row():
    """The toggle icon is built into the sidebar footer status row (the
    network status area), with a Librem 5-sized touch target."""
    text = (SRC / "ui" / "sidebar.py").read_text()
    assert "self.filter_button = Gtk.Button(" in text
    assert "self.status_row.append(self.filter_button)" in text
    assert "self.filter_button.set_size_request(44, 44)" in text
    # both states use runtime-verified glyphs (tests/runtime-icons-51.txt)
    assert "view-conceal-symbolic" in text
    assert "view-reveal-symbolic" in text


def _toggle_fake(count=3, reveal=False, feed="global", with_sidebar=True):
    pushes = []
    sidebar = types.SimpleNamespace(
        update_filter_toggle=lambda c, r: pushes.append((c, r))
    )
    calls = []
    mw = types.SimpleNamespace(
        db=types.SimpleNamespace(
            count_word_muted_recent=lambda **kw: calls.append(kw) or count
        ),
        pub_key="pkself",
        active_feed_type=feed,
        sidebar=sidebar if with_sidebar else None,
    )
    fake = types.SimpleNamespace(main_window=mw)
    fake._reveal_scope_kwargs = lambda: _reveal_scope(fake)
    return fake, pushes, calls


def test_update_filter_toggle_pushes_count(monkeypatch):
    monkeypatch.setattr(shield_settings, "shield_get", lambda k: True)
    monkeypatch.setattr(shield_settings, "get_word_reveal", lambda: False)
    fake, pushes, calls = _toggle_fake()
    _class_method(
        SRC / "ui/feed_view.py",
        "FeedView",
        "update_filter_toggle",
        package="gnostr.ui",
    )(fake)
    assert pushes == [(3, False)]
    assert calls == [{}]  # global scope: no kwargs


def test_update_filter_toggle_reveal_flag_pushed(monkeypatch):
    monkeypatch.setattr(shield_settings, "shield_get", lambda k: True)
    monkeypatch.setattr(shield_settings, "get_word_reveal", lambda: True)
    fake, pushes, _ = _toggle_fake()
    _class_method(
        SRC / "ui/feed_view.py",
        "FeedView",
        "update_filter_toggle",
        package="gnostr.ui",
    )(fake)
    assert pushes == [(3, True)]


def test_update_filter_toggle_hidden_paths(monkeypatch):
    monkeypatch.setattr(shield_settings, "shield_get", lambda k: True)
    monkeypatch.setattr(shield_settings, "get_word_reveal", lambda: False)
    # zero count -> push (0, False) so the icon hides
    fake, pushes, _ = _toggle_fake(count=0)
    _class_method(
        SRC / "ui/feed_view.py",
        "FeedView",
        "update_filter_toggle",
        package="gnostr.ui",
    )(fake)
    assert pushes == [(0, False)]
    # mute filter off -> nothing is hidden
    monkeypatch.setattr(shield_settings, "shield_get", lambda k: False)
    fake, pushes, _ = _toggle_fake()
    _class_method(
        SRC / "ui/feed_view.py",
        "FeedView",
        "update_filter_toggle",
        package="gnostr.ui",
    )(fake)
    assert pushes == [(0, False)]
    # unsupported feed scope -> hidden
    monkeypatch.setattr(shield_settings, "shield_get", lambda k: True)
    fake, pushes, _ = _toggle_fake(feed="pulse")
    _class_method(
        SRC / "ui/feed_view.py",
        "FeedView",
        "update_filter_toggle",
        package="gnostr.ui",
    )(fake)
    assert pushes == [(0, False)]


def test_update_filter_toggle_scopes_to_feed_kind(monkeypatch):
    monkeypatch.setattr(shield_settings, "shield_get", lambda k: True)
    monkeypatch.setattr(shield_settings, "get_word_reveal", lambda: False)
    fake, _pushes, calls = _toggle_fake(feed="following")
    _class_method(
        SRC / "ui/feed_view.py",
        "FeedView",
        "update_filter_toggle",
        package="gnostr.ui",
    )(fake)
    assert calls == [{"owner_pubkey": "pkself"}]


def test_update_filter_toggle_no_sidebar_is_inert():
    """Duck-typed FakeWindow harnesses without a sidebar must not crash
    (house getattr-guard rule)."""
    fake, pushes, calls = _toggle_fake(with_sidebar=False)
    _class_method(
        SRC / "ui/feed_view.py",
        "FeedView",
        "update_filter_toggle",
        package="gnostr.ui",
    )(fake)
    assert pushes == [] and calls == []  # count never even queried


def _sidebar_toggle_fake():
    return types.SimpleNamespace(main_window=None, filter_button=MagicMock())


def test_filter_toggle_icon_hidden_when_zero():
    fake = _sidebar_toggle_fake()
    _class_method(
        SRC / "ui/sidebar.py",
        "Sidebar",
        "update_filter_toggle",
        package="gnostr.ui",
    )(fake, 0, False)
    fake.filter_button.set_visible.assert_called_once_with(False)


def test_filter_toggle_icon_muted_state():
    fake = _sidebar_toggle_fake()
    _class_method(
        SRC / "ui/sidebar.py",
        "Sidebar",
        "update_filter_toggle",
        package="gnostr.ui",
    )(fake, 3, False)
    fake.filter_button.set_icon_name.assert_called_once_with("view-conceal-symbolic")
    fake.filter_button.set_tooltip_text.assert_called_once_with(
        "3 posts filtered — tap to show them"
    )
    fake.filter_button.set_visible.assert_called_with(True)


def test_filter_toggle_icon_revealed_state():
    fake = _sidebar_toggle_fake()
    _class_method(
        SRC / "ui/sidebar.py",
        "Sidebar",
        "update_filter_toggle",
        package="gnostr.ui",
    )(fake, 3, True)
    fake.filter_button.set_icon_name.assert_called_once_with("view-reveal-symbolic")
    fake.filter_button.set_tooltip_text.assert_called_once_with(
        "Showing filtered posts — tap to hide"
    )


def test_filter_toggle_click_flips_and_rebinds(monkeypatch):
    calls = []
    monkeypatch.setattr(shield_settings, "get_word_reveal", lambda: False)
    monkeypatch.setattr(shield_settings, "set_word_reveal", lambda v: calls.append(v))
    fake = types.SimpleNamespace(
        main_window=types.SimpleNamespace(
            on_word_reveal_toggle=lambda: calls.append("rebind")
        )
    )
    _class_method(
        SRC / "ui/sidebar.py",
        "Sidebar",
        "on_filter_toggle_clicked",
        package="gnostr.ui",
    )(fake, None)
    assert calls == [True, "rebind"]


def test_filter_toggle_click_without_handler_is_inert(monkeypatch):
    """FakeWindow harnesses without the rebind handler must not crash."""
    calls = []
    monkeypatch.setattr(shield_settings, "get_word_reveal", lambda: True)
    monkeypatch.setattr(shield_settings, "set_word_reveal", lambda v: calls.append(v))
    fake = types.SimpleNamespace(main_window=types.SimpleNamespace())
    _class_method(
        SRC / "ui/sidebar.py",
        "Sidebar",
        "on_filter_toggle_clicked",
        package="gnostr.ui",
    )(fake, None)
    assert calls == [False]


def test_word_reveal_toggle_rebinds_active_feed():
    switched = []
    fake = types.SimpleNamespace(
        active_feed_type="global", switch_feed=lambda f: switched.append(f)
    )
    _class_method(SRC / "main.py", "MainWindow", "on_word_reveal_toggle")(fake)
    assert switched == ["global"]

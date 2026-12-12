"""Regression guards for the FLX1 field report (invisible welcome buttons,
zap-comment markup crash storm, FYP pack-list rebuild storm).

1. Adw.ActionRow subtitles are Pango markup. User-controlled text that can
   contain a bare '&' (zap comments, curator names) must be escaped before
   it reaches set_subtitle(); unescaped text fails markup parsing on every
   rebuild (72 Gtk-WARNINGs in one FLX1 session). Static scan guard, same
   style as test_adw_actionrow_api.py.

2. FYP pack discovery fans one REQ out to every active relay, so the same
   pack arrives N times; _on_pack_event must coalesce rebuilds through
   _schedule_pack_refresh (idle_add pending flag) instead of rebuilding
   the list per event (O(N^2) churn froze the mobile main loop for ~60s).
"""

import ast
import inspect
import types
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "gnostr"


# --- 1. subtitle markup escaping ------------------------------------------

def _subtitle_call_lines(path):
    """(lineno, line) for every set_subtitle( call line in a source file."""
    out = []
    for lineno, line in enumerate(path.read_text().splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        if "set_subtitle(" in line:
            out.append((lineno, line))
    return out


def test_user_text_subtitles_are_escaped():
    """Any set_subtitle fed from user-controlled data must escape markup.

    The scan is deliberately narrow: lines pulling ["comment"] (zap
    comments) or a curator name into a subtitle must route through
    markup_escape_text. Static/vocab subtitles are safe by construction.
    """
    problems = []
    for path in sorted(SRC.rglob("*.py")):
        for lineno, line in _subtitle_call_lines(path):
            user_data = '["comment"]' in line or "curator" in line
            if user_data and "markup_escape_text" not in line:
                problems.append(f"{path.relative_to(SRC)}:{lineno}: {line.strip()}")
    assert not problems, (
        "unescaped user text reaches an Adw subtitle (Pango markup):\n"
        + "\n".join(problems)
    )


def test_multiline_comment_subtitles_escaped():
    """The two known zap-comment sites escape on the set_subtitle line
    even when the call spans lines (comment key on a previous line)."""
    offenders = []
    for rel in ("dialogs.py", "zaps/ui.py"):
        path = SRC / rel
        lines = path.read_text().splitlines()
        for i, line in enumerate(lines):
            if 'set_subtitle(' in line and "markup_escape_text" not in line:
                window = "\n".join(lines[max(0, i - 2): i + 2])
                if '["comment"]' in window:
                    offenders.append(f"{rel}:{i + 1}")
    assert not offenders, f"zap comment subtitle not escaped at {offenders}"


# --- 2. FYP pack refresh coalescing ---------------------------------------

def _extract_method(rel_path, class_name, method_name):
    """AST-extract one method from a GTK-bound module (importing the
    module under mock-gi would Mock the class away)."""
    path = SRC / rel_path
    tree = ast.parse(path.read_text())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    ns = {}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(path), "exec"), ns)
    return ns[method_name]


def _coalesce_contract(rel_path, class_name, method_name, attr, rebuild_name):
    """N schedule calls before the idle fires => exactly one rebuild."""
    schedule = _extract_method(rel_path, class_name, method_name)

    queued = []
    rebuilds = []
    self_ = types.SimpleNamespace(**{attr: False})
    setattr(self_, rebuild_name, lambda: rebuilds.append(1))
    glib = types.SimpleNamespace(idle_add=lambda fn, *a, **k: queued.append(fn))
    schedule.__globals__["GLib"] = glib

    for _ in range(25):
        schedule(self_)
    assert getattr(self_, attr) is True
    assert rebuilds == [], "rebuild ran synchronously per event"
    assert len(queued) == 1, f"expected 1 queued idle, got {len(queued)}"
    assert queued[0]() is False  # idle callback runs once, then unsubscribes
    assert rebuilds == [1]
    assert getattr(self_, attr) is False
    # a later event schedules a fresh rebuild
    schedule(self_)
    assert len(queued) == 2


def test_schedule_pack_refresh_coalesces():
    """N schedule calls before the idle fires => exactly one rebuild."""
    _coalesce_contract(
        "ui/find_people.py", "FindPeopleView", "_schedule_pack_refresh",
        "_pack_refresh_pending", "_refresh_pack_rows",
    )


def test_dm_inbox_reload_coalesces():
    _coalesce_contract(
        "ui/dm_inbox_view.py", "DMInboxView", "_schedule_reload",
        "_reload_pending", "reload",
    )


def test_thread_replies_refresh_coalesces():
    _coalesce_contract(
        "ui/thread_view.py", "ThreadView", "_schedule_replies_refresh",
        "_replies_refresh_pending", "reload_replies",
    )


# --- 3. activatable rows: 'activated' handlers must be reachable ----------

def test_activated_rows_are_activatable():
    """AdwPreferencesRow:activatable defaults to FALSE — a row that connects
    to 'activated' without set_activatable(True) silently never fires
    (FLX1: welcome rows showed a chevron but ignored every tap)."""
    problems = []
    for path in sorted(SRC.rglob("*.py")):
        lines = path.read_text().splitlines()
        for i, line in enumerate(lines):
            if 'connect("activated"' not in line:
                continue
            var = line.split("connect")[0].strip().rstrip(".")
            window = "\n".join(lines[max(0, i - 6): i + 1])
            if f"{var}.set_activatable(True)" not in window:
                problems.append(f"{path.relative_to(SRC)}:{i + 1}: {line.strip()}")
    assert not problems, (
        "'activated' handler on a row that is not set_activatable(True):\n"
        + "\n".join(problems)
    )


# --- 4. windows launched from modal settings must close it first ----------

def test_wizard_launchers_close_modal_settings_first():
    """RelayPreferencesWindow is set_modal(True): on mobile a modal window
    grabs all input, so any window presented while it stays open cannot be
    touched (FLX1: wizard options only became selectable after closing the
    settings window). Both launchers must close() settings before present()."""
    for method in ("_on_rerun_welcome", "_on_show_reveal"):
        src = _extract_method(
            "dialogs.py", "RelayPreferencesWindow", method
        )
        src = inspect.getsource(src)
        assert "self.close()" in src, (
            f"{method} must close the modal settings window before "
            "presenting, or the new window never receives input"
        )
        assert src.index("self.close()") < src.index(".present()"), (
            f"{method} must close settings BEFORE present()"
        )


# --- 5. Adw.ActionRow constructor subtitles with user text ------------------

def test_actionrow_kwarg_subtitles_are_escaped():
    """Adw.ActionRow(subtitle=...) is Pango markup too — the set_subtitle
    scan misses constructor kwargs (FLX1: curator handles with '&' still
    tripped 'escape ampersand as &amp;')."""
    problems = []
    for path in sorted(SRC.rglob("*.py")):
        text = path.read_text()
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if line.lstrip().startswith("#"):
                continue
            if "subtitle=" not in line or "set_subtitle" in line:
                continue
            window = "\n".join(lines[max(0, i - 1): i + 2])
            user_data = (
                "shortened_handle(" in window
                or "subtitle=sub)" in line
            )
            if user_data and "markup_escape_text" not in window:
                problems.append(f"{path.relative_to(SRC)}:{i + 1}: {line.strip()}")
    assert not problems, (
        "unescaped user text reaches an Adw.ActionRow subtitle kwarg:\n"
        + "\n".join(problems)
    )


# --- 6. Adw.ActionRow must live in a GtkListBox -----------------------------

def test_wizard_action_rows_are_in_a_listbox():
    """Adw.ActionRow placed into a plain Gtk.Box warns 'can only be placed
    into GtkListBox' and loses row styling (3x on FLX1 startup). The wizard
    steps that build ActionRows must parent them into a Gtk.ListBox."""
    src = (SRC / "ui" / "welcome.py").read_text()
    assert "Gtk.ListBox" in src, "wizard ActionRows need a Gtk.ListBox parent"
    assert "content.append(row)" not in src, (
        "Adw.ActionRow appended straight to the page box — wrap in Gtk.ListBox"
    )


# --- 7. publish-skipped logging is rate-limited ------------------------------

def test_publish_skip_warning_is_rate_limited():
    """A disconnected relay used to print 'publish skipped' once per queued
    event (FLX1: 20 relays x N events flooded the console). The print must
    be guarded by a per-relay time window."""
    src = (SRC / "client.py").read_text()
    assert "publish skipped" in src
    idx = src.index("publish skipped")
    window = src[max(0, idx - 400): idx]
    assert "_last_skip_warn" in window, (
        "publish-skipped print must be rate-limited per relay"
    )

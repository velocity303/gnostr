"""GNOSTR-RELAYCFG-R5 tier-2 real-GTK harness: the persistent conflict rows.

Builds the REAL dialogs.build_relay_conflict_row against real Adw/Gtk —
one Adw.ActionRow per conflicted url with its reason subtitle and the two
manual-override buttons (Keep mine / Accept relay) — inside a realized
window, and asserts the buttons fire the right callback with the right url.
The tier-1 ast tests (tests/test_relaycfg_status.py) pin the resolution
rules against fakes; this file is the only place the rows themselves are
exercised against real GTK.

Runs standalone (NOT under the pytest suite: conftest mocks gi).
Skips cleanly with exit code 77 (meson "skip") when real GTK4/Adw or a
display is unavailable.

Usage:  xvfb-run -a /usr/bin/python3 tests/test_relaycfg_conflicts_gtk_real.py
"""

import ast
import os
import sys
import tempfile
import types

_TMPDIR = tempfile.mkdtemp(prefix="gnostr-relaycfg-r5-test-")
os.environ["XDG_DATA_HOME"] = os.path.join(_TMPDIR, "data")

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import GLib, Gtk
except Exception as e:  # no PyGObject / GTK4 / Adw on this interpreter
    print("SKIP: real GTK4/Adw unavailable (%s)" % e)
    sys.exit(77)

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    print("SKIP: no display (run under xvfb-run)")
    sys.exit(77)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "gnostr")
if os.path.join(ROOT, "src") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "src"))

# Avoid running gnostr/__init__ (needs a compiled GResource absent outside
# an installed build): bare namespace package + importlib for vocab.py only
# (stdlib-only at import time), same isolation pattern as
# test_compose_gtk_real.py.
import importlib.util  # noqa: E402

_pkg = types.ModuleType("gnostr")
_pkg.__path__ = [SRC]
sys.modules["gnostr"] = _pkg


def _load(name, relpath):
    spec = importlib.util.spec_from_file_location(name, os.path.join(SRC, relpath))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


vocab = _load("gnostr.vocab", "vocab.py")

# Extract ONLY build_relay_conflict_row from dialogs.py (importing dialogs.py
# whole would pull client/key_manager weight this harness does not need).
with open(os.path.join(SRC, "dialogs.py"), encoding="utf-8") as f:
    _src = f.read()
_ns = {"Adw": __import__("gi.repository", fromlist=["Adw"]).Adw, "Gtk": Gtk, "vocab": vocab}
_found = False
for _node in ast.walk(ast.parse(_src)):
    if isinstance(_node, ast.FunctionDef) and _node.name == "build_relay_conflict_row":
        exec(ast.get_source_segment(_src, _node), _ns)
        _found = True
if not _found:
    print("FAIL: build_relay_conflict_row not found in dialogs.py")
    sys.exit(1)
build_relay_conflict_row = _ns["build_relay_conflict_row"]

FAILS = []
CHECKS_RUN = [0]


def check(name, cond, detail=""):
    CHECKS_RUN[0] += 1
    if not cond:
        FAILS.append("%s %s" % (name, detail))
        print("FAIL: %s %s" % (name, detail))


def pump():
    ctx = GLib.MainContext.default()
    for _ in range(50):
        if not ctx.pending():
            break
        ctx.iteration(False)


CONFLICTS = [
    {
        "url": "wss://alpha.example",
        "reason": "flags differ from another device",
        "remote_ts": 200,
        "remote_roles": ["read"],
    },
    {
        "url": "wss://beta.example",
        "reason": "removed on another device but has custom flags",
        "remote_ts": 300,
        "remote_roles": None,
    },
]

calls = []
win = Gtk.Window(title="relaycfg-r5-conflicts")
group = _ns["Adw"].PreferencesGroup(title="Sync conflicts")
win.set_child(group)
rows = [build_relay_conflict_row(c, lambda u: calls.append(("keep", u)),
                                 lambda u: calls.append(("accept", u)))
        for c in CONFLICTS]
for row in rows:
    group.add(row)
win.present()
pump()

for row, c in zip(rows, CONFLICTS):
    check("row-title-" + c["url"], row.get_title() == c["url"], row.get_title())
    check(
        "row-subtitle-" + c["url"],
        row.get_subtitle() == c["reason"],
        row.get_subtitle(),
    )

# Collect the suffix buttons per row. Adw.ActionRow wraps suffix widgets in
# internal containers, so walk the widget tree recursively.
def buttons_of(row):
    out = {}

    def walk(w):
        if isinstance(w, Gtk.Button):
            out[w.get_label()] = w
        if isinstance(w, Gtk.Widget):
            for child in w.observe_children():
                walk(child)

    walk(row)
    return out

for row, c in zip(rows, CONFLICTS):
    btns = buttons_of(row)
    check("keep-button-" + c["url"], "Keep mine" in btns, str(sorted(btns)))
    check("accept-button-" + c["url"], "Accept relay" in btns, str(sorted(btns)))
    check("buttons-sensitive-" + c["url"], all(b.get_sensitive() for b in btns.values()))

# Clicking must fire the callback bound to THIS row's url (closure capture —
# the classic loop-variable bug this pins).
b0 = buttons_of(rows[0])
b1 = buttons_of(rows[1])
b0["Keep mine"].emit("clicked")
check("keep-fires-row0-url", calls == [("keep", "wss://alpha.example")], str(calls))
b1["Accept relay"].emit("clicked")
check(
    "accept-fires-row1-url",
    calls == [("keep", "wss://alpha.example"), ("accept", "wss://beta.example")],
    str(calls),
)
b1["Keep mine"].emit("clicked")
check(
    "keep-fires-row1-url",
    calls[-1] == ("keep", "wss://beta.example"),
    str(calls),
)

# The rows must survive a real size allocation pass (no unrealized-only
# assumptions): present again and pump a full frame.
win.present()
pump()
check("rows-realized", all(r.get_realized() for r in rows))

win.destroy()

if FAILS:
    print("R5 CONFLICT-ROW HARNESS: %d/%d checks failed" % (len(FAILS), CHECKS_RUN[0]))
    sys.exit(1)
print("R5 CONFLICT-ROW HARNESS OK (%d checks)" % CHECKS_RUN[0])

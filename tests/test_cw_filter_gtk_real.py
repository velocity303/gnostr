#!/usr/bin/env python3
"""GNOSTR-CWFILTER collapsed/revealed frames (tier 2, real GTK4).

Renders the REAL CWStubWidget and PostWidget on a real Adw window and
screenshots both states end-to-end (not mocked widgets):

  * collapsed: a 'content-warning'-tagged note renders as the stub card —
    identity row + tag warning text + 44px Reveal button — with the post
    BODY absent from the entire widget tree;
  * revealed: emitting the Reveal button's real 'clicked' signal runs the
    cw_reveal swap in place (stub out, full PostWidget at the same feed
    position, body text present, id pinned session-wide);
  * generic label: a 'spoiler' tag with empty text renders the NIP-36
    generic 'Content warning' text;
  * the real DB row shape (tags as a JSON *string*) decides collapse via
    nip36.should_collapse — JSON-string tag column tolerated (house rule);
  * following-feed / toggle-off / already-revealed never collapse.

Runs standalone (NOT under pytest: conftest mocks gi). Skips with exit 77
when real GTK4/Adw/Gst or a display is unavailable (meson-safe).

Usage (assertions only):
    xvfb-run -a /usr/bin/python3 tests/test_cw_filter_gtk_real.py
Usage (assertions + screenshot handshake; prints SHOT <name> lines and
waits for a single 'ack' line on stdin before continuing):
    python3 tests/test_cw_filter_gtk_real.py --shots /path/outdir
Device (phone's GTK runtime via the packaged flatpak; modules load from
THIS tree, not /app/share):
    flatpak run --command=python3 --filesystem=home tech.livingonlinux.gnostr \
        <tree>/tests/test_cw_filter_gtk_real.py --shots <tree>/frames
"""

import functools
import os
import sys
import tempfile
import types
import importlib.util

_TMPDIR = tempfile.mkdtemp(prefix="gnostr-cwfilter-gtk-")
os.environ["XDG_DATA_HOME"] = os.path.join(_TMPDIR, "data")

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    gi.require_version("Gst", "1.0")
    gi.require_version("GstVideo", "1.0")
    from gi.repository import Gtk, Adw, GLib
except Exception as e:  # no PyGObject / GTK4 / Adw / Gst on this interpreter
    print("SKIP: real GTK4/Adw/Gst unavailable (%s)" % e)
    sys.exit(77)

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    print("SKIP: no display (run under xvfb-run or on a device session)")
    sys.exit(77)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "gnostr")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

SHOTS_DIR = None
if "--shots" in sys.argv:
    SHOTS_DIR = sys.argv[sys.argv.index("--shots") + 1]
    os.makedirs(SHOTS_DIR, exist_ok=True)


def _load(name, path, pkg):
    """Load one gnostr module by file path WITHOUT executing gnostr/__init__.py
    (which drags in client -> ecdsa); its subtree modules then resolve
    normally through the synthetic namespace's __path__ (house pattern from
    tests/test_longpost_collapse_gtk_real.py)."""
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = pkg
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_modules():
    gp = types.ModuleType("gnostr")
    gp.__path__ = [SRC]
    sys.modules["gnostr"] = gp
    up = types.ModuleType("gnostr.ui")
    up.__path__ = [os.path.join(SRC, "ui")]
    sys.modules["gnostr.ui"] = up
    _load("gnostr.nip36", os.path.join(SRC, "nip36.py"), "gnostr")
    pw = _load(
        "gnostr.ui.post_widget", os.path.join(SRC, "ui", "post_widget.py"), "gnostr.ui"
    )
    collapse = _load(
        "gnostr.util.collapse", os.path.join(SRC, "util", "collapse.py"), "gnostr.util"
    )
    db = _load("gnostr.database", os.path.join(SRC, "database.py"), "gnostr")
    return pw, collapse, db


# -- fixtures ---------------------------------------------------------------------
P1 = "a" * 64
P2 = "b" * 64
TS = 1765900000

BODY_TOKEN = "SECRETLIKE_BODY_TOKEN_XJ7QZ never visible while collapsed"
NORMAL_ID = "e1" * 32
CW_ID = "c2" * 32
SPOILER_ID = "d3" * 32

EVENTS = [
    {
        "id": NORMAL_ID,
        "pubkey": P1,
        "kind": 1,
        "created_at": TS,
        "tags": [],
        "content": "an ordinary global post with no warning tag. "
        + "filler words " * 30,
        "sig": "",
    },
    {
        "id": CW_ID,
        "pubkey": P2,
        "kind": 1,
        "created_at": TS + 1,
        "tags": [["content-warning", "graphic gore description"]],
        "content": BODY_TOKEN + ". " + "body filler words " * 40,
        "sig": "",
    },
    {
        "id": SPOILER_ID,
        "pubkey": P2,
        "kind": 1,
        "created_at": TS + 2,
        "tags": [["spoiler", ""]],
        "content": BODY_TOKEN + " season finale twist. " + "body filler words " * 40,
        "sig": "",
    },
]


def _collect(root, pred, acc=None):
    if acc is None:
        acc = []
    if pred(root):
        acc.append(root)
    if isinstance(root, Gtk.Widget):
        child = root.get_first_child()
        while child is not None:
            _collect(child, pred, acc)
            child = child.get_next_sibling()
    return acc


def _label_text(root):
    return " ".join(
        (lbl.get_text() or "")
        for lbl in _collect(root, lambda n: isinstance(n, Gtk.Label))
    )


def _reveal_button(root):
    return [
        b
        for b in _collect(root, lambda n: isinstance(n, Gtk.Button))
        if (b.get_label() or "") == "Reveal"
    ]


def settle(ms):
    loop = GLib.MainLoop()
    GLib.timeout_add(ms, loop.quit)
    loop.run()


class FakeClient:
    def connect(self, *a, **k):
        pass

    def disconnect(self, *a, **k):
        pass

    def fetch_profile(self, *a, **k):
        pass

    def trust_shield_decide(self, *a, **k):
        return "normal"


def _extract_cw_reveal(PostWidget, collapse_util):
    """ast-extract the REAL MainWindow.cw_reveal out of main.py (house
    pattern, cf. tests/test_dm_ui_wiring.py). A copied swap contract is how
    this harness nearly shipped green while production called the
    nonexistent Gtk.Box.insert(widget, pos) — the harness must drive the
    production body, never a transcription of it."""
    import ast

    with open(os.path.join(SRC, "main.py")) as fh:
        tree = ast.parse(fh.read())
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "MainWindow":
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef) and sub.name == "cw_reveal":
                    ns = {"PostWidget": PostWidget, "collapse_util": collapse_util}
                    exec(
                        compile(
                            ast.Module(body=[sub], type_ignores=[]), "main.py", "exec"
                        ),
                        ns,
                    )
                    return ns["cw_reveal"]
    raise RuntimeError("MainWindow.cw_reveal not found in main.py")


class FakeWindow:
    """MainWindow surface the stubs/PostWidget touch during construction,
    plus the REAL cw_reveal extracted from main.py (same swap contract)."""

    def __init__(self, db, PostWidget, collapse_util):
        self.db = db
        self.client = FakeClient()
        self.event_widgets = {}
        self.pub_key = None
        self.active_feed_type = "global"
        self._cw_revealed = set()
        self.content_nav = types.SimpleNamespace(
            push=lambda *a: None, pop=lambda *a: None
        )
        self.cw_reveal = functools.partial(
            _extract_cw_reveal(PostWidget, collapse_util), self
        )

    def show_profile(self, *a, **k):
        pass

    def show_thread(self, *a, **k):
        pass

    def add_toast(self, *a, **k):
        pass

    def trust_reveal(self, *a, **k):
        pass


def main():
    Adw.init()
    pw_mod, collapse_util, db_mod = _load_modules()
    PostWidget = pw_mod.PostWidget
    CWStubWidget = pw_mod.CWStubWidget
    from gnostr import nip36

    failed = 0

    def check(name, cond, detail=""):
        nonlocal failed
        if cond:
            print("PASS: %s" % name)
        else:
            failed += 1
            print("FAIL: %s%s" % (name, (" (%s)" % detail) if detail else ""))

    def shot(name):
        if SHOTS_DIR is None:
            return
        settle(700)  # let the tree paint into the X/Wayland framebuffer
        print("SHOT %s" % name, flush=True)
        ack = sys.stdin.readline()  # driver: waits for ack after grabbing the frame
        if ack.strip() != "ack":
            print("WARN: no ack for %s" % name)

    # Isolated DB: GLib caches user dirs on first call, so redirect the
    # function itself (house pattern) — never touch a developer's real DB.
    data_home = tempfile.mkdtemp(prefix="gnostr-cwfilter-db-")
    GLib.get_user_data_dir = lambda: data_home
    db = db_mod.Database()
    check("harness DB isolated", db.db_path.startswith(data_home), db.db_path)
    db.save_events(EVENTS)
    db.save_profile(P1, '{"display_name": "Alice Ordinary"}', TS)
    db.save_profile(P2, '{"display_name": "Carol Warning"}', TS)

    mw = FakeWindow(db, PostWidget, collapse_util)
    cap = collapse_util.collapse_chars()

    # Real DB read path: get_event_by_id parses the JSON tag column into a
    # list (_rows_to_events) — the collapse decision must fire on that row.
    # The JSON-*string* tag column (raw feed-row shape) is tolerated at the
    # nip36 helper level and asserted there directly.
    row = db.get_event_by_id(CW_ID)
    check("DB read path returns parsed tag list", isinstance(row["tags"], list))
    check(
        "should_collapse on real DB row (global, toggle on)",
        nip36.should_collapse(row, "global", True, mw._cw_revealed) is True,
        repr(row["tags"]),
    )
    check(
        "nip36 tolerates JSON-string tag column",
        nip36.should_collapse(
            {"kind": 1, "id": "x", "tags": '[["content-warning", "gore"]]'},
            "global",
            True,
            set(),
        )
        is True,
    )

    # ---- scene A: global feed, collapsed ------------------------------
    win = Adw.Window(title="gnostr CWFILTER harness")
    win.set_default_size(540, 1100)  # Librem-5-ish portrait
    feed = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    Page = Gtk.ScrolledWindow()
    Page.set_child(feed)
    win.set_content(Page)

    PostWidget(
        mw, P1, EVENTS[0]["content"], NORMAL_ID, [], created_at=TS, collapse_cap=cap
    )
    feed.append(mw.event_widgets[NORMAL_ID])
    CWStubWidget(
        mw, P2, EVENTS[1]["content"], CW_ID, EVENTS[1]["tags"], created_at=TS + 1
    )
    feed.append(mw.event_widgets[CW_ID])

    win.present()
    settle(700)

    stub = mw.event_widgets.get(CW_ID)
    check(
        "stub registered in event_widgets",
        stub is not None and getattr(stub, "is_cw_stub", False),
    )
    # Regression (device crash 2026-12-29): main.on_profile_updated refreshes
    # every event_widget matching a pubkey via w.lbl_name/w.avatar — the
    # collapsed stub must satisfy that contract or the signal handler dies
    # with AttributeError the first time a kind-0 arrives for a CW author.
    check(
        "stub satisfies on_profile_updated contract (lbl_name + avatar)",
        stub is not None
        and hasattr(stub, "lbl_name")
        and hasattr(stub, "avatar"),
    )
    if stub is not None and hasattr(stub, "lbl_name"):
        stub.lbl_name.set_label("Fresh Name")
        check("stub name label updates", stub.lbl_name.get_label() == "Fresh Name")
    tree = _label_text(feed)
    check(
        "collapsed card shows the tag warning text", "graphic gore description" in tree
    )
    check("collapsed card hides the post body", BODY_TOKEN not in tree)
    rb = _reveal_button(feed)
    check("Reveal button present", len(rb) == 1)
    if rb:
        h = rb[0].get_size_request().height
        check("Reveal touch target >= 44px (tux Q1)", h >= 44, str(h))
    shot("cw-collapsed-feed")

    # ---- scene B: real 'clicked' -> cw_reveal swap --------------------
    rb[0].emit(
        "clicked"
    )  # house rule: real signal delivery, never direct handler calls
    settle(700)
    revealed = mw.event_widgets.get(CW_ID)
    check(
        "revealed widget is the full PostWidget",
        revealed is not None and not getattr(revealed, "is_cw_stub", False),
    )
    check("revealed body visible", BODY_TOKEN in _label_text(feed))
    check("revealed id pinned for the session", CW_ID in mw._cw_revealed)
    kids = []
    c = feed.get_first_child()
    while c is not None:
        kids.append(c)
        c = c.get_next_sibling()
    check(
        "revealed card keeps its feed position (index 1)",
        len(kids) == 2 and kids[1] is revealed,
    )
    check("stub removed from tree", stub.get_parent() is None)
    shot("cw-revealed-feed")

    # ---- scene C: generic label (spoiler tag, empty text) -------------
    win2 = Adw.Window(title="gnostr CWFILTER harness — generic label")
    win2.set_default_size(540, 700)
    feed2 = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    Page2 = Gtk.ScrolledWindow()
    Page2.set_child(feed2)
    win2.set_content(Page2)
    CWStubWidget(
        mw, P2, EVENTS[2]["content"], SPOILER_ID, EVENTS[2]["tags"], created_at=TS + 2
    )
    feed2.append(mw.event_widgets[SPOILER_ID])
    win2.present()
    settle(700)
    tree2 = _label_text(feed2)
    check("spoiler tag renders generic NIP-36 label", nip36.GENERIC_CW_LABEL in tree2)
    check("generic-label card still hides the body", BODY_TOKEN not in tree2)
    shot("cw-generic-label")

    # ---- decision matrix (pure, real nip36) ----------------------------
    # id-bearing event: the revealed-exempt rung keys on event["id"], so the
    # fixture must carry the id that goes into the revealed set (a harness
    # with an id-less event would pass for the wrong reason).
    ev = {"id": "k", "kind": 1, "tags": [["content-warning", "x"]]}
    check(
        "following feed never collapses",
        nip36.should_collapse(ev, "following", True, set()) is False,
    )
    check(
        "toggle off never collapses",
        nip36.should_collapse(ev, "global", False, set()) is False,
    )
    check(
        "revealed id not re-collapsed",
        nip36.should_collapse(ev, "global", True, {ev["id"]}) is False,
    )
    check(
        "untagged note not collapsed",
        nip36.should_collapse({"id": "u", "kind": 1, "tags": []}, "global", True, set())
        is False,
    )

    win.destroy()
    win2.destroy()
    print("HARNESS %s" % ("FAILED" if failed else "PASS"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

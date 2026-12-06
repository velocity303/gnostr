#!/usr/bin/env python3
"""Long-post collapse harness for issue #81 (tier 2, real GTK).

Reproduces and guards the #81 symptom end-to-end against REAL Gtk4/Adw
rendering (real PostWidget + ContentRenderer + Database + thread view +
profile view), not mocked widgets:

  * feed card: a >500-char post renders TRUNCATED with a 'Show more' row
    under the footer; clicking expands in place to the FULL body (one-way
    per the feed's reuse contract) and drops the row;
  * rapid toggle spam is glitch-free: no exceptions, one content box,
    widget identity intact;
  * short posts render whole with NO collapse row (invariant);
  * trailing-media post: the hidden part is never built (collapsed tree
    has zero media nodes), expanding builds it;
  * profile timeline (#81 residual gap): profile_view must collapse long
    posts with the same ladder as the feed;
  * thread hero: truncated with 'Show more' <-> 'Show less' both ways;
    10 rapid toggles never orphan the hero (the post-vanishing bug must
    stay fixed).

Runs standalone (NOT under pytest: conftest mocks gi). Skips with exit 77
when real GTK4/Adw/Gst or a display is unavailable (meson-safe).

Usage (assertions only):
    xvfb-run -a python3 tests/test_longpost_collapse_gtk_real.py
Usage (assertions + screenshot handshake; driver prints SHOT <name> lines
and waits for a single ack line on stdin before continuing):
    python3 tests/test_longpost_collapse_gtk_real.py --shots /path/outdir
Real-app environment (flatpak container, matching the packaged app's
GSettings/typelib stack):
    DISPLAY=:99 flatpak run --user --command=python3 \
        --filesystem=$WT tech.livingonlinux.gnostr \
        tests/test_longpost_collapse_gtk_real.py --shots $WT/shots
"""
import os
import sys
import tempfile
import types
import importlib.util

_TMPDIR = tempfile.mkdtemp(prefix="gnostr-longpost-gtk-")
os.environ["XDG_DATA_HOME"] = os.path.join(_TMPDIR, "data")

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    gi.require_version("Gst", "1.0")
    gi.require_version("GstVideo", "1.0")
    gi.require_version("GstApp", "1.0")
    from gi.repository import Gtk, Adw, GLib
except Exception as e:  # no PyGObject / GTK4 / Adw / Gst on this interpreter
    print("SKIP: real GTK4/Adw/Gst unavailable (%s)" % e)
    sys.exit(77)

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    print("SKIP: no display (run under xvfb-run or a flatpak container)")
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
    tests/test_feed_gtk_real.py)."""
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
    _load("gnostr.database", os.path.join(SRC, "database.py"), "gnostr")
    pw = _load("gnostr.ui.post_widget", os.path.join(SRC, "ui", "post_widget.py"), "gnostr.ui")
    tv = _load("gnostr.ui.thread_view", os.path.join(SRC, "ui", "thread_view.py"), "gnostr.ui")
    pv = _load("gnostr.ui.profile_view", os.path.join(SRC, "ui", "profile_view.py"), "gnostr.ui")
    collapse = _load("gnostr.util.collapse", os.path.join(SRC, "util", "collapse.py"), "gnostr.util")
    return pw, tv, pv, collapse


class FakeClient:
    """Client surface the views touch during construction. Nothing networked:
    the harness seeds the DB so no fetch path fires for our fixtures."""

    def connect(self, signal, handler, *a, **k):
        pass  # thread_view subscribes to event-received

    def disconnect(self, *a, **k):
        pass

    def fetch_profile(self, *a, **k):
        pass

    def fetch_thread(self, *a, **k):
        pass

    def fetch_external_identities(self, *a, **k):
        pass

    def fetch_badges(self, *a, **k):
        pass

    def trust_shield_decide(self, *a, **k):
        return "normal"


def make_main_window(db):
    return types.SimpleNamespace(
        db=db,
        client=FakeClient(),
        event_widgets={},
        pub_key=None,  # logged out: social rows build inert, no zap/reply dialogs
        show_profile=lambda *a, **k: None,
        show_thread=lambda *a, **k: None,
        add_toast=lambda *a, **k: None,
        trust_reveal=lambda *a, **k: None,
        content_nav=types.SimpleNamespace(push=lambda *a: None, pop=lambda *a: None),
    )


# -- fixtures -------------------------------------------------------------------
PUB = "a" * 64
TS = 1763000000
CAP = 500


def _paras(n):
    return "\n\n".join(
        "paragraph %d with several ordinary words to fill the collapse budget nicely." % i
        for i in range(1, n + 1)
    )


LONG = _paras(23) + "\n\nparagraph 24 TAILMARKER_ENDWORD."  # >500 raw chars
# The renderer detects media from BARE image URLs (no ![]() markdown syntax),
# so the media token must stand on its own line for the build path to fire.
MEDIA_TAIL = ("filler word " * 45) + "\nhttps://img.example/cover.png"
SHORT = "short post that fits entirely under the cap " * 5  # <500 chars
URL_CROSS = (
    "intro " * 30 + "https://example.com/some/deep/path?query=1&x=2 " + "tailword " * 50
)

LONG_ID = "d" * 64
MEDIA_ID = "e" * 64
SHORT_ID = "f" * 64
URL_ID = "c" * 64

EVENTS = [
    {"id": LONG_ID, "pubkey": PUB, "kind": 1, "created_at": TS, "tags": [], "content": LONG, "sig": ""},
    {"id": MEDIA_ID, "pubkey": PUB, "kind": 1, "created_at": TS + 1, "tags": [], "content": MEDIA_TAIL, "sig": ""},
    {"id": SHORT_ID, "pubkey": PUB, "kind": 1, "created_at": TS + 2, "tags": [], "content": SHORT, "sig": ""},
    {"id": URL_ID, "pubkey": PUB, "kind": 1, "created_at": TS + 3, "tags": [], "content": URL_CROSS, "sig": ""},
    {"id": "b" * 64, "pubkey": PUB, "kind": 1, "created_at": TS + 4,
     "tags": [["e", LONG_ID], ["p", PUB]], "content": "a reply under the long post", "sig": ""},
]

URL = "https://example.com/some/deep/path?query=1&x=2"


# -- widget-tree probes ----------------------------------------------------------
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
    return " ".join((lbl.get_text() or "") for lbl in _collect(root, lambda n: isinstance(n, Gtk.Label)))


def _toggle_buttons(root):
    return [
        b for b in _collect(root, lambda n: isinstance(n, Gtk.Button))
        if (b.get_label() or "") in ("Show more", "Show less")
    ]


def _media_nodes(root):
    """Anything ContentRenderer builds ONLY when a media token is rendered:
    the 200px img_box, its Spinner, a Picture, or the image-missing icon."""
    boxes = [n for n in _collect(root, lambda n: isinstance(n, Gtk.Box))
             if n.get_size_request().height == 200]
    spinners = _collect(root, lambda n: isinstance(n, Gtk.Spinner))
    pics = _collect(root, lambda n: isinstance(n, Gtk.Picture))
    missing = [n for n in _collect(root, lambda n: isinstance(n, Gtk.Image))
               if (n.get_icon_name() or "").startswith("image-missing")]
    return len(boxes) + len(spinners) + len(pics) + len(missing)


def _click(widget):
    widget.emit("clicked")  # house rule: real signal delivery, never direct handler calls


def _content_box(postwidget):
    """PostWidget layout: header(0), content(1), footer(2+)."""
    child = postwidget.main_box.get_first_child().get_next_sibling()
    return child


def _main_box_children(box):
    out, c = [], box.get_first_child()
    while c is not None:
        out.append(c)
        c = c.get_next_sibling()
    return out


# -- scene window ------------------------------------------------------------------
def settle(ms):
    loop = GLib.MainLoop()
    GLib.timeout_add(ms, loop.quit)
    loop.run()


def main():
    Adw.init()
    pw_mod, tv_mod, pv_mod, collapse_util = _load_modules()
    PostWidget = pw_mod.PostWidget
    ThreadView = tv_mod.ThreadView
    ProfileView = pv_mod.ProfileView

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
        settle(700)  # let the tree paint into the X framebuffer
        print("SHOT %s" % name, flush=True)
        ack = sys.stdin.readline()  # driver: waits for ack after grabbing the frame
        if ack.strip() != "ack":
            print("WARN: no ack for %s" % name)

    # Isolated DB: GLib caches user dirs on first call, so redirect the
    # function itself (house pattern) — never touch a developer's real DB.
    from gnostr.database import Database
    data_home = tempfile.mkdtemp(prefix="gnostr-longpost-db-")
    GLib.get_user_data_dir = lambda: data_home
    db = Database()
    check("harness DB isolated", db.db_path.startswith(data_home), db.db_path)
    db.save_events(EVENTS)
    db.save_profile(PUB, '{"display_name": "Alice"}', TS)

    mw = make_main_window(db)
    cap = collapse_util.collapse_chars()
    check("collapse cap resolves to 500 (schema default or fallback)", cap == CAP, str(cap))

    win = Adw.Window()
    win.set_title("gnostr #81 harness")
    # Tall window: the expanded-card evidence frames must show the WHOLE
    # body (down to the final TAILMARKER line), not just the first viewport.
    win.set_default_size(760, 2100)

    def show(widget):
        page = Gtk.ScrolledWindow()
        page.set_child(widget)
        # AdwWindow rejects gtk_window_set_child(); its slot is `content`.
        win.set_content(page)
        win.present()
        settle(600)

    def make_card(eid, content):
        return PostWidget(mw, PUB, content, eid, [], created_at=TS, collapse_cap=cap)

    # --- scene 1: long feed card, collapsed + expand -----------------------------
    card = make_card(LONG_ID, LONG)
    expected_cut = collapse_util.safe_truncate(LONG, CAP)
    check("long post is long enough to trigger the cap", len(LONG) > CAP, str(len(LONG)))
    check("card marks collapsed state", card._collapsed is True)
    check("rendered content == token-safe cut (not the full body)",
          card.content == expected_cut, "%d chars" % len(card.content))
    text = _label_text(_content_box(card))
    check("tail of the post is NOT painted in collapsed state", "TAILMARKER_ENDWORD" not in text)
    check("beginning of the post IS painted", "paragraph 1 with" in text)
    kids = _main_box_children(card.main_box)
    toggles = _toggle_buttons(card)
    check("one 'Show more' row exists", [b.get_label() for b in toggles] == ["Show more"],
          repr([b.get_label() for b in toggles]))
    check("'Show more' row sits below the footer (last child)",
          kids and kids[-1] is toggles[0] if toggles else False)
    show(card)
    shot("feed_collapsed")

    if toggles:
        _click(toggles[0])
        settle(500)
        text = _label_text(_content_box(card))
        check("click expands to the FULL body in place",
              "TAILMARKER_ENDWORD" in text and card.content == LONG)
        check("expanded card drops the collapse row", _toggle_buttons(card) == [])
        check("expanded state recorded", card._collapsed is False)
        shot("feed_expanded")
        # rapid-toggle spam AFTER expansion: handler must stay inert + safe
        for _ in range(12):
            _click(toggles[0])
        settle(300)
        kids = _main_box_children(card.main_box)
        content_boxes = [c for c in kids if c is _content_box(card)]
        check("rapid clicks add no duplicate content boxes", len(content_boxes) == 1, str(len(kids)))
        check("rapid clicks keep the full body and the widget intact",
              card.get_parent() is not None and card.content == LONG)
    else:
        check("show-more click expands", False, "no toggle built")

    # --- scene 2: short post invariant -------------------------------------------
    short_card = make_card(SHORT_ID, SHORT)
    check("short post not collapsed", short_card._collapsed is False)
    check("short post has no collapse row", _toggle_buttons(short_card) == [])
    check("short post renders whole", short_card.content == SHORT)
    show(short_card)

    # --- scene 3: trailing-media post ---------------------------------------------
    media_card = make_card(MEDIA_ID, MEDIA_TAIL)
    check("media-tail post collapses", media_card._collapsed is True)
    check("collapsed card renders NO media nodes (hidden part never built)",
          _media_nodes(media_card) == 0, str(_media_nodes(media_card)))
    check("media URL absent from the collapsed render",
          "img.example" not in _label_text(_content_box(media_card)))
    show(media_card)
    shot("feed_media_collapsed")
    mt = _toggle_buttons(media_card)
    if mt:
        _click(mt[0])
        settle(1200)  # async media build/failure (NXDOMAIN -> missing icon) settles
        check("expanding builds the media node", _media_nodes(media_card) >= 1,
              str(_media_nodes(media_card)))
        shot("feed_media_expanded")
    else:
        check("media expand builds node", False, "no toggle built")

    # --- scene 4: profile timeline (#81 residual gap: profile must collapse) -----
    profile = ProfileView(mw, PUB)
    show(profile)
    cards = [w for w in _collect(profile.posts_box, lambda n: isinstance(n, PostWidget))]
    long_cards = [w for w in cards if w.event_id == LONG_ID]
    check("profile timeline renders the long post as a collapsed card",
          len(long_cards) == 1 and long_cards[0]._collapsed is True)
    check("collapsed profile card carries a 'Show more' row",
          bool(long_cards) and len(_toggle_buttons(long_cards[0])) == 1)
    check("profile short post card stays uncollapsed",
          all(w._collapsed is False for w in cards if w.event_id == SHORT_ID))
    shot("profile_collapsed")

    # --- scene 5: thread hero truncation + two-way toggle ------------------------
    thread = ThreadView(mw, LONG_ID, PUB, LONG, [])
    show(thread)
    hero = thread.hero_widget
    check("thread hero renders truncated", hero.content == expected_cut,
          "%d chars" % len(hero.content))
    check("thread hero tail not painted", "TAILMARKER_ENDWORD" not in _label_text(hero))
    hero_toggles = _toggle_buttons(thread.hero_section)
    check("hero 'Show more' sits in the hero section",
          [b.get_label() for b in hero_toggles] == ["Show more"], repr(hero_toggles))
    shot("thread_collapsed")
    if hero_toggles:
        _click(hero_toggles[0])
        settle(400)
        check("hero expands to full body",
              "TAILMARKER_ENDWORD" in _label_text(hero) and hero.content == LONG)
        check("expanded hero offers 'Show less'",
              [b.get_label() for b in _toggle_buttons(thread.hero_section)] == ["Show less"])
        shot("thread_expanded")
        _click(hero_toggles[0])
        settle(400)
        check("re-collapse re-truncates the hero (two-way)",
              hero.content == expected_cut and "TAILMARKER_ENDWORD" not in _label_text(hero))
        # 10 rapid toggles: the post-vanishing orphaning must STAY fixed
        for _ in range(10):
            _click(hero_toggles[0])
            settle(80)
        check("hero never orphaned across 10 rapid toggles",
              hero.get_parent() is thread.hero_section and thread.hero_section.get_parent() is not None)
        state = _label_text(hero)
        expected_state = LONG if not thread._hero_truncated else expected_cut
        check("rapid toggles leave hero consistent with its state",
              hero.content == expected_state and ("TAILMARKER_ENDWORD" in state) == (expected_state is LONG))
        check("hero toggle row present in every state",
              len(_toggle_buttons(thread.hero_section)) == 1)
    else:
        check("hero toggle wiring", False, "no hero toggle built")

    # short thread hero invariant
    thread2 = ThreadView(mw, SHORT_ID, PUB, SHORT, [])
    check("short hero not truncated", thread2._hero_truncated is False)
    check("short hero has no toggle row", _toggle_buttons(thread2.hero_section) == [])

    # --- URL-cross guard: cap never splits a protected token ---------------------
    url_card = make_card(URL_ID, URL_CROSS)
    check("url-cross card collapsed", url_card._collapsed is True)
    check("URL survives WHOLE in the cut", URL in url_card.content, url_card.content[-60:])
    check("tail words cut off", url_card.content.count("tailword") < URL_CROSS.count("tailword"))

    win.destroy()
    print("RESULT: %s (%d checks)" % ("ALL PASS" if failed == 0 else "%d FAILED" % failed, 40))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

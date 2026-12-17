#!/usr/bin/env python3
"""DB-SEEDED-METRICS real-GTK harness (tier 2, audit t_f330cafe Q3).

Guards the durable-counts fix against REAL Gtk4/Adw rendering (real
PostWidget + real Database, isolated via XDG_DATA_HOME):

  * a boot-loaded post whose likes/reposts/replies exist ONLY in the DB
    renders the tallies on its footer labels at construction — before any
    thread open (the old build showed 0 until fetch_thread ran, and lost
    the counts on restart);
  * a kind-7 like followed by an unlike from the same author nets to zero
    in the seeded label (audit item 1 in the seeded path);
  * EMOJI-TALLY (audit item 3): kind-7 emoji reactions do NOT inflate the
    heart label — they render as a compact chip ('❤ 1  👀 1') on the card
    at construction, hidden on a post with no emoji reactions;
  * the client session base is seeded with the same tallies (live
    metrics-updated totals ride on top instead of clobbering them);
  * a post with no stored engagement keeps its 0 labels (invariant).

Runs standalone (NOT under pytest: conftest mocks gi). Skips with exit 77
when real GTK4/Adw/Gst or a display is unavailable (meson-safe).

Usage:
    xvfb-run -a python3 tests/test_db_seeded_metrics_gtk_real.py
"""

import os
import sys
import tempfile
import types
import importlib.util

_TMPDIR = tempfile.mkdtemp(prefix="gnostr-seeded-metrics-gtk-")
os.environ["XDG_DATA_HOME"] = os.path.join(_TMPDIR, "data")

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    gi.require_version("Gst", "1.0")
    gi.require_version("GstVideo", "1.0")
    gi.require_version("GstApp", "1.0")
    from gi.repository import Gtk  # noqa: F401
except Exception as e:  # no PyGObject / GTK4 / Adw / Gst on this interpreter
    print("SKIP: real GTK4/Adw/Gst unavailable (%s)" % e)
    sys.exit(77)

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    print("SKIP: no display (run under xvfb-run)")
    sys.exit(77)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "gnostr")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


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
    db = _load("gnostr.database", os.path.join(SRC, "database.py"), "gnostr")
    pw = _load(
        "gnostr.ui.post_widget", os.path.join(SRC, "ui", "post_widget.py"), "gnostr.ui"
    )
    return db, pw


class FakeClient:
    """Client surface PostWidget touches. seed_engagement_base mirrors
    client.merge_engagement_base's max-merge so the harness can assert the
    base the real client would hold."""

    def __init__(self):
        self.metrics = {}

    def connect(self, signal, handler, *a, **k):
        pass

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

    def seed_engagement_base(self, event_ids, tallies=None):
        if tallies is None:
            return {}
        for eid, t in tallies.items():
            cur = self.metrics.get(eid)
            if cur is None:
                self.metrics[eid] = dict(t)
            else:
                for k in ("likes", "reposts", "replies"):
                    if t[k] > cur[k]:
                        cur[k] = t[k]
                dst = cur.setdefault("reactions", {})
                for key, n in (t.get("reactions") or {}).items():
                    if n > (dst.get(key) or 0):
                        dst[key] = n
        return tallies


def make_main_window(db):
    return types.SimpleNamespace(
        db=db,
        client=FakeClient(),
        event_widgets={},
        pub_key=None,  # logged out: social rows build inert
        show_profile=lambda *a, **k: None,
        show_thread=lambda *a, **k: None,
        add_toast=lambda *a, **k: None,
        trust_reveal=lambda *a, **k: None,
        content_nav=types.SimpleNamespace(push=lambda *a: None, pop=lambda *a: None),
    )


# -- fixtures -------------------------------------------------------------------
PUB = "a" * 64
POST_ID = "d" * 64
TS = 1763000000

POST = {
    "id": POST_ID,
    "pubkey": PUB,
    "kind": 1,
    "created_at": TS,
    "tags": [],
    "content": "a post with historical engagement stored in the DB",
    "sig": "",
}
CLEAN_ID = "c" * 64
CLEAN = {
    "id": CLEAN_ID,
    "pubkey": PUB,
    "kind": 1,
    "created_at": TS + 1,
    "tags": [],
    "content": "a post nobody engaged with",
    "sig": "",
}

# 3 kind-7 authors: 'e' plain like, 'f' likes then unlikes (nets 0), and
# TWO emoji reactions (❤ and 👀, audit item 3) — the emoji bucket must NOT
# inflate the heart label. One repost, two replies. Expected likes = 1.
ENGAGEMENT = [
    {
        "id": "1" * 64,
        "pubkey": "e" * 64,
        "kind": 7,
        "created_at": TS + 2,
        "tags": [["e", POST_ID], ["p", PUB]],
        "content": "+",
        "sig": "",
    },
    {
        "id": "2" * 64,
        "pubkey": "f" * 64,
        "kind": 7,
        "created_at": TS + 3,
        "tags": [["e", POST_ID], ["p", PUB]],
        "content": "+",
        "sig": "",
    },
    {
        "id": "3" * 64,
        "pubkey": "f" * 64,
        "kind": 7,
        "created_at": TS + 9,
        "tags": [["e", POST_ID], ["p", PUB]],
        "content": "-",
        "sig": "",
    },
    {
        "id": "4" * 64,
        "pubkey": "0" * 64,
        "kind": 7,
        "created_at": TS + 4,
        "tags": [["e", POST_ID], ["p", PUB]],
        "content": "❤",
        "sig": "",
    },
    {
        "id": "5" * 64,
        "pubkey": "1" * 64,
        "kind": 6,
        "created_at": TS + 5,
        "tags": [["e", POST_ID], ["p", PUB]],
        "content": "",
        "sig": "",
    },
    {
        "id": "6" * 64,
        "pubkey": "2" * 64,
        "kind": 1,
        "created_at": TS + 6,
        "tags": [["e", POST_ID], ["p", PUB]],
        "content": "reply one",
        "sig": "",
    },
    {
        "id": "7" * 64,
        "pubkey": "3" * 64,
        "kind": 1,
        "created_at": TS + 7,
        "tags": [["e", POST_ID], ["p", PUB]],
        "content": "reply two",
        "sig": "",
    },
    {
        "id": "8" * 64,
        "pubkey": "4" * 64,
        "kind": 7,
        "created_at": TS + 8,
        "tags": [["e", POST_ID], ["p", PUB]],
        "content": "\U0001f440",
        "sig": "",
    },
]


def main():
    db_mod, pw_mod = _load_modules()
    db = db_mod.Database()
    # Guard (house rule): GLib caches XDG dirs on the FIRST call, so the env
    # var above only works because it is set before any gi import. If that
    # ever regresses, refuse to write fixture rows into the real dev DB.
    if not db.db_path.startswith(_TMPDIR):
        print(f"ABORT: Database resolved {db.db_path} outside {_TMPDIR}")
        sys.exit(1)
    db.save_event(POST)
    db.save_event(CLEAN)
    for ev in ENGAGEMENT:
        db.save_event(ev)

    mw = make_main_window(db)

    # 1. The boot-loaded card: tallies on the labels AT CONSTRUCTION —
    #    no thread was ever opened, no live sub is running.
    w = pw_mod.PostWidget(mw, PUB, POST["content"], POST_ID, POST["tags"])
    got = (
        w.lbl_likes.get_label(),
        w.lbl_reposts.get_label(),
        w.lbl_replies.get_label(),
    )
    assert got == ("1", "1", "2"), "seeded labels wrong: %r" % (got,)
    print("PASS: labels seeded from DB before any thread open: %r" % (got,))

    # 1b. EMOJI-TALLY (audit item 3): the two stored emoji reactions
    #     render as a compact chip, and did NOT inflate the heart label
    #     (assertion 1: likes stayed 1, not 3).
    chip = w.lbl_reactions
    assert chip.get_visible(), "emoji chip hidden despite stored emoji reactions"
    chip_text = chip.get_label()
    assert chip_text == "\u2764 1  \U0001f440 1", "emoji chip wrong: %r" % (chip_text,)
    print(f"PASS: emoji chip rendered: {chip_text!r} (heart label stayed 1)")

    # 2. The client session base carries the same tallies (live totals
    #    increment on top of this instead of clobbering it).
    base = mw.client.metrics.get(POST_ID) or {}
    assert base.get("likes") == 1, "client base not seeded: %r" % (base,)
    assert base.get("reposts") == 1 and base.get("replies") == 2, (
        "client base not seeded: %r" % (base,)
    )
    assert base.get("reactions") == {"\u2764": 1, "\U0001f440": 1}, (
        "client base missing reactions: %r" % (base,)
    )
    print("PASS: client metrics base seeded: %r" % (base,))

    # 3. Unlike nets to zero per author in the SEEDED path (audit item 1):
    #    author f's '+' then '-' pair is absent from the like count, and
    #    the emoji bucket tallies per normalized glyph (audit item 3).
    tallies = db.engagement_tallies_for_events([POST_ID])
    assert tallies[POST_ID]["likes"] == 1, tallies
    assert tallies[POST_ID]["reactions"] == {"\u2764": 1, "\U0001f440": 1}, tallies
    print("PASS: like->unlike pair nets to zero; emoji tallied separately")

    # 4. Invariant: a post with no stored engagement keeps its 0 labels.
    w2 = pw_mod.PostWidget(mw, PUB, CLEAN["content"], CLEAN_ID, CLEAN["tags"])
    got2 = (
        w2.lbl_likes.get_label(),
        w2.lbl_reposts.get_label(),
        w2.lbl_replies.get_label(),
    )
    assert got2 == ("0", "0", "0"), "clean card not zero: %r" % (got2,)
    assert not w2.lbl_reactions.get_visible(), "clean card shows an emoji chip"
    assert POST_ID not in mw.client.metrics or mw.client.metrics[POST_ID]["likes"] == 1
    print("PASS: card with no stored engagement keeps 0 labels + hidden chip")

    print("ALL PASS")


if __name__ == "__main__":
    main()

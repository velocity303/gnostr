#!/usr/bin/env python3
"""NIP-30 emoji-palette tier-2 harness (t_03708a62).

Builds a REAL PostWidget under real GTK (logged-in FakeWindow) and drives the
like-button long-press through REAL signal delivery (house rule: emit real
signals, never call handlers directly):

  1. a GestureLongPress is attached to btn_like (spy captured at construction);
  2. emitting "pressed" on it opens the real Gtk.Popover palette (lazy build);
  3. the popover holds the 8 palette emoji buttons in a 4x2 grid;
  4. emitting "clicked" on one button publishes kind-7 content=emoji +
     emj=:shortcode: through the real handler chain, pops the palette down,
     toasts, and NEVER touches the heart counter;
  5. the tap path still works: emitting "clicked" on btn_like publishes the
     plain '+' like with no emj (click + long-press coexist on one button).

Standalone script (never collected by pytest — conftest collect_ignore_glob).
Self-skips with exit 77 (meson "skip") when gi/GTK4/Adw/Gst or a display is
missing — never a false green. Run: xvfb-run /usr/bin/python3 tests/
test_nip30_palette_gtk_real.py
"""

import os
import sys
import tempfile
import types

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    gi.require_version("Gst", "1.0")
    from gi.repository import Gtk, Adw, GLib
except (ImportError, ValueError):
    sys.exit(77)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_ROOT, "src")

MY_PK = "ab" * 32
AUTHOR = "cd" * 32
EVENT_ID = "ef" * 32
TS = 1765000000


def _load_modules():
    """Load the real post_widget through a synthetic `gnostr` package (the real
    package __init__ pulls main/ui/__init__ and a compiled GResource that is
    absent outside an installed build — same stub contract as the cw harness)."""
    pkg = types.ModuleType("gnostr")
    pkg.__path__ = [os.path.join(_SRC, "gnostr")]
    sys.modules["gnostr"] = pkg
    ui = types.ModuleType("gnostr.ui")
    ui.__path__ = [os.path.join(_SRC, "gnostr", "ui")]
    sys.modules["gnostr.ui"] = ui
    util = types.ModuleType("gnostr.util")
    util.__path__ = [os.path.join(_SRC, "gnostr", "util")]
    sys.modules["gnostr.util"] = util

    def _load(mod_name, rel_path):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            mod_name, os.path.join(_SRC, rel_path)
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod

    _load("gnostr.nip36", os.path.join("gnostr", "nip36.py"))
    pw = _load("gnostr.ui.post_widget", os.path.join("gnostr", "ui", "post_widget.py"))
    _load("gnostr.util.collapse", os.path.join("gnostr", "util", "collapse.py"))
    db = _load("gnostr.database", os.path.join("gnostr", "database.py"))
    return pw, db


def settle(ms):
    loop = GLib.MainLoop()
    GLib.timeout_add(ms, loop.quit)
    loop.run()


class SpyLongPress(Gtk.GestureLongPress):
    """Captures every GestureLongPress constructed AFTER the patch, so the
    harness can find the one whose get_widget() is btn_like and emit a real
    'pressed' on it (PR #124 gesture-spy pattern)."""

    instances = []

    def __init__(self):
        super().__init__()
        SpyLongPress.instances.append(self)


class FakeClient:
    def __init__(self):
        self.reactions = []

    def connect(self, *a, **k):
        pass

    def disconnect(self, *a, **k):
        pass

    def fetch_profile(self, *a, **k):
        pass

    def trust_shield_decide(self, *a, **k):
        return None

    def publish_reaction(self, target_event_id, target_pubkey, content="+", emj=None):
        self.reactions.append((target_event_id, target_pubkey, content, emj))
        return True


class FakeWindow:
    """MainWindow surface PostWidget touches during construction + the two
    recorder hooks the palette path uses (client.publish_reaction, add_toast).
    pub_key is SET — the like long-press is wired only when logged in."""

    def __init__(self, db):
        self.db = db
        self.client = FakeClient()
        self.event_widgets = {}
        self.pub_key = MY_PK
        self.active_feed_type = "global"
        self.content_nav = types.SimpleNamespace(
            can_pop=lambda: False, pop_top=lambda: None
        )
        self.toasts = []

    def show_profile(self, *a, **k):
        pass

    def show_thread(self, *a, **k):
        pass

    def trust_reveal(self, *a, **k):
        pass

    def add_toast(self, toast):
        self.toasts.append(toast)


def _grid_buttons(grid):
    out = []
    for row in range(2):
        for col in range(4):
            child = grid.get_child_at(col, row)
            if child is not None:
                out.append(child)
    return out


def main():
    Adw.init()
    pw_mod, db_mod = _load_modules()
    PostWidget = pw_mod.PostWidget
    palette = list(pw_mod.REACTION_PALETTE)

    failed = 0

    def check(name, cond, detail=""):
        nonlocal failed
        if cond:
            print("PASS: %s" % name)
        else:
            failed += 1
            print("FAIL: %s%s" % (name, (" (%s)" % detail) if detail else ""))

    # Isolated DB (house pattern: redirect GLib.get_user_data_dir itself).
    data_home = tempfile.mkdtemp(prefix="gnostr-nip30-db-")
    GLib.get_user_data_dir = lambda: data_home
    db = db_mod.Database()
    check("harness DB isolated", db.db_path.startswith(data_home), db.db_path)

    # Patch the spy BEFORE the widget is built so the real __init__ wiring
    # constructs spy gestures (card-level long-press included; disambiguated
    # below via get_widget()).
    Gtk.GestureLongPress = SpyLongPress

    mw = FakeWindow(db)
    win = Adw.Window(title="gnostr NIP-30 palette harness")
    win.set_default_size(540, 700)
    feed = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    page = Gtk.ScrolledWindow()
    page.set_child(feed)
    win.set_content(page)

    pw = PostWidget(
        mw, AUTHOR, "NIP-30 palette harness post", EVENT_ID, [], created_at=TS
    )
    feed.append(pw)
    win.present()
    settle(700)

    # ---- 1. the like button carries a real long-press gesture ------------
    like_gestures = [g for g in SpyLongPress.instances if g.get_widget() is pw.btn_like]
    check(
        "exactly one GestureLongPress on btn_like",
        len(like_gestures) == 1,
        "found %d" % len(like_gestures),
    )
    check(
        "palette is lazy (not built at construction)",
        getattr(pw, "_emoji_palette", None) is None,
    )

    # ---- 2. real 'pressed' emission opens the palette --------------------
    like_gestures[0].emit("pressed", 10.0, 10.0)
    settle(300)
    pop = getattr(pw, "_emoji_palette", None)
    check("palette built on long-press", isinstance(pop, Gtk.Popover))
    check(
        "palette anchored to btn_like",
        pop is not None and pop.get_parent() is pw.btn_like,
    )
    check("palette popped up", pop is not None and pop.get_visible())

    # ---- 3. the grid holds the 8 palette emoji buttons -------------------
    grid = pop.get_child() if pop is not None else None
    check("palette child is a Gtk.Grid", isinstance(grid, Gtk.Grid))
    buttons = _grid_buttons(grid) if grid is not None else []
    check("palette has 8 emoji buttons", len(buttons) == 8, "found %d" % len(buttons))
    labels = [b.get_label() for b in buttons]
    check(
        "button labels match the palette in order",
        labels == [e for e, _s in palette],
        repr(labels),
    )

    heart_before = pw.lbl_likes.get_label()

    # ---- 4. real 'clicked' on the fire button publishes content+emj ------
    fire_btn = next(b for b in buttons if b.get_label() == "🔥")
    fire_btn.emit("clicked")
    settle(300)
    check(
        "fire click published exactly one reaction",
        len(mw.client.reactions) == 1,
        repr(mw.client.reactions),
    )
    if mw.client.reactions:
        ev_id, pk, content, emj = mw.client.reactions[0]
        check("published kind-7 content is the emoji", content == "🔥", content)
        check("published emj shortcode is colon-wrapped", emj == ":fire:", repr(emj))
        check("published against this card", ev_id == EVENT_ID and pk == AUTHOR)
    check("palette popped down after publish", pop.get_visible() is False)
    check(
        "success toast shown",
        any(t.get_title() == "Reacted 🔥" for t in mw.toasts),
        repr([t.get_title() for t in mw.toasts]),
    )
    check(
        "heart counter untouched by emoji",
        pw.lbl_likes.get_label() == heart_before,
        "%r -> %r" % (heart_before, pw.lbl_likes.get_label()),
    )

    # ---- 5. tap path intact: '+' like with no emj -------------------------
    pw.btn_like.emit("clicked")
    settle(300)
    check(
        "tap still publishes a plain like",
        len(mw.client.reactions) == 2,
        repr(mw.client.reactions),
    )
    if len(mw.client.reactions) == 2:
        _ev, _pk, content, emj = mw.client.reactions[1]
        check(
            "tap content is '+' with no emj",
            content == "+" and emj is None,
            repr(mw.client.reactions[1]),
        )

    # ---- 6. reopening reuses the same popover (lazy contract) -------------
    pop_count_before = len(
        [g for g in SpyLongPress.instances if g.get_widget() is pw.btn_like]
    )
    like_gestures[0].emit("pressed", 10.0, 10.0)
    settle(300)
    check(
        "reopen reuses the same popover", pw._emoji_palette is pop and pop.get_visible()
    )
    check(
        "no extra gesture leaked",
        len([g for g in SpyLongPress.instances if g.get_widget() is pw.btn_like])
        == pop_count_before,
    )

    win.destroy()
    print("HARNESS %s" % ("FAILED" if failed else "PASS"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

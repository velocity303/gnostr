"""Real-GTK thumb-pipeline harness (link-enrichment-v1 Slice D).

Tier-1 (test_thumb_cache.py / test_thumb_scheduler.py) proves the cache and
debounce contracts headless; this harness proves the parts mocks cannot:

  1. Placeholder BEFORE load: a fresh card shows the icon, zero Gtk.Picture.
  2. Texture swap AFTER a (faked-network) fetch: a Gtk.Picture lands inside
     the FIXED 120x68 slot and the slot measures 120x68 before AND after —
     zero layout shift (spec §6.4).
  3. Zero fetch during scroll: with the real GLib timer, ticks that never
     settle fetch nothing; one sweep fires 150 ms after the last tick.
  4. Visibility window: a card beyond viewport+1 viewport is not fetched.
  5. Offline degrades to a plain card: a failing fetch leaves the icon
     placeholder, NO image-missing icon, no error UI, and the URL is
     negative-cached (no retry on the next sweep).
  6. Disk tier warm restart: after clearing the memory cache (simulated
     restart), the same ThumbCache serves the texture with ZERO network
     calls (the §6.4 "network per thumb <= 1 GET/session" line).
  7. The thumb GET uses the 10 s timeout (budget table).

Standalone run (NOT under the pytest suite — conftest mocks gi):
    xvfb-run -a python3 tests/test_link_thumb_gtk_real.py
Skips cleanly with exit code 77 (meson "skip") when real GTK4/Adw or a
display is unavailable.
"""

import os
import sys
import tempfile
import types

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import Adw, GLib, GdkPixbuf, Gtk
except Exception as e:
    print("SKIP: real GTK4/Adw unavailable (%s)" % e)
    sys.exit(77)

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    print("SKIP: no display (run under xvfb-run)")
    sys.exit(77)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "gnostr")
sys.path.insert(0, os.path.join(ROOT, "src"))

criticals = []


def _log_handler(domain, level, message, user_data):
    criticals.append("%s: %s" % (domain, message.strip()))


GLib.log_set_handler(
    None,
    GLib.LogLevelFlags.LEVEL_ERROR | GLib.LogLevelFlags.LEVEL_CRITICAL,
    _log_handler,
    None,
)

# Stub the gnostr package so the REAL modules load without running
# gnostr/__init__ (which needs a compiled GResource). Unlike the slice-C
# harness this one does NOT stub the renderer: the disk tier lives in the
# real ImageLoader, so only the NETWORK is faked (fake opener below).
_gp = types.ModuleType("gnostr")
_gp.__path__ = [SRC]
sys.modules["gnostr"] = _gp
_ui = types.ModuleType("gnostr.ui")
_ui.__path__ = [os.path.join(SRC, "ui")]
sys.modules["gnostr.ui"] = _ui

import gnostr.renderer as renderer  # noqa: E402  (real ImageLoader)
from gnostr.ui.link_card import LinkCard  # noqa: E402
from gnostr.ui.thumb_scheduler import ThumbScheduler  # noqa: E402
from gnostr.util.linkmeta import classify  # noqa: E402
from gnostr.util.thumb_cache import ThumbCache  # noqa: E402

# A real 320x180 JPEG (what i.ytimg.com/mqdefault actually is) generated
# locally — the decode path is the real GdkPixbuf/Gdk.Texture code.
_pix = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 320, 180)
_pix.fill(0xFF3366CC)
_ok, JPEG = _pix.save_to_bufferv("jpeg")

YT1 = "https://youtu.be/dQw4w9WgXcQ"
BAD = "https://youtu.be/BxBADBADBAD"  # fetch always fails (offline sim)
FAR = "https://youtu.be/AAAAAAAAAAA"  # beyond viewport+margin: never fetched


class _Resp:
    def __init__(self, data):
        self._d = data

    def read(self, n=-1):
        return self._d if n is None or n < 0 else self._d[:n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Opener:
    """Fake proxy_opener.proxy_opener(): serves JPEG for every URL except
    the BAD video, which raises like a dead network."""

    def __init__(self):
        self.calls = []
        self.timeouts = []

    def open(self, req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        self.calls.append(url)
        self.timeouts.append(timeout)
        if "BxBADBADBAD" in url:
            raise OSError("simulated offline")
        return _Resp(JPEG)


OPENER = _Opener()
renderer.proxy_opener.proxy_opener = lambda: OPENER

failures = []


def check(name, cond):
    print(("PASS" if cond else "FAIL") + ": " + name)
    if not cond:
        failures.append(name)


def pump(ms):
    loop = GLib.MainLoop()
    GLib.timeout_add(ms, loop.quit)
    loop.run()


def _descendants(widget, pred):
    out = []
    w = widget.get_first_child()
    while w is not None:
        if pred(w):
            out.append(w)
        out.extend(_descendants(w, pred))
        w = w.get_next_sibling()
    return out


def pictures(card):
    return _descendants(card._thumb_slot, lambda w: isinstance(w, Gtk.Picture))


def icons(card):
    return _descendants(card._thumb_slot, lambda w: isinstance(w, Gtk.Image))


def slot_size(card):
    mn = card._thumb_slot.measure(Gtk.Orientation.HORIZONTAL, -1)
    mv = card._thumb_slot.measure(Gtk.Orientation.VERTICAL, -1)
    return (mn[0], mv[0])


Adw.init()
tmpdir = tempfile.mkdtemp(prefix="gnostr-thumb-harness-")
renderer.ImageLoader._thumb_disk_cache = ThumbCache(tmpdir)
cache = renderer.ImageLoader._thumb_disk_cache

win = Gtk.Window()
win.set_default_size(360, 400)
scrolled = Gtk.ScrolledWindow()
scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
scrolled.set_child(box)
win.set_child(scrolled)
sched = ThumbScheduler(scrolled)

card1 = LinkCard(YT1, "Never Gonna Give You Up", win)
card_bad = LinkCard(BAD, "Broken thumb", win)
spacer = Gtk.Box()
spacer.set_size_request(10, 1500)
card_far = LinkCard(FAR, "Far below", win)
for c in (card1, card_bad, spacer, card_far):
    box.append(c)
    if isinstance(c, LinkCard):
        sched.register(c)

# --- 1. placeholder before load -----------------------------------------
check("slot measures 120x68 before load", slot_size(card1) == (120, 68))
check("icon placeholder present before load", len(icons(card1)) == 1)
check("no texture before load", pictures(card1) == [])
check("no network before settle", OPENER.calls == [])

win.present()
pump(700)  # map -> debounce (150 ms) -> sweep -> worker -> idle_add swap

# --- 2. texture swap after fake fetch ------------------------------------
check("texture swapped in after fetch", len(pictures(card1)) == 1)
check("slot still 120x68 after swap (zero shift)", slot_size(card1) == (120, 68))
thumb1 = classify(YT1).thumb_url
check("thumb GET went through the shared opener", thumb1 in OPENER.calls)
check("thumb GET used the 10 s timeout", set(OPENER.timeouts) == {10})
check("disk tier written", os.path.exists(cache.path_for(thumb1)))

# --- 3. visibility window -------------------------------------------------
check(
    "far card not fetched (viewport+1 margin)",
    classify(FAR).thumb_url not in OPENER.calls,
)
check("far card still placeholder", pictures(card_far) == [])

# --- 4. offline degrades to a plain card ----------------------------------
bad_thumb = classify(BAD).thumb_url
check("failed fetch: no texture", pictures(card_bad) == [])
check("failed fetch: icon kept", len(icons(card_bad)) == 1)
check(
    "failed fetch: NO image-missing swap",
    not any(
        (i.get_gicon() is not None and "image-missing" in str(i.get_gicon()))
        for i in icons(card_bad)
    ),
)
check("failed fetch: negative-cached", cache.is_negative(bad_thumb))
n_before = len(OPENER.calls)
sched.sweep()
pump(200)
check("negative cache: no retry on next sweep", len(OPENER.calls) == n_before)

# --- 5. warm restart: disk tier serves with zero network ------------------
with renderer.ImageLoader._cache_lock:
    renderer.ImageLoader._cache.clear()
with renderer.ImageLoader._ongoing_lock:
    renderer.ImageLoader._ongoing.clear()
card2 = LinkCard(YT1, "Never Gonna Give You Up", win)
box.insert_child_after(card2, card1)
sched.register(card2)
n_before = len(OPENER.calls)
sched.sweep()
pump(400)
check("restart: texture from disk", len(pictures(card2)) == 1)
check("restart: zero network calls", len(OPENER.calls) == n_before)

# --- 6. real-timer debounce: zero fetch during scroll ---------------------
win2 = Gtk.Window()
win2.set_default_size(360, 400)
scrolled2 = Gtk.ScrolledWindow()
box2 = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
scrolled2.set_child(box2)
win2.set_child(scrolled2)
sched2 = ThumbScheduler(scrolled2)
spy = LinkCard(YT1, "x", win2)
swaps = []
_orig = spy.ensure_thumb
spy.ensure_thumb = lambda: (swaps.append(1), _orig())
box2.append(spy)
sched2.register(spy)
win2.present()
pump(300)  # let win2 allocate; the map-time tick settles once first
swaps.clear()
for _ in range(6):  # a flick: ticks keep arriving, never settles
    sched2.note_scroll()
    pump(30)
check("zero fetch during scroll (real timer)", swaps == [])
sched2.note_scroll()
pump(80)  # still under the 150 ms settle
check("no early fire under 150 ms", swaps == [])
pump(250)  # past the settle
check("one sweep after settle", len(swaps) == 1)

check("no GTK criticals", criticals == [])
if criticals:
    print("\n".join(criticals))

win.destroy()
if failures:
    print("\n%d FAILURE(S): %s" % (len(failures), ", ".join(failures)))
    sys.exit(1)
print("\nALL CHECKS PASSED")

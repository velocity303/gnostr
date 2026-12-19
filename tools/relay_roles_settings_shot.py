#!/usr/bin/env python3
"""GNOSTR-RELAY-ROLES settings evidence (tier-2, standalone — NOT pytest).

Renders the REAL RelayPreferencesWindow + SearchDialog under xvfb with a
fake client and captures three PNGs into docs/screenshots/:

  relay-roles-settings.png     relays page: Read/Write/Search switches in
                               the row expander (Search ON) + role summary
  relay-roles-nip11-seeds.png  scrolled page: opt-in 'Suggested search
                               relays' seed rows + the NIP-11 NIP-50
                               capability row (advertised vs warning)
  search-no-relays-hint.png    Search dialog typing a text query with no
                               search-role relay -> inline hint copy

Usage (system python has real gi; the venv one does not):
  xvfb-run -a -s "-screen 0 640x900x24" /usr/bin/python3 \
      tools/relay_roles_settings_shot.py
"""

import os
import subprocess
import sys
import tempfile

_TMPDIR = tempfile.mkdtemp(prefix="gnostr-relayroles-shots-")
os.environ["XDG_DATA_HOME"] = os.path.join(_TMPDIR, "data")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVIDENCE = os.path.join(ROOT, "docs", "screenshots")
os.makedirs(EVIDENCE, exist_ok=True)

# Same GSettings trick as test_relay_settings_gtk_real.py: the window reads
# proxy settings via Gio.Settings; missing schema = uncatchable g_error abort.
import shutil

_SCHEMA_DIR = os.path.join(_TMPDIR, "data", "glib-2.0", "schemas")
os.makedirs(_SCHEMA_DIR, exist_ok=True)
for _f in os.listdir(os.path.join(ROOT, "data")):
    if _f.endswith(".gschema.xml"):
        shutil.copy(os.path.join(ROOT, "data", _f), _SCHEMA_DIR)
subprocess.run(["glib-compile-schemas", _SCHEMA_DIR], check=False)

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gio, GLib, Gtk
except Exception as e:
    print("SKIP: real GTK4/Adw unavailable (%s)" % e)
    sys.exit(77)

if not os.environ.get("DISPLAY"):
    print("SKIP: no display (run under xvfb-run)")
    sys.exit(77)

if os.path.join(ROOT, "src") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "src"))

import importlib.util
import types

_pkg = types.ModuleType("gnostr")
_pkg.__path__ = [os.path.join(ROOT, "src", "gnostr")]
sys.modules["gnostr"] = _pkg
_ui = types.ModuleType("gnostr.ui")
_ui.__path__ = [os.path.join(ROOT, "src", "gnostr", "ui")]
sys.modules["gnostr.ui"] = _ui
_util = types.ModuleType("gnostr.util")
_util.__path__ = [os.path.join(ROOT, "src", "gnostr", "util")]
sys.modules["gnostr.util"] = _util


def _load(name, relpath):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(ROOT, "src", "gnostr", relpath)
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


import gnostr.relay_entries as relay_entries  # noqa: E402  (pure module)

_pkg.relay_entries = relay_entries
_load("gnostr.nostr_utils", "nostr_utils.py")
_load("gnostr.key_manager", "key_manager.py")
_load("gnostr.proxy_settings", "proxy_settings.py")
_load("gnostr.key_health", "key_health.py")
_load("gnostr.util.tor_state", "util/tor_state.py")
groups = _load("gnostr.groups", "groups.py")
_pkg.groups = groups
dialogs = _load("gnostr.dialogs", "dialogs.py")

# NIP-11 stub: damus advertises NIP-50 (subtitle 'Advertised'); nos.lol has
# a doc WITHOUT it (the warning path). No network in an evidence shot; peek
# answers both so the 'Checking…' background branch never fires.
_DOC50 = {"supported_nips": [0, 11, 50]}
_DOC_NO50 = {"supported_nips": [0, 11, 23]}
groups.peek_nip11 = lambda url: (
    (_DOC50, 0) if url == DAMUS else (_DOC_NO50, 0) if url == NOS else None
)
groups.fetch_nip11 = lambda url: None

DAMUS = "wss://relay.damus.io"
NOS = "wss://nos.lol"
ONION = "wss://parkerisparkingisparke.onion"


class FakeDb:
    """Explicit shapes where the settings builder indexes/iterates a
    specific type; permissive [] fallback for everything else."""

    _EXPLICIT = {
        "get_mute_sets": {},
        "get_disabled_mute_sets": set(),
        "get_friend_mute_lists": {},
        "zaps_received": [],
        "get_subscribed_mute_sets": [],
        "zap_month_spent": 0,
        "get_mute_state": {},
        "get_profile": None,
    }

    def __getattr__(self, name):
        def _f(*a, **k):
            v = FakeDb._EXPLICIT.get(name, [])
            return list(v) if isinstance(v, list) else v

        return _f


class FakeClient:
    def __init__(self):
        self.db = FakeDb()
        self.relay_entries = [
            {"url": DAMUS, "roles": ["read", "write", "search"], "enabled": True},
            {"url": NOS, "roles": ["read", "search"], "enabled": True},
            {"url": ONION, "roles": ["write", "dm"], "enabled": False},
        ]
        self.relay_urls = {e["url"] for e in self.relay_entries if e["enabled"]}
        self.relay_log = []
        self.relay_status = {}
        self.relay_last_error = {}
        self.relay_last_publish = {}
        self.settings_page = "relays"
        self.my_pubkey = "a" * 64
        self.calls = []
        self._handlers = {}

    def connect(self, signal, fn):
        self._handlers.setdefault(signal, []).append(fn)

    def emit(self, signal, *a):
        for fn in self._handlers.get(signal, []):
            fn(self, *a)

    def set_settings_page(self, page_id):
        self.calls.append(("settings_page", page_id))

    def set_relay_roles(self, url, roles):
        self.calls.append(("roles", url, tuple(roles)))

    def set_relay_enabled(self, url, enabled):
        self.calls.append(("enabled", url, enabled))

    def move_relay_entry(self, url, delta):
        return True

    def remove_relay_entry(self, url):
        return True

    def add_relay_entry(self, url, roles=None):
        self.calls.append(("add", url, tuple(roles or [])))
        return True

    def search_text(self, q):
        return None  # no search-role relay path -> inline hint


class App(Adw.Application):
    def __init__(self):
        super().__init__(
            application_id="tech.livingonlinux.gnostr.relayroletest",
            flags=Gio.ApplicationFlags.NON_UNIQUE,
        )
        self._failed = False

    def do_activate(self):
        try:
            self._activate()
        except Exception:
            import traceback

            traceback.print_exc()
            self._failed = True
            self.quit()
        return True

    def _activate(self):
        win = Gtk.ApplicationWindow(application=self)
        win.set_default_size(360, 720)
        self.main_win = win
        self.client = FakeClient()
        win.client = self.client
        self.dlg = dialogs.RelayPreferencesWindow(self.client, win)
        self.dlg.set_default_size(360, 720)
        win.present()
        self.dlg.present()
        GLib.timeout_add_seconds(30, self._watchdog)
        GLib.timeout_add(250, self._step_expand)
        return True

    def _watchdog(self):
        print("TIMEOUT: driver did not finish in 30s")
        self._failed = True
        self.quit()
        return False

    def _step(self, fn, ms=220):
        GLib.timeout_add(ms, lambda: self._safe(fn))
        return False

    def _safe(self, fn):
        try:
            fn()
        except Exception:
            import traceback

            traceback.print_exc()
            self._failed = True
            self.quit()
        return False

    def _step_expand(self):
        self.dlg.set_visible_page(self.dlg.relays_page)
        return self._step(self._expand)

    def _expand(self):
        row = self.dlg.relay_rows[NOS]["row"]
        row.set_expanded(True)
        try:
            self.dlg._fill_details(NOS)
        except Exception:
            pass
        self.dlg._fill_nip50(NOS)
        self.dlg._fill_nip50(DAMUS)
        return self._step(self._shot1, 400)

    def _shot1(self):
        self._capture(os.path.join(EVIDENCE, "relay-roles-settings.png"))
        # scroll the relays page to its bottom so the NIP-11 warning at the
        # tail of the expanded row + the seed group become visible
        self._scroll_relays()
        return self._step(self._shot1b, 400)

    def _scroll_relays(self):
        def find_sw(w, acc=None):
            acc = [] if acc is None else acc
            if isinstance(w, Gtk.ScrolledWindow):
                acc.append(w)
            child = w.get_first_child() if isinstance(w, Gtk.Widget) else None
            while child:
                find_sw(child, acc)
                child = child.get_next_sibling()
            return acc

        for sw in find_sw(self.dlg.relays_page):
            adj = sw.get_vadjustment()
            if adj is not None:
                adj.set_value(adj.get_upper() - adj.get_page_size())

    def _shot1b(self):
        self._capture(os.path.join(EVIDENCE, "relay-roles-nip11-seeds.png"))
        return self._step(self._search_dialog)

    def _search_dialog(self):
        self.dlg.set_visible(False)
        self.sdlg = dialogs.SearchDialog(self.main_win)
        self.sdlg.set_default_size(460, 420)
        self.sdlg.entry.set_text("hopstr and linux")
        self.sdlg.on_search()
        self.sdlg.present()
        return self._step(self._shot2, 400)

    def _shot2(self):
        self._capture(os.path.join(EVIDENCE, "search-no-relays-hint.png"))
        print("DONE: wrote evidence shots")
        self.quit()
        return False

    def _capture(self, path):
        # ImageMagick x11 grab of the whole virtual screen (window is the
        # only thing on it; see gnostr-flatpak-gui-evidence skill).
        r = subprocess.run(["import", "-window", "root", path], capture_output=True)
        if r.returncode != 0 or not os.path.exists(path):
            raise RuntimeError("capture failed: %s" % r.stderr.decode())
        print("shot:", path, os.path.getsize(path), "bytes")


app = App()
_code = app.run([])
sys.exit(1 if getattr(app, "_failed", False) else _code)

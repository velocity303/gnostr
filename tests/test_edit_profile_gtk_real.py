#!/usr/bin/env python3
"""EditProfileDialog tier-2 real-GTK harness (never pytest-collected;
conftest ignores *_gtk_real.py — run standalone:

    xvfb-run -a /usr/bin/python3 tests/test_edit_profile_gtk_real.py

Regression for the device-evidence crash (t_c220a706): GTK >= 4.24 parents
add_suffix() children to an internal box, so ent_picture.get_parent() is a
Box, not the Adw.ActionRow — the old shortcut raised AttributeError inside
EditProfileDialog.__init__, which crashed onboarding _finish() for every
new account (profile dialog never appeared, wizard never armed). No mock
test could catch this: test_welcome.py drives a fake dialog object.

Checks (real widget tree, no mocks):
  1. EditProfileDialog constructs without raising.
  2. the Upload… button is present in the tree;
  3. it hangs off the SAME Adw.ActionRow that contains ent_picture
     (i.e. it really landed in the row suffix, not dropped on the floor);
  4. no Gtk criticals during construction.

Self-skips with exit 77 when GTK4/Adw or a display is absent.
"""

import pathlib
import sys
import types

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, GLib, Gtk
except Exception:
    sys.exit(77)

try:
    if not Gtk.init_check():
        sys.exit(77)
except Exception:
    sys.exit(77)

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "gnostr"

# ---------------------------------------------------------------------------
# Stub packages (house pattern, cf. test_ww_fyp1_gtk_real): importing the
# real gnostr package runs __init__ -> window.ui, a compiled GResource that
# is absent outside an installed build. dialogs.py's heavy siblings
# (nostr_utils/key_manager/search_core/util.collapse) are stubbed — this
# harness drives construction only, not protocol code. vocab loads REAL.
# ---------------------------------------------------------------------------

_pkg = types.ModuleType("gnostr")
_pkg.__path__ = [str(SRC)]
sys.modules["gnostr"] = _pkg

_nu = types.ModuleType("gnostr.nostr_utils")
_nu.hex_to_npub = lambda pk: "npub1stub"
sys.modules["gnostr.nostr_utils"] = _nu

_km = types.ModuleType("gnostr.key_manager")


class KeyManager:
    @staticmethod
    def load_key():
        return None


_km.KeyManager = KeyManager
sys.modules["gnostr.key_manager"] = _km

_sc = types.ModuleType("gnostr.search_core")
sys.modules["gnostr.search_core"] = _sc

_util = types.ModuleType("gnostr.util")
_util.__path__ = [str(SRC / "util")]
_collapse = types.ModuleType("gnostr.util.collapse")
_util.collapse = _collapse
sys.modules["gnostr.util"] = _util
sys.modules["gnostr.util.collapse"] = _collapse


def _load(name, path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


vocab = _load("gnostr.vocab", SRC / "vocab.py")
dialogs = _load("gnostr.dialogs", SRC / "dialogs.py")

# ---------------------------------------------------------------------------
# Gtk critical/error spy (house pattern: criticals are invisible to stdout).
# ---------------------------------------------------------------------------

CRITICALS = []


def _log_spy(_domain, level, message, _user_data):
    if level in (GLib.LogLevelFlags.LEVEL_CRITICAL, GLib.LogLevelFlags.LEVEL_ERROR):
        CRITICALS.append(message.strip())


GLib.log_set_handler(
    None,
    GLib.LogLevelFlags.LEVEL_ERROR | GLib.LogLevelFlags.LEVEL_CRITICAL,
    _log_spy,
    None,
)

FAILS = []


def check(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}: {name}{' :: ' + detail if detail else ''}")
    if not ok:
        FAILS.append(name)


def _walk(node):
    yield node
    child = node.get_first_child()
    while child is not None:
        yield from _walk(child)
        child = child.get_next_sibling()


def _ancestors(widget):
    w = widget.get_parent()
    while w is not None:
        yield w
        w = w.get_parent()


Adw.init()

# ---------------------------------------------------------------------------
# 1) construction is the regression: __init__ raised AttributeError on
#    GTK >= 4.24 before the fix.
# ---------------------------------------------------------------------------

parent_win = Gtk.Window()
try:
    dlg = dialogs.EditProfileDialog(client=object(), parent=parent_win)
    built = True
except Exception as exc:  # noqa: BLE001 - the regression IS any exception
    built = False
    print(f"construction raised: {exc!r}")

check("EditProfileDialog constructs without raising", built)
if not built:
    print(f"SUMMARY: {len(FAILS)} failed")
    sys.exit(1)

# ---------------------------------------------------------------------------
# 2-3) the Upload… button must live in the picture row's suffix area:
#      same Adw.ActionRow that parents ent_picture's chain.
# ---------------------------------------------------------------------------

upload_btn = None
for w in _walk(dlg):
    if isinstance(w, Gtk.Button) and (w.get_label() or "") == "Upload…":
        upload_btn = w
        break
check("Upload… button present in dialog tree", upload_btn is not None)

if upload_btn is not None:
    pic_row = next(
        (a for a in _ancestors(dlg.ent_picture) if isinstance(a, Adw.ActionRow)), None
    )
    check("ent_picture sits inside an Adw.ActionRow", pic_row is not None)
    in_row = pic_row is not None and any(a is pic_row for a in _ancestors(upload_btn))
    check("Upload… button is in the picture row (suffix)", in_row)

# 4) quiet GTK
check("no Gtk criticals during construction", not CRITICALS, "; ".join(CRITICALS[:3]))

print(f"SUMMARY: {len(FAILS)} failed")
sys.exit(1 if FAILS else 0)

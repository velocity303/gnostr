"""Static guard: every Adw.EntryRow / Adw.PasswordEntryRow must live in a
GtkListBox (or an Adw.PreferencesGroup, which listboxes rows internally).

libadwaita 1.10 logs on map:
    AdwEntryRow 0x... placed into GtkBox 0x..., can only be placed into GtkListBox
FLX1 2026-12-12 caught exactly this for the group composer (groups_page)
and the longform comment composer (articles_page) while every mock stayed
green — Gtk.Box accepts any child, so only the real runtime complains.

CI runs only `pytest tests/` (the *_gtk_real harnesses are meson-only), so
this source scan is what keeps the whole app regression-proof for this bug
class (house pattern: test_adw_actionrow_api.py, test_dm_gtk422_api.py).

Detection (per file):
  * row vars      — names assigned from Adw.[Password]EntryRow(...)
  * placements    — <container>.append|add|prepend(<row var>) calls
  * container decl— the container variable's assignment call in the same
                    file: Gtk.ListBox / Adw.PreferencesGroup /
                    AdwPreferencesGroup OK; anything else flagged.
Placement via add_prefix/add_suffix decorates a row, never places one, so
it is not a placement site.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "gnostr"

ROW_CTORS = {"EntryRow", "PasswordEntryRow"}
PLACEMENT_METHODS = {"append", "add", "prepend"}
# Containers that legitimately listbox their rows (verified against the
# GNOME //51 runtime 2026-12-16: PreferencesGroup parents its rows with a
# GtkListBox and warns nothing).
OK_CONTAINERS = {"ListBox", "PreferencesGroup", "AdwPreferencesGroup"}


def _ctor_name(node):
    """Call func name for Adw.EntryRow(...) / Adw.PasswordEntryRow(...)."""
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _target_name(target):
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return None


def _scan_file(path):
    tree = ast.parse(path.read_text(), filename=str(path))
    row_vars = set()
    containers = {}
    placements = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            if isinstance(node.value, ast.Call):
                ctor = _ctor_name(node.value.func)
                if ctor in ROW_CTORS:
                    for t in node.targets:
                        name = _target_name(t)
                        if name:
                            row_vars.add(name)
                else:
                    for t in node.targets:
                        name = _target_name(t)
                        if name:
                            containers.setdefault(name, ctor or "unknown")
        elif isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Call):
            ctor = _ctor_name(node.value.func)
            name = _target_name(node.target)
            if name and ctor in ROW_CTORS:
                row_vars.add(name)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in PLACEMENT_METHODS and node.args:
                placed = _target_name(node.args[0])
                if placed and placed in row_vars:
                    container = _target_name(node.func.value)
                    placements.append((node.lineno, placed, container))

    problems = []
    for lineno, placed, container in placements:
        kind = containers.get(container)
        if kind is None:
            problems.append(
                f"{path.relative_to(SRC)}:{lineno}: {container}.append/add("
                f"{placed}) — container kind unresolvable; declare it as "
                f"Gtk.ListBox or Adw.PreferencesGroup so the scan can prove it"
            )
        elif kind not in OK_CONTAINERS:
            problems.append(
                f"{path.relative_to(SRC)}:{lineno}: {placed} placed into a "
                f"{kind} — AdwEntryRow can only be placed into GtkListBox "
                f"(libadwaita 1.10 runtime warning, FLX1 2026-12-12)"
            )
    return row_vars, placements, problems


def test_all_entryrows_placed_in_listboxes():
    all_rows = set()
    all_placements = 0
    problems = []
    for path in sorted(SRC.rglob("*.py")):
        rows, placements, file_problems = _scan_file(path)
        all_rows.update(f"{path.relative_to(SRC)}::{name}" for name in rows)
        all_placements += len(placements)
        problems.extend(file_problems)

    # Sanity floors: the scan must actually SEE the app's row sites, or a
    # silent scanner breakage would pass vacuously (12+ rows app-wide).
    assert (
        len(all_rows) >= 12
    ), "scan found only %d EntryRow creations — scanner drift?" % len(all_rows)
    assert all_placements >= len(all_rows), (
        "%d placements for %d created rows: every EntryRow needs a "
        "detectable placement site" % (all_placements, len(all_rows))
    )
    assert not problems, "AdwEntryRow outside a listboxing container:\n" + "\n".join(
        problems
    )

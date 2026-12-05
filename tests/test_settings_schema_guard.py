"""Tier-1 guard: every Gio.Settings.new bootstrap must probe the schema source.

A MISSING compiled schema (dev run from a worktree, redirected XDG_DATA_HOME,
uninstalled user prefix) makes Gio.Settings.new() itself a FATAL GLib abort
(GLib-GIO-ERROR "Settings schema 'tech.livingonlinux.gnostr' is not
installed") — not a catchable Python exception, so try/except hard-fallback
alone cannot protect the app. Every settings bootstrap must call
SettingsSchemaSource.get_default().lookup() BEFORE constructing a Settings
object (issue #81 harness crash; mirrors util/collapse._settings).
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "gnostr"

# Bootstrap sites carrying Gio.Settings.new today; the floor keeps the guard
# honest if a site is deleted AND flags new unguarded call sites immediately.
MIN_SITES = 8


def _functions(tree):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


def _attrs_called(fn):
    return [c.func for c in ast.walk(fn) if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)]


def _uses_settings_new(fn):
    for f in _attrs_called(fn):
        if f.attr == "new" and isinstance(f.value, ast.Attribute) and f.value.attr == "Settings":
            return True
    return False


def _probes_schema_source(fn):
    attrs = {f.attr for f in _attrs_called(fn)}
    return "lookup" in attrs and "get_default" in attrs


def test_all_settings_new_sites_probe_schema_source():
    offenders = []
    total = 0
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in _functions(tree):
            if _uses_settings_new(fn):
                total += 1
                if not _probes_schema_source(fn):
                    offenders.append(f"{path.relative_to(SRC.parent.parent)}::{fn.name}")
    assert total >= MIN_SITES, f"settings-bootstrap site count dropped: {total} < {MIN_SITES}"
    assert not offenders, "Gio.Settings.new without SettingsSchemaSource guard: " + ", ".join(
        offenders
    )

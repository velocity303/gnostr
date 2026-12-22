#!/usr/bin/env python3
"""Icon-lookup probe (tier-2) — gnostr port of the FireFinance
icon_lookup_probe.py, same contract, but scanning *AST string constants*
instead of raw regex: gnostr's source deliberately keeps comments naming the
historically-broken glyphs to explain why they are banned, and a raw scan
would resurrect them as false "references".

Runs in a FRESH process (the test suite mocks gi, so GTK must be probed out
of process). The caller stages the repo icons as a hicolor tree under an XDG
data dir (see tests/test_icons.py::_stage_icons) so the IconTheme lookup
mirrors what flatpak does at runtime; the probe resolves EVERY name against
one theme, exactly like a packaged run.

Exit codes: 0 all names resolve; 1 unresolved names listed on stdout;
2 probe could not run (no real GTK available — caller should skip, not fail).
"""

import argparse
import ast
import re
import sys

NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]*-symbolic")


def icon_names_from_source(py_file):
    """Icon-name constants in one .py file (docstrings/comments excluded:
    only whole-string constants shaped like an icon name count)."""
    names = set()
    for node in ast.walk(ast.parse(py_file.read_text())):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if NAME_RE.fullmatch(node.value):
                names.add(node.value)
    return names


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--from-dir",
        action="append",
        default=[],
        help="scan .py files under this dir for -symbolic constants",
    )
    parser.add_argument(
        "--name",
        action="append",
        default=[],
        help="explicit name to check (repeatable)",
    )
    args = parser.parse_args(argv)

    names = set(args.name)
    from pathlib import Path

    for d in args.from_dir:
        for py in sorted(Path(d).rglob("*.py")):
            names |= icon_names_from_source(py)

    if not names:
        print("no icon names collected")
        return 2

    try:
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import Gio, Gtk
    except (ImportError, ValueError) as exc:
        print(f"no real GTK available: {exc}")
        return 2

    # Flatpak/GTK resolves icons through the XDG data dirs, NOT by walking
    # directories — build the theme exactly like a packaged run does.
    theme = Gtk.IconTheme.new()
    if not hasattr(theme, "set_custom_theme"):
        # GTK >= 4.17: IconTheme was decoupled from displays and the
        # index.theme machinery; the DISPLAY's default theme is the exact
        # object Gtk.Image resolves through at runtime (it reads
        # XDG_DATA_DIRS at display creation, so the staged tree is picked
        # up from the environment).
        from gi.repository import Gdk

        display = Gdk.Display.get_default()
        if display is None:
            print("no display for IconTheme (headless?)")
            return 2
        theme = Gtk.IconTheme.get_for_display(display)
        unresolved = sorted(n for n in names if not theme.has_icon(n))
        print(f"{len(names) - len(unresolved)}/{len(names)} names resolve")
        for name in unresolved:
            print(f"UNRESOLVED: {name}")
        return 1 if unresolved else 0

    theme.set_custom_theme("Adwaita")  # ensures symbolic recolor context
    search_path_set = set()
    for xdg in (e for e in (sys.environ.get("XDG_DATA_DIRS") or "").split(":") if e):
        icons = Path(xdg) / "icons"
        if icons.is_dir():
            for sub in sorted(icons.iterdir()):
                if sub.name != "hicolor" and (sub / "index.theme").is_file():
                    theme.add_search_path(str(sub))
                    search_path_set.add(sub.name)
            if (icons / "hicolor" / "index.theme").is_file():
                theme.add_search_path(
                    str(icons)
                )  # hicolor itself is scanned via its index
                search_path_set.add("hicolor(index)")
    # Fallback for the flatpak layout (/app/share/icons/hicolor indexed at startup):
    if not search_path_set:
        theme.add_search_path("/usr/share/icons")
        theme.add_search_path("/app/share/icons")

    unresolved = sorted(n for n in names if not theme.has_icon(n))
    print(f"{len(names) - len(unresolved)}/{len(names)} names resolve")
    for name in unresolved:
        print(f"UNRESOLVED: {name}")
    return 1 if unresolved else 0


if __name__ == "__main__":
    sys.exit(main())

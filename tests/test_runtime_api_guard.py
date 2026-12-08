"""Phone-runtime guard: reject GTK/libadwaita APIs newer than the oldest
org.gnome.Platform we ship to (FuriPhone FLX1). Field bug 2026-12-08:
Gtk.Label.set_monospace() (GTK 4.30) hard-crashed startup on the phone;
the .monospace CSS class (GTK 4.0) is the portable equivalent.

Static scan only — no gi import, so it runs in plain CI.
"""

import pathlib
import re

SRC = pathlib.Path(__file__).resolve().parent.parent / "src" / "gnostr"

# attribute-call -> minimum version that introduced it
TOO_NEW = {
    "set_monospace": "GTK 4.30 (use add_css_class('monospace'))",
    "get_toasts": "libadwaita 1.7 (use the window's Adw.ToastOverlay host)",
    "set_overflow": "GTK 4.18",
    "insert_child_above": "GTK 4.16 (iterate to the sibling and use insert_child_after)",
    "insert_child_below": "GTK 4.16 (iterate to the sibling and use insert_child_after)",
}

_CALL = re.compile(r"\.(" + "|".join(TOO_NEW) + r")\s*\(")


def test_no_too_new_gtk_apis():
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        for lineno, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), 1
        ):
            if line.lstrip().startswith("#"):
                continue
            m = _CALL.search(line)
            if m:
                offenders.append(
                    f"{path.relative_to(SRC.parent)}:{lineno}: "
                    f".{m.group(1)}() — {TOO_NEW[m.group(1)]}"
                )
    assert not offenders, "APIs newer than the phone runtime:\n" + "\n".join(offenders)

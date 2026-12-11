"""Static guard: GTK4 has no "draw" signal — DrawingArea painting must use
set_draw_func (found in the bunker pairing dialog, ConnectSignerWindow).

`widget.connect("draw", handler)` raises `TypeError: unknown signal name:
draw` on the GTK4 flatpak runtime (measured on the Librem 5), so the dialog
crashed during construction whenever segno was present. MagicMock-based unit
tests can never catch this — a mock happily accepts any connect() — so the
guard is a source scan instead (same pattern as test_clipboard_api.py).

Correct GTK4 pattern: widget.set_draw_func(func) where
func(widget, cr, width, height) — see ui/find_people.py _QRArea.
"""

from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "gnostr"


def test_no_connect_draw_calls():
    offenders = []
    for py in SRC.rglob("*.py"):
        text = py.read_text(encoding="utf-8")
        for i, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            code = stripped.split("#", 1)[0]
            if 'connect("draw"' in code or "connect('draw'" in code:
                offenders.append(f"{py.relative_to(SRC.parent)}:{i}: {stripped}")
    assert not offenders, (
        'GTK4 has no "draw" signal; connect("draw", ...) raises TypeError at '
        "runtime. Use widget.set_draw_func(func) with "
        "func(widget, cr, width, height).\n" + "\n".join(offenders)
    )

"""Static guard: DM views must not call GTK/Adw APIs removed in the GTK 4.22
runtime shipped on the Librem 5.

Each of these compiled/imported fine on older GTK but raised AttributeError at
runtime on the phone, killing the DM inbox or thread view on open:

- Adw.Clamp.set_tightening_ratio  (added 1.6; use set_tightening_threshold)
- Gtk.ScrolledWindow.set_scroll_on_focus  (removed 4.20; default was FALSE)
- Gtk.Entry.set_enable_ime  (removed 4.16; IME always enabled)
- Gtk.Widget.get_children  (removed 4.10; walk get_first_child/next_sibling)

Source-scan test per tests/AGENTS.md — no gi import needed.
"""

from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "gnostr" / "ui"

BANNED = [
    ("set_tightening_ratio", "use set_tightening_threshold (px) instead"),
    ("set_scroll_on_focus", "removed in GTK 4.20; default was already FALSE"),
    ("set_enable_ime", "removed in GTK 4.16; IME input is always enabled"),
    (
        ".get_children(",
        "removed in GTK 4.10; walk get_first_child()/get_next_sibling()",
    ),
    (
        "row.destroy(",
        "GTK4 removed GtkWidget.destroy(); unparent list rows via "
        "ListBox.remove(row) (MyFilesPage._finish_refresh crash, live run)",
    ),
    (
        "text_view.set_placeholder_text",
        "GtkTextView placeholder is GTK 4.24+; compose_box uses an overlay label "
        "(Gtk.Entry.set_placeholder_text is fine — this ban is TextView-only)",
    ),
    (
        "ImageType.PIXBUF",
        "GTK3 legacy enum; GTK4 stores pixbufs as PAINTABLE",
    ),
    (
        ".is_valid()",
        "Gtk.Image.is_valid is GTK3-only; detached-widget guard is get_parent()",
    ),
    (
        "FileList.new(",
        "Gdk.FileList has no plain new(); use new_from_list/new_from_array",
    ),
]

UI_FILES = [
    "dm_inbox_view.py",
    "dm_thread_view.py",
    "dm_recipient_view.py",
    "peer_actions.py",
    "followers_list_view.py",
    "icons.py",
    "compose_box.py",
    # GNOSTR-FILES-EVID live run: row.destroy() here crashed Refresh inside
    # the GLib idle callback while every mock stayed green.
    "my_files_page.py",
]


def test_ui_views_no_removed_gtk_apis():
    problems = []
    for fname in UI_FILES:
        path = SRC / fname
        assert path.exists(), f"missing {path}"
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            for needle, hint in BANNED:
                if needle in line:
                    problems.append(f"{fname}:{lineno}: {needle!r} — {hint}")
    assert not problems, "removed GTK/Adw API used:\n" + "\n".join(problems)


# Adw.Banner has never had set_hidden() — the reveal API is set_revealed().
# A mocked-Mock test suite happily "passed" a set_hidden call while the phone
# crashed at window construction (RELSET-5 E2E, 2026-10-22). Source scan so
# the mocked suite can never green-light it again.
def test_no_banner_set_hidden():
    root = SRC.parent
    problems = []
    for path in sorted(root.rglob("*.py")):
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if "set_hidden(" in line:
                problems.append(f"{path.relative_to(root)}:{lineno}")
    assert (
        not problems
    ), "Adw.Banner.set_hidden does not exist; use set_revealed(bool):\n" + "\n".join(
        problems
    )

"""Icon/desktop-entry contract tests (GNOSTR-ICON pass 2026-12, Fire-family
pipeline parity: fit-7 / ff-17).

Background: gnostr referenced several symbolic names that do not exist in
the GNOME runtime (money-symbolic — compounded into "money-symbolic-symbolic"
by the sidebar's suffix loop — plus chat-bubble, edit-create, star,
emblem-money, emblem-favorite, battery-level, format-text-code,
media-video, video, network-server-secure). GTK4 resolves unknown names to a
silent image-missing paintable, so these rendered blank/broken on clean
installs while working on fallback-rich dev hosts. Fix pattern, same as the
FireFinance icon pass: app-local SVGs (data/icons/hicolor/symbolic/apps,
ATTRIBUTION.md) for brand marks, and only runtime-verified names for generic
actions, frozen here so a regression fails CI:

- Tier-1 (always): banned names stay out of src *string literals* (ast-based
  scan — historical comments explaining WHY a name is banned are fine);
  every referenced name (including sidebar tuple bases, which the sidebar
  loop suffixes with "-symbolic") is either an installed local SVG or listed
  in tests/runtime-icons-51.txt (a snapshot of the org.gnome.Platform 51
  icon names); local files satisfy the symbolic contract (16px canvas,
  Adwaita base fill #2e3436 so GTK recolors them light AND dark); the
  .desktop/.metainfo follow the family naming conventions; and the
  swap-any-SVG property (replace the brand SVGs with any valid placeholder,
  zero code changes) holds.
- Tier-2 (real GTK subprocess): tests/icon_lookup_probe.py runs in a FRESH
  process with the repo icons staged into XDG_DATA_DIRS as a hicolor tree —
  the same resolution flatpak performs at runtime. The probe exits 2 (and
  this test skips) when no real GTK/display exists in the environment.

Parity note vs ff-17: gnostr's brand artwork is hand-drawn (not generated),
so there is no tools/gen_icons.py determinism test here; the symbolic
contract test is the pin instead.
"""

import ast
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "gnostr"
ICON_ROOT = REPO / "data" / "icons" / "hicolor"
LOCAL_ICON_DIR = ICON_ROOT / "symbolic" / "apps"
RUNTIME_SNAPSHOT = Path(__file__).resolve().parent / "runtime-icons-51.txt"
APP_ID = "tech.livingonlinux.gnostr"

# Names a find() against the org.gnome.Platform 51 runtime proved absent —
# the historical broken glyphs. They must never return as *string literals*
# in src (docstrings/comments may still name them to explain the ban).
BANNED_NAMES = {
    "money-symbolic",
    "chat-bubble-symbolic",
    "edit-create-symbolic",
    "star-symbolic",
    "emblem-money-symbolic",
    "emblem-favorite-symbolic",
    "battery-level-symbolic",
    "format-text-code-symbolic",
    "media-video-symbolic",
    "video-symbolic",
    "network-server-secure-symbolic",
}

ADWAITA_SYMBOLIC_BASE = "#2e3436"
NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]*-symbolic")


def _ast_icon_names(py_file):
    """Icon-name string CONSTANTS in a file (comments are not constants —
    explanatory comments about banned names do not count as references)."""
    names = set()
    for node in ast.walk(ast.parse(py_file.read_text())):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if NAME_RE.fullmatch(node.value):
                names.add(node.value)
    return names


def sidebar_base_names():
    """Third slot of the sidebar items() tuples; the render loop suffixes
    each with '-symbolic' via f-string, so they must be bare glyph bases."""
    text = (SRC / "ui" / "sidebar.py").read_text()
    return [
        icon
        for _rid, icon in re.findall(r'\("(\w+)",\s*"[^"]+",\s*"([a-z0-9-]+)"\)', text)
    ]


def referenced_icon_names():
    names = set()
    for py in sorted(SRC.rglob("*.py")):
        names |= _ast_icon_names(py)
    names.update(base + "-symbolic" for base in sidebar_base_names())
    return names


def local_icon_names():
    return {p.stem for p in LOCAL_ICON_DIR.glob("*.svg")}


def _referenced():
    names = referenced_icon_names()
    assert names, "found no icon names in src — the extractor broke"
    return names


def test_broken_runtime_names_stay_out_of_src_literals():
    offenders = BANNED_NAMES & _referenced()
    assert not offenders, (
        "icon names proven absent from org.gnome.Platform 51 are back as "
        f"string literals in src: {sorted(offenders)} "
        "(see data/icons/ATTRIBUTION.md / tests/runtime-icons-51.txt)"
    )


def test_every_referenced_name_resolves():
    runtime_names = set(RUNTIME_SNAPSHOT.read_text().split())
    unresolved = sorted(
        n
        for n in _referenced()
        if n not in local_icon_names() and n not in runtime_names
    )
    assert not unresolved, (
        "icon names neither installed locally nor present in the "
        f"org.gnome.Platform 51 snapshot: {unresolved}"
    )


def test_sidebar_icon_bases_are_bare():
    # The sidebar loop appends '-symbolic' to each base; a base that already
    # ends in -symbolic produced the unresolvable double-suffix icon
    # (money-symbolic → money-symbolic-symbolic, the Goals-row bug).
    bad = [base for base in sidebar_base_names() if base.endswith("-symbolic")]
    assert not bad, f"sidebar icon bases must NOT end in '-symbolic': {bad}"


def test_local_svgs_meet_symbolic_contract():
    expected = {
        f"{APP_ID}-symbolic",  # symbolic app icon (mirrors brand shape)
        "gnostr-goal-symbolic",  # sidebar Goals nav glyph
        "gnostr-zap-symbolic",  # zap fallback glyph
        "gnostr-globe-symbolic",  # sidebar Global Feed nav glyph
    }
    present = local_icon_names()
    assert (
        expected <= present
    ), f"missing local symbolic icons: {sorted(expected - present)}"
    for path in sorted(LOCAL_ICON_DIR.glob("*-symbolic.svg")):
        text = path.read_text()
        assert 'width="16"' in text and 'height="16"' in text, path
        assert 'viewBox="' in text, path
        assert ADWAITA_SYMBOLIC_BASE in text, (
            f"{path.name}: must carry the Adwaita symbolic base fill "
            f"{ADWAITA_SYMBOLIC_BASE} or GTK symbolic recoloring "
            "(light/dark) will not apply"
        )
        assert (
            "url(#" not in text
        ), f"{path.name}: symbolic icons may not use gradients/filters"


def test_svg_roots_inside_flatpak_sniff_window():
    # flatpak build-export validates every icon in the hicolor tree with
    # flatpak-validate-icon, which sniffs the image format from a 256-byte
    # window: if the '<svg' root tag starts beyond byte 256 the export fails
    # with "is not a valid icon: Format not recognized" (CI run 954: a
    # multi-line attribution comment between the XML declaration and the
    # root pushed '<svg' to byte ~420 and the whole flatpak build died).
    # Attribution prose belongs in ATTRIBUTION.md / <title>, not in a
    # pre-root comment.
    for path in sorted(ICON_ROOT.rglob("*.svg")):
        offset = path.read_bytes().find(b"<svg")
        assert 0 <= offset <= 256, (
            f"{path.relative_to(ICON_ROOT)}: '<svg' root at byte {offset} — "
            "flatpak-validate-icon only sniffs the first 256 bytes; move any "
            "comment after the root element or into ATTRIBUTION.md"
        )


def test_every_local_symbolic_svg_is_installed():
    """A local SVG that is never installed renders blank in the flatpak even
    though every src-side reference resolves in tests (the glyph is only found
    at runtime from the *installed* hicolor tree). Every app-local symbolic SVG
    must therefore be listed in data/icons/meson.build's install_data(). This
    guards the exact gap that would have shipped the globe glyph unbundled."""
    meson = (REPO / "data" / "icons" / "meson.build").read_text()
    installed = set(re.findall(r"'([a-z0-9][a-z0-9._-]*\.svg)'", meson))
    # The app-id symbolic is referenced as (application_id + '-symbolic.svg').
    installed.add(f"{APP_ID}-symbolic.svg")
    local = {p.name for p in LOCAL_ICON_DIR.glob("*.svg")}
    missing = local - installed
    assert not missing, (
        f"local symbolic SVGs not in install_data(): {sorted(missing)} — "
        "they would render blank on device"
    )


def test_symbolic_app_icon_mirrors_app_basename():
    # Family conventions rows 17/18: app icon = app-id.svg, symbolic =
    # app-id-symbolic.svg — both present, symbolic is the 16px variant.
    assert (ICON_ROOT / "scalable" / "apps" / f"{APP_ID}.svg").exists()
    assert (LOCAL_ICON_DIR / f"{APP_ID}-symbolic.svg").exists()
    sym_text = (LOCAL_ICON_DIR / f"{APP_ID}-symbolic.svg").read_text()
    assert 'width="16"' in sym_text, "symbolic app icon must be a 16px canvas"
    # NOTE: deliberately no assertions on the brand SVG's internals — the
    # swap-any-SVG property (test_swap_any_svg_property + CI swap proof)
    # requires the pipeline to work with ANY valid artwork, and this test
    # runs inside that swapped tree.


def test_desktop_entry_contract():
    # Family conventions: filename app-id.desktop, Icon= basename == app-id,
    # StartupWMClass == app-id; X-Purism-FormFactor is the mobile (Phosh/
    # Librem5) packaging marker for the SAME file the flatpak installs.
    desktop = REPO / "data" / f"{APP_ID}.desktop"
    text = desktop.read_text()
    keys = dict(
        line.split("=", 1)
        for line in text.splitlines()
        if "=" in line and not line.startswith("#")
    )
    assert keys["Icon"] == APP_ID
    assert keys["StartupWMClass"] == APP_ID
    assert keys["Type"] == "Application"
    assert "Network" in keys["Categories"]
    assert keys.get("X-Purism-FormFactor"), "mobile packaging marker missing"


def test_metainfo_id_contract():
    # CONV-1 row 11: metainfo <id> = the plain app-id (no .desktop suffix —
    # firefit and firefinance both ship the plain form; renaming a canonical
    # surface is the owner's call, so the worker card keeps main's value).
    # The modern AppStream 1.0 desktop pairing lives in <launchable>, which
    # is what appstreamcli 1.1 validates and libappstream-glib matches on.
    text = (REPO / "data" / f"{APP_ID}.metainfo.xml").read_text()
    m = re.search(r"<id>([^<]+)</id>", text)
    assert (
        m and m.group(1) == APP_ID
    ), "metainfo <id> must be the plain app-id (CONV-1 row 11)"
    launchable = re.search(r'<launchable type="desktop-id">([^<]+)</launchable>', text)
    assert (
        launchable and launchable.group(1) == f"{APP_ID}.desktop"
    ), "launchable must pin the desktop file"


def test_swap_any_svg_property(tmp_path):
    """The pipeline's core property: replace the brand SVGs with ANY valid
    placeholders and the derived artifacts (16px symbolic contract, PNG
    export inputs) still work — no code change required. (CI additionally
    proves this through the real meson install in scripts/icon_swap_proof.sh.)"""
    staged = tmp_path / "icons"
    shutil.copytree(ICON_ROOT, staged)
    placeholder_symbolic = (
        '<svg width="16" height="16" viewBox="0 0 16 16" '
        'xmlns="http://www.w3.org/2000/svg"><rect x="2" y="2" width="12" '
        'height="12" fill="#2e3436"/></svg>'
    )
    placeholder_scalable = (
        '<svg width="512" height="512" viewBox="0 0 512 512" '
        'xmlns="http://www.w3.org/2000/svg"><rect x="64" y="64" width="384" '
        'height="384" rx="48" fill="#8F4CBB"/></svg>'
    )
    (staged / "symbolic" / "apps" / f"{APP_ID}-symbolic.svg").write_text(
        placeholder_symbolic
    )
    (staged / "scalable" / "apps" / f"{APP_ID}.svg").write_text(placeholder_scalable)

    # Symbolic contract still holds for the placeholder...
    sym = (staged / "symbolic" / "apps" / f"{APP_ID}-symbolic.svg").read_text()
    assert 'width="16"' in sym and ADWAITA_SYMBOLIC_BASE in sym
    # ...and the PNG export input is still a valid SVG that renders.
    rsvg = shutil.which("rsvg-convert")
    if rsvg is None:
        return  # export contract checked where rsvg-convert exists (CI/SDK)
    out = tmp_path / "swap-export.png"
    subprocess.run(
        [
            rsvg,
            "-w",
            "128",
            "-h",
            "128",
            "-o",
            str(out),
            str(staged / "scalable" / "apps" / f"{APP_ID}.svg"),
        ],
        check=True,
    )
    assert out.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"

    # ...and the app source needed ZERO changes for the swap: every icon
    # name referenced in src still resolves against the swapped tree
    # (names are basenames; artwork is pluggable).
    swapped_locals = {p.stem for p in (staged / "symbolic" / "apps").glob("*.svg")}
    runtime_names = set(RUNTIME_SNAPSHOT.read_text().split())
    still_unresolved = sorted(
        n for n in _referenced() if n not in swapped_locals and n not in runtime_names
    )
    assert not still_unresolved


def _stage_icons(staged_root):
    """ff-17 staging traps, both pinned here: GTK appends 'icons' to every
    XDG_DATA_DIRS entry (so the tree is <root>/icons/hicolor, not
    <root>/share/...), and hicolor is only scanned through its index.theme,
    whose directory sections need Size/MinSize/MaxSize/Type or GTK skips
    them ('has no size field')."""
    hicolor = staged_root / "icons" / "hicolor"
    shutil.copytree(ICON_ROOT, hicolor, dirs_exist_ok=True)
    return hicolor


def test_gtk_icon_theme_finds_every_referenced_name(tmp_path):
    """Tier-2: a fresh subprocess probe resolves every name through the real
    Gtk.IconTheme with the repo icons staged as hicolor — the resolution
    flatpak performs at runtime (the probe doubles as the sandbox check; see
    the CI 'Flatpak icon/desktop assertions' step)."""
    _stage_icons(tmp_path / "xdg")
    # A bare container has no XDG_DATA_DIRS and GTK *replaces* (not
    # extends) its default search path when the var is set — always append
    # the system dirs or Adwaita (the standard symbolic names) vanishes.
    base = os.environ.get("XDG_DATA_DIRS", "") or "/usr/local/share:/usr/share"
    env = {"XDG_DATA_DIRS": str(tmp_path / "xdg") + os.pathsep + base}

    cmd = [
        sys.executable,
        str(REPO / "tests" / "icon_lookup_probe.py"),
        "--from-dir",
        str(SRC),
        "--name",
        APP_ID,  # app icon (non-symbolic name; sidebar construction below)
    ]
    cmd += ["--name"] + [base + "-symbolic" for base in sidebar_base_names()]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
    if proc.returncode == 2:
        import pytest

        pytest.skip(
            f"probe could not run here (no real GTK/display):\n{proc.stdout}\n{proc.stderr}"
        )
    assert (
        proc.returncode == 0
    ), f"icon lookup probe failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}"

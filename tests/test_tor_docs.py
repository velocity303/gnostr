"""tor-v1-docs guard: the tor setup guide must exist, stay complete, and be
reachable from both the README and the in-app Settings dialog.

Source-level checks (no GTK): the doc is the v1 tor contract (spec
gnostr-tor-onion-support-v1 A.3/A.4) — gnostr never starts tor, the README
teaches the system daemon. The V6 probe landed the empirical Flatpak wording
(shared netns: loopback works out of the box), so a placeholder/TODO left in
the doc means the probe result was reverted.
"""

import os
import re

REPO = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
DOC = os.path.join(REPO, "docs", "tor-setup.md")


def _doc():
    with open(DOC) as f:
        return f.read()


def test_doc_exists():
    assert os.path.exists(DOC)


def test_doc_covers_required_sections():
    text = _doc()
    for needle in [
        "dnf install tor",
        "apt install tor",
        "pacman -S tor",
        "SocksPort 127.0.0.1:9050",  # minimal torrc
        "ss -ltn | grep 9050",  # verification one-liners
        "\\x05\\x01\\x00",  # SOCKS5 greeting probe
        "Orbot",  # Librem 5 note
        "Phosh",
        "systemctl",
    ]:
        assert needle in text, f"tor-setup.md missing: {needle!r}"


def test_doc_has_no_unresolved_probe_todo():
    # V6 probe result landed (2026-10-21): Flatpak shares the host netns.
    text = _doc()
    assert not re.search(r"\bTODO\b", text), "gateway-IP TODO left in tor-setup.md"
    assert (
        "shared network namespace" in text.lower() or "shares the host network" in text
    )


def test_readme_links_the_guide():
    with open(os.path.join(REPO, "README.md")) as f:
        assert "docs/tor-setup.md" in f.read()


def _gh_slug(heading):
    """GitHub's anchor slug: lowercase, punctuation dropped, spaces -> hyphens."""
    s = re.sub(r"[^\w\s-]", "", heading.strip().lower())
    return re.sub(r"\s", "-", s)


def test_settings_dialog_links_the_guide():
    with open(os.path.join(REPO, "src/gnostr/dialogs.py")) as f:
        text = f.read()
    assert "_build_tor_group" in text
    # GNOSTR-TOR-LINK: the in-app link must be a web URL. A file:// URI to
    # the sandbox-internal docs copy cannot be opened by the host desktop
    # launcher (Gtk.UriLauncher fails inside Flatpak), so the link points
    # at the README Tor section instead.
    assert "https://github.com/velocity303/gnostr#tor--privacy" in text
    body = text.split("def on_open_tor_docs", 1)[1].split("\n    def ", 1)[0]
    assert "file://" not in body, "on_open_tor_docs must not launch file:// URIs"
    # failures must surface (the old None-callback swallowed every error)
    assert "launch_finish" in body and "add_toast" in body
    # group must actually be built by the window ctor, not dead code
    # (RELSET-3: the tor group moved onto the Network page — the ctor passes
    # self.network_page, not a local `page`).
    assert re.search(r"self\._build_tor_group\(self\.network_page\)", text)


def test_in_app_anchor_matches_readme_heading():
    # The anchor drifts silently if someone renames the README heading —
    # GitHub would 404 the section and the in-app link would land at the
    # top of the README with no error. Pin slug(heading) == used anchor.
    with open(os.path.join(REPO, "README.md")) as f:
        readme = f.read()
    m = re.search(r"^#+ (Tor[^\n]*)$", readme, re.M)
    assert m, "README lost its Tor section heading"
    with open(os.path.join(REPO, "src/gnostr/dialogs.py")) as f:
        dialogs = f.read()
    used = re.search(r"gnostr#([a-z0-9-]+)", dialogs)
    assert used, "in-app Tor link lost its README anchor"
    assert used.group(1) == _gh_slug(m.group(1)), (
        f"in-app anchor {used.group(1)!r} drifted from README heading "
        f"{m.group(1)!r} (slug {_gh_slug(m.group(1))!r})"
    )


def test_meson_installs_the_guide():
    # install_data lives in the ROOT meson.build (src/ cannot reference ../..)
    with open(os.path.join(REPO, "meson.build")) as f:
        text = f.read()
    assert "docs/tor-setup.md" in text
    assert "gnostr" in text and "docs" in text

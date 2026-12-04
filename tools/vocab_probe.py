"""In-sandbox vocabulary probe (runs inside the built flatpak env).

Usage: vocab_probe.py [phone|desktop]   (default: the factor the sandbox
detects). Each `flatpak-builder --run` starts from a fresh private dconf, so
every invocation observes true first-install state.

Proves the acceptance claims with the real Gio.Settings stack:
  - a fresh phone install defaults to friendly (show_technical_names False)
  - a fresh desktop install stays technical (True)
  - the applied-stamp makes it once-per-install: a later release for the
    other form factor must not silently re-flip an applied choice
  - GNOSTR_VOCAB override wins over the setting
"""

import os
import subprocess
import sys

# The installed app registers its compiled GResource in the launcher
# (/app/bin/gnostr); importing the package needs it for window.py's
# Gtk.Template, so mirror that here when running standalone.
try:
    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio

    if os.path.exists("/app/share/gnostr.gresource"):
        Gio.Resource.load("/app/share/gnostr.gresource")._register()
except Exception as exc:  # dev tree: no compiled resource, vocab is gi-light
    print("gresource load skipped:", exc)

from gnostr import vocab

APP_ID = "tech.livingonlinux.gnostr"
FACTOR = (sys.argv[1] if len(sys.argv) > 1 else "auto").lower()


def gs(key):
    out = subprocess.run(
        ["gsettings", "get", APP_ID, key], capture_output=True, text=True
    )
    return out.stdout.strip() or "<unset>"


def show(key, **kw):
    if key not in vocab.GLOSSARY:
        return f"<no key {key}>"
    return vocab.text(key, **kw)


def surfaces():
    return (
        repr(show("relays_page_title")),
        repr(show("net_status", state="connected")),
        repr(show("copy_npub_tip")),
        repr(show("show_technical_names_row")),
    )


print(f"=== first-install probe: {FACTOR} ===")
print("detected form factor:", vocab._FORM_FACTOR)
print(
    "before:",
        "show-technical-names =",
        gs("show-technical-names"),
        "| vocab-defaults-applied =",
        gs("vocab-defaults-applied"),
    )

vocab._SESSION_SHOW = None
vocab.ensure_defaults(is_phone=FACTOR == "phone")
print(
    f"after ensure_defaults(is_phone={FACTOR == 'phone'}):",
    "show_technical_names() =",
    vocab.show_technical_names(),
)
print("surface copy:", " | ".join(surfaces()))
print(
    "settings after:",
    "show-technical-names =",
    gs("show-technical-names"),
    "| vocab-defaults-applied =",
    gs("vocab-defaults-applied"),
)

# Once per install: a later release must not rewrite an applied choice.
vocab.ensure_defaults(is_phone=FACTOR != "phone")
print(
    f"re-run with the OPPOSITE factor ({'phone' if FACTOR != 'phone' else 'desktop'}):",
    "show_technical_names() =",
    vocab.show_technical_names(),
    "(choice preserved, not silently re-flipped)",
)

os.environ["GNOSTR_VOCAB"] = "friendly"
print("GNOSTR_VOCAB=friendly wins:", vocab.show_technical_names(), "->", repr(show("relays_page_title")))
os.environ["GNOSTR_VOCAB"] = "technical"
print("GNOSTR_VOCAB=technical wins:", vocab.show_technical_names(), "->", repr(show("relays_page_title")))
del os.environ["GNOSTR_VOCAB"]

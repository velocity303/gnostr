#!/usr/bin/env python3
"""Consolidated zap-button harness (UX request 2026-12, tier 2, real GTK).

One button per post: the zap button itself carries the Σ-sats total and
gains the .zap-active highlight once the current user has a verified
receipt. Guards:

  * zapable author + logged in -> btn_zap exists, NO separate total chip;
  * set_zap_total renders the total INSIDE the zap button label;
  * a verified receipt from me at construction -> button starts highlighted
    ('flat' class preserved);
  * mark_zapped() highlights + refreshes the total;
  * set_zap_total(0) clears the label (no 'maybe zap' state);
  * own post (not zappable) with a known total -> read-only fallback chip.

Runs standalone (NOT under pytest: conftest mocks gi). Skips with exit 77
when real GTK4/Adw or a display is unavailable (meson-safe).

Usage:
    xvfb-run -a python3 tests/test_zap_button_consolidated_gtk_real.py
"""
import os
import sys
import tempfile
import types

_TMPDIR = tempfile.mkdtemp(prefix="gnostr-zapbtn-gtk-")
os.environ["XDG_DATA_HOME"] = os.path.join(_TMPDIR, "data")

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Gtk, Adw
except Exception as e:
    print("SKIP: real GTK4/Adw unavailable (%s)" % e)
    sys.exit(77)

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    print("SKIP: no display (run under xvfb-run)")
    sys.exit(77)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)  # test the WORKING TREE, not the container's copy

# The app entry script normally registers the compiled UI resources; do the
# same here (compile into the temp dir so the working tree stays clean).
from gi.repository import Gio  # noqa: E402

_RES = os.path.join(_TMPDIR, "gnostr.gresource")
_GDIR = os.path.join(SRC, "gnostr")
import subprocess  # noqa: E402

subprocess.run(
    ["glib-compile-resources", "--target=" + _RES, "--sourcedir=" + _GDIR,
     os.path.join(_GDIR, "gnostr.gresource.xml")],
    check=True,
)
Gio.Resource.load(_RES)._register()

from gnostr.database import Database  # noqa: E402
from gnostr.ui.post_widget import PostWidget  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("PASS" if cond else "FAIL") + ": " + name + ((" — " + detail) if detail else ""))
    if not cond:
        FAILS.append(name)


class FakeClient:
    def connect(self, *a, **k):
        pass

    def disconnect(self, *a, **k):
        pass

    def fetch_profile(self, *a, **k):
        pass

    def trust_shield_decide(self, *a, **k):
        return "normal"


def make_main_window(db, my_pk):
    return types.SimpleNamespace(
        db=db,
        client=FakeClient(),
        event_widgets={},
        pub_key=my_pk,
        show_profile=lambda *a, **k: None,
        show_thread=lambda *a, **k: None,
        add_toast=lambda *a, **k: None,
        trust_reveal=lambda *a, **k: None,
        content_nav=types.SimpleNamespace(push=lambda *a: None, pop=lambda *a: None),
    )


MY_PK = "11" * 32
AUTHOR = "22" * 32
EID = "33" * 32
TS = 1763000000
BODY = "a perfectly ordinary short post for the zap button harness."


def fake_verified(bolt11, sender, msat):
    import hashlib

    return {
        "event_id": hashlib.sha256(bolt11.encode()).hexdigest(),
        "request_id": "req-" + bolt11,
        "target_e": EID,
        "target_k": "1",
        "recipient": AUTHOR,
        "sender": sender,
        "bolt11": bolt11,
        "amount_msat": msat,
        "comment": "",
        "dedupe_key": bolt11,
        "ts": TS,
    }


def main():
    Adw.init()
    # Real Database over a temp dir -> full init_db schema (same trick as
    # tests/test_zap_receipt.py's fixture).
    import tempfile
    from unittest.mock import patch

    tmp = tempfile.mkdtemp()

    class FakeGLib:
        @staticmethod
        def get_user_data_dir():
            return tmp

    with patch("gnostr.database.GLib", FakeGLib):
        db = Database()
    db.save_profile(AUTHOR, '{"lud16": "sats@example.com"}', TS)
    mw = make_main_window(db, MY_PK)

    def make_card():
        return PostWidget(mw, AUTHOR, BODY, EID, [], created_at=TS)

    # --- scene 1: zapable author -> one button, no chip ------------------------
    card = make_card()
    check("zap button exists for zapable author", card.btn_zap is not None)
    check("no separate total chip at zero", card.btn_zap_total is None)
    check("not highlighted before any zap", "zap-active" not in card.btn_zap.get_css_classes())
    check("'flat' kept on plain button", "flat" in card.btn_zap.get_css_classes())

    # --- scene 2: total renders inside the zap button --------------------------
    db.save_zap(fake_verified("lnbcOther", AUTHOR[:8] + "f" * 56, 1_000_000))
    card.set_zap_total(1_000)
    check("total shows inside zap button label", card.lbl_zap.get_label() == "1,000",
          repr(card.lbl_zap.get_label()))
    check("still no second button", card.btn_zap_total is None)
    card.set_zap_total(0)
    check("zero clears the label", card.lbl_zap.get_label() == "")

    # --- scene 3: my receipt at construction -> starts highlighted -------------
    db.save_zap(fake_verified("lnbcMine", MY_PK, 21_000))
    card2 = make_card()
    check("button starts highlighted when I already zapped",
          "zap-active" in card2.btn_zap.get_css_classes())
    check("'flat' survives the highlight class",
          "flat" in card2.btn_zap.get_css_classes())
    check("total includes my zap", card2.lbl_zap.get_label() == "1,021",
          repr(card2.lbl_zap.get_label()))

    # --- scene 4: mark_zapped highlights + refreshes ---------------------------
    card.set_zap_total(0)
    card.mark_zapped()
    check("mark_zapped highlights", "zap-active" in card.btn_zap.get_css_classes())
    check("mark_zapped refreshes total from db", card.lbl_zap.get_label() == "1,021",
          repr(card.lbl_zap.get_label()))

    # --- scene 5: own post with known total -> read-only fallback chip ---------
    db.save_profile(MY_PK, '{"lud16": "me@example.com"}', TS)
    card3 = PostWidget(mw, MY_PK, BODY, "44" * 32, [], created_at=TS)
    check("own post has no zap button", card3.btn_zap is None)
    card3.set_zap_total(500)
    check("fallback chip appears for non-zappable post with totals",
          card3.btn_zap_total is not None)
    check("chip carries the total", card3.lbl_zap.get_label() == "500")
    card3.set_zap_total(0)
    check("chip removed at zero", card3.btn_zap_total is None)

    # --- scene 6: db helper ------------------------------------------------------
    check("user_zapped_event true for me", db.user_zapped_event(EID, MY_PK) is True)
    check("user_zapped_event false for stranger", db.user_zapped_event(EID, "99" * 32) is False)

    print("RESULT:", "ALL PASS" if not FAILS else "%d FAILURES: %s" % (len(FAILS), FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())

"""Tier-1 tests for the GNOSTR-EVI "Explain this event" inspector.

The pure layer (event_explain.explain_event) must give the right verdict for
a known-good event and for mutated events (acceptance criterion), decode
kind/tags through the vocabulary layer, and never raise on garbage. The
wiring tests source-pin the dialog entry points in post_widget / the dialog
module (mock-gi tier-1 never builds real widgets).
"""

import copy
import json
import os

from gnostr.event_explain import (
    VERDICT_BAD_ID,
    VERDICT_BAD_SIG,
    VERDICT_MALFORMED,
    VERDICT_OK,
    VERDICT_SENTENCE,
    explain_event,
)
from gnostr.failure_copy import is_plain_sentence
from gnostr.nostr_utils import sign_event

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")
with open(os.path.join(FIXTURES, "zap_test_vectors.json")) as _f:
    ZAP_KEYS = json.load(_f)["keys"]
PUB, SEC = ZAP_KEYS["sender_pub"], ZAP_KEYS["sender_sec"]

SRC = os.path.join(os.path.dirname(__file__), "..", "src", "gnostr")


def known_good_event():
    """Deterministic signed kind-1 event (zap-test-vectors keys)."""
    ev = {
        "pubkey": PUB,
        "created_at": 1700000000,
        "kind": 1,
        "tags": [["e", "a" * 64], ["p", "b" * 64]],
        "content": "Explain this event test vector",
    }
    return sign_event(ev, SEC)


# --- verdicts ---------------------------------------------------------


def test_known_good_event_verdict():
    ev = known_good_event()
    info = explain_event(ev)
    assert info["verdict"] == VERDICT_OK
    assert info["id_ok"] and info["sig_ok"]
    assert info["id_recomputed"] == ev["id"]
    assert info["npub"].startswith("npub1")
    assert info["created_at_local"]
    assert json.loads(info["raw_json"]) == ev


def test_tampered_content_is_bad_id():
    ev = known_good_event()
    tampered = copy.deepcopy(ev)
    tampered["content"] = "content rewritten after signing"
    info = explain_event(tampered)
    assert info["verdict"] == VERDICT_BAD_ID
    assert not info["id_ok"] and not info["sig_ok"]
    assert info["sentence"] == VERDICT_SENTENCE[VERDICT_BAD_ID]


def test_tampered_sig_is_bad_sig():
    ev = known_good_event()
    flipped = copy.deepcopy(ev)
    # Flip the last nibble of the signature: the stored id still matches the
    # contents (id_ok), only the BIP-340 check fails.
    last = int(ev["sig"][-1], 16) ^ 0x1
    flipped["sig"] = ev["sig"][:-1] + format(last, "x")
    info = explain_event(flipped)
    assert info["verdict"] == VERDICT_BAD_SIG
    assert info["id_ok"] and not info["sig_ok"]


def test_malformed_inputs_never_raise():
    for junk in (
        None,
        "not a dict",
        {},
        {"kind": "x", "created_at": 1},
        {
            "pubkey": "zz",
            "id": "zz",
            "created_at": 1,
            "kind": 1,
            "tags": [],
            "content": "",
        },
        {
            "pubkey": PUB,
            "id": "c" * 64,
            "created_at": 1,
            "kind": 1,
            "tags": "not-a-list",
            "content": "",
        },
    ):
        info = explain_event(junk)
        assert info["verdict"] == VERDICT_MALFORMED


def test_verdict_sentences_are_plain():
    for sentence in VERDICT_SENTENCE.values():
        assert is_plain_sentence(sentence), sentence


# --- vocabulary decoding ----------------------------------------------


def test_kind_label_honours_toggle(monkeypatch):
    ev = known_good_event()
    monkeypatch.setenv("GNOSTR_VOCAB", "friendly")
    assert explain_event(ev)["kind_label"] == "Text post"
    monkeypatch.setenv("GNOSTR_VOCAB", "technical")
    assert explain_event(ev)["kind_label"] == "kind 1 (short text note)"


def test_tag_summary_honours_toggle(monkeypatch):
    ev = known_good_event()
    monkeypatch.setenv("GNOSTR_VOCAB", "friendly")
    info = explain_event(ev)
    assert info["tag_summary"] == "Related post ×1, Author mention ×1"
    assert info["tag_decoded"][0][0] == "Related post"
    monkeypatch.setenv("GNOSTR_VOCAB", "technical")
    assert explain_event(ev)["tag_summary"] == "e ×1, p ×1"


def test_unknown_kind_degrades_plainly(monkeypatch):
    ev = known_good_event()
    ev["kind"] = 999999
    ev = sign_event(ev, SEC)
    monkeypatch.setenv("GNOSTR_VOCAB", "friendly")
    assert explain_event(ev)["kind_label"] == "Post type 999999"


# --- wiring (source pins) ----------------------------------------------


def _read(rel):
    with open(os.path.join(SRC, rel)) as f:
        return f.read()


def test_post_widget_wires_the_inspector():
    src = _read("ui/post_widget.py")
    # Long-press menu carries both actions...
    assert "card.explain" in src
    assert "_open_event_explainer" in src
    # ...the dialog is opened from the stored event (pure local compute)...
    assert "get_event_by_id" in src
    assert "EventExplainDialog" in src
    # ...and a desktop right-click opens the same menu (button 3).
    assert "get_current_button() == 3" in src


def test_dialog_shows_details_and_raw_json():
    src = _read("ui/event_explain_dialog.py")
    assert 'Gtk.Expander(label="Details")' in src
    assert "raw_json" in src
    assert "set_selectable(True)" in src
    # Verdict sentence is the first thing shown, error-styled when bad.
    assert "error-label" in src


def test_dialog_imports_under_mock_gi():
    from gnostr.ui.event_explain_dialog import EventExplainDialog  # noqa: F401

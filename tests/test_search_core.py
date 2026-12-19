"""GNOSTR-SEARCH2 P1: search_core spec vectors (§9.1–§9.4) + classifier/
quality unit coverage. Pure tier-1: no gi, no network, no fixtures.

search_core is the deterministic core of docs/specs/search-ux-v1.md §8 P1:
query classifier (§2.1), REQ frame builder (§2.2/§2.3), tokenizer +
highlighter (§3.3), match verification + precision scoring (§5.2), mute drop
(§5.1), profile-enrichment selection (§3.2). The client/dialog wire-up is
covered in test_relay_roles_search.py / test_search_quality_client.py.
"""

import json
import types

import pytest

from gnostr import search_core as sc

# ---------------------------------------------------------------------------
# §9.1 classifier vectors (bech32 reference-validated in the spec)
# ---------------------------------------------------------------------------

NPUB = "npub180czyrqafk9ccls0tfxeutmv3gdn6hnlng9jcntw3u9pktpafe0sxayqca"
NOTE = "note180czyrqafk9ccls0tfxeutmv3gdn6hnlng9jcntw3u9pktpafe0shh8ap4"
BAD_NPUB = "npub180czyrqafk9ccls0tfxeutmv3gdn6hnlng9jcntw3u9pktpafe0sxayqcb"
HEX = "3bf0220c1d4d8b8c7e0f5a4d9e2f6c8a1b3d5e7f9a0b2c4d6e8f0a1b2c3d4e5f"


def test_classify_npub_person():
    assert sc.classify_query(NPUB) == {"mode": "person", "hex": HEX}


def test_classify_note_id():
    assert sc.classify_query(NOTE) == {"mode": "note-id", "hex": HEX}


def test_classify_broken_checksum_falls_through_to_text():
    # §9.1: invalid bech32 NEVER errors — it is a text query verbatim.
    assert sc.classify_query(BAD_NPUB) == {"mode": "text", "query": BAD_NPUB}


def test_classify_bare_hex_id_or_pubkey():
    assert sc.classify_query(HEX) == {"mode": "id-or-pubkey", "hex": HEX}
    # uppercase accepted, normalized to lowercase
    assert sc.classify_query(HEX.upper()) == {"mode": "id-or-pubkey", "hex": HEX}


def test_classify_text_shapes():
    assert sc.classify_query("!!!@@@###") == {"mode": "text", "query": "!!!@@@###"}
    assert sc.classify_query("gibberishqqqq") == {
        "mode": "text",
        "query": "gibberishqqqq",
    }
    assert sc.classify_query("bitcoin node") == {
        "mode": "text",
        "query": "bitcoin node",
    }
    assert sc.classify_query("") == {"mode": "text", "query": ""}
    assert sc.classify_query(None) == {"mode": "text", "query": ""}


def test_classify_naddr_addressable():
    # built with the repo's own encoder (round-trip is the assertion; the
    # bech32 reference parity of the codec itself is pinned in
    # test_nostr_types.py)
    from gnostr import packs

    enc = packs.encode_naddr(30023, HEX, "search-ux-v1", [])
    cls = sc.classify_query(enc)
    assert cls == {
        "mode": "addressable",
        "kind": 30023,
        "d": "search-ux-v1",
        "pubkey": HEX,
    }


def test_classify_nprofile_person():
    from gnostr import packs

    enc = packs.encode_nprofile(HEX, [])
    assert sc.classify_query(enc) == {"mode": "person", "hex": HEX}


def test_lookup_stages_person_two_stages_parallel():
    cls = sc.classify_query(NPUB)
    stages, seq = sc.lookup_stages(cls)
    assert seq is False
    assert stages == [
        {"kinds": [0], "authors": [HEX], "limit": 1},
        {"kinds": [1], "authors": [HEX], "limit": 20},
    ]


def test_lookup_stages_hex_sequential_ids_then_authors():
    # §9.1: 'try {"ids":[hex]} first, then {"kinds":[0],"authors":[hex]}'
    stages, seq = sc.lookup_stages({"mode": "id-or-pubkey", "hex": HEX})
    assert seq is True
    assert stages == [
        {"ids": [HEX], "limit": 1},
        {"kinds": [0], "authors": [HEX], "limit": 1},
    ]


def test_lookup_stages_note_and_addressable():
    stages, seq = sc.lookup_stages({"mode": "note-id", "hex": HEX})
    assert (seq, stages) == (False, [{"ids": [HEX], "limit": 1}])
    stages, seq = sc.lookup_stages(
        {"mode": "addressable", "kind": 30023, "d": "x", "pubkey": HEX}
    )
    assert seq is False
    assert stages == [{"kinds": [30023], "#d": ["x"], "authors": [HEX], "limit": 1}]


# ---------------------------------------------------------------------------
# §9.2 REQ payload vector
# ---------------------------------------------------------------------------


def test_build_text_req_exact_wire_vector():
    sub_id, filt = sc.build_text_req("bitcoin node", "notes", "7d", now=1797110000)
    assert sub_id == "gsearch:887869cc:p1"
    assert filt == {
        "kinds": [1],
        "search": "bitcoin node",
        "since": 1796505200,
        "limit": 50,
    }


def test_build_text_req_chips_matrix():
    # All + any time: no kinds, no since
    _, filt = sc.build_text_req("x", "all", "any", now=1000)
    assert filt == {"search": "x", "limit": 50}
    # People + 24h
    _, filt = sc.build_text_req("x", "people", "24h", now=100000)
    assert filt == {"kinds": [0], "search": "x", "since": 13600, "limit": 50}
    # Articles + 30d
    _, filt = sc.build_text_req("x", "articles", "30d", now=1000)
    assert filt == {
        "kinds": [30023],
        "search": "x",
        "since": 1000 - 2592000,
        "limit": 50,
    }


def test_build_text_req_never_carries_offset():
    # §7 hard rule / §9.6 tripwire: searchnos hard-CLOSEs on offset.
    for chips in (("all", "any"), ("notes", "24h"), ("people", "7d")):
        _, filt = sc.build_text_req("q", chips[0], chips[1], now=999)
        assert "offset" not in filt


def test_search_sub_id_deterministic_and_page_scoped():
    a = sc.search_sub_id("bitcoin node", "notes", "7d")
    assert a == "gsearch:887869cc:p1"
    assert a == sc.search_sub_id("bitcoin node", "notes", "7d")  # deterministic
    assert sc.search_sub_id("bitcoin node", "notes", "7d", page=2).endswith(":p2")
    assert sc.search_sub_id("other", "notes", "7d") != a


def test_chip_mapping_helpers():
    assert sc.chip_for_kinds(None) == "notes"
    assert sc.chip_for_kinds([0]) == "people"
    assert sc.chip_for_kinds([1]) == "notes"
    assert sc.chip_for_kinds([30023]) == "articles"
    assert sc.chip_for_since(None, 1000) == "any"
    assert sc.chip_for_since(1000 - 86400, 1000) == "24h"
    assert sc.chip_for_since(1000 - 7 * 86400, 1000) == "7d"
    assert sc.chip_for_since(500, 1000) == "s500"  # arbitrary since token


# ---------------------------------------------------------------------------
# §3.3 tokenizer + highlight
# ---------------------------------------------------------------------------


def test_tokenize_drops_short_words_and_stopwords():
    assert sc.tokenize_query("The Bitcoin Node") == ["bitcoin", "node"]
    assert sc.tokenize_query("how do i run a bitcoin node?") == [
        "run",
        "bitcoin",
        "node",
    ]
    assert sc.tokenize_query("!!!@@@###") == []
    assert sc.tokenize_query("") == []


def test_highlight_exact_vector():
    # §9.4: case-insensitive whole-word, original case preserved
    assert sc.highlight("a bitcoin Node today", ["node"]) == (
        "a bitcoin <b>Node</b> today"
    )


def test_highlight_escapes_markup_first():
    assert sc.highlight("<b>x</b> node", ["node"]) == (
        "&lt;b&gt;x&lt;/b&gt; <b>node</b>"
    )


def test_highlight_caps_at_three_matches():
    out = sc.highlight("node node node node", ["node"])
    assert out.count("<b>") == 3


def test_highlight_whole_word_only():
    # 'node' must not match inside 'nodemon'
    assert sc.highlight("run nodemon", ["node"]) == "run nodemon"


def test_highlight_centered_window_on_late_match():
    text = "x" * 300 + " bitcoin " + "y" * 300
    out = sc.highlight(text, ["bitcoin"])
    assert "<b>bitcoin</b>" in out
    assert out.startswith("…") and out.endswith("…")
    assert len(out) <= 120 + 2 + len("<b></b>") + 2


def test_preview_markup_kind0_uses_about():
    ev = {
        "kind": 0,
        "content": json.dumps({"name": "bob", "about": "runs a bitcoin node"}),
    }
    assert sc.preview_markup(ev, ["node"]) == "runs a bitcoin <b>node</b>"


def test_preview_markup_strips_markdown_markers():
    ev = {"kind": 1, "content": "my **bitcoin** node"}
    assert sc.preview_markup(ev, ["bitcoin"]) == "my <b>bitcoin</b> node"


# ---------------------------------------------------------------------------
# §5.2 match verification + precision scoring
# ---------------------------------------------------------------------------


def test_event_matches_vector():
    tokens = sc.tokenize_query("bitcoin node")
    assert sc.event_matches(
        {"kind": 1, "content": "#Bitcoin #Bitcoin #Bitcoin"}, tokens
    )
    assert not sc.event_matches({"kind": 1, "content": "4KOBHOIxx3xWCfyjV4OY"}, tokens)
    # kind 0 verifies against profile fields, not raw JSON noise
    assert sc.event_matches(
        {"kind": 0, "content": json.dumps({"name": "bitcoiner"})}, tokens
    )
    # zero tokens: NOTHING verifies (garbage query -> 0 rows, spec acceptance)
    assert not sc.event_matches({"kind": 1, "content": "anything"}, [])


def test_precision_scorer_vector():
    # §9.3: 20 received / 3 kept = 0.15 < 0.2 -> flagged
    s = sc.PrecisionScorer()
    s.record("wss://ditto.pub", 20, 3)
    assert s.precision("wss://ditto.pub") == pytest.approx(0.15)
    assert s.is_low_precision("wss://ditto.pub") is True


def test_precision_scorer_needs_20_events_before_flagging():
    s = sc.PrecisionScorer()
    s.record("wss://r", 10, 0)  # 0% but under the 20-event floor
    assert s.is_low_precision("wss://r") is False
    s.record("wss://r", 10, 8)  # rolling window: 20 recv / 8 kept = 0.4
    assert s.is_low_precision("wss://r") is False


def test_precision_scorer_rolling_window_two_pages():
    s = sc.PrecisionScorer()
    s.record("wss://r", 15, 15)  # page 1: perfect
    s.record("wss://r", 15, 0)  # page 2: garbage -> 30/15 = 0.5 not flagged
    assert s.is_low_precision("wss://r") is False
    s.record("wss://r", 15, 0)  # page 3 evicts page 1 -> 30/0 = 0.0 flagged
    assert s.is_low_precision("wss://r") is True
    assert s.precision("wss://unknown") is None
    assert s.is_low_precision("wss://unknown") is False


# ---------------------------------------------------------------------------
# §5.1 mute drop + quality_filter
# ---------------------------------------------------------------------------


def _db(muted=(), friend_lists=(), profiles=None):
    db = types.SimpleNamespace()
    db.get_mute_state = lambda: {"p": list(muted)}
    db.get_friend_mute_lists = lambda: [
        {"state": json.dumps({"p": list(fl)})} for fl in friend_lists
    ]
    db.get_profile = lambda pk: (profiles or {}).get(pk)
    return db


def test_muted_pubkeys_unions_own_and_bridge_lists():
    db = _db(muted=["a" * 64], friend_lists=[["b" * 64], ["c" * 64]])
    assert sc.muted_pubkeys(db) == {"a" * 64, "b" * 64, "c" * 64}


def test_muted_pubkeys_guards_broken_db():
    assert sc.muted_pubkeys(None) == set()
    assert sc.muted_pubkeys(types.SimpleNamespace()) == set()


def test_quality_filter_drops_muted_then_unverified():
    tokens = ["bitcoin"]
    ev_muted = {"id": "1", "pubkey": "m" * 64, "kind": 1, "content": "bitcoin"}
    ev_bad = {"id": "2", "pubkey": "g" * 64, "kind": 1, "content": "spam"}
    ev_good = {"id": "3", "pubkey": "h" * 64, "kind": 1, "content": "bitcoin!"}
    kept = sc.quality_filter([ev_muted, ev_bad, ev_good], tokens, {"m" * 64})
    assert [e["id"] for e in kept] == ["3"]


# ---------------------------------------------------------------------------
# §3.2 enrichment selection
# ---------------------------------------------------------------------------


def test_authors_to_enrich_distinct_missing_capped():
    profiles = {"a" * 64: {"name": "known"}}
    db = _db(profiles=profiles)
    events = [
        {"pubkey": "a" * 64},
        {"pubkey": "b" * 64},
        {"pubkey": "b" * 64},  # duplicate author counted once
        {"pubkey": "c" * 64},
    ]
    assert sc.authors_to_enrich(events, db) == ["b" * 64, "c" * 64]
    many = [{"pubkey": f"{i:064x}"} for i in range(60)]
    assert len(sc.authors_to_enrich(many, db)) == 50  # §3.2 cap

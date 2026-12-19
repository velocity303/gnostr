"""GNOSTR-SEARCH2 P1 client wiring: NIP-11 search gate (§2.2 invariant 2),
quality pipeline on settle (§5.1 mute drop + §5.2 verification + precision
report), identifier point lookups (§2.1), batch profile enrichment (§3.2),
and the offset prohibition tripwire (§9.6).

Reuses the FakeSearchRelay/FakeClient harness from test_relay_roles_search
(house pattern: shared fakes live in the sibling test module, imported
directly). Roles come from relay_entries; the fake relays record REQs.
"""

import json

import gnostr  # noqa: F401  (real package; harness import order)
from gnostr import relay_entries as re_

from test_relay_roles_client import BOTH_R, DM_R, READ_R, FakeClient
from test_relay_roles_search import (
    SEARCH2_R,
    SEARCH_R,
    FakeSearchRelay,
    _note,
    _search_client,
)

NPUB_HEX = "3bf0220c1d4d8b8c7e0f5a4d9e2f6c8a1b3d5e7f9a0b2c4d6e8f0a1b2c3d4e5f"


class FakeOnceRelay(FakeSearchRelay):
    """Also records request_once calls (the §3.2 batch-enrichment seam)."""

    def __init__(self, url):
        super().__init__(url)
        self.once = []  # (sub_id, filters)

    def request_once(self, sub_id, filters):
        self.once.append((sub_id, filters))


def _nip11(nip50):
    return {"supported_nips": [0, 9] + ([50] if nip50 else [])}


def _lookup_client():
    entries = re_.normalize_entries([{"url": READ_R, "roles": ["read", "write"]}])
    c = FakeClient(entries=entries)
    c.active_relays[READ_R] = FakeOnceRelay(READ_R)
    return c


# ---------------------------------------------------------------------------
# §2.2 invariant 2: never REQ a relay whose NIP-11 doc lacks NIP-50
# (the gate reads the shared groups.peek_nip11 cache — same source the
# Settings warning uses; monkeypatched here like the sentinel tests do)
# ---------------------------------------------------------------------------


def _fake_peek(nip50_urls):
    """peek_nip11 stand-in: fresh SUCCESS doc for urls in nip50_urls AND
    for urls marked 'yes'; docs absent elsewhere (unknown)."""

    def peek(url):
        if url in nip50_urls:
            return (_nip11(nip50=True), 0)
        if url in nip50_urls or url.startswith("wss://no50"):
            return (_nip11(nip50=False), 0)
        return None

    return peek


def test_nip11_gate_skips_non_nip50_relay(monkeypatch):
    from gnostr import groups

    monkeypatch.setattr(groups, "peek_nip11", lambda u: (_nip11(False), 0))
    c = _search_client()
    qid = c.search_text("bitcoin")
    # EVERY relay's doc says no NIP-50 -> all silently skipped; the dialog
    # then shows its 'no search relays' hint (qid None), never a REQ.
    for u in (SEARCH_R, SEARCH2_R):
        assert c.active_relays[u].requests == []
    assert qid is None


def test_nip11_gate_allows_nip50_and_unknown_docs(monkeypatch):
    from gnostr import groups

    monkeypatch.setattr(groups, "peek_nip11", _fake_peek({SEARCH_R}))
    c = _search_client()
    c.search_text("bitcoin")
    assert len(c.active_relays[SEARCH_R].requests) == 1  # doc says NIP-50
    # SEARCH2_R has no cached doc -> user opted in by hand -> REQ allowed
    assert len(c.active_relays[SEARCH2_R].requests) == 1


def test_nip11_gate_negative_cache_is_unknown_not_refused(monkeypatch):
    # peek_nip11 hides negative entries (returns None) — a relay whose doc
    # fetch FAILED is still 'unknown', never refused.
    from gnostr import groups

    monkeypatch.setattr(groups, "peek_nip11", lambda u: None)
    c = _search_client()
    c.search_text("bitcoin")
    assert len(c.active_relays[SEARCH_R].requests) == 1


# ---------------------------------------------------------------------------
# §5.1/§5.2 quality pipeline on settle
# ---------------------------------------------------------------------------


def test_garbage_query_emits_zero_unverified_rows():
    # Spec acceptance: 'garbage query against ditto shows 0 unverified rows'
    c = _search_client()
    qid = c.search_text("!!!@@@###")
    sub_id = c._search_pending[qid]["sub_id"]
    cb = c.active_relays[SEARCH_R]._sub_watch[sub_id]
    for i in range(5):
        cb(_note(i, 100 + i))  # a lying relay returns whatever it likes
    c._search_eose(sub_id)
    c._search_eose(sub_id)
    hits = [e for e in c.emitted if e[0] == "note-search-results"]
    assert len(hits) == 1
    assert json.loads(hits[0][2]) == []  # nothing verifies against no tokens


def test_verified_rows_survive_and_precision_report_lands():
    c = _search_client()
    qid = c.search_text("bitcoin node")
    sub_id = c._search_pending[qid]["sub_id"]
    cb = c.active_relays[SEARCH_R]._sub_watch[sub_id]
    good = {
        "kind": 1,
        "pubkey": "a" * 64,
        "content": "my bitcoin node",
        "id": "g" * 64,
        "created_at": 200,
    }
    spam = {
        "kind": 1,
        "pubkey": "b" * 64,
        "content": "4KOBHOIxx3xWCfyjV4OY",
        "id": "s" * 64,
        "created_at": 300,
    }
    cb(good)
    cb(spam)
    c._search_eose(sub_id)
    c._search_eose(sub_id)
    hits = [e for e in c.emitted if e[0] == "note-search-results"]
    events = json.loads(hits[0][2])
    assert [e["id"] for e in events] == ["g" * 64]  # spam dropped
    report = c.search_quality_report[SEARCH_R]
    assert report["received"] == 2
    assert report["kept"] == 1
    assert report["precision"] == 0.5
    assert report["low_precision"] is False


def test_muted_author_dropped_from_results():
    c = _search_client()
    c.db.get_mute_state = lambda: {"p": ["m" * 64]}
    qid = c.search_text("bitcoin")
    sub_id = c._search_pending[qid]["sub_id"]
    cb = c.active_relays[SEARCH_R]._sub_watch[sub_id]
    cb(
        {
            "kind": 1,
            "pubkey": "m" * 64,
            "content": "bitcoin from a muted guy",
            "id": "m" * 64,
            "created_at": 1,
        }
    )
    cb(
        {
            "kind": 1,
            "pubkey": "f" * 64,
            "content": "bitcoin from a friend",
            "id": "f" * 64,
            "created_at": 2,
        }
    )
    c._search_eose(sub_id)
    c._search_eose(sub_id)
    hits = [e for e in c.emitted if e[0] == "note-search-results"]
    events = json.loads(hits[0][2])
    assert [e["id"] for e in events] == ["f" * 64]


def test_precision_flag_after_20_received_3_kept():
    # §9.3 vector end-to-end through the client
    c = _search_client()
    qid = c.search_text("bitcoin node")
    sub_id = c._search_pending[qid]["sub_id"]
    cb = c.active_relays[SEARCH_R]._sub_watch[sub_id]
    for i in range(20):
        content = "a bitcoin node" if i < 3 else "4KOBHOIxx3xWCfyjV4OY"
        cb(
            {
                "kind": 1,
                "pubkey": "a" * 64,
                "content": content,
                "id": f"{i:064x}",
                "created_at": 100 + i,
            }
        )
    c._search_eose(sub_id)
    c._search_eose(sub_id)
    report = c.search_quality_report[SEARCH_R]
    assert report["received"] == 20 and report["kept"] == 3
    assert abs(report["precision"] - 0.15) < 1e-9
    assert report["low_precision"] is True


# ---------------------------------------------------------------------------
# §2.1 identifier point lookups
# ---------------------------------------------------------------------------


def test_lookup_routes_to_read_relays_not_search_relays():
    c = _search_client()
    rd = FakeOnceRelay("wss://readonly.test")
    c.active_relays["wss://readonly.test"] = rd
    c.relay_entries.append(
        {"url": "wss://readonly.test", "roles": ["read"], "enabled": True}
    )
    qid = c.search_lookup(
        [
            {"kinds": [0], "authors": [NPUB_HEX], "limit": 1},
            {"kinds": [1], "authors": [NPUB_HEX], "limit": 20},
        ]
    )
    assert qid is not None
    assert len(rd.requests) == 1  # stage 1 only
    assert rd.requests[0][1] == {"kinds": [0], "authors": [NPUB_HEX], "limit": 1}
    # SEARCH_R is search-ONLY: a lookup never touches it (SEARCH2_R also
    # holds the read role, so it legitimately receives the stage-1 REQ).
    assert c.active_relays[SEARCH_R].requests == []


def test_lookup_sequential_advances_only_when_stage_empty():
    c = _lookup_client()
    qid = c.search_lookup(
        [
            {"ids": ["a" * 64], "limit": 1},
            {"kinds": [0], "authors": ["a" * 64], "limit": 1},
        ],
        sequential=True,
    )
    sub1 = c._search_pending[qid]["sub_id"]
    assert c.active_relays[READ_R].requests[0][1] == {"ids": ["a" * 64], "limit": 1}
    c._search_eose(sub1)  # stage 1 empty -> advance
    sub2 = c._search_pending[qid]["sub_id"]
    assert sub2 != sub1
    assert c.active_relays[READ_R].requests[1][1] == {
        "kinds": [0],
        "authors": ["a" * 64],
        "limit": 1,
    }
    # stage 2 finds a profile -> settle; lookup results skip verification
    prof = {
        "kind": 0,
        "pubkey": "a" * 64,
        "content": '{"name":"x"}',
        "id": "p" * 64,
        "created_at": 5,
    }
    c.active_relays[READ_R]._sub_watch[sub2](prof)
    c._search_eose(sub2)
    hits = [e for e in c.emitted if e[0] == "note-search-results"]
    assert [e["id"] for e in json.loads(hits[0][2])] == ["p" * 64]


def test_lookup_stage_with_hits_settles_without_advancing():
    c = _lookup_client()
    qid = c.search_lookup(
        [
            {"ids": ["a" * 64], "limit": 1},
            {"kinds": [0], "authors": ["a" * 64], "limit": 1},
        ],
        sequential=True,
    )
    sub1 = c._search_pending[qid]["sub_id"]
    hit = {
        "kind": 1,
        "pubkey": "b" * 64,
        "content": "the note",
        "id": "a" * 64,
        "created_at": 9,
    }
    c.active_relays[READ_R]._sub_watch[sub1](hit)
    c._search_eose(sub1)  # stage 1 HIT -> settle immediately, no stage 2
    assert len(c.active_relays[READ_R].requests) == 1
    hits = [e for e in c.emitted if e[0] == "note-search-results"]
    assert [e["id"] for e in json.loads(hits[0][2])] == ["a" * 64]


# ---------------------------------------------------------------------------
# §3.2 batch profile enrichment
# ---------------------------------------------------------------------------


def test_fetch_profiles_batch_single_req_capped():
    c = _lookup_client()
    r = c.active_relays[READ_R]
    c.fetch_profiles_batch(["a" * 64, "b" * 64] + ["c" * 64] * 10)
    assert len(r.once) == 1
    sub_id, filt = r.once[0]
    assert sub_id.startswith("metabatch_")
    assert filt == {"kinds": [0], "authors": ["a" * 64, "b" * 64, "c" * 64], "limit": 3}
    c.fetch_profiles_batch([f"{i:064x}" for i in range(60)])
    assert len(r.once[1][1]["authors"]) == 50  # §3.2 cap


def test_fetch_profiles_batch_empty_is_noop():
    c = _lookup_client()
    c.fetch_profiles_batch([])
    assert c.active_relays[READ_R].once == []


# ---------------------------------------------------------------------------
# §9.6 offset prohibition (client-level tripwire)
# ---------------------------------------------------------------------------


def test_client_never_emits_offset_in_any_filter():
    c = _search_client()
    c.search_text("x")
    c.search_lookup([{"ids": ["a" * 64], "limit": 1}])
    for relay in c.active_relays.values():
        for _, filt, _snap in relay.requests:
            assert "offset" not in filt

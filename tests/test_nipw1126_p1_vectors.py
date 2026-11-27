"""NIPW1126-P1 acceptance harness (spec nipw1126-p1-final-v1).

Runs ALL 19 vector groups from tests/fixtures/nipw1126_p1_test_vectors.json
against the REAL shipped code paths — gnostr.relay_sentinel, gnostr.nip51 and
gnostr.zaps.request.verify_event_sig — and compares every result against the
manifest's pinned `expect` block (never its `actual` block).

Byte-exact layer: the byte-exact fixtures are consumed as shipped
(pinned sha256 verified below) and re-verified against what the shipped
planner + house signer produce.  Fixtures are NEVER regenerated here.

Pins (frozen by the contract / audit resolution t_83fe2b7d):
  created_at 1893456000 (head/shards) and 1893456001 (TV6 shrink)
  wire key order pubkey,kind,created_at,tags,content,id,sig
  json.dumps(separators=(',',':'), ensure_ascii=False)
  events ndjson   sha256 899e20936a1107e21122b5b6cc27f410209f373e6bcb9005ce4ed514ffb7b704
  req ndjson      sha256 203de9db09f76b39dc03d6457f04ddefce42c4e2f06a6847fd81b791df8d608b
"""

import hashlib
import json
import os

from gnostr import nip51, nostr_utils
from gnostr import relay_sentinel as rs
from gnostr.zaps.request import verify_event_sig

HERE = os.path.dirname(os.path.abspath(__file__))
MANIFEST_PATH = os.path.join(HERE, "fixtures", "nipw1126_p1_test_vectors.json")
EVENTS_NDJSON = os.path.join(
    HERE, "fixtures", "nipw1126-p1", "p1_fixtures_events.ndjson"
)
REQ_NDJSON = os.path.join(HERE, "fixtures", "nipw1126-p1", "p1_fixtures_req.ndjson")

EVENTS_SHA256 = "899e20936a1107e21122b5b6cc27f410209f373e6bcb9005ce4ed514ffb7b704"
REQ_SHA256 = "203de9db09f76b39dc03d6457f04ddefce42c4e2f06a6847fd81b791df8d608b"

# house throwaway keypair lineage (deviation D1) — privkey 1 / privkey 2
SEC1 = "0" * 63 + "1"
SEC2 = "0" * 63 + "2"
A1 = "79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"
A2 = "c6047f9441ed7d6d3045406e95c07cd85c778e4b8cef3ca7abac09b95c709ee5"

TS = 1893456000  # pinned created_at (deviation D2)
TS6 = 1893456001  # TV6 shrink timestamp (monotonic +1)
FETCH_PIN = 1795692600  # pinned NIP-11 fetched_at in capability_record_fixtures

KIND3, KIND10000, KIND30000, KIND10021 = 3, 10000, 30000, 10021


# ------------------------------------------------------------- fixture loading
def _load_manifest():
    with open(MANIFEST_PATH, encoding="utf-8") as fh:
        return json.load(fh)


MANIFEST = _load_manifest()
VECTORS = {v["id"]: v for v in MANIFEST["test_vectors"]}


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canon(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _strip_plan(events):
    """Order/run-invariance view: every plan field except the clock."""
    return [
        _canon({k: v for k, v in e.items() if k != "created_at"})
        for e in sorted(events, key=lambda e: (e["kind"], e["tags"][0]))
    ]


def _event_bytes(ev):
    """Fixture wire bytes, pinned key order (id/sig last)."""
    return _canon(
        {
            k: ev[k]
            for k in ("pubkey", "kind", "created_at", "tags", "content", "id", "sig")
        }
    )


def _event_lines():
    with open(EVENTS_NDJSON, encoding="utf-8") as fh:
        return [line.rstrip("\n") for line in fh if line.strip()]


def _events_by_fixture():
    ids = MANIFEST["event_fixture_ids"]
    lines = _event_lines()
    assert len(ids) == len(lines), f"{len(ids)} ids vs {len(lines)} ndjson lines"
    out = {}
    for fid, line in zip(ids, lines):
        ev = json.loads(line)
        assert _event_bytes(ev) == line, f"fixture {fid} wire bytes not pinned order"
        out[fid] = ev
    return out


def _req_lines():
    with open(REQ_NDJSON, encoding="utf-8") as fh:
        return [line.rstrip("\n") for line in fh if line.strip()]


def _fixture_ref(fid):
    return next(f for f in MANIFEST["event_fixtures"] if f["fixture"] == fid)


def _cap(name):
    """RelayCapability from a shipped capability fixture record."""
    pool = dict(MANIFEST["capability_record_fixtures"])
    pool.update(MANIFEST["synthetic_cap_fixtures"])
    return rs.RelayCapability.from_record(pool[name])


# -------------------------------------------------------------- pinned recipes
def seed_pk(i):
    return hashlib.sha256(f"gnostr-nipw-p1-follow|{i:04d}".encode("utf-8")).hexdigest()


def follows(n):
    return [seed_pk(i) for i in range(n)]


def authors(n):
    return [f"{i:064x}" for i in range(n)]


def _sign(ev, sec=SEC1):
    """House signer path (nostr_utils.sign_event), exactly as the fixtures were
    produced: id + sig added in place, house verifier must accept."""
    out = nostr_utils.sign_event(dict(ev), sec)
    assert out is not None and out.get("sig")
    assert out["id"] == nostr_utils.compute_event_id(out)
    assert verify_event_sig(out)
    return out


def expect(gid):
    return VECTORS[gid]["expect"]


# ------------------------------------------------------------ fixture integrity
def test_p1_fixture_files_sha256_match_audit_pins():
    import hashlib as _h

    with open(EVENTS_NDJSON, "rb") as fh:
        assert _h.sha256(fh.read()).hexdigest() == EVENTS_SHA256
    with open(REQ_NDJSON, "rb") as fh:
        assert _h.sha256(fh.read()).hexdigest() == REQ_SHA256


def test_p1_fixture_refs_match_shipped_ndjson():
    events = _events_by_fixture()
    for ref in MANIFEST["event_fixtures"]:
        ev = events[ref["fixture"]]
        assert ev["id"] == ref["id"]
        assert ev["sig"] == ref["sig"]
        assert ev["kind"] == ref["kind"]
        assert ev["pubkey"] == ref["pubkey"]
        assert ev["created_at"] == ref["created_at"]
        assert len(ev["tags"]) == ref["n_tags"]
        raw = _event_bytes(ev)
        assert len(raw.encode("utf-8")) == ref["json_bytes"]
        assert _sha(raw) == ref["json_sha256"]
        # every shipped fixture passes the house verifier
        assert verify_event_sig(ev) is True, ref["fixture"]


def test_p1_all_19_vector_groups_have_a_test():
    """Acceptance gate accounting: every group in the shipped vector file must
    be exercised by this harness (via expect(<gid>) or @scenario(<gid>)), and
    the group count must stay 19 as the audit pinned it."""
    import re

    gids = [v["id"] for v in VECTORS.values()]
    assert len(gids) == 19, gids
    src = open(__file__, encoding="utf-8").read()
    refs = set(re.findall(r'expect\(\s*"([^"]+)"', src)) | set(
        re.findall(r'@scenario\("([^"]+)"', src)
    )
    uncovered = [g for g in gids if g not in refs]
    assert uncovered == [], f"vector groups with no test: {uncovered}"


# =========================================================== TV0 reference 8x8
def test_tv0_reference_planner_8x8_against_shipped_planner():
    """Re-executes the 8 pinned reference-planner scenarios against the shipped
    nip51 planner (all 8 must pass, none may return None)."""
    results = {}

    def scenario(name):
        def deco(fn):
            results[name] = fn()
            return fn

        return deco

    @scenario("tv1_acceptance_2001")
    def _():
        plan = nip51.build_contact_list_events(A1, follows(2001), [2000], TS)
        head = [e for e in plan["events"] if e["kind"] == KIND3][0]
        shards = [e for e in plan["events"] if e["kind"] == KIND30000]
        ptr = [e for e in plan["events"] if e["kind"] == KIND10021]
        assert plan["cap"] == 2000 and len(head["tags"]) <= 2000
        assert len(head["tags"]) == 1992 and len(shards) >= 1 and len(ptr) == 1
        return True

    @scenario("tv2_determinism_across_runs")
    def _():
        a = nip51.build_contact_list_events(A1, follows(2001), [2000], TS)
        b = nip51.build_contact_list_events(A1, follows(2001), [2000, 4000, None], TS)
        assert _strip_plan(a["events"]) == _strip_plan(b["events"])
        assert a["shards"] == b["shards"]
        return a["cap"] == b["cap"] == 2000

    @scenario("tv3_no_advertised_caps_default")
    def _():
        plan = nip51.build_contact_list_events(A1, follows(2001), [None, None], TS)
        assert plan["cap"] == 2000 and len(plan["shards"]) == 2
        return True

    @scenario("tv4_wine_only_no_shards")
    def _():
        plan = nip51.build_contact_list_events(A1, follows(2001), [4000], TS)
        head = [e for e in plan["events"] if e["kind"] == KIND3][0]
        assert plan["cap"] == 4000 and not plan["shards"] and len(head["tags"]) == 2001
        assert not any(e["kind"] in (KIND30000, KIND10021) for e in plan["events"])
        return True

    @scenario("tv5_boundaries")
    def _():
        no_shard = nip51.build_contact_list_events(A1, follows(1992), [2000], TS)
        sharded = nip51.build_contact_list_events(A1, follows(1993), [2000], TS)
        assert not no_shard["shards"]
        assert [len(s) for s in sharded["shards"]] == [1991, 2]
        return True

    @scenario("tv6_shrink_tombstones")
    def _():
        plan = nip51.build_contact_list_events(
            A1,
            follows(1900),
            [2000],
            TS6,
            prior_d_tags=["gnostr-follows-0", "gnostr-follows-1"],
        )
        tomb = [e for e in plan["events"] if e["kind"] == KIND30000]
        ptr = [e for e in plan["events"] if e["kind"] == KIND10021]
        assert sorted(e["tags"][0][1] for e in tomb) == [
            "gnostr-follows-0",
            "gnostr-follows-1",
        ]
        assert all(len(e["tags"]) == 1 for e in tomb)
        assert len(ptr) == 1 and ptr[0]["tags"] == []
        return True

    @scenario("tv7_mute_vector")
    def _():
        mutes = {
            "p": {seed_pk(7001), seed_pk(7000)},
            "word": {"linux is better", "scambait"},
            "t": {"politics"},
            "e": {seed_pk(8000)},
        }
        ev, cap, trunc = nip51.mute_list_build(A1, mutes, [2000], TS)
        assert cap == 2000 and trunc is False and len(ev["tags"]) == 6
        big = {
            "p": {seed_pk(i) for i in range(10)},
            "word": {f"w{i}" for i in range(5)},
            "t": {f"t{i}" for i in range(5)},
            "e": {seed_pk(9000 + i) for i in range(5)},
        }
        ev2, cap2, trunc2 = nip51.mute_list_build(A1, big, [16], TS)
        assert cap2 == 16 and trunc2 is True and len(ev2["tags"]) == 16
        return True

    @scenario("tv8_mute_feed_filter")
    def _():
        mutes = {
            "p": {A2},
            "word": {"spamword"},
            "t": {"spoilers"},
            "e": {_events_by_fixture()["F-TV8-EMUTE-TARGET"]["id"]},
        }
        events = _events_by_fixture()
        want = expect("TV8-mute-feed-filter")
        return all(
            nip51.mute_list_filter(mutes, events[fid]) == want[fid] for fid in want
        )

    assert results and all(v is not None for v in results.values())
    assert expect("TV0-reference-planner-8x8") == {"all_pass": True, "n_results": 8}
    assert {"all_pass": all(results.values()), "n_results": len(results)} == expect(
        "TV0-reference-planner-8x8"
    )


# ================================================== TV1 acceptance (byte-exact)
def test_tv1_acceptance_2001_follows_cap2000_structural():
    exp = expect("TV1-acceptance-2001-folkcap2000")
    plan = nip51.build_contact_list_events(A1, follows(2001), [2000], TS)
    evs = plan["events"]
    shards = [e for e in evs if e["kind"] == KIND30000]
    ptr = [e for e in evs if e["kind"] == KIND10021]
    head = [e for e in evs if e["kind"] == KIND3][0]
    canon = plan["canonical"]

    assert plan["cap"] == exp["cap"]
    assert len(head["tags"]) == exp["head_tags"]
    assert [len(e["tags"]) - 1 for e in shards] == exp["shard_p_counts"]
    assert [len(e["tags"]) for e in shards] == exp["shard_tag_counts"]
    assert all(t[0] == "d" for e in shards for t in e["tags"][:1])
    assert len(ptr) == 1 and len(ptr[0]["tags"]) == exp["pointer_tags"]
    assert [t[1] for t in ptr[0]["tags"]] == exp["pointer_a_tags"]
    assert all(len(e["tags"]) <= 2000 for e in evs) is exp["all_events_le_cap"]
    assert ([t[1] for t in head["tags"]] == canon[:1992]) is exp[
        "head_is_prefix_mirror"
    ]
    rebuilt = [t[1] for e in shards for t in e["tags"][1:]]
    assert (rebuilt == canon) is exp["shards_rebuild_canon"]
    assert nip51.follow_sets_resolve(shards) == canon


def test_tv1_acceptance_2001_follows_cap2000_byte_exact_fixtures():
    """Shipped code's planner output, signed through the house signer, must be
    byte-identical to the byte-exact fixtures (ids e0379eef…8378 / e23b1206…c7fb
    / 550e9144…257d / eb7d86eb…acf6)."""
    shipped = _events_by_fixture()
    order = ["F-TV1-SHARD0", "F-TV1-SHARD1", "F-TV1-POINTER", "F-TV1-HEAD"]
    plan = nip51.build_contact_list_events(A1, follows(2001), [2000], TS)
    assert len(plan["events"]) == 4
    signed_sigs = []
    for fid, planned in zip(order, plan["events"]):
        signed = _sign(planned)
        signed_sigs.append(signed["sig"])
        assert _event_bytes(signed) == _event_bytes(shipped[fid]), fid
        assert signed["id"] == _fixture_ref(fid)["id"], fid
        # the pinned planner shim signs the identical digest
        assert nip51.sign_hex(planned, SEC1) == shipped[fid]["sig"], fid
    assert [verify_event_sig(shipped[f]) for f in order] == expect(
        "TV1-acceptance-2001-folkcap2000"
    )["verified_sigs"]
    assert {shipped[f]["id"] for f in order} == {
        "e0379eef73af1b1b9192f551906aa2924986cec433cca70a30c58577e7ea8378",
        "e23b12066aaf11e45ad8863274a48dd6d519924728472cea790eb98461f8c7fb",
        "550e9144b18eced08dbbacdbed19bb9f2840e16c2723272c363334b7f6db257d",
        "eb7d86eb24f5c5caf693d249876a9d5c4ea3c4698e7b18d73b5afa7a3e09acf6",
    }


# =========================================================== TV2..TV5 structure
def test_tv2_run_and_relay_order_invariance():
    exp = expect("TV2-run-order-invariance")
    a = nip51.build_contact_list_events(A1, follows(2001), [2000], TS)
    b = nip51.build_contact_list_events(
        A1, list(reversed(follows(2001))), [4000, 2000, None], TS
    )
    same = _strip_plan(a["events"]) == _strip_plan(b["events"])
    assert same is exp["identical_struct"]
    # byte layer: re-signing both plans yields the same fixture bytes
    for fid, ev_a, ev_b in zip(
        ["F-TV1-SHARD0", "F-TV1-SHARD1", "F-TV1-POINTER", "F-TV1-HEAD"],
        a["events"],
        b["events"],
    ):
        assert _event_bytes(_sign(ev_a)) == _event_bytes(_sign(ev_b)), fid


def test_tv3_default_cap_2000_when_no_relay_advertises():
    exp = expect("TV3-default-cap-2000")
    plan = nip51.build_contact_list_events(A1, follows(2001), [None, None], TS)
    head = [e for e in plan["events"] if e["kind"] == KIND3][0]
    ptr = [e for e in plan["events"] if e["kind"] == KIND10021][0]
    assert plan["cap"] == exp["cap"] == rs.DEFAULT_MAX_EVENT_TAGS
    assert len(plan["shards"]) == exp["n_shards"]
    assert len(head["tags"]) == exp["head_tags"]
    assert len(ptr["tags"]) == exp["pointer_tags"]
    # the shim itself never substitutes the DEFAULT (pinned behaviour)
    assert nip51.cap_for_publish([]) == 2000


def test_tv4_cap4000_no_shards_head_equals_uncapped_fixture():
    exp = expect("TV4-wine-cap4000-no-shards")
    plan = nip51.build_contact_list_events(A1, follows(2001), [4000], TS)
    head = [e for e in plan["events"] if e["kind"] == KIND3][0]
    assert plan["cap"] == exp["cap"]
    assert len(head["tags"]) == exp["head_tags"]
    assert (len(head["tags"]) <= 4000) is exp["head_le_cap"]
    assert len(plan["shards"]) == exp["n_shards"]
    assert (
        not any(e["kind"] in (KIND30000, KIND10021) for e in plan["events"])
    ) is exp["no_30000_or_10021"]
    signed = _sign(head)
    uncapped = _events_by_fixture()["F-UNCAPPED-HEAD2001"]
    # D4: one fixture serves both TV4 (planner head @4000) and G4a (deny @2000)
    assert _event_bytes(signed) == _event_bytes(uncapped)
    assert signed["id"] == uncapped["id"]


def test_tv5_boundary_1992_fits_1993_shards():
    exp = expect("TV5-boundaries-1992-1993")
    for n in (1992, 1993):
        plan = nip51.build_contact_list_events(A1, follows(n), [2000], TS)
        got = {
            "n_shards": len(plan["shards"]),
            "shard_p_counts": [len(s) for s in plan["shards"]],
        }
        assert got == exp[str(n)], n


# ============================================================ TV6 tombstones
def test_tv6_shrink_emits_tombstones_and_clears_pointer():
    exp = expect("TV6-shrink-tombstones")
    shipped = _events_by_fixture()
    plan = nip51.build_contact_list_events(
        A1,
        follows(1900),
        [2000],
        TS6,
        prior_d_tags=["gnostr-follows-0", "gnostr-follows-1"],
    )
    tomb = [e for e in plan["events"] if e["kind"] == KIND30000]
    ptr = [e for e in plan["events"] if e["kind"] == KIND10021]
    head = [e for e in plan["events"] if e["kind"] == KIND3][0]
    assert sorted(e["tags"][0][1] for e in tomb) == exp["tombstoned"]
    assert len(ptr) == 1 and ptr[0]["tags"] == [] and exp["pointer_cleared"]
    assert len(head["tags"]) == exp["head_tags"]
    assert (not any(len(e["tags"]) > 1 for e in tomb)) is exp["no_new_shards"]
    # byte-exact fixtures (matched by identity, not emission order: the
    # shipped plan emits head before tombstones, the fixture ndjson lists them
    # the other way round; event bytes are order-independent)
    planned = {}
    for ev in plan["events"]:
        if ev["kind"] == KIND30000:
            planned[
                {
                    "gnostr-follows-0": "F-TV6-TOMBSTONE0",
                    "gnostr-follows-1": "F-TV6-TOMBSTONE1",
                }[ev["tags"][0][1]]
            ] = ev
        elif ev["kind"] == KIND10021:
            planned["F-TV6-POINTER-CLEAR"] = ev
        else:
            planned["F-TV6-HEAD"] = ev
    assert sorted(planned) == sorted(
        ["F-TV6-TOMBSTONE0", "F-TV6-TOMBSTONE1", "F-TV6-POINTER-CLEAR", "F-TV6-HEAD"]
    )
    verified = []
    for fid in (
        "F-TV6-TOMBSTONE0",
        "F-TV6-TOMBSTONE1",
        "F-TV6-POINTER-CLEAR",
        "F-TV6-HEAD",
    ):
        signed = _sign(planned[fid], SEC1)
        assert _event_bytes(signed) == _event_bytes(shipped[fid]), fid
        verified.append(verify_event_sig(signed))
    assert verified == exp["verified_sigs"]


# ================================================== TV7 mute list order/cap
def test_tv7_mute_list_priority_order_and_truncation():
    exp = expect("TV7-mute-list-order-and-truncation")
    shipped = _events_by_fixture()
    mutes = {
        "p": {seed_pk(7001), seed_pk(7000)},
        "word": {"linux is better", "scambait"},
        "t": {"politics"},
        "e": {seed_pk(8000)},
    }
    ev, cap, trunc = nip51.mute_list_build(A1, mutes, [2000], TS)
    assert len(ev["tags"]) == exp["tags_full"]
    assert [t[0] for t in ev["tags"]] == exp["order_full"]
    assert trunc is exp["truncated_full"]
    assert _event_bytes(_sign(ev)) == _event_bytes(shipped["F-TV7-MUTE6"])

    big = {
        "p": {seed_pk(i) for i in range(10)},
        "word": {f"w{i}" for i in range(5)},
        "t": {f"t{i}" for i in range(5)},
        "e": {seed_pk(9000 + i) for i in range(5)},
    }
    ev2, cap2, trunc2 = nip51.mute_list_build(A1, big, [16], TS)
    assert len(ev2["tags"]) == exp["tags_trunc"]
    assert trunc2 is exp["truncated_trunc"]
    assert [t[0] for t in ev2["tags"]] == exp["order_trunc"]  # p > word > t > e cut
    assert _event_bytes(_sign(ev2)) == _event_bytes(shipped["F-TV7-MUTE-TRUNC16"])
    assert [
        verify_event_sig(shipped[f]) for f in ("F-TV7-MUTE6", "F-TV7-MUTE-TRUNC16")
    ] == exp["verified_sigs"]


def test_tv8_mute_feed_filter():
    exp = expect("TV8-mute-feed-filter")
    shipped = _events_by_fixture()
    mutes = {
        "p": {A2},
        "word": {"spamword"},
        "t": {"spoilers"},
        "e": {shipped["F-TV8-EMUTE-TARGET"]["id"]},
    }
    got = {fid: nip51.mute_list_filter(mutes, shipped[fid]) for fid in exp}
    assert got == exp
    # persistence round-trip keeps the same filter semantics
    restored = nip51.mute_list_parse(nip51.mute_list_serialize(mutes))
    assert {fid: nip51.mute_list_filter(restored, shipped[fid]) for fid in exp} == exp


# ===================================================== S capability normalization
S_DOCS = MANIFEST["nip11_doc_fixtures"]
S_RELAYS = {
    "S1-nostr.land": "wss://nostr.land",
    "S2-nostr.wine": "wss://nostr.wine",
    "S3-nos.lol": "wss://nos.lol",
    "S4-relay.primal.net": "wss://relay.primal.net",
    "S5-relay.snort.social": "wss://relay.snort.social",
    "S6-nostr.band": "wss://nostr.band",
}


def _normalized_records():
    out = {}
    for sid, relay in S_RELAYS.items():
        host = relay[len("wss://") :]
        doc = S_DOCS.get(host)
        if doc is None:
            # nostr.band: fetch failure path -> default provenance, no doc
            cap = rs.RelayCapability.from_doc(relay, None)
        else:
            cap = rs.RelayCapability.from_doc(relay, doc, fetched_at=FETCH_PIN)
        out[sid] = cap
    return out


def test_s_normalize_capability_records_from_shipped_nip11_docs():
    exp = expect("S-normalize-capability-records")
    for sid, want in exp.items():
        cap = _normalized_records()[sid]
        assert cap.relay == want["relay"], sid
        assert cap.health == want["health"] and cap.provenance == want["provenance"]
        assert cap.fetched_at == want["fetched_at"]
        assert cap.fees_admission_msats == want["fees_admission_msats"]
        assert (
            cap.claims == {int(k): v for k, v in want["claims"].items()}
            or cap.claims == want["claims"]
        ), sid
        # full 12-field canonical record, superset of the V1 limit keys
        assert set(cap.limits) == set(rs.LIMIT_FIELDS)
        if "limits_all_none" in want:
            assert all(v is None for v in cap.limits.values()), sid
        else:
            for field, value in want["limits_superset_V1"].items():
                assert cap.limits[field] == value, (sid, field)


def test_capability_fetch_uses_injected_opener_and_groups_cache(monkeypatch):
    """capability() reuses groups.fetch_nip11 (THE cache) with an injected
    opener; a doc-less fetch yields the default record, never a guess."""
    from gnostr import groups as g

    seen = {}

    def fake_fetch(url, opener=None, timeout=4, attempts=3, force=False):
        seen["url"] = url
        seen["opener"] = opener
        return S_DOCS["nostr.land"]

    monkeypatch.setattr(g, "fetch_nip11", fake_fetch)
    marker = object()
    cap = rs.capability("wss://nostr.land/", opener=marker, fetched_at=FETCH_PIN)
    assert seen["url"] == "wss://nostr.land"
    assert seen["opener"] is marker
    assert cap.relay == "wss://nostr.land"
    assert cap.limits["max_event_tags"] == 2000
    assert cap.provenance == "nip11"

    monkeypatch.setattr(g, "fetch_nip11", lambda *a, **k: None)
    miss = rs.capability("wss://nostr.band", opener=marker)
    assert miss.provenance == "default" and miss.doc is None
    assert all(v is None for v in miss.limits.values())


# ============================================================ G write gate order
def test_g_write_gate_order_1_to_6():
    exp = expect("G-write-gates-order")
    events = _events_by_fixture()
    decisions = {
        "G1-land-payment-deny": rs.write_allowed(
            _cap("S1-nostr.land"), events["F-PROBE-K3-1TAG"]
        ),
        "G2-restricted-writes-deny": rs.write_allowed(
            _cap("CAP_RESTRICTED"), events["F-PROBE-K1"]
        ),
        "G3-noslol-allow": rs.write_allowed(_cap("S3-nos.lol"), events["F-PROBE-K1"]),
        "G4a-uncapped2001-tags-deny": rs.write_allowed(
            _cap("CAP_2000"), events["F-UNCAPPED-HEAD2001"]
        ),
        "G4b-sharded-head1992-allow": rs.write_allowed(
            _cap("CAP_2000"), events["F-TV1-HEAD"]
        ),
        "G5-message-length-deny": (
            *rs.write_allowed(_cap("CAP_1024"), events["F-UNCAPPED-HEAD2001"]),
            rs.event_json_len(events["F-UNCAPPED-HEAD2001"]),
        ),
        "G6a-created-too-new-deny": rs.write_allowed(
            _cap("CAP_CREATED"), events["F-G6-CREATED-TOO-NEW"], now_ts=TS
        ),
        "G6b-created-too-old-deny": rs.write_allowed(
            _cap("CAP_CREATED"), events["F-G6-CREATED-TOO-OLD"], now_ts=TS
        ),
        "G6c-created-ok-allow": rs.write_allowed(
            _cap("CAP_CREATED"), events["F-G6-CREATED-OK"], now_ts=TS
        ),
        "G7-observed-payment-reject-deny": rs.write_allowed(
            _cap("CAP_PAYREJ"), events["F-PROBE-K1"]
        ),
        "G8-wine-backstop-tags-allow-then-payment-deny": rs.write_allowed(
            _cap("S2-nostr.wine"), events["F-TV1-HEAD"]
        ),
    }
    got = {
        k: [v[0], v[1]] if len(v) == 2 else [v[0], v[1], v[2]]
        for k, v in decisions.items()
    }
    assert got == {k: list(v) for k, v in exp.items()}


def test_write_gate_payment_precedes_tag_backstop_on_nopeers():
    """Q4/OQ4: nostr.wine (payment_required, max_event_tags 4000) denies with
    payment_required, and the tag backstop is not what unblocks it."""
    events = _events_by_fixture()
    allowed, reason = rs.write_allowed(_cap("S2-nostr.wine"), events["F-TV1-HEAD"])
    assert (allowed, reason) == (False, "payment_required")
    # the uncapped 2001-tag kind-3 exceeds wine's advertised 4000? no: 2001 < 4000,
    # so gate 1 (payment) is the deny — the cap backstop is not consulted first
    assert len(events["F-UNCAPPED-HEAD2001"]["tags"]) < 4000


def test_adapter_shims_return_raw_advertised_values_only(monkeypatch):
    """sentinel_max_event_tags never substitutes DEFAULT_MAX_EVENT_TAGS;
    can_write is gates 1-3 only (no event-level gates)."""
    table = {
        rs._norm(c["relay"]): rs.RelayCapability.from_record(c)
        for c in (
            MANIFEST["capability_record_fixtures"]["S1-nostr.land"],
            MANIFEST["capability_record_fixtures"]["S3-nos.lol"],
            MANIFEST["capability_record_fixtures"]["S6-nostr.band"],
            MANIFEST["synthetic_cap_fixtures"]["CAP_RESTRICTED"],
        )
    }
    monkeypatch.setattr(
        rs,
        "cached_capability",
        lambda url: (
            table[rs._norm(url)]
            if rs._norm(url) in table
            else rs.RelayCapability.from_doc(rs._norm(url), None)
        ),
    )
    assert rs.sentinel_max_event_tags("wss://nostr.land") == 2000
    assert rs.sentinel_max_event_tags("wss://nos.lol") is None
    assert rs.sentinel_max_event_tags("wss://nostr.band") is None
    assert rs.can_write("wss://nostr.land") is False  # payment_required
    assert rs.can_write("wss://nos.lol") is True
    assert rs.can_write("wss://nostr.band") is True
    assert rs.can_write("wss://restricted.example") is False


# ================================================================ GR read gates
def test_gr_read_gates_seed_membership_and_observations():
    exp = expect("GR-read-gates")
    wine_auth = rs.RelayCapability.from_doc(
        "wss://nostr.wine",
        S_DOCS["nostr.wine"],
        fetched_at=FETCH_PIN,
        observed={"auth_required_for": {"read:kind4": FETCH_PIN}},
    )
    got = {
        "GR1-wine-observed-auth-kind4-deny": list(
            rs.read_allowed(wine_auth, "read:kind4")
        ),
        "GR2-wine-kind1-allow": list(
            rs.read_allowed(_cap("S2-nostr.wine"), "read:kind1")
        ),
        "GR3-seed-aggr-noslol-land-deny": list(
            rs.read_allowed(_cap("CAP_SEED"), "read:*")
        ),
        "GR4-unreachable-deny": list(rs.read_allowed(_cap("CAP_UNREACH"), "read:*")),
    }
    assert got == {k: list(v) for k, v in exp.items()}
    # the live seed set (client.py:22) denies aggr even with no doc at all
    seed = rs.RelayCapability.from_doc("wss://aggr.nostr.land", None)
    assert rs.read_allowed(seed, "read:*") == (False, "auth_required")
    # a fetched doc that disproves auth_required re-opens the read role
    reopened = rs.RelayCapability.from_doc(
        "wss://aggr.nostr.land",
        {"limitation": {"auth_required": False}},
        fetched_at=FETCH_PIN,
    )
    assert rs.read_allowed(reopened, "read:*") == (True, None)


# ============================================================ CT COUNT tri-state
def test_ct_count_support_tri_state():
    exp = expect("CT-count-tri-state")
    land_unsupported = rs.RelayCapability.from_doc(
        "wss://nostr.land",
        S_DOCS["nostr.land"],
        fetched_at=FETCH_PIN,
        observed={"unsupported": {"count:*": FETCH_PIN}},
    )
    count_unsupported = rs.RelayCapability.from_record(
        dict(
            MANIFEST["synthetic_cap_fixtures"]["CAP_COUNT"],
            observed={"unsupported": {"count:kind3": FETCH_PIN}},
        )
    )
    got = {
        "CT1-land-claims45-false": rs.count_supported(
            _cap("S1-nostr.land"), "count:kind1"
        ),
        "CT2-land-observed-unsupported": rs.count_supported(
            land_unsupported, "count:kind1"
        ),
        "CT3-primal-claimed": rs.count_supported(
            _cap("S4-relay.primal.net"), "count:kind3"
        ),
        "CT4-observed-live-seen": rs.count_supported(
            _cap("CAP_COUNT"), "count:kind3", True
        ),
        "CT5-claimed-no-live-seen": rs.count_supported(
            _cap("CAP_COUNT"), "count:kind3", False
        ),
        "CT6-none-after-unsupported": rs.count_supported(
            count_unsupported, "count:kind3", True
        ),
    }
    assert got == exp


def test_count_ok_observation_feed_promotes_observed(monkeypatch):
    """OQ3: a COUNT that produced an OK-shaped response is the session-scoped
    'observed' signal (never persisted, never claimed as a capability)."""
    rs.reset_session_state()
    monkeypatch.setattr(rs, "_stamp", lambda: 1795692600)
    table = {"wss://relay.primal.net": _cap("S4-relay.primal.net")}
    monkeypatch.setattr(rs, "cached_capability", lambda url: table[rs._norm(url)])
    assert rs.count_supported(_cap("S4-relay.primal.net"), "count:kind3") == "claimed"
    rs.observe_count_ok("wss://relay.primal.net")
    merged = rs._merged(_cap("S4-relay.primal.net"))
    assert rs.count_supported(merged, "count:kind3") == "observed"
    assert merged.observed["count_ok_ts"] == 1795692600
    rs.reset_session_state()
    assert rs._merged(_cap("S4-relay.primal.net")).observed.get("count_ok_ts") is None
    assert (
        rs.count_supported(rs._merged(_cap("S4-relay.primal.net")), "count:kind3")
        == "claimed"
    )


# ================================================================ OK/CLOSED feeds
def test_ok_and_closed_observation_feeds(monkeypatch):
    rs.reset_session_state()
    monkeypatch.setattr(rs, "_stamp", lambda: 1795692600)
    rs.observe_ok("wss://nostr.land", False, "payment-required: premium relay", 3)
    rs.observe_ok("wss://nos.lol", False, "auth-required: NIP-42 needed", 1)
    rs.observe_ok("wss://relay.primal.net", False, "not supported: kind 30000", 30000)
    rs.observe_ok("wss://relay.snort.social", True, "", 1)
    rs.observe_closed("wss://aggr.nostr.land", "auth-required: subscription")
    land = rs._merged(_cap("S1-nostr.land"))
    noslol = rs._merged(_cap("S3-nos.lol"))
    primal = rs._merged(_cap("S4-relay.primal.net"))
    snort = rs._merged(_cap("S5-relay.snort.social"))
    assert land.observed.get("payment_rejected_ts") == 1795692600
    assert noslol.observed.get("auth_required_for") == {
        "write:kind1": 1795692600,
        "write:*": 1795692600,
    }
    assert primal.observed.get("unsupported") == {
        "write:kind30000": 1795692600,
        "write:*": 1795692600,
    }
    assert snort.observed.get("auth_required_for") == {}
    assert rs.can_write("wss://nostr.land") is False
    assert rs.can_write("wss://nos.lol") is False
    # 'not supported' is NOT a term of the frozen write gate order 1-3 (it feeds
    # the read gate and the count tri-state), so writability is unchanged here
    assert rs.can_write("wss://relay.primal.net") is True
    assert rs.write_allowed(
        primal,
        {"kind": 30000, "pubkey": A1, "created_at": TS, "tags": [], "content": ""},
    ) == (True, None)
    closed = rs._merged(_cap("CAP_SEED"))
    assert closed.observed.get("auth_required_for") == {"read:*": 1795692600}
    assert rs.read_allowed(closed, "read:*") == (False, "auth_required")
    rs.observe_closed("wss://nostr.band", "rate-limited: too many REQs")
    band = rs._merged(_cap("S6-nostr.band"))
    assert band.observed.get("rate_limited_ts") == 1795692600
    rs.reset_session_state()


# ================================================================ R chunk guard
def _req_fixture(fid):
    names = [f["fixture"] for f in MANIFEST["req_fixtures"]]
    idx = names.index(fid)
    return _req_lines()[idx]


def test_r2_chunk_2000_authors_against_nostr_land():
    exp = expect("R2-chunk-2000-authors-land")
    cap = _cap("S1-nostr.land")
    flt = {"authors": authors(2000)}
    chunks, meta = rs.chunk_plan("feed_follows", flt, cap)
    assert meta["budget"] == exp["budget"]
    assert meta["template_bytes"] == exp["template_bytes"]
    assert meta["per_chunk"] == exp["per_chunk"]
    assert [cid for cid, _ in chunks] == exp["ids"]
    counts = [len(json.loads(wire)[2]["authors"]) for _, wire in chunks]
    assert counts == exp["author_counts"]
    flat = [a for _, wire in chunks for a in json.loads(wire)[2]["authors"]]
    assert (flat == flt["authors"]) is exp["authors_order_preserved_full"]
    assert all(len(w.encode("utf-8")) <= exp["budget"] for _, w in chunks)
    # byte layer: each chunk line is the shipped REQ fixture
    for i, (_, wire) in enumerate(chunks):
        fid = f"R2-CHUNK{i:02d}"
        assert wire == _req_fixture(fid), fid
    assert plan_wire_ids_match_ids(chunks)


def test_r3_chunk_undeclared_relay_uses_safe_floor():
    exp = expect("R3-chunk-undeclared-default")
    cap = _cap("S6-nostr.band")  # default provenance: no limits
    flt = {"authors": authors(2000)}
    chunks, meta = rs.chunk_plan("feed_follows", flt, cap)
    assert meta["budget"] == exp["budget"] == rs.SAFE_FLOOR - rs.SAFETY_MARGIN
    assert rs.budget(cap) == rs.SAFE_FLOOR - rs.SAFETY_MARGIN
    assert meta["per_chunk"] == exp["per_chunk"]
    assert len(chunks) == exp["n_chunks"]
    assert [cid for cid, _ in chunks] == exp["ids"]
    assert [len(json.loads(w)[2]["authors"]) for _, w in chunks] == exp["author_counts"]
    for i, (_, wire) in enumerate(chunks):
        assert wire == _req_fixture(f"R3-CHUNK{i:02d}"), i


def test_r1_chunk_that_fits_is_untouched():
    exp = expect("R1-chunk-fits-passthrough")
    cap = _cap("S1-nostr.land")
    flt = {"authors": authors(100)}
    full = rs.req_wire("feed_follows", [flt])
    chunks, meta = rs.chunk_plan("feed_follows", flt, cap)
    assert len(chunks) == exp["n_chunks"]
    assert chunks == [("feed_follows", full)]
    assert meta["chunks"][0]["req_bytes"] == exp["unchanged_bytes"]
    assert chunks[0][1] == _req_fixture("R1-CHUNK00")
    assert chunks[0][1] == rs.plan_chunks("feed_follows", flt, cap)[0][1]


def test_r5_subid_fit_and_idempotence():
    exp = expect("R5-subid-fit-and-idempotence")
    base = "dm_auth_chunkprobe_follow_list_refresh"
    assert rs.chunk_base_id(base) == exp["base38"]
    assert f"{rs.chunk_base_id(base)}_03" == exp["base38_chunk3"]
    assert len(rs.chunk_base_id("x" * 80)) == exp["x80_clamped_len"]
    samples = (
        "feed_follows",
        "x" * 80,
        base,
        "a" * 63,
        "a" * 64,
        "thread_" + "b" * 100,
    )
    assert (
        all(
            rs.clamp_sub_id(rs.clamp_sub_id(s, 60), 60) == rs.clamp_sub_id(s, 60)
            for s in samples
        )
        is exp["idempotent_60"]
    )
    # parity with the merged client.nip01_sub_id at max_len=63 (house pattern:
    # extract the shipped function from source; no reimplementation)
    merged = _merged_nip01_sub_id()
    assert (
        all(rs.clamp_sub_id(s, 63) == merged(s) for s in samples)
        is exp["matches_merged_at_63_all_samples"]
    )
    assert all(
        len(merged(s)) <= 63 and len(rs.clamp_sub_id(s, 63)) <= 63 for s in samples
    )
    # wine advertises max_subid_length 71: the NIP-01 63 ceiling still binds
    cap = _cap("S2-nostr.wine")
    assert cap.limits["max_subid_length"] == 71
    chunks = rs.plan_chunks("x" * 80, {"authors": authors(20000)}, cap)
    assert len(chunks) > 1
    assert max(len(cid) for cid, _ in chunks) == exp["id_len_x80_chunk1"] == 63
    assert plan_wire_ids_match_ids(chunks)


# ================================================================= X / D groups
def test_x_tamper_negatives_detected_by_house_verifier():
    exp = expect("X-tamper-negatives")
    shipped = _events_by_fixture()
    import copy

    tamper = []

    ev0 = copy.deepcopy(shipped["F-TV1-HEAD"])
    last = ev0["sig"][-1]
    ev0["sig"] = ev0["sig"][:-1] + ("0" if last != "0" else "1")
    tamper.append(("sig-flipped-last-bit", verify_event_sig(ev0) is False))

    ev1 = copy.deepcopy(shipped["F-TV1-HEAD"])
    ev1["created_at"] += 1
    tamper.append(("created_at-bumped-id-mismatch", verify_event_sig(ev1) is False))

    ev2 = copy.deepcopy(shipped["F-TV1-HEAD"])
    ev2["tags"] = ev2["tags"][:-1]
    tamper.append(("tags-dropped-id-mismatch", verify_event_sig(ev2) is False))

    ev3 = copy.deepcopy(shipped["F-TV7-MUTE6"])
    ev3["pubkey"] = "ff" * 32
    tamper.append(("pubkey-swap-sig-fail", verify_event_sig(ev3) is False))

    assert [ok for _, ok in tamper] == list(exp)


def test_d_signature_determinism_resigns_identical_bytes():
    exp = expect("D-signature-determinism")
    shipped = _events_by_fixture()
    det = []
    for fid in ("F-TV1-HEAD", "F-TV1-POINTER", "F-TV7-MUTE6", "F-TV8-E3"):
        src = shipped[fid]
        ev = {
            "pubkey": src["pubkey"],
            "kind": src["kind"],
            "created_at": src["created_at"],
            "tags": src["tags"],
            "content": src["content"],
        }
        sec = SEC2 if src["pubkey"] == A2 else SEC1
        signed = _sign(ev, sec)
        det.append(_event_bytes(signed) == _event_bytes(src))
        # the planner's own shim agrees with the house signer byte-for-byte
        assert nip51.sign_hex(ev, sec) == src["sig"]
    assert det == list(exp)


def test_d_planner_output_identical_across_repeated_runs():
    a = nip51.build_contact_list_events(A1, follows(2001), [2000], TS)
    b = nip51.build_contact_list_events(A1, list(reversed(follows(2001))), [2000], TS)
    assert [_canon(e) for e in a["events"]] == [_canon(e) for e in b["events"]]
    cap = _cap("S1-nostr.land")
    c1 = rs.plan_chunks("feed_follows", {"authors": authors(2000)}, cap)
    c2 = rs.plan_chunks("feed_follows", {"authors": authors(2000)}, cap)
    assert c1 == c2


# ----------------------------------------------------------------- helpers
def plan_wire_ids_match_ids(chunks):
    """Every chunk REQ stays NIP-01-legal (<= 63 chars) and unique."""
    ids = [cid for cid, _ in chunks]
    return all(len(cid) <= 63 for cid in ids) and len(set(ids)) == len(ids)


def _merged_nip01_sub_id():
    """Pull client.nip01_sub_id out of the shipped source with ast (house
    pattern) so the parity check exercises the merged client helper."""
    import ast
    import hashlib
    import textwrap
    import urllib.parse

    src = os.path.join(os.path.dirname(HERE), "src", "gnostr", "client.py")
    tree = ast.parse(open(src, encoding="utf-8").read())
    fn = next(
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "nip01_sub_id"
    )
    ns = {"urllib": urllib.parse, "hashlib": hashlib, "SUB_ID_MAX_LEN": 63}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), src, "exec"), ns)
    return ns["nip01_sub_id"]

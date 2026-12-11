"""Find your people (spec nipw-find-your-people-v1) — pure pytest, no GTK.

Every assertion is driven by the canonical vectors file
(tests/data/nipw-find-your-people-v1-vectors.json, sha256-pinned below to
the spec card's f40c2bb3…). Covers: V1 pack validation, V2 apply/merge/
idempotency/signed kind-3/removal, V3 share-card QR golden, V4 resolve
table, V6 naddr golden, plus the §5.4 worked example, the §4 zero-profile
rendering invariant, and the §5.1 >100-member warning (never truncates).
"""

import hashlib
import json
import pathlib

import pytest

from gnostr import nostr_utils, packs

DATA = pathlib.Path(__file__).parent / "data" / "nipw-find-your-people-v1-vectors.json"
VECTORS_SHA256 = "f40c2bb397f46e6a232e5164457ec68ee54a41276551677d4ea5e7056d5bd4fa"


@pytest.fixture(scope="module")
def vectors():
    raw = DATA.read_bytes()
    assert (
        hashlib.sha256(raw).hexdigest() == VECTORS_SHA256
    ), "vendored vectors drifted from the canonical spec file"
    return json.loads(raw)


@pytest.fixture(scope="module")
def v1(vectors):
    return vectors["V1_pack_event_39089"]["event"]


@pytest.fixture(scope="module")
def keys(vectors):
    return vectors["keys"]


# --------------------------------------------------------------------------
# V1 — pack event validation (spec §7)
# --------------------------------------------------------------------------


def test_v1_pack_event_valid(v1):
    assert packs.validate_pack_event(v1) is True


def test_v1_event_id_recompute(v1):
    assert nostr_utils.compute_event_id(v1) == v1["id"]


def test_v1_address_and_members(v1):
    assert packs.pack_coord(v1) == (
        f"39089:{v1['pubkey']}:gnostr-pack/seed-crypto-curious"
    )
    assert packs.pack_members(v1) == [
        "402c1a9aecc3846c2a524aeacdbe1ec9470b59020bae0bcee4206932e92f909b",
        "52a16cdc6558b23b2c19c76162f49ee48ebaa0042b0ec64f43b3b26632d564b8",
        "aac9bcb794d18acf98e9191da39bc761491dcd7a15497f2456c3df46ea64f6ea",
    ]
    assert packs.pack_d_tag(v1) == "gnostr-pack/seed-crypto-curious"
    assert packs.pack_title(v1) == "Crypto-Curious Starter Pack"


def test_v1_tampered_sig_rejected(v1):
    bad = dict(v1)
    bad["sig"] = "00" * 64
    assert packs.validate_pack_event(bad) is False


def test_v1_tampered_id_rejected(v1):
    bad = dict(v1)
    bad["id"] = "00" * 32
    assert packs.validate_pack_event(bad) is False


def test_v1_tampered_member_list_rejected(v1):
    """Poisoned pack: adding a member invalidates the id — must never render."""
    bad = dict(v1)
    bad["tags"] = v1["tags"] + [["p", "ab" * 32]]
    assert packs.validate_pack_event(bad) is False


def test_v1_wrong_kind_rejected(v1):
    bad = dict(v1)
    bad["kind"] = 30000
    assert packs.validate_pack_event(bad) is False


def test_v1_author_mismatch_rejected(v1):
    """§7: a 39089 whose pubkey differs from the requested author filter is
    a protocol error — drop it."""
    assert packs.validate_pack_event(v1, expected_author="ab" * 32) is False
    assert packs.validate_pack_event(v1, expected_author=v1["pubkey"]) is True


# --------------------------------------------------------------------------
# V2 — apply / idempotency / signed kind-3 / whole-pack removal
# --------------------------------------------------------------------------


def test_v2_apply_merge_golden(vectors):
    v = vectors["V2_pack_apply_kind3"]
    merged = packs.apply_pack(v["input_existing_tags"], v["pack_members"])
    assert merged == v["expected_merged_tags"]


def test_v2_apply_idempotent(vectors):
    v = vectors["V2_pack_apply_kind3"]
    once = packs.apply_pack(v["input_existing_tags"], v["pack_members"])
    twice = packs.apply_pack(once, v["pack_members"])
    assert twice == v["idempotent_reapply_tags"] == once


def test_v2_existing_tags_never_rewritten(vectors):
    """Petname + relay hint of an existing follow survive pack application."""
    v = vectors["V2_pack_apply_kind3"]
    merged = packs.apply_pack(v["input_existing_tags"], v["pack_members"])
    assert merged[0] == [
        "p",
        "7d88d3509252c31372423bc320d12238ec0967c0473c931f0eaf1ed3c9fffa6e",
        "",
        "Pal",
    ]


def test_v2_signed_replaceable_kind3(vectors):
    """The merged tag list, signed by the newcomer's own key, reproduces the
    golden id + sig byte-exactly (key = sha256('gnostr-fyp-v1|newcomer'))."""
    v = vectors["V2_pack_apply_kind3"]
    golden = v["signed_replaceable_kind3"]
    priv = hashlib.sha256(b"gnostr-fyp-v1|newcomer").hexdigest()
    assert nostr_utils.get_public_key(priv) == golden["pubkey"]
    event = nostr_utils.build_event(
        golden["pubkey"], 3, "", golden["tags"], created_at=golden["created_at"]
    )
    signed = nostr_utils.sign_event(event, priv)
    assert signed is not None
    assert signed["id"] == golden["id"]
    assert signed["sig"] == golden["sig"]


def test_v2_whole_pack_removal_golden(vectors):
    v = vectors["V2_pack_apply_kind3"]
    merged = packs.apply_pack(v["input_existing_tags"], v["pack_members"])
    back = packs.remove_pack_members(merged, v["pack_members"])
    assert back == v["whole_pack_removal_expected_tags"]


def test_v2_relay_hint_applied_to_added_members(vectors):
    v = vectors["V2_pack_apply_kind3"]
    merged = packs.apply_pack(
        v["input_existing_tags"], v["pack_members"], relay_hint="wss://nos.lol"
    )
    for tag in merged[1:]:
        assert tag[2] == "wss://nos.lol"
        assert tag[3] == ""  # pack application never mints petnames


# --------------------------------------------------------------------------
# §5.4 worked example (normative)
# --------------------------------------------------------------------------


def _pack(coord_pub, d, members):
    return {
        "pubkey": coord_pub,
        "kind": 39089,
        "tags": [["d", d]] + [["p", m] for m in members],
    }


def test_worked_example_shared_members_survive():
    A, B, C, D, E = ["a" * 64, "b" * 64, "c" * 64, "d" * 64, "e" * 64]
    p1, p2 = _pack("f" * 64, "p1", [A, B, C]), _pack("f" * 64, "p2", [B, C, D])
    reg = packs.registry_apply({}, p1, 1)
    reg = packs.registry_apply(reg, p2, 2)
    follows = [A, B, C, D, E]  # kind-3 after applying both packs
    assert set(packs.manual_follows(follows, reg)) == {E}
    # Remove P1: A drops; B,C survive (covered by P2)
    after1 = packs.recompute_follows(follows, reg, remove_coord=packs.pack_coord(p1))
    assert set(after1) == {B, C, D, E}
    reg2 = packs.registry_remove(reg, packs.pack_coord(p1))
    # Then remove P2: B,C,D drop; manual E remains
    after2 = packs.recompute_follows(after1, reg2, remove_coord=packs.pack_coord(p2))
    assert after2 == [E]


def test_removal_is_commutative_under_application_order():
    A, B, C, D = ["a" * 64, "b" * 64, "c" * 64, "d" * 64]
    p1, p2 = _pack("f" * 64, "p1", [A, B, C]), _pack("f" * 64, "p2", [B, C, D])
    reg_ab = packs.registry_apply(packs.registry_apply({}, p1, 1), p2, 2)
    reg_ba = packs.registry_apply(packs.registry_apply({}, p2, 1), p1, 2)
    follows = [A, B, C, D]
    assert set(packs.recompute_follows(follows, reg_ab, packs.pack_coord(p1))) == {
        B,
        C,
        D,
    }
    assert set(packs.recompute_follows(follows, reg_ba, packs.pack_coord(p1))) == {
        B,
        C,
        D,
    }


# --------------------------------------------------------------------------
# §5.5 registry persistence round-trip
# --------------------------------------------------------------------------


def test_registry_save_load_roundtrip(tmp_path, v1):
    path = str(tmp_path / "applied_packs.json")
    reg = packs.registry_apply({}, v1, 1800000001, source_relay="wss://nos.lol")
    assert packs.registry_save(path, reg) is True
    loaded = packs.registry_load(path)
    assert loaded == reg
    coord = packs.pack_coord(v1)
    assert loaded[coord]["curator_pubkey"] == v1["pubkey"]
    assert loaded[coord]["members"] == packs.pack_members(v1)


def test_registry_load_missing_or_corrupt_is_empty(tmp_path):
    missing = str(tmp_path / "nope.json")
    assert packs.registry_load(missing) == {}
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    assert packs.registry_load(str(corrupt)) == {}


# --------------------------------------------------------------------------
# V3 — share card QR golden (spec §5.6)
# --------------------------------------------------------------------------


def test_v3_nprofile_encode_golden(vectors):
    v = vectors["V3_share_card_qr"]
    nprofile = packs.encode_nprofile(
        v["decode_roundtrip"]["pubkey"], v["decode_roundtrip"]["relays"]
    )
    assert nprofile == v["nprofile"]
    assert (
        packs.share_card_payload(
            v["decode_roundtrip"]["pubkey"], v["decode_roundtrip"]["relays"]
        )
        == v["qr_payload"]
    )


def test_v3_npub_fallback_golden(vectors):
    v = vectors["V3_share_card_qr"]
    assert packs.npub_fallback(v["decode_roundtrip"]["pubkey"]) == v["npub_fallback"]


def test_v3_decode_roundtrip(vectors):
    v = vectors["V3_share_card_qr"]
    decoded = nostr_utils.decode_nprofile(v["nprofile"])
    assert decoded[0] == v["decode_roundtrip"]["pubkey"]
    assert decoded[1] == v["decode_roundtrip"]["relays"]


def test_v3_scan_reuse_via_resolve(vectors):
    """A scanned QR payload feeds resolve_profile_identifier UNCHANGED."""
    v = vectors["V3_share_card_qr"]
    assert (
        nostr_utils.resolve_profile_identifier(v["qr_payload"])
        == v["decode_roundtrip"]["pubkey"]
    )


def test_share_card_never_bare_npub(vectors):
    """QR payload is nprofile-based; npub appears only as the text fallback."""
    v = vectors["V3_share_card_qr"]
    assert "nprofile" in v["qr_payload"]
    assert "npub" not in v["qr_payload"]


# --------------------------------------------------------------------------
# V4 — resolve table (spec §5.7): the input grammar, unchanged
# --------------------------------------------------------------------------


def test_v4_resolve_table(vectors):
    for row in vectors["V4_resolve_table"]:
        got = nostr_utils.resolve_profile_identifier(row["input"])
        assert got == row["expect"], f"row failed: {row['input'][:40]!r}"


# --------------------------------------------------------------------------
# V6 — pack sharing via naddr (spec §5.8)
# --------------------------------------------------------------------------


def test_v6_naddr_encode_golden(vectors):
    v = vectors["V6_pack_share_naddr"]
    coord, relays = v["coord"], v["relays"]
    naddr = packs.encode_naddr(coord["kind"], coord["pubkey"], coord["d"], relays)
    assert naddr == v["naddr"]


def test_v6_naddr_decode(vectors):
    v = vectors["V6_pack_share_naddr"]
    decoded = packs.decode_pack_naddr(v["naddr"])
    assert decoded == {
        "kind": 39089,
        "pubkey": v["coord"]["pubkey"],
        "d": v["coord"]["d"],
        "relays": v["relays"],
    }


def test_v6_resolve_nostr_prefixed(vectors):
    v = vectors["V6_pack_share_naddr"]
    assert (
        nostr_utils.resolve_profile_identifier(f"nostr:{v['naddr']}")
        == v["resolve_profile_identifier_nostr_prefixed"]
    )


def test_v6_pack_naddr_from_event(vectors, v1):
    v = vectors["V6_pack_share_naddr"]
    assert packs.pack_naddr(v1, v["relays"]) == v["naddr"]


def test_naddr_decoder_accepts_reordered_and_unknown_tlbs(vectors):
    """NIP-19: decoders MUST accept any TLV order and ignore unknown types."""
    v = vectors["V6_pack_share_naddr"]
    coord, pubkey = v["coord"], v["coord"]["pubkey"]
    # t3 first, unknown t9 in the middle, t2 before t0 — still decodes.
    raw = (
        bytes([3, 4])
        + (39089).to_bytes(4, "big")
        + bytes([9, 2])
        + b"\xff\xff"
        + bytes([2, 32])
        + bytes.fromhex(pubkey)
        + bytes([0, len(coord["d"])])
        + coord["d"].encode()
    )
    five = nostr_utils.convertbits(raw, 8, 5, True)
    naddr = nostr_utils.bech32_encode("naddr", five)
    decoded = packs.decode_pack_naddr(naddr)
    assert decoded["pubkey"] == pubkey
    assert decoded["d"] == coord["d"]
    assert decoded["kind"] == 39089


# --------------------------------------------------------------------------
# §4 rendering invariant + §5.1 size warning
# --------------------------------------------------------------------------


def test_shortened_handle_format():
    pk = "402c1a9aecc3846c2a524aeacdbe1ec9470b59020bae0bcee4206932e92f909b"
    assert packs.shortened_handle(pk) == "npub1…402c1a9a"


def test_member_display_zero_profile_fallback():
    """407-member packs returned ZERO kind-0 profiles on 4 relays (probe §4):
    the provenance view renders from pack data alone — not an error state."""
    pk = "402c1a9aecc3846c2a524aeacdbe1ec9470b59020bae0bcee4206932e92f909b"
    assert packs.member_display(None, pk) == "npub1…402c1a9a"
    assert packs.member_display({}, pk) == "npub1…402c1a9a"
    assert packs.member_display({"display_name": "Alice"}, pk) == "Alice"
    assert packs.member_display({"name": "alice"}, pk) == "alice"


def test_size_warning_above_100_never_truncates():
    members = [f"{i:064x}" for i in range(101)]
    pack = _pack("f" * 64, "big", members)
    assert packs.pack_size_warning(pack) is not None
    assert len(packs.pack_members(pack)) == 101  # nothing dropped
    small = _pack("f" * 64, "small", ["a" * 64])
    assert packs.pack_size_warning(small) is None


# --------------------------------------------------------------------------
# §5.6 share-relay cap + decode edge cases
# --------------------------------------------------------------------------


def test_share_relay_max_constant():
    assert packs.SHARE_RELAY_MAX == 4


def test_encode_nprofile_bad_input_returns_none():
    assert packs.encode_nprofile("nothex", ["wss://nos.lol"]) is None
    assert packs.encode_nprofile("a" * 64, ["not-ascii-\u00e9"]) is None


def test_decode_pack_naddr_rejects_non_naddr():
    assert packs.decode_pack_naddr("npub1" + "q" * 58) is None
    assert packs.decode_pack_naddr("") is None
    assert packs.decode_pack_naddr(None) is None


# --------------------------------------------------------------------------
# §9 AC4 static guards (source-scan, same style as tests/test_clipboard_api.py)
# --------------------------------------------------------------------------

REPO = pathlib.Path(__file__).resolve().parent.parent

FEATURE_SOURCES = [
    "src/gnostr/packs.py",
    "src/gnostr/ui/find_people.py",
    "src/gnostr/client.py",
    "src/gnostr/main.py",
]


def test_no_contacts_upload_or_address_book():
    """AC4 / §6.4: no contacts-upload, no address-book read, no hashed-contact
    matching anywhere in the v1 surface."""
    banned = [
        "contacts-upload",
        "contacts_upload",
        "upload_contacts",
        "address_book",
        "addressbook",
        "folks",
        "hashed_contacts",
    ]
    for rel in FEATURE_SOURCES:
        text = (REPO / rel).read_text().lower()
        for tok in banned:
            assert tok not in text, f"{rel} contains banned token {tok!r}"


def test_qr_area_uses_set_draw_func_not_draw_vfunc():
    """GTK4 snapshot renderers never call the draw vfunc on a DrawingArea
    (measured on the Librem 5 GL renderer: do_draw never fires, the area
    allocates but paints nothing). set_draw_func is the only path that runs."""
    src = (REPO / "src/gnostr/ui/find_people.py").read_text()
    assert "set_draw_func" in src
    assert "def do_draw" not in src
    assert 'connect("draw"' not in src

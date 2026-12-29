"""keyword-filter-v1 migration step 1: WordSnapshot pre-warm contract.

V6 is the load-bearing one: the snapshot path must be BYTE-IDENTICAL to
the shipped per-event normalize_text loop — same hit/no-hit AND the same
first word — at 100/500/1500 words on the 200-event bench corpus. Plus
the plumbing contracts: pair/order preservation, idempotence, and the
reserved key never leaking into a published kind-10000 or the db JSON
round-trip (every other consumer reads only the MUTE_TAG_ORDER keys).
"""

import json
import os
import sys

from gnostr import nip51

_PERF = os.path.join(os.path.dirname(os.path.abspath(__file__)), "perf")
if _PERF not in sys.path:
    sys.path.insert(0, _PERF)

from kwbench import make_events, make_words  # noqa: E402


def _ev(content):
    return {
        "id": "0" * 64,
        "pubkey": "a" * 64,
        "kind": 1,
        "content": content,
        "tags": [],
    }


# --- V6 equivalence (spec §5: byte-identical to the shipped loop) ----------


def test_v6_identical_to_shipped_loop_at_bench_sizes():
    evs = make_events(200)
    for n in (100, 500, 1500):
        words = make_words(n)
        shipped = {"word": words}
        prewarmed = nip51.state_with_word_snapshot({"word": words})
        for ev in evs:
            a = nip51.mute_state_match(shipped, ev)
            b = nip51.mute_state_match(prewarmed, ev)
            assert a == b, (
                f"V6 mismatch at {n} words, event {ev['id']}: "
                f"shipped={a} prewarmed={b}"
            )


def test_v6_first_word_identity_substring_pass():
    # multiple words hit in pass 1; container order decides which is
    # reported — both paths must report the SAME word, not just a hit.
    words = ["beta", "alpha", "gamma"]
    ev = _ev("gamma then alpha then beta")
    assert nip51.mute_state_match({"word": words}, ev) == ("word", "beta")
    snapped = nip51.state_with_word_snapshot({"word": words})
    assert nip51.mute_state_match(snapped, ev) == ("word", "beta")


def test_v6_first_word_identity_normalize_pass():
    # both words hit ONLY after normalization (tashkeel in content); the
    # snapshot must preserve container order here too — sorting pairs
    # would change the reported word.
    words = ["خبيث", "مثابر"]
    ev = _ev("هذا منشور مُثابر وخبيث مع التشكيل")
    shipped = nip51.mute_state_match({"word": words}, ev)
    snapped = nip51.mute_state_match(
        nip51.state_with_word_snapshot({"word": words}), ev
    )
    assert shipped == ("word", "خبيث")
    assert snapped == shipped


def test_snapshot_arabic_tashkeel_semantics():
    # the spec's headline vector: "مُثابر" (with tashkeel) matches the
    # bare mute word through the snapshot path.
    snapped = nip51.state_with_word_snapshot({"word": ["مثابر"]})
    hit = nip51.mute_state_match(
        snapped, _ev("هذا منشور يحتوي على كلمة مُثابر مع التشكيل")
    )
    assert hit == ("word", "مثابر")


# --- snapshot plumbing contracts --------------------------------------------


def test_word_snapshot_pairs_and_order():
    snap = nip51.word_snapshot(["b", "", "a"])
    assert snap.words == ("b", "", "a")
    # falsy words are skipped in the pairs exactly like the shipped loop,
    # order preserved otherwise.
    assert snap.norm_pairs == (("b", "b"), ("a", "a"))


def test_state_with_word_snapshot_attaches_copy_once():
    st = {"word": {"free", "money"}}
    out = nip51.state_with_word_snapshot(st)
    assert nip51.WORD_SNAPSHOT_KEY in out
    assert nip51.WORD_SNAPSHOT_KEY not in st  # caller's dict untouched
    assert nip51.state_with_word_snapshot(out) is out  # idempotent


def test_state_without_words_returned_unchanged():
    st = {"p": {"a" * 64}}
    assert nip51.state_with_word_snapshot(st) is st
    assert nip51.state_with_word_snapshot(None) == {}


def test_snapshot_all_falsy_words_skips_normalize_pass():
    snapped = nip51.state_with_word_snapshot({"word": [""]})
    assert nip51.mute_state_match(snapped, _ev("anything at all")) is None


def test_snapshot_never_leaks_into_published_list_or_db_json():
    # mute_list_build reads only MUTE_TAG_ORDER keys, and the db's JSON
    # round-trip (Database.set_mute_state) re-dumps only those keys — the
    # reserved snapshot key cannot reach the wire either way.
    st = nip51.state_with_word_snapshot({"word": ["free", "money"], "p": ["a" * 64]})
    ev, _cap, _trunc = nip51.mute_list_build("a" * 64, st, {}, 1700000000)
    words = sorted(t[1] for t in ev["tags"] if t[0] == "word")
    assert words == ["free", "money"]
    db_json = json.dumps({k: sorted(st.get(k, ())) for k in nip51.MUTE_TAG_ORDER})
    assert nip51.WORD_SNAPSHOT_KEY not in db_json


def test_mute_set_match_consumes_record_snapshot():
    # the overlay path: a subscribed set record carrying a snapshot must
    # hit through the same rung (this is what _shield_overlay_of attaches).
    rec = {
        "kind": 30029,
        "d": "shield",
        "title": "Shield",
        "state": nip51.state_with_word_snapshot({"word": ["مثابر"]}),
    }
    ev = _ev("منشور فيه كلمة مُثابر")
    hit = nip51.mute_set_match({"word": []}, [rec], ev)
    assert (hit.origin, hit.tag_type, hit.value) == ("set", "word", "مثابر")

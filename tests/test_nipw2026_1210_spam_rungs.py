"""nipw2026-1210-spam-rungs-v1 (NIPW-1210-P3): homoglyph-normalized word
mutes + cross-account duplicate rung.

Spec: ~/Briefcase/nipw-2026-12-10-proposals.md P3 (miku, 2026-12-10).
Vectors: tests/fixtures/nipw2026_1210_spam_rungs_vectors.json (spec test
vector block, re-verified byte-exact at implementation).

Rung 1 (nip51): normalize BOTH sides before the substring test, as an
ADDITIVE second pass — the shipped lowercase-substring pass (locked house
decision, nip51.py) stays byte-for-byte first and untouched.

Rung 2 (trust_shield + client): rolling-window duplicate detector —
sha256(normalized content) -> distinct authors; >= 3 distinct NON-FOLLOWED
authors inside the window collapse every event with that digest (COLLAPSE
posture, same as bot-guard). Rung sits after E1/E2/reveal and before the
rank rungs; decide() (TrustShieldPolicy) stays pure — the rung lives in
client.trust_shield_decide with window state on the client.

NOTE (spec-grounding deviation): the spec cites the bot-guard rung e64c8a9
as merged; it is NOT in main (it lives on origin/feature/nipw1207-p2). The
duplicate rung therefore occupies the same documented ladder slot (after
E2, before the rank rungs) and reuses the same `event=` call signature so
the two rungs stack cleanly when that branch merges.

Same ast-extraction pattern as test_trust_shield.py (client.py imports gi).
"""

import ast
import json
import os

import pytest

from gnostr import nip51
from gnostr import textnorm
from gnostr import trust_settings
from gnostr import trust_shield

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(
    REPO, "tests", "fixtures", "nipw2026_1210_spam_rungs_vectors.json"
)
PROVIDER = "a" * 64
RELAY = "wss://trust.example"
AUTHOR_A = "b" * 64
AUTHOR_B = "c" * 64
AUTHOR_C = "d" * 64
AUTHOR_D = "e" * 64
FOLLOWED = "f" * 64
SELF = "1" * 64


def _vectors():
    with open(FIXTURE) as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# rung 1a: textnorm — the spec vectors, byte-exact
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", _vectors()["normalize_cases"], ids=lambda c: c["case"])
def test_normalize_spec_vectors(case):
    assert textnorm.normalize_text(case["input"]) == case["expect"]


def test_digest_spec_vector():
    digest = _vectors()["digest"]
    for case in _vectors()["normalize_cases"]:
        assert textnorm.content_digest(case["input"]) == digest


def test_normalize_idempotent():
    for case in _vectors()["normalize_cases"]:
        once = textnorm.normalize_text(case["input"])
        assert textnorm.normalize_text(once) == once
    # idempotence also on already-normalized confusable output
    assert textnorm.normalize_text(textnorm.normalize_text("FRЕЕ")) == "free"


def test_normalize_strips_combining_marks():
    # precomposed e-acute and decomposed e + COMBINING ACUTE both fold to e
    assert textnorm.normalize_text("fr\u00e9e") == "free"
    assert textnorm.normalize_text("fre\u0301e") == "free"


def test_normalize_nfkc_fullwidth():
    assert textnorm.normalize_text("\uff46\uff52\uff45\uff45 zaps") == "free zaps"


def test_normalize_confusables_cyrillic_and_greek():
    # Cyrillic es U+0441 -> c, Cyrillic o U+043E -> o, Cyrillic ie U+0435 -> e
    # (written so each \\uXXXX consumes exactly four hex digits: соdе)
    assert textnorm.normalize_text("\u0441\u043ed\u0435") == "code"
    assert textnorm.normalize_text("\u03bfffer") == "offer"
    # uppercase homoglyph: casefold runs BEFORE the map, so Cyrillic IE
    # uppercase U+0415 folds onto the lowercase key
    assert textnorm.normalize_text("FR\u0415E") == "free"


def test_normalize_preserves_punctuation_and_emoji():
    # open question (b): punctuation-preserving (locked for v1)
    assert textnorm.normalize_text("buy!!! now") == "buy!!! now"
    assert textnorm.normalize_text("free \U0001f4b8 zaps") == "free \U0001f4b8 zaps"


def test_normalize_collapses_whitespace():
    assert textnorm.normalize_text("  a\t\tb \n c  ") == "a b c"


def test_normalize_never_raises_on_junk():
    assert textnorm.normalize_text(None) == ""
    assert textnorm.normalize_text(12345) == ""
    assert textnorm.normalize_text(["free"]) == ""
    assert textnorm.content_digest(None) == textnorm.content_digest("")


# ---------------------------------------------------------------------------
# rung 1b: nip51 word mute — additive normalized second pass
# ---------------------------------------------------------------------------


def _word_hit(words, content):
    return nip51.mute_state_match(
        {"word": set(words)}, {"pubkey": "c" * 64, "tags": [], "content": content}
    )


def test_mute_vector_cyrillic_variant_caught():
    vec = _vectors()["mute_case"]
    hit = _word_hit([vec["word"]], vec["content"])
    assert hit == ("word", vec["word"])


def test_plain_substring_semantics_unchanged():
    # the locked decision: lowercase substring containment, punctuation-
    # attached spam caught, clean posts never caught.
    assert _word_hit(["buy"], "do not BUY now") == ("word", "buy")
    assert _word_hit(["crypto"], "buy!!! crypto!!! now") == ("word", "crypto")
    assert _word_hit(["free"], "this note is about the linux kernel") is None


def test_homoglyph_mute_word_catches_plain_content():
    # BOTH sides normalize: a mute word typed with homoglyphs still catches
    # plain content (a user copying a disguised scam word into the list).
    assert _word_hit(["fr\u0435e"], "free gnostr zaps") == ("word", "fr\u0435e")


def test_normalized_pass_never_narrows_the_plain_pass():
    # anything the plain pass caught still matches (strictly additive):
    assert _word_hit(["free"], "FREE!!!") == ("word", "free")
    # and a homoglyph variant now matches too, reporting the USER's word
    assert _word_hit(["free"], "fr\u0435e!!!") == ("word", "free")


def test_word_mute_empty_words_ignored_in_both_passes():
    assert _word_hit(["", None], "anything") is None


# ---------------------------------------------------------------------------
# rung 2a: trust_shield pure pieces — DuplicateWindow + duplicate_candidate
# ---------------------------------------------------------------------------


def test_duplicate_candidate_threshold():
    assert trust_shield.duplicate_candidate(2) is False
    assert trust_shield.duplicate_candidate(3) is True
    assert trust_shield.duplicate_candidate(4) is True
    assert trust_shield.DUPLICATE_AUTHOR_THRESHOLD == 3


def test_duplicate_window_distinct_authors_refcounted():
    w = trust_shield.DuplicateWindow()
    w.observe("d1", "A")
    w.observe("d1", "A")  # same author twice: still ONE distinct author
    w.observe("d1", "B")
    assert w.distinct_authors("d1") == {"A", "B"}
    assert w.distinct_authors("unknown") == set()


def test_duplicate_window_eviction_is_bounded_and_refcount_safe():
    w = trust_shield.DuplicateWindow(max_events=3)
    w.observe("d1", "A")
    w.observe("d2", "X")
    w.observe("d1", "A")  # refcount: A twice on d1
    w.observe("d1", "B")  # evicts the OLDEST (d1,A) — A still has one copy
    assert len(w._events) == 3
    assert w.distinct_authors("d1") == {"A", "B"}  # A survived via refcount
    w.observe("d3", "Y")  # evicts (d2,X)
    assert w.distinct_authors("d2") == set()


def test_duplicate_window_memory_bounded_at_default():
    w = trust_shield.DuplicateWindow()
    for i in range(5000):
        w.observe(f"d{i % 7}", f"author{i % 3}")
    assert len(w._events) == trust_shield.DUPLICATE_WINDOW_MAX_EVENTS == 500


# ---------------------------------------------------------------------------
# rung 2b: client-level integration — ast-extract the real ladder onto a
# FakeClient (house pattern; NostrClient subclasses mocked GObject)
# ---------------------------------------------------------------------------

_SRC = open(os.path.join(REPO, "src", "gnostr", "client.py")).read()
_TREE = ast.parse(_SRC)
_CLIENT_CLS = next(
    n for n in _TREE.body if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
)


def _extract(name):
    fn = next(
        n for n in _CLIENT_CLS.body if isinstance(n, ast.FunctionDef) and n.name == name
    )
    mod = ast.Module(body=[fn], type_ignores=[])
    ast.fix_missing_locations(mod)
    from gi.repository import GLib  # conftest-mocked; _trust_note_pending needs it

    ns = {
        "trust_shield": trust_shield,
        "trust_settings": trust_settings,
        "textnorm": textnorm,
        "time": __import__("time"),
        "GLib": GLib,
    }
    exec(compile(mod, "<client-extract>", "exec"), ns)
    return ns[name]


_decide = _extract("trust_shield_decide")
_follows_set = _extract("_trust_follows_set")
_note_pending = _extract("_trust_note_pending")
_active = _extract("_trust_active")


class FakeDB:
    def __init__(self, rank=None):
        self._rank = rank

    def get_trust_rank(self, provider, pubkey):
        return self._rank


class FakeClient:
    """Binds the real trust_shield_decide / _trust_follows_set /
    _trust_note_pending / _trust_active."""

    trust_shield_decide = _decide
    _trust_follows_set = _follows_set
    _trust_note_pending = _note_pending
    _trust_active = _active

    def __init__(self, db, follows=()):
        self.db = db
        self.my_pubkey = SELF
        self._trust_dead = False
        self._trust_follows = set(follows)
        self._trust_revealed = set()
        self._trust_pending = set()
        self._rank_ttl = trust_shield.RankTTLCache()
        self._trust_flush_source = None
        self._trust_dup_window = trust_shield.DuplicateWindow()

    def _trust_flush(self):  # batching plumbing is not under test here
        self._trust_pending.clear()

    def _trust_flush_tick(self):
        return False


@pytest.fixture
def shield_on(monkeypatch):
    """Shield active (flag/provider/relay set). No bot-guard keys: that rung
    is not on main (see module docstring)."""
    vals = {
        "trust-shield": True,
        "trust-shield-provider": PROVIDER,
        "trust-shield-relay": RELAY,
        "trust-shield-threshold": 25,
        "trust-shield-max-age-days": 7,
    }
    monkeypatch.setattr(
        trust_settings,
        "trust_get",
        lambda key, fallback=None: vals[key] if key in vals else fallback,
    )
    return vals


def _post(author, content):
    return {"pubkey": author, "content": content, "kind": 1, "tags": []}


def test_two_authors_no_verdict(shield_on):
    c = FakeClient(FakeDB(rank=None))
    assert c.trust_shield_decide(AUTHOR_A, event=_post(AUTHOR_A, "blast")) == "normal"
    assert c.trust_shield_decide(AUTHOR_B, event=_post(AUTHOR_B, "blast")) == "normal"


def test_three_authors_collapse(shield_on):
    c = FakeClient(FakeDB(rank=None))
    assert c.trust_shield_decide(AUTHOR_A, event=_post(AUTHOR_A, "blast")) == "normal"
    assert c.trust_shield_decide(AUTHOR_B, event=_post(AUTHOR_B, "blast")) == "normal"
    # the third distinct author's OWN copy collapses too (observe-before-check)
    assert c.trust_shield_decide(AUTHOR_C, event=_post(AUTHOR_C, "blast")) == "collapse"
    # and every later event with that digest collapses, including A's
    assert c.trust_shield_decide(AUTHOR_A, event=_post(AUTHOR_A, "blast")) == "collapse"


def test_homoglyph_variants_share_one_digest(shield_on):
    # the two rungs compose: per-account homoglyph casing of the same blast
    # counts as ONE digest (spec duplicate_cases vector).
    c = FakeClient(FakeDB(rank=None))
    variants = _vectors()["duplicate_cases"]["blast_content_variants"]
    authors = (AUTHOR_A, AUTHOR_B, AUTHOR_C)
    verdicts = [
        c.trust_shield_decide(a, event=_post(a, text))
        for a, text in zip(authors, variants)
    ]
    assert verdicts == ["normal", "normal", "collapse"]


def test_followed_authors_never_count_toward_threshold(shield_on):
    # a followed author's event returns NORMAL at E2 BEFORE the rung — it
    # is never observed, so it can never push a blast over the threshold.
    c = FakeClient(FakeDB(rank=None), follows={FOLLOWED})
    assert c.trust_shield_decide(FOLLOWED, event=_post(FOLLOWED, "blast")) == "normal"
    assert c.trust_shield_decide(AUTHOR_B, event=_post(AUTHOR_B, "blast")) == "normal"
    assert c.trust_shield_decide(AUTHOR_C, event=_post(AUTHOR_C, "blast")) == "normal"
    # only 2 unfollowed authors observed so far; the THIRD unfollowed trips
    assert c.trust_shield_decide(AUTHOR_D, event=_post(AUTHOR_D, "blast")) == "collapse"


def test_followed_author_never_collapses_even_at_threshold(shield_on):
    c = FakeClient(FakeDB(rank=None), follows={FOLLOWED})
    for a in (AUTHOR_A, AUTHOR_B, AUTHOR_C):
        c.trust_shield_decide(a, event=_post(a, "blast"))
    assert c.trust_shield_decide(FOLLOWED, event=_post(FOLLOWED, "blast")) == "normal"


def test_self_never_observed(shield_on):
    c = FakeClient(FakeDB(rank=None))
    assert c.trust_shield_decide(SELF, event=_post(SELF, "blast")) == "normal"
    assert len(c._trust_dup_window._events) == 0


def test_reveal_beats_duplicate_rung(shield_on):
    c = FakeClient(FakeDB(rank=None))
    c._trust_revealed.add(AUTHOR_A)
    assert c.trust_shield_decide(AUTHOR_A, event=_post(AUTHOR_A, "blast")) == "normal"
    assert len(c._trust_dup_window._events) == 0  # reveal returns before rung


def test_no_event_leaves_window_untouched(shield_on):
    # pre-rung call shape (no event) is byte-for-byte the old ladder
    c = FakeClient(FakeDB(rank=None))
    assert c.trust_shield_decide(AUTHOR_A) == "normal"  # E3, no rank
    assert len(c._trust_dup_window._events) == 0


def test_shield_off_never_observes(monkeypatch):
    monkeypatch.setattr(trust_settings, "trust_get", lambda key, fallback=None: False)
    c = FakeClient(FakeDB(rank=None))
    assert c.trust_shield_decide(AUTHOR_A, event=_post(AUTHOR_A, "blast")) == "normal"
    assert len(c._trust_dup_window._events) == 0


def test_empty_content_never_arms_the_rung(shield_on):
    # kind-6 reposts carry content "" — one shared digest across unrelated
    # events would be a false-positive class; the rung must skip them.
    c = FakeClient(FakeDB(rank=None))
    for a in (AUTHOR_A, AUTHOR_B, AUTHOR_C):
        assert c.trust_shield_decide(a, event=_post(a, "")) == "normal"
    assert c.trust_shield_decide(AUTHOR_D, event=_post(AUTHOR_D, "   ")) == "normal"
    assert len(c._trust_dup_window._events) == 0


def test_junk_event_shape_never_raises(shield_on):
    c = FakeClient(FakeDB(rank=None))
    assert c.trust_shield_decide(AUTHOR_A, event="not-a-dict") == "normal"
    assert c.trust_shield_decide(AUTHOR_A, event={}) == "normal"


def test_window_eviction_clears_threshold(shield_on):
    # blast scrolls out of the rolling window -> new copies stop collapsing
    c = FakeClient(FakeDB(rank=None))
    c._trust_dup_window = trust_shield.DuplicateWindow(max_events=4)
    for a in (AUTHOR_A, AUTHOR_B, AUTHOR_C):
        c.trust_shield_decide(a, event=_post(a, "blast"))  # C trips the rung
    # flood unrelated content: every blast entry evicts (window holds 4)
    for i in range(4):
        assert (
            c.trust_shield_decide(AUTHOR_D, event=_post(AUTHOR_D, f"noise {i}"))
            == "normal"
        )
    assert c.trust_shield_decide(AUTHOR_A, event=_post(AUTHOR_A, "blast")) == "normal"


# ---------------------------------------------------------------------------
# ladder position + purity source pins
# ---------------------------------------------------------------------------


def test_rung_sits_after_exemptions_before_rank_rungs():
    src = _SRC
    body = src[src.index("def trust_shield_decide") :]
    i_reveal = body.index("_trust_revealed")
    i_rung = body.index("_trust_dup_window.observe")
    i_rank = body.index("get_trust_rank")
    assert i_reveal < i_rung < i_rank


def test_policy_decide_stays_pure():
    # the rung must NOT leak window state into TrustShieldPolicy.decide
    src = open(os.path.join(REPO, "src", "gnostr", "trust_shield.py")).read()
    i = src.index("def decide")
    j = src.index("def ", i + 1) if "def " in src[i + 1 :] else len(src)
    decide_body = src[i:j]
    assert "DuplicateWindow" not in decide_body
    assert "deque" not in decide_body


def test_nip51_plain_pass_precedes_normalized_pass():
    src = open(os.path.join(REPO, "src", "gnostr", "nip51.py")).read()
    body = src[src.index("def mute_state_match") :]
    i_plain = body.index("if word and word in content")
    i_norm = body.index("norm_content")
    assert i_plain < i_norm


def test_textnorm_installed_in_meson_and_init():
    # DOX flatpak rule: every new src module ships via install_data
    mb = open(os.path.join(REPO, "src", "gnostr", "meson.build")).read()
    assert "'textnorm.py'," in mb
    init = open(os.path.join(REPO, "src", "gnostr", "__init__.py")).read()
    assert "from . import textnorm" in init
    # and textnorm stays gi-free (the whole point of the early-import rule)
    tn = open(os.path.join(REPO, "src", "gnostr", "textnorm.py")).read()
    assert "gi.repository" not in tn

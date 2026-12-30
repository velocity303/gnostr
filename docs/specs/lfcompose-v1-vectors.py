"""Regenerate the LFCompose v1 test vectors (docs/specs/lfcompose-v1.md §7).

Loads nip44/longform directly via importlib so the script runs on plain
CPython without gi/GTK. Requires the `ecdsa` package only.

Usage: python3 docs/specs/lfcompose-v1-vectors.py
"""
import importlib.util
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve()
SRC = HERE.parents[2] / "src" / "gnostr"


def _load(name, extra=()):
    # nip44 imports .libcrypto relatively; longform imports .nip44/.nostr_utils.
    # Build a synthetic package so relative imports resolve without running
    # src/gnostr/__init__.py (which pulls in gi).
    pkg = "lfcompose_vectors_pkg"
    if pkg not in sys.modules:
        import types
        p = types.ModuleType(pkg)
        p.__path__ = [str(SRC)]
        sys.modules[pkg] = p
    spec = importlib.util.spec_from_file_location(
        f"{pkg}.{name}", SRC / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{pkg}.{name}"] = mod
    spec.loader.exec_module(mod)
    return mod


try:
    import ecdsa  # noqa: F401
except ImportError:
    sys.exit("needs the pure-python 'ecdsa' package (pip install --user ecdsa)")

nostr_utils = _load("nostr_utils")
nip44 = _load("nip44")
longform = _load("longform")

PRIV = "11" * 32
sk = ecdsa.SigningKey.from_string(bytes.fromhex(PRIV), curve=ecdsa.SECP256k1)
PUB = "%064x" % sk.get_verifying_key().pubkey.point.x()
CREATED = 1766000000

# V1: self conversation key (byte-exact pin)
conv = nip44.get_conversation_key(bytes.fromhex(PRIV), bytes.fromhex(PUB))
assert conv.hex() == (
    "a65131cde28eaad748cae74823789762b626ec54411e4e2f7bc125d30b689899"), conv.hex()

# V2: inner unsigned draft JSON (exact)
inner = {
    "kind": 30023,
    "created_at": CREATED,
    "pubkey": PUB,
    "tags": [["d", "hello-gnostr"], ["title", "Hello gnostr"],
             ["t", "nostr"], ["t", "linux"]],
    "content": "# Hello\n\nFirst **long-form** draft.",
}
inner_json = json.dumps(inner, separators=(",", ":"), ensure_ascii=False)
assert '"tags":[["d","hello-gnostr"],["title","Hello gnostr"]' in inner_json

# wrap + round-trip (V3)
ct = nip44.encrypt(inner_json, conv)
assert nip44.decrypt(ct, conv) == inner_json  # nonce is random; decrypt pins it
wrap = {
    "kind": 31234, "created_at": CREATED, "pubkey": PUB,
    "tags": [["p", PUB], ["k", "30023"], ["d", "hello-gnostr"]],
    "content": ct,
}
entry = longform.parse_draft_event(
    dict(wrap, id="ab" * 32), privkey_hex=PRIV, self_pubkey_hex=PUB)
assert entry is not None
assert entry.d == "hello-gnostr" and entry.title == "Hello gnostr"
assert entry.content == inner["content"] and entry.target_kind == 30023
assert entry.word_count == 5
assert entry.extra_tags == [["t", "nostr"], ["t", "linux"]]

# V4: publish rebuild keeps d continuity
tmpl = longform.build_article_from_draft(entry, PUB)
assert tmpl["kind"] == 30023
assert [t for t in tmpl["tags"] if t[0] == "d"] == [["d", "hello-gnostr"]]
assert tmpl["content"] == inner["content"]

print("lfcompose-v1 vectors V1-V4: PASS")
print("V5 slugify table is asserted in tests/test_longform.py (S1 card).")

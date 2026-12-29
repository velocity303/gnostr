"""Shared harness for the hydrate-native benchmarks (t_c90ad71e).

Replicates the SHIPPING crypto/DB code byte-for-byte (skill rule: use
gnostr.verify.batch_verify etc. directly, never re-derived copies).
gi/proxy_opener/lnurl are stubbed; the stubs only stand in for the import
wall, never for measured work.
"""
import json
import os
import sys
import time
import types

REPO = os.environ.get("GNNOSTR_REPO", os.path.expanduser("~/hb"))
SRC = os.path.join(REPO, "src")

# ---- import stubs (import wall only; nothing measured uses these) ----
gi = types.ModuleType("gi")
gi_repository = types.ModuleType("gi.repository")


class _GLib:
    @staticmethod
    def get_user_data_dir():
        return os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/hb/dbhome"))


gi_repository.GLib = _GLib
gi.require_version = lambda *a: None
sys.modules["gi"] = gi
sys.modules["gi.repository"] = gi_repository

proxy_opener_stub = types.ModuleType("gnostr.proxy_opener")
proxy_opener_stub.proxy_opener = lambda *a, **k: None  # never called
sys.modules["gnostr.proxy_opener"] = proxy_opener_stub

lnurl_stub = types.ModuleType("gnostr.zaps.lnurl")


def _lnurl_getattr(name):
    # PEP-562: any name zaps/__init__ imports resolves to a dummy exception
    # class (nothing measured calls them).
    return type(name, (Exception,), {})


lnurl_stub.__getattr__ = _lnurl_getattr
sys.modules["gnostr.zaps.lnurl"] = lnurl_stub

# ---- synthetic-package trick: import submodules without gi-heavy __init__
pkg = types.ModuleType("gnostr")
pkg.__path__ = [os.path.join(SRC, "gnostr")]
sys.modules["gnostr"] = pkg
sys.path.insert(0, SRC)

import gnostr.feed_classify  # noqa: E402  (real; database.py imports it)
import gnostr.nostr_utils as NU  # noqa: E402  (real: compute_event_id, sign_event)
import gnostr.verify as HOUSE  # noqa: E402  (real shipping batch verifier)
import gnostr.zaps.request as ZR  # noqa: E402  (real single verifier)

BASE_TS = 1_893_456_000  # fixed future timestamps per gnostr-spec-vectors rule


def load_corpus(path):
    with open(path) as f:
        return json.load(f)


def make_corpus(n=2048, priv_hex="11" * 32):
    """Signed kind-1 events at FLX1-realistic shape (~416B content avg)."""
    events = []
    for i in range(n):
        body = (
            f"note {i} " + ("the quick brown fox jumps over the lazy dog " * 8)
        )[: 380 + (i % 120)]
        ev = {
            "pubkey": NU.get_public_key(priv_hex) if hasattr(NU, "get_public_key") else None,
            "created_at": BASE_TS + i,
            "kind": 1,
            "content": body,
            "tags": [["client", "gnostr"], ["language", "en"]],
        }
        if ev["pubkey"] is None:
            from ecdsa import SECP256k1
            from ecdsa.keys import SigningKey

            sk = SigningKey.from_string(bytes.fromhex(priv_hex), curve=SECP256k1)
            ev["pubkey"] = sk.get_verifying_key().to_string("compressed").hex()
        events.append(NU.sign_event(ev, priv_hex))
    return events

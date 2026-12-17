"""Engagement fetch caps raised — engagement audit item 5.

Popular threads truncated silently: thread reactions capped at 100 combined
kind-6/7 per root, replies/comments at 50, and the zap live-sub limit of 50
applied ACROSS the whole follow graph (up to 300 authors), so only the 50
newest receipts ever arrived.

Fix (raise path, per the card's "paginate or raise" option): caps raised to
the de facto relay ceiling — reactions 500 (most relays clamp `limit` to 500
anyway; a continuation page beyond it would need per-relay EOSE plumbing),
replies/comments 200, zaps 200 (bounded startup LNURL-verification cost).
NIP-45 COUNT was evaluated and NOT implemented: none of the relays in use
(nos.lol, relay.primal.net, relay.damus.io, nostr.wine) advertise `count` in
their NIP-11 doc (live probe 2026-12-16), so a COUNT REQ would buy nothing.

NostrClient subclasses the conftest-mocked GObject, so methods are
ast-extracted from source and bound onto fake selves (house pattern,
see test_follow_sync / test_1111_on_kind1).
"""

import ast
import json
import os
import types

_CLIENT_PATH = os.path.normpath(
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr", "client.py"
    )
)
_ROOT = "a" * 64


def _extract_method(path, class_name, method_name, extra_ns=None):
    """Compile one method out of a source file without importing the module
    (the real class subclasses the conftest-mocked GObject)."""
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    ns = {
        "json": json,
        "GLib": types.SimpleNamespace(idle_add=lambda fn, *a: fn(*a)),
    }
    if extra_ns:
        ns.update(extra_ns)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), path, "exec"), ns)
    return ns[method_name]


class _SubRecorder:
    def __init__(self):
        self.subscribed = []

    def subscribe(self, sub_id, filters, snapshot=False):
        self.subscribed.append((sub_id, filters))


# --- 1. fetch_thread REQ caps (tier-1 pin) ----------------------------------


def _fetch_thread():
    return _extract_method(
        _CLIENT_PATH,
        "NostrClient",
        "fetch_thread",
        {"nip01_sub_id": lambda s: s[:63]},
    )


def test_fetch_thread_req_shape_new_caps():
    fetch_thread = _fetch_thread()
    self = _SubRecorder()
    fetch_thread(self, _ROOT)
    assert len(self.subscribed) == 1
    sub_id, filters = self.subscribed[0]
    assert sub_id.startswith("thread_")
    assert len(sub_id) <= 63  # NIP-01 clamp (test_subid_nip01) intact
    # root + kind-1 replies + reactions/reposts + NIP-22 comments
    assert filters[0] == {"ids": [_ROOT]}
    assert filters[1] == {"kinds": [1], "#e": [_ROOT], "limit": 200}
    assert filters[2] == {"kinds": [6, 7], "#e": [_ROOT], "limit": 500}
    assert filters[3] == {"kinds": [1111], "#e": [_ROOT], "limit": 200}


def test_caps_never_silently_shrink_again():
    """Regression guard: each cap is at least the raised value AND the
    reactions cap sits at the 500 relay ceiling — a future refactor lowering
    a filter back to 50/100 (the audit-item-5 truncation) fails here."""
    fetch_thread = _fetch_thread()
    self = _SubRecorder()
    fetch_thread(self, _ROOT)
    _, filters = self.subscribed[0]
    replies, reactions, comments = filters[1], filters[2], filters[3]
    assert replies["limit"] >= 200
    assert reactions["limit"] >= 500
    assert comments["limit"] >= 200
    # the old audit-item-5 caps must be gone from this function entirely
    assert replies["limit"] != 50
    assert reactions["limit"] != 100
    assert comments["limit"] != 50


# --- 2. zap live-sub cap ------------------------------------------------------


def _subscribe_zaps():
    return _extract_method(_CLIENT_PATH, "NostrClient", "subscribe_zaps")


def test_zap_sub_limit_raised_and_authors_still_clamped():
    subscribe_zaps = _subscribe_zaps()
    self = _SubRecorder()
    authors = ["b" * 64, "c" * 64]
    subscribe_zaps(self, authors)
    assert len(self.subscribed) == 1
    sub_id, filters = self.subscribed[0]
    assert sub_id == "sub_zaps"
    assert filters == {"kinds": [9735], "#p": authors, "limit": 200}
    # 300-author clamp (relay-economy guard, test_backfill_phase2 lineage)
    many = ["%02x" % i + "0" * 62 for i in range(350)]
    self2 = _SubRecorder()
    subscribe_zaps(self2, many)
    _, filters2 = self2.subscribed[0]
    assert len(filters2["#p"]) == 300
    assert filters2["limit"] >= 200 and filters2["limit"] != 50


def test_zap_sub_no_authors_no_req():
    subscribe_zaps = _subscribe_zaps()
    self = _SubRecorder()
    subscribe_zaps(self, [])
    subscribe_zaps(self, None)
    assert self.subscribed == []

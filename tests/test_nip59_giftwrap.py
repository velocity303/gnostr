"""GIFTWRAP (kanban t_248e395c): NIP-59 gift-wrapped DM receive.

Fixture tests: a known keypair's kind-4 (and the NIP-17 kind-14 / NIP-44
kind-44 rumor variants) is wrapped under every NIP-59 convention gnostr
admits — legacy direct (wrap 13), legacy seal (13 -> 14 -> rumor), and
current (1059 -> 13 -> rumor) — and DMService.unwrap()/schedule_unwrap()
must recover the plaintext rumor, persist it under the SIGNED rumor's own
id, and land it in the gateway exactly like a native kind-4.

Harness is tier-1 house style (see tests/AGENTS.md): DMService methods are
read from source with ast and bound to a fake self — DMService is a
GObject.Object subclass and NostrClient's module pulls gi; the real
gateway (SQLiteDMGateway) and the real nip44/nostr_utils are used for
byte-exact round-trips.

Send path is deliberately untested here: GIFTWRAP is receive-only.
"""

import ast
import functools
import json
import os
import threading
import time

import ecdsa
import pytest

import gnostr.nip44 as nip44
from gnostr.nostr_utils import compute_event_id, get_public_key, sign_event

SRC = os.path.join(os.path.dirname(__file__), "..", "src", "gnostr")
DM_SERVICE_SRC = os.path.join(SRC, "service", "dm_service.py")
CLIENT_SRC = os.path.join(SRC, "client.py")
CLIENT_SRC_TEXT = open(CLIENT_SRC, encoding="utf-8").read()

# Deterministic on-curve identities (scalars < secp256k1 n; pubkeys are
# derived, never invented — a hex string is not a valid pubkey).
OUR_PRIV = "aa" * 32
OUR_PK = get_public_key(OUR_PRIV)
SENDER_PRIV = "bb" * 32
SENDER_PK = get_public_key(SENDER_PRIV)
EPH1_PRIV = "cc" * 32
EPH1_PK = get_public_key(EPH1_PRIV)
EPH2_PRIV = "dd" * 32
EPH2_PK = get_public_key(EPH2_PRIV)

_T0 = 1735689600  # fixed rumor timestamp


def _dm_methods():
    tree = ast.parse(open(DM_SERVICE_SRC, encoding="utf-8").read())
    class_def = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "DMService"
    )
    return {n.name: n for n in class_def.body if isinstance(n, ast.FunctionDef)}


def _dm_unbound(name):
    fn = _dm_methods()[name]
    fn.decorator_list = []
    ns = {"json": json, "threading": threading}  # unwrap/_layer_event use json
    # Bind the file's module-level constants (WRAP_KINDS/SEAL_KINDS/
    # RUMOR_KINDS) into the exec ns — an AST-extracted method NameErrors on
    # any module constant its body reads (house pattern, cf.
    # test_relay_usage_economy.py).
    tree = ast.parse(open(DM_SERVICE_SRC, encoding="utf-8").read())
    for node in tree.body:
        if isinstance(node, ast.Assign):
            exec(
                compile(ast.Module(body=[node], type_ignores=[]), DM_SERVICE_SRC, "exec"),
                ns,
            )
    exec(compile(ast.Module(body=[fn], type_ignores=[]), DM_SERVICE_SRC, "exec"), ns)
    ns["nip44"] = nip44  # dm_service imports it module-level (after the class)
    return ns[name]


def _make_dm_service(gateway, our_privkey):
    """Real DMService methods bound onto a fake self (tier-1 house pattern)."""
    methods = _dm_methods()
    fake = type("FakeDM", (), {})()
    fake._our_pubkey_value = get_public_key(our_privkey)
    # DMService.__init__ normalizes the privkey to raw bytes via
    # _as_key_bytes — the fake must carry the same shape.
    fake._our_privkey = bytes.fromhex(our_privkey)
    fake._gateway = gateway
    fake._conv_cache = {}
    fake._conv_lock = threading.Lock()
    fake._idle_add = lambda fn, *a: fn(*a)
    fake._unwrapping = set()
    fake._decrypting = set()
    fake.emitted = []
    fake.emit = lambda sig, *a: fake.emitted.append((sig,) + a)
    for name in methods:
        setattr(
            fake,
            name,
            functools.partial(_dm_unbound(name), fake),
        )
    return fake


def _conv(priv_hex, pub_hex):
    return nip44.get_conversation_key(bytes.fromhex(priv_hex), bytes.fromhex(pub_hex))


def _inner_json(ev):
    return json.dumps(ev, separators=(",", ":"), ensure_ascii=False)


def _rumor4(plaintext, ts=_T0, sender_priv=SENDER_PRIV, sender_pk=SENDER_PK,
            recipient_pk=OUR_PK):
    """Kind-4 rumor: content NIP-44-sealed sender->recipient, like native."""
    rumor = {
        "pubkey": sender_pk,
        "created_at": ts,
        "kind": 4,
        "tags": [["p", recipient_pk]],
        "content": nip44.encrypt(plaintext, _conv(sender_priv, recipient_pk)),
    }
    rumor["id"] = compute_event_id(rumor)  # sig-independent id
    return rumor  # unsigned: wrapped rumors carry no top-level sig


def _seal(inner, kind, signer_priv, signer_pk, recipient_pk, ts):
    ev = {
        "pubkey": signer_pk,
        "created_at": ts,
        "kind": kind,
        "tags": [],
        "content": nip44.encrypt(_inner_json(inner), _conv(signer_priv, recipient_pk)),
    }
    return sign_event(ev, signer_priv)


def _wrap(inner_ev, kind, eph_priv, eph_pk, recipient_pk, ts):
    ev = {
        "pubkey": eph_pk,
        "created_at": ts,
        "kind": kind,
        "tags": [["p", recipient_pk]],
        "content": nip44.encrypt(_inner_json(inner_ev), _conv(eph_priv, recipient_pk)),
    }
    return sign_event(ev, eph_priv)


def _legacy_direct(rumor, eph_priv=EPH1_PRIV, eph_pk=EPH1_PK):
    """Original NIP-59: kind-13 wrap holds the kind-4 rumor directly."""
    return _wrap(rumor, 13, eph_priv, eph_pk, OUR_PK, rumor["created_at"] + 2)


def _legacy_seal(rumor, eph_priv=EPH1_PRIV, eph_pk=EPH1_PK):
    """Pre-rename convention: wrap 13 -> seal 14 -> rumor 4."""
    seal = _seal(rumor, 14, SENDER_PRIV, SENDER_PK, OUR_PK, rumor["created_at"] + 1)
    return _wrap(seal, 13, eph_priv, eph_pk, OUR_PK, rumor["created_at"] + 2)


def _current(rumor, eph_priv=EPH1_PRIV, eph_pk=EPH1_PK):
    """Current NIP-59/NIP-17: wrap 1059 -> seal 13 -> rumor."""
    seal = _seal(rumor, 13, SENDER_PRIV, SENDER_PK, OUR_PK, rumor["created_at"] + 1)
    return _wrap(seal, 1059, eph_priv, eph_pk, OUR_PK, rumor["created_at"] + 2)


class FakeGateway:
    def __init__(self):
        self.saved = []
        self.lock = threading.Lock()

    def save_event(self, ev):
        self.saved.append(dict(ev))

    def update_content(self, event_id, content):
        for ev in self.saved:
            if ev.get("id") == event_id:
                ev["content"] = content


# ── unwrap: every admitted convention recovers the rumor ─────────────────


@pytest.mark.parametrize(
    "build,label",
    [
        (_legacy_direct, "legacy wrap-13 direct kind-4"),
        (_legacy_seal, "legacy wrap-13 seal-14 kind-4"),
        (_current, "current wrap-1059 seal-13 kind-4"),
    ],
    ids=str,
)
def test_wrap_conventions_unwrap_to_kind4_rumor(build, label):
    plaintext = "gm from a gift-wrap client 🎁"
    rumor = _rumor4(plaintext)
    wrap = build(rumor)
    svc = _make_dm_service(FakeGateway(), OUR_PRIV)

    row, recovered = svc.unwrap(wrap)

    assert recovered == plaintext, label
    # The persisted rumor row is the NATIVE kind-4 message: signed rumor's
    # own id (identical to the id the same DM carries when sent unwrapped),
    # author, kind and timestamp — not the wrap's.
    assert row["id"] == rumor["id"]
    assert row["pubkey"] == SENDER_PK
    assert row["kind"] == 4
    assert row["created_at"] == rumor["created_at"]
    assert row["content"] == plaintext
    # Direction is derived by the gateway (save_event computes is_inbound
    # from pubkey vs our own key); the row is a plain normalized event.
    assert row["pubkey"] == SENDER_PK


def test_nip17_plaintext_rumor14_unwraps():
    """Current chain with a plaintext kind-14 chat rumor (NIP-17)."""
    rumor = {
        "pubkey": SENDER_PK,
        "created_at": _T0,
        "kind": 14,
        "tags": [["p", OUR_PK]],
        "content": "plain-text rumor chat",
    }
    wrap = _current(rumor)
    svc = _make_dm_service(FakeGateway(), OUR_PRIV)
    row, plaintext = svc.unwrap(wrap)
    assert plaintext == "plain-text rumor chat"
    assert row["kind"] == 14
    assert row["content"] == "plain-text rumor chat"


def test_kind44_sealed_direct_rumor_unwraps():
    """Kind-44 sealed-direct rumor inside the seal (NIP-44 content)."""
    rumor = {
        "pubkey": SENDER_PK,
        "created_at": _T0,
        "kind": 44,
        "tags": [["p", OUR_PK]],
        "content": nip44.encrypt("sealed direct", _conv(SENDER_PRIV, OUR_PK)),
    }
    wrap = _current(rumor)
    svc = _make_dm_service(FakeGateway(), OUR_PRIV)
    row, plaintext = svc.unwrap(wrap)
    assert plaintext == "sealed direct"
    assert row["kind"] == 44
    assert row["content"] == "sealed direct"


# ── guards ───────────────────────────────────────────────────────────────


def test_impersonation_guard_rejects_rumor_signed_by_wrong_key():
    """NIP-59 recv rule: the seal is signed by the rumor's author."""
    rumor = _rumor4("hello")
    seal = _seal(rumor, 13, EPH2_PRIV, EPH2_PK, OUR_PK, _T0 + 1)  # signer != rumor.pubkey
    wrap = _wrap(seal, 1059, EPH1_PRIV, EPH1_PK, OUR_PK, _T0 + 2)
    svc = _make_dm_service(FakeGateway(), OUR_PRIV)
    with pytest.raises(ValueError, match="impersonation"):
        svc.unwrap(wrap)


def test_non_dm_rumor_is_rejected():
    rumor = {
        "pubkey": SENDER_PK,
        "created_at": _T0,
        "kind": 7,
        "tags": [["p", OUR_PK], ["e", "ab" * 32]],
        "content": "+ react",
    }
    wrap = _current(rumor)
    svc = _make_dm_service(FakeGateway(), OUR_PRIV)
    with pytest.raises(ValueError, match="not a DM"):
        svc.unwrap(wrap)


def test_foreign_wrap_raises_like_foreign_kind4():
    """Wrapped for a different recipient -> nip44 failure -> raise."""
    rumor = _rumor4("not for you")
    other_pk = get_public_key("ee" * 32)
    seal = _seal(rumor, 13, SENDER_PRIV, SENDER_PK, other_pk, _T0 + 1)
    wrap = _wrap(seal, 1059, EPH1_PRIV, EPH1_PK, other_pk, _T0 + 2)
    svc = _make_dm_service(FakeGateway(), OUR_PRIV)
    with pytest.raises(Exception):
        svc.unwrap(wrap)


def test_unrelated_kind13_rejected():
    """A bare kind-13 whose content is not a NIP-44 layer is refused."""
    svc = _make_dm_service(FakeGateway(), OUR_PRIV)
    bare = sign_event(
        {
            "pubkey": SENDER_PK,
            "created_at": _T0,
            "kind": 13,
            "tags": [],
            "content": "not a gift wrap at all",
        },
        SENDER_PRIV,
    )
    with pytest.raises((ValueError, Exception)):
        svc.unwrap(bare)


# ── id determinism: re-wrapping the same DM dedupes at the gateway PK ───


def test_rewrap_dedupes_on_signed_rumor_id():
    rumor = _rumor4("same DM twice wrapped")
    w1 = _current(rumor, EPH1_PRIV, EPH1_PK)
    w2 = _current(rumor, EPH2_PRIV, EPH2_PK)
    assert w1["id"] != w2["id"]  # different wraps...
    gw1, gw2 = FakeGateway(), FakeGateway()
    row1, _ = _make_dm_service(gw1, OUR_PRIV).unwrap(w1)
    row2, _ = _make_dm_service(gw2, OUR_PRIV).unwrap(w2)
    # ...but the same recovered rumor id, so dm_messages PK dedupes them.
    assert row1["id"] == row2["id"] == rumor["id"]

    # A signed native kind-4 with the same rumor fields yields the SAME id
    # (NIP-01 id is sig-independent), so native and wrapped copies merge.
    signed = sign_event(dict(rumor), SENDER_PRIV)
    assert signed["id"] == rumor["id"]


def test_double_arrival_is_deduped_in_gateway_roundtrip(tmp_path, monkeypatch):
    from gnostr.gateway.dm_gateway import SQLiteDMGateway

    monkeypatch.setattr(
        "gnostr.gateway.dm_gateway.GLib.get_user_data_dir",
        lambda: str(tmp_path),
        raising=False,
    )
    gw = SQLiteDMGateway()
    gw.set_our_pubkey(OUR_PK)
    try:
        rumor = _rumor4("dedup me")
        w1 = _current(rumor, EPH1_PRIV, EPH1_PK)
        w2 = _current(rumor, EPH2_PRIV, EPH2_PK)
        svc = _make_dm_service(gw, OUR_PRIV)

        done = threading.Event()
        svc.schedule_unwrap(w1, callback=lambda *_: done.set())
        assert done.wait(5)
        svc.schedule_unwrap(w2)  # callback-less; swallow is the dedup path
        time.sleep(0.3)

        convs = gw.get_conversations(10)
        assert len(convs) == 1
        assert convs[0]["peer_pk"] == SENDER_PK
        assert convs[0]["unread_count"] == 1  # not 2 — same row, single bump

        msgs = gw.get_thread(SENDER_PK, 10, None)
        assert len(msgs) == 1
        assert msgs[0]["content"] == "dedup me"
    finally:
        gw.close()


# ── schedule_unwrap: persist-before-callback ordering ────────────────────


def test_schedule_unwrap_persists_row_before_callback():
    gw = FakeGateway()
    svc = _make_dm_service(gw, OUR_PRIV)
    rumor = _rumor4("ordered persistence")
    wrap = _current(rumor)

    seen = {}
    done = threading.Event()

    def cb(row, error):
        # The gateway must already hold the plaintext row when the UI is
        # woken — same ordering contract as schedule_decrypt.
        seen["saved"] = list(gw.saved)
        seen["row"] = row
        seen["error"] = error
        done.set()

    svc.schedule_unwrap(wrap, callback=cb)
    assert done.wait(5)
    assert seen["saved"] and seen["saved"][0]["id"] == rumor["id"]
    assert seen["saved"][0]["content"] == "ordered persistence"
    assert seen["row"]["id"] == rumor["id"]
    assert seen["error"] is None


def test_schedule_unwrap_callbackless_emits_decrypted_signal():
    gw = FakeGateway()
    svc = _make_dm_service(gw, OUR_PRIV)
    svc.schedule_unwrap(_current(_rumor4("signal me")))
    deadline = time.time() + 5
    while time.time() < deadline and not svc.emitted:
        time.sleep(0.02)
    sigs = [e[0] for e in svc.emitted]
    assert sigs == ["dm-decrypted"]
    assert svc.emitted[0][2] == "signal me"


def test_schedule_unwrap_failure_emits_decrypt_error():
    gw = FakeGateway()
    svc = _make_dm_service(gw, OUR_PRIV)
    svc.schedule_unwrap({"kind": 13, "content": "junk", "pubkey": SENDER_PK})
    deadline = time.time() + 5
    while time.time() < deadline and not svc.emitted:
        time.sleep(0.02)
    assert [e[0] for e in svc.emitted] == ["dm-decrypt-error"]


def test_schedule_unwrap_inflight_guard_drops_repeats():
    gw = FakeGateway()
    svc = _make_dm_service(gw, OUR_PRIV)
    wrap = _current(_rumor4("once"))
    svc.schedule_unwrap(wrap)
    svc.schedule_unwrap(wrap)  # same id while in flight -> dropped
    deadline = time.time() + 5
    while time.time() < deadline and not gw.saved:
        time.sleep(0.02)
    time.sleep(0.2)
    assert len(gw.saved) == 1


# ── client wiring: _handle_event routes wraps, REQ admits wrap kinds ────


def _client_ns():
    import gi  # noqa: F401  (conftest's mock)
    from gi.repository import GLib, GObject

    ns = {
        "__name__": "gnostr.client",
        "__package__": "gnostr",
        "json": json,
        "GLib": types_glib(),
        "GObject": GObject,
        "re": __import__("re"),
        "time": time,
        "threading": threading,
    }
    exec(compile(open(CLIENT_SRC, encoding="utf-8").read(), CLIENT_SRC, "exec"), ns)
    ns["GLib"].idle_add = lambda fn, *a: fn(*a)
    return ns


def types_glib():
    from types import SimpleNamespace

    def gtype(obj):
        t = type(obj)
        t.__gtype_name__ = t.__name__
        return t

    return SimpleNamespace(
        idle_add=lambda fn, *a: fn(*a),
        G_TYPE_INVALID=0,
        G_TYPE_PYOBJECT=99,
        g_type_from_name=gtype,
        PARAM_FLAG_READABLE=1,
    )


def _client_fake(ns):
    # _handle_event calls self.get_ref_id() for every event (metrics path);
    # bind it into ns so __getattr__ below can serve it like a real method.
    if "get_ref_id" not in ns:
        ns["get_ref_id"] = _extract_client_method(ns, "get_ref_id")

    class FakeClient:
        def __init__(self):
            self.my_pubkey = OUR_PK
            self.my_privkey = OUR_PRIV
            self.dm_service = None
            self.dm_replies = {}
            self.subscribed = []
            self.emitted = []
            self.seen_events = set()
            self.metrics = {}
            self.event_buffer = []
            self.db = None

        def subscribe(self, sub_id, filters):
            self.subscribed.append((sub_id, filters))

        def _subscribe_all(self, sub_id, filters):
            self.subscribe(sub_id, filters)

        def emit(self, sig, *args):
            self.emitted.append((sig,) + args)

        def _buffer_event(self, ev):
            # _handle_event buffers EVERY event (gnostr-startup-2 batched
            # ingestion) before kind dispatch; the fake records instead of
            # running the real flush machinery (house pattern, cf.
            # test_community_shield.py).
            self.event_buffer.append(ev)

        def __getattr__(self, name):
            fn = ns.get(name)
            if callable(fn):
                return functools.partial(fn, self)
            raise AttributeError(name)

    return FakeClient()


def _extract_client_method(ns, name):
    tree = ast.parse(CLIENT_SRC_TEXT)
    cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
    )
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
    fn.decorator_list = []
    exec(compile(ast.Module(body=[fn], type_ignores=[]), CLIENT_SRC, "exec"), ns)
    return ns.pop(name)


def test_handle_event_routes_kind13_to_schedule_unwrap():
    ns = _client_ns()
    handle = _extract_client_method(ns, "_handle_event")
    client = _client_fake(ns)
    gateway = FakeGateway()
    client.dm_service = _make_dm_service(gateway, OUR_PRIV)

    rumor = _rumor4("wrapped via client")
    client.dm_replies[rumor["id"]] = rumor
    wrap = _legacy_direct(rumor)

    handle(client, wrap)  # _handle_event takes the parsed event dict

    deadline = time.time() + 5
    while time.time() < deadline and not gateway.saved:
        time.sleep(0.02)
    assert gateway.saved, "wrap never reached the gateway"
    assert gateway.saved[0]["id"] == rumor["id"]
    assert gateway.saved[0]["content"] == "wrapped via client"
    # The UI wake signal carries the rumor author's key (client.py contract).
    conv_sigs = [e for e in client.emitted if e[0] == "dm-conversations-updated"]
    assert conv_sigs and conv_sigs[0][1] == SENDER_PK
    # A wrap is NOT feed content: it must never reach event-received.
    assert "event-received" not in [e[0] for e in client.emitted]


def test_handle_event_ignores_wrap_when_dm_service_missing():
    ns = _client_ns()
    handle = _extract_client_method(ns, "_handle_event")
    client = _client_fake(ns)
    client.dm_service = None  # key not yet unlocked: silent, never raises
    wrap = _legacy_direct(_rumor4("x"))
    handle(client, wrap)
    time.sleep(0.2)
    # _handle_event emits generic signals (quote-event-received) for EVERY
    # kind — assert absence of the DM-specific ones, not an empty emit list.
    dm_sigs = [e for e in client.emitted if e[0].startswith("dm-")]
    assert dm_sigs == []


def test_handle_event_ignores_own_wrapped_echo():
    ns = _client_ns()
    handle = _extract_client_method(ns, "_handle_event")
    client = _client_fake(ns)
    gateway = FakeGateway()
    client.dm_service = _make_dm_service(gateway, OUR_PRIV)
    # A wrap WE authored (pubkey == ours) is our own outbound echo.
    rumor = _rumor4("own echo", sender_priv=OUR_PRIV, sender_pk=OUR_PK)
    wrap = _current(rumor, EPH1_PRIV, EPH1_PK)
    wrap["pubkey"] = OUR_PK
    client.dm_replies[rumor["id"]] = rumor
    handle(client, wrap)
    time.sleep(0.3)
    assert gateway.saved == []


def test_subscribe_dm_req_admits_wrap_kinds():
    ns = _client_ns()
    subscribe_dm = _extract_client_method(ns, "subscribe_dm")
    client = _client_fake(ns)
    subscribe_dm(client)
    subs = dict(client.subscribed)
    assert "dm_sub" in subs
    # Re-pinned contract (t_248e395c): native DMs AND gift wraps share one
    # subscription; the unwrap happens service-side before any UI sees them.
    assert subs["dm_sub"]["kinds"] == [4, 13, 1059]
    assert subs["dm_sub"]["#p"] == [OUR_PK]

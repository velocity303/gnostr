"""GNOSTR-ZAPFETCH: on-demand kind-0 fetch for unknown zap recipients.

Bug (live 2026-12-18): a zap to a valid recipient silently failed and
others' 9735 receipts for that recipient were rejected "rule 1: recipient
LNURL metadata unavailable" because the recipient's kind-0 was absent from
the local DB. Fixes under test:

  1. send gate fetches the missing kind-0 (bounded) before declaring
     not-zapable (zaps/ui.py gate_worker -> client.fetch_profile_now);
  2. a 9735 whose recipient profile is missing parks and re-verifies when
     the profile lands (bounded TTL) instead of a permanent reject;
  3. source fix: fetch_profile defers (no TTL poisoning) when zero relays
     are active and drains on the next relay CONNECTED edge;
  4. rule-1 signer mismatch busts the 1 h metadata cache and refetches
     once — provider nostrPubkey rotation (blade17 forensics 2026-12-18);
  5. every rejection log names the recipient pubkey (first 8 hex);
  6. GNOSTR-ZAPLNURL (t_3dee0417): a TRANSIENT LNURL metadata fetch
     failure (Tor flake) parks the receipt and retries with backoff
     instead of hard-rejecting; stale-if-error serves an expired cache
     entry through an outage; a definitive not-zapable answer still
     rejects immediately (no park).

House pattern (test_zap_flood_pipeline): ast-extract the client methods
against a fake self — importing gnostr.client drags in the whole GTK app.
"""

import ast
import json
import queue
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

SRC = Path(__file__).parent.parent / "src" / "gnostr" / "client.py"
FIXTURES = Path(__file__).parent / "fixtures"

VECTORS = json.loads((FIXTURES / "zap_test_vectors.json").read_text())
RECEIPT = VECTORS["v3_zap_receipt"]
RECIPIENT = next(t[1] for t in RECEIPT["tags"] if t[0] == "p")
LNURLP_PUB = VECTORS["v1_lnurlp_metadata"]["nostrPubkey"]
STALE_PUB = VECTORS["keys"]["recipient_pub"]  # a different valid key
PROFILE = {"pubkey": RECIPIENT, "lud16": "alice@example.com"}


class FakeGLib:
    """idle_add runs inline (test thread == 'main thread')."""

    def idle_add(self, fn, *args):
        fn(*args)
        return True


_GLIB = FakeGLib()


def _extract(*names):
    """Pull method ASTs from client.py and compile them standalone."""
    tree = ast.parse(SRC.read_text())
    fns = {}
    for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
        for n in cls.body:
            if isinstance(n, ast.FunctionDef):
                fns.setdefault(n.name, n)
    out = {}
    for name in names:
        fn = fns[name]
        mod = ast.Module(body=[fn], type_ignores=[])
        ast.fix_missing_locations(mod)
        ns = {
            "__package__": "gnostr",  # so `from .zaps...` resolves
            "time": time,
            "threading": threading,
            "json": json,
            "GLib": _GLIB,
        }
        exec(compile(mod, str(SRC), "exec"), ns)
        out[name] = ns[name]
    return out


CLIENT = _extract(
    "fetch_profile",
    "fetch_profile_now",
    "_handle_status",
    "_process_zap_receipt",
    "_park_zap_for_profile",
    "_park_zap_for_metadata",
    "_zap_meta_fetch_waiter",
    "_zap_meta_metadata_waiter",
    "_zap_rule1_retry",
    "_zap_metadata_lookup",
)


class FakeRelay:
    """Records REQs; optionally 'delivers' a kind-0 via on_req after a delay."""

    def __init__(self, deliver=None, delay=0.0):
        self.reqs = []
        self._deliver = deliver
        self._delay = delay

    def request_once(self, sub_id, filter_dict):
        self.reqs.append((sub_id, filter_dict))
        if self._deliver:
            threading.Timer(self._delay, self._deliver).start()


class FakeDb:
    def __init__(self):
        self.profiles = {}
        self.saved = []

    def get_profile(self, pubkey):
        return self.profiles.get(pubkey)

    def save_zap(self, info):
        self.saved.append(info)


def make_client(db=None, relays=None):
    c = SimpleNamespace()
    c.db = db or FakeDb()
    c.active_relays = relays if relays is not None else {}
    c.requested_profiles = {}
    c._zap_queue = queue.Queue()
    c._zap_seen = {}
    c._zap_meta_negative = {}
    c._zap_meta_transient = {}  # GNOSTR-ZAPLNURL: short transient negative
    c._zap_reject_logged = {}
    c._zap_meta_park = {}
    c._zap_meta_park_lock = threading.Lock()
    c._zap_meta_fetching = set()
    c._profile_fetch_pending = set()
    c.ZAP_META_PARK_TTL_S = 300.0
    c.ZAP_META_PARK_MAX = 256
    c.ZAP_META_TRANSIENT_NEG_S = 60.0
    c.ZAP_META_RETRY_BACKOFF_S = 1.0
    c.ZAP_META_RETRY_BACKOFF_MAX_S = 8.0
    c.emitted = []
    c.status_log = []
    c.relay_status = {}
    c.relay_last_error = {}
    c.emitted_status = []
    # GNOSTR-OUTBOX landed after this fake was written: the real
    # fetch_profile / _handle_status now call these. Outbox stays off here.
    c.outbox_enabled = lambda: False
    c._flush_publish_queue = lambda: None
    c.fetch_profile = lambda pk, ttl=600: CLIENT["fetch_profile"](c, pk, ttl)
    # main merge-interaction fix: fetch_profile gained the outbox branch
    # (GNOSTR-OUTBOX) after this harness was written; outbox is OFF by
    # default, so the flat fan-out path is what the drain test exercises.
    c.outbox_enabled = lambda: False
    c.fetch_profile_now = lambda pk, timeout=5.0: CLIENT["fetch_profile_now"](
        c, pk, timeout
    )
    c._zap_metadata_lookup = lambda pk: CLIENT["_zap_metadata_lookup"](c, pk)
    c._process_zap_receipt = lambda ev: CLIENT["_process_zap_receipt"](c, ev)
    c._park_zap_for_profile = lambda ev, pk: CLIENT["_park_zap_for_profile"](c, ev, pk)
    c._park_zap_for_metadata = lambda ev, pk: CLIENT["_park_zap_for_metadata"](
        c, ev, pk
    )
    c._zap_meta_fetch_waiter = lambda pk: CLIENT["_zap_meta_fetch_waiter"](c, pk)
    c._zap_meta_metadata_waiter = lambda pk: CLIENT["_zap_meta_metadata_waiter"](c, pk)
    c._zap_rule1_retry = lambda ev, pk: CLIENT["_zap_rule1_retry"](c, ev, pk)
    c._handle_status = lambda url, st: CLIENT["_handle_status"](c, url, st)
    # fetch_profile's outbox branch (client.py, NIP-65) reads this; the fake
    # pins the shipped default (outbox-mode OFF = flat fan-out).
    c.outbox_enabled = lambda: False
    c._role_tag = lambda url: ""
    c._log_relay = lambda msg: c.status_log.append(msg)
    c.emit = lambda sig, *a: c.emitted.append((sig, *a))
    c._sign = lambda ev: ev
    c._write_relays = lambda: {}
    return c


def _receipt_for(recipient):
    ev = json.loads(json.dumps(RECEIPT))
    for t in ev["tags"]:
        if t[0] == "p":
            t[1] = recipient
    return ev


# ---------------------------------------------------------------- send path


def test_send_gate_fetches_missing_profile_end_to_end(monkeypatch):
    """Acceptance: empty DB + unknown-but-zapable pubkey -> the send gate
    fetches the kind-0 from a (fake) relay and the zap proceeds (sheet opens)."""
    import gnostr.zaps.ui as zaps_ui

    db = FakeDb()

    def deliver():
        db.profiles[RECIPIENT] = dict(PROFILE)  # relay 'returns' the kind-0

    relay = FakeRelay(deliver=deliver, delay=0.05)
    client = make_client(db=db, relays={"wss://r": relay})

    sheets = []
    monkeypatch.setattr(
        zaps_ui,
        "fetch_metadata",
        lambda url, **kw: dict(VECTORS["v1_lnurlp_metadata"]),
    )
    monkeypatch.setattr(
        zaps_ui,
        "ZapSheet",
        lambda *a, **k: sheets.append(a) or SimpleNamespace(present=lambda: None),
    )
    monkeypatch.setattr(zaps_ui, "GLib", FakeGLib())

    mw = SimpleNamespace(
        db=db,
        client=client,
        pub_key="a" * 64,
        add_toast=lambda t: None,
    )
    zaps_ui._start_zap_with_backend(
        mw, RECIPIENT, None, object(), None, lambda *a: None
    )
    deadline = time.monotonic() + 5
    while not sheets and time.monotonic() < deadline:
        time.sleep(0.05)
    assert sheets, "zap sheet never opened — gate did not resolve the recipient"
    assert RECIPIENT in db.profiles  # kind-0 landed via the fake relay


def test_send_gate_not_zapable_when_kind0_unfetchable(monkeypatch, capsys):
    """Kind-0 genuinely unfetchable -> clear toast + attributable log."""
    import gnostr.zaps.ui as zaps_ui

    db = FakeDb()
    client = make_client(db=db, relays={"wss://r": FakeRelay()})  # never answers
    toasts = []
    sheets = []
    monkeypatch.setattr(zaps_ui, "ZapSheet", lambda *a, **k: sheets.append(a))
    monkeypatch.setattr(zaps_ui, "GLib", FakeGLib())
    monkeypatch.setattr(
        zaps_ui,
        "Adw",
        SimpleNamespace(Toast=lambda title=None: SimpleNamespace(title=title)),
    )
    mw = SimpleNamespace(
        db=db, client=client, pub_key="a" * 64, add_toast=lambda t: toasts.append(t)
    )
    zaps_ui._start_zap_with_backend(
        mw, RECIPIENT, None, object(), None, lambda *a: None
    )
    deadline = time.monotonic() + 8
    while not toasts and time.monotonic() < deadline:
        time.sleep(0.05)
    assert any("doesn't support zaps" in getattr(t, "title", str(t)) for t in toasts)
    assert not sheets
    out = capsys.readouterr().out
    assert RECIPIENT[:8] in out and "kind-0" in out


def test_no_wallet_path_logs(monkeypatch, capsys):
    """blade17 forensics: the no-NWC-wallet dead-end must leave a log line."""
    import gnostr.zaps.ui as zaps_ui

    db = FakeDb()
    mw = SimpleNamespace(
        db=db,
        client=make_client(db=db),
        pub_key="a" * 64,
        add_toast=lambda t: None,
    )
    zaps_ui._start_zap_with_backend(
        mw, RECIPIENT, None, None, None, lambda *a: None
    )  # backend=None
    out = capsys.readouterr().out
    assert "no NWC wallet" in out and RECIPIENT[:8] in out


# ------------------------------------------------------------- receipt path


def test_receipt_parked_then_verified_after_profile_lands(monkeypatch):
    """Acceptance: a 9735 arriving before the profile lands gets verified
    after the on-demand fetch (fake relay), not permanently rejected."""
    import gnostr.zaps.lnurl as lnurl_mod

    monkeypatch.setattr(
        lnurl_mod,
        "fetch_metadata",
        lambda url, **kw: dict(VECTORS["v1_lnurlp_metadata"]),
    )
    db = FakeDb()

    def deliver():
        db.profiles[RECIPIENT] = dict(PROFILE)

    relay = FakeRelay(deliver=deliver, delay=0.1)
    c = make_client(db=db, relays={"wss://r": relay})

    c._process_zap_receipt(RECEIPT)  # profile missing -> parked, waiter starts
    assert not c.emitted, "receipt must not be emitted while parked"
    assert not db.saved

    # drain the re-queue exactly like the zap worker would
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            ev = c._zap_queue.get(timeout=0.2)
        except queue.Empty:
            continue
        c._process_zap_receipt(ev)  # profile has landed by now
        break
    assert any(
        s[0] == "zap-received" for s in c.emitted
    ), f"receipt not verified after profile landed: emitted={c.emitted}"
    assert db.saved, "verified receipt not persisted (save_zap)"


def test_park_expiry_rejection_names_recipient(capsys):
    """Unfetchable kind-0 -> bounded park expires with an attributable log."""
    db = FakeDb()
    c = make_client(db=db, relays={"wss://r": FakeRelay()})  # never answers
    c.fetch_profile_now = lambda pk, timeout=5.0: None  # no 5 s block in-test
    c.ZAP_META_PARK_TTL_S = 0.3
    c._process_zap_receipt(RECEIPT)
    deadline = time.monotonic() + 5
    out = ""
    while time.monotonic() < deadline:
        out += capsys.readouterr().out
        if "rejected" in out:
            break
        time.sleep(0.1)
    assert f"[{RECIPIENT[:8]}]" in out
    assert "metadata unavailable" in out
    with c._zap_meta_park_lock:
        assert not c._zap_meta_park and not c._zap_meta_fetching


def test_rule1_stale_key_busts_cache_and_accepts(monkeypatch):
    """blade17 forensics: provider rotated its nostrPubkey; the cached
    (stale) key rejects rule 1 — the retry must force-refetch and accept."""
    import gnostr.zaps.lnurl as lnurl_mod

    calls = []

    def fake_fetch(url, force=False, **kw):
        calls.append(force)
        return {"nostrPubkey": LNURLP_PUB if force else STALE_PUB}

    monkeypatch.setattr(lnurl_mod, "fetch_metadata", fake_fetch)
    db = FakeDb()
    db.profiles[RECIPIENT] = dict(PROFILE)  # profile present, metadata cached stale
    c = make_client(db=db, relays={"wss://r": FakeRelay()})

    c._process_zap_receipt(RECEIPT)
    assert any(
        s[0] == "zap-received" for s in c.emitted
    ), "stale-key receipt not accepted after forced refetch"
    assert True in calls, "force=True refetch never issued"
    assert db.saved


def test_rejection_log_names_recipient(capsys):
    """Diagnosability: a plain rule-1 metadata-unavailable rejection names
    the recipient (first 8 hex)."""
    db = FakeDb()
    db.profiles[RECIPIENT] = {"pubkey": RECIPIENT}  # profile, but no lud16
    c = make_client(db=db, relays={"wss://r": FakeRelay()})
    c._process_zap_receipt(RECEIPT)
    out = capsys.readouterr().out
    assert f"[{RECIPIENT[:8]}]" in out and "rule 1" in out


# ------------------------------------------------------------- source fix


def test_fetch_profile_defers_without_relays_no_ttl_poison():
    c = make_client(relays={})
    c.fetch_profile(RECIPIENT)
    assert RECIPIENT in c._profile_fetch_pending
    assert RECIPIENT not in c.requested_profiles  # TTL NOT poisoned


def test_pending_drains_on_connected():
    c = make_client(relays={})
    c.fetch_profile(RECIPIENT)
    relay = FakeRelay()
    c.active_relays = {"wss://r": relay}
    c._handle_status("wss://r", SimpleNamespace(status="CONNECTED", details=""))
    assert not c._profile_fetch_pending
    assert any(f[1].get("authors") == [RECIPIENT] for f in relay.reqs)
    assert RECIPIENT in c.requested_profiles  # now actually requested


def test_fetch_profile_now_returns_existing_profile():
    db = FakeDb()
    db.profiles[RECIPIENT] = dict(PROFILE)
    c = make_client(db=db, relays={})
    assert c.fetch_profile_now(RECIPIENT)["lud16"] == "alice@example.com"


# ------------------------------------------- transient LNURL metadata (ZAPLNURL)


def test_transient_metadata_failure_parks_then_accepts(monkeypatch):
    """Tor flake on the LNURL metadata fetch parks the receipt (no reject,
    no drop); when the endpoint answers again the receipt re-verifies and
    lands — rules 2-7 still enforced on the re-check."""
    import gnostr.zaps.lnurl as lnurl_mod

    state = {"down": True}

    def fake_fetch(url, force=False, **kw):
        if state["down"]:
            raise lnurl_mod.ZapHTTPError("Could not reach LNURL server: timeout")
        return dict(VECTORS["v1_lnurlp_metadata"])

    monkeypatch.setattr(lnurl_mod, "fetch_metadata", fake_fetch)
    db = FakeDb()
    db.profiles[RECIPIENT] = dict(PROFILE)  # kind-0 present: NOT a ZAPFETCH park
    c = make_client(db=db, relays={})

    c._process_zap_receipt(RECEIPT)
    assert not c.emitted, "transient failure must not emit"
    assert not db.saved, "transient failure must not persist"
    with c._zap_meta_park_lock:
        assert c._zap_meta_park, "receipt not parked for metadata retry"

    state["down"] = False
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            ev = c._zap_queue.get(timeout=0.2)
        except queue.Empty:
            continue
        c._process_zap_receipt(ev)
        break
    assert any(
        s[0] == "zap-received" for s in c.emitted
    ), "parked receipt not accepted after the endpoint recovered"
    assert db.saved


def test_transient_metadata_park_expiry_logs_and_clears(capsys, monkeypatch):
    """Persistent outage: the bounded park expires with an attributable
    log naming the recipient; nothing is accepted unverified and the park
    drains."""
    import gnostr.zaps.lnurl as lnurl_mod

    def always_down(url, force=False, **kw):
        raise lnurl_mod.ZapHTTPError("Could not reach LNURL server: timeout")

    monkeypatch.setattr(lnurl_mod, "fetch_metadata", always_down)
    db = FakeDb()
    db.profiles[RECIPIENT] = dict(PROFILE)
    c = make_client(db=db, relays={})
    c.ZAP_META_PARK_TTL_S = 0.3
    c.ZAP_META_RETRY_BACKOFF_S = 0.1
    c.ZAP_META_RETRY_BACKOFF_MAX_S = 0.2

    c._process_zap_receipt(RECEIPT)
    deadline = time.monotonic() + 5
    out = ""
    while time.monotonic() < deadline:
        out += capsys.readouterr().out
        if "rejected" in out:
            break
        time.sleep(0.1)
    assert f"[{RECIPIENT[:8]}]" in out
    assert "transient" in out
    assert not db.saved and not c.emitted
    with c._zap_meta_park_lock:
        assert not c._zap_meta_park and not c._zap_meta_fetching


def test_transient_negative_cache_bounds_refetch(monkeypatch):
    """Worker-thread protection: during an outage the lookup raises
    without re-fetching (short negative), so a flood of receipts to one
    recipient costs ONE HTTP timeout, not one per receipt."""
    import gnostr.zaps.lnurl as lnurl_mod

    calls = []

    def down(url, force=False, **kw):
        calls.append(force)
        raise lnurl_mod.ZapHTTPError("down")

    monkeypatch.setattr(lnurl_mod, "fetch_metadata", down)
    db = FakeDb()
    db.profiles[RECIPIENT] = dict(PROFILE)
    c = make_client(db=db, relays={})
    for _ in range(3):
        with pytest.raises(lnurl_mod.ZapHTTPError):
            c._zap_metadata_lookup(RECIPIENT)
    assert calls == [False], "transient negative did not bound the refetch"


def test_stale_if_error_serves_expired_metadata(monkeypatch):
    """lnurl.fetch_metadata stale-if-error: a transient network failure
    serves the expired cache entry (rule 1 still verifies against it);
    force=True — the nostrPubkey rotation path — never serves stale."""
    import gnostr.zaps.lnurl as lnurl_mod

    lnurl_mod.clear_metadata_cache()
    meta = dict(VECTORS["v1_lnurlp_metadata"])
    lnurl = lnurl_mod.url_to_lnurl("https://lnurl.example.com/lnurlp/alice")
    lnurl_mod._metadata_cache[lnurl] = (time.time() - 1.0, meta)

    def boom(*a, **kw):
        raise lnurl_mod.ZapHTTPError("Could not reach LNURL server: timeout")

    monkeypatch.setattr(lnurl_mod, "_http_get_json", boom)
    assert lnurl_mod.fetch_metadata(lnurl)["nostrPubkey"] == meta["nostrPubkey"]
    with pytest.raises(lnurl_mod.ZapHTTPError):
        lnurl_mod.fetch_metadata(lnurl, force=True)
    lnurl_mod.clear_metadata_cache()


def test_stale_not_served_on_definitive_gate_failure(monkeypatch):
    """A server that ANSWERS and fails the §1.2 gate is definitive — the
    stale entry must not mask that signal."""
    import gnostr.zaps.lnurl as lnurl_mod

    lnurl_mod.clear_metadata_cache()
    meta = dict(VECTORS["v1_lnurlp_metadata"])
    lnurl = lnurl_mod.url_to_lnurl("https://lnurl.example.com/lnurlp/alice")
    lnurl_mod._metadata_cache[lnurl] = (time.time() - 1.0, meta)
    monkeypatch.setattr(lnurl_mod, "_http_get_json", lambda *a, **kw: {"tag": "error"})
    with pytest.raises(lnurl_mod.NotZapableError):
        lnurl_mod.fetch_metadata(lnurl)
    lnurl_mod.clear_metadata_cache()


def test_definitive_not_zapable_not_parked(capsys):
    """No LNURL target = definitive reject: no park, no waiter — the
    transient machinery must never defer a real answer."""
    db = FakeDb()
    db.profiles[RECIPIENT] = {"pubkey": RECIPIENT}  # profile, but no lud16
    c = make_client(db=db, relays={})
    c._process_zap_receipt(RECEIPT)
    out = capsys.readouterr().out
    assert f"[{RECIPIENT[:8]}]" in out and "rule 1" in out
    with c._zap_meta_park_lock:
        assert not c._zap_meta_park and not c._zap_meta_fetching


def test_rule1_mismatch_transient_refetch_parks_then_accepts(monkeypatch):
    """Stale rotated key + outage on the forced refetch: park, retry with
    backoff, accept once the endpoint answers with the rotated key."""
    import gnostr.zaps.lnurl as lnurl_mod

    state = {"calls": 0}

    def flaky(url, force=False, **kw):
        state["calls"] += 1
        if not force:
            return {"nostrPubkey": STALE_PUB}  # cached stale -> rule 1 mismatch
        if state["calls"] < 3:
            raise lnurl_mod.ZapHTTPError("down")  # refetch hits the outage
        return {"nostrPubkey": LNURLP_PUB}

    monkeypatch.setattr(lnurl_mod, "fetch_metadata", flaky)
    db = FakeDb()
    db.profiles[RECIPIENT] = dict(PROFILE)
    c = make_client(db=db, relays={})
    c.ZAP_META_RETRY_BACKOFF_S = 0.1
    c.ZAP_META_RETRY_BACKOFF_MAX_S = 0.2

    c._process_zap_receipt(RECEIPT)
    assert not c.emitted, "parked retry must not emit before metadata resolves"
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            ev = c._zap_queue.get(timeout=0.2)
        except queue.Empty:
            continue
        c._process_zap_receipt(ev)
        break
    assert any(
        s[0] == "zap-received" for s in c.emitted
    ), "rotated-key receipt not accepted after the refetch recovered"
    assert db.saved


# ---------------------------------------------------------------------------
# ZAP-PARK-POP: a resolved metadata waiter must POP its entries from the park
# ---------------------------------------------------------------------------


def test_metadata_waiter_pops_resolved_park_entries(monkeypatch):
    """Regression: _zap_meta_metadata_waiter requeued resolved receipts but
    never popped them from _zap_meta_park (unlike _zap_meta_fetch_waiter).
    The lingering entry made a later transient failure hit the
    ``eid in park`` early-return in _park_zap_for_metadata, stranding the
    receipt until the 300 s TTL with no active waiter."""
    import gnostr.zaps.lnurl as lnurl_mod

    state = {"down": True}

    def fake_fetch(url, force=False, **kw):
        if state["down"]:
            raise lnurl_mod.ZapHTTPError("Could not reach LNURL server: timeout")
        return dict(VECTORS["v1_lnurlp_metadata"])

    monkeypatch.setattr(lnurl_mod, "fetch_metadata", fake_fetch)
    db = FakeDb()
    db.profiles[RECIPIENT] = dict(PROFILE)
    c = make_client(db=db, relays={})
    c.ZAP_META_RETRY_BACKOFF_S = 0.05
    c.ZAP_META_RETRY_BACKOFF_MAX_S = 0.1

    c._process_zap_receipt(RECEIPT)  # transient failure -> parked + waiter
    with c._zap_meta_park_lock:
        parked = set(c._zap_meta_park)
    assert parked, "receipt was not parked"

    state["down"] = False
    deadline = time.monotonic() + 5
    while c._zap_queue.empty() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not c._zap_queue.empty(), "parked receipt was never re-queued"
    # The waiter releases the park lock before re-queueing, so a non-empty
    # queue means the resolved-path pops have already happened.
    with c._zap_meta_park_lock:
        assert not (
            parked & set(c._zap_meta_park)
        ), "resolved waiter left its entry parked (leak)"
        assert RECIPIENT not in c._zap_meta_fetching

    # Consequence (b): a second transient failure after resolution must park
    # again AND start a fresh waiter — on the leaking code the stale entry
    # short-circuits _park_zap_for_metadata and nobody ever retries.
    state["down"] = True
    ev = c._zap_queue.get_nowait()
    assert c._park_zap_for_metadata(ev, RECIPIENT) is True
    with c._zap_meta_park_lock:
        assert (
            RECIPIENT in c._zap_meta_fetching
        ), "second park started no waiter (receipt stranded until TTL)"
    state["down"] = False
    while True:
        with c._zap_meta_park_lock:
            if RECIPIENT not in c._zap_meta_fetching:
                break
            if time.monotonic() > deadline:
                raise AssertionError("second waiter never resolved")
        time.sleep(0.05)
    with c._zap_meta_park_lock:
        assert not c._zap_meta_park, "second resolved waiter left entries"

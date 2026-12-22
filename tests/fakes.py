"""In-process fake relay + headless client harness (card gn-15 GNOSTR-AGT).

Purpose: exercise the REAL gnostr relay machinery — NostrClient, NostrRelay,
the REQ token bucket, pending_publishes OK-acks, NIP-37 draft flow — without
network, GTK, or libsecret. Nothing here re-implements protocol behaviour:
the shims only replace the three external dependencies client.py touches
(websocket-client, GLib main context, GObject signals) and the fake relay
stores/serves events like a minimal NIP-01 relay.

Used by tests/test_cli_agent_contract.py; importable by future CLI/agent
tests (tests/AGENTS.md).
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import types
from collections import deque
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from gnostr import nostr_utils  # noqa: E402  (real signing helpers)

# ---------------------------------------------------------------------------
# GObject / GLib / Secret shims
# ---------------------------------------------------------------------------


class _ShimGObject:
    class SignalFlags:
        RUN_FIRST = 1
        RUN_LAST = 2
        NO_RECURSION = 4
        DETAILED = 8
        ACTION = 16
        MUST_EMIT = 32

    class Object:
        def __init__(self, *args, **kwargs):
            self._shim_handlers = {}

        def connect(self, detailed_signal, handler, *user_data):
            name = detailed_signal.split("::")[0]
            self._shim_handlers.setdefault(name, []).append((handler, user_data))
            return id(handler)

        def disconnect(self, handler_id):
            for handlers in self._shim_handlers.values():
                for entry in list(handlers):
                    if id(entry[0]) == handler_id:
                        handlers.remove(entry)

        def emit(self, detailed_signal, *args):
            name = detailed_signal.split("::")[0]
            for handler, user_data in list(self._shim_handlers.get(name, [])):
                handler(self, *args, *user_data)


class ShimGLib:
    """idle_add/timeout_add with a real wall-clock pump(); dirs from env."""

    SOURCE_REMOVE = False
    SOURCE_CONTINUE = True

    def __init__(self, config_dir: str, data_dir: str):
        self._idle: deque = deque()
        self._timeouts: dict = {}
        self._next_id = 1
        self._lock = threading.Lock()
        self._config_dir = config_dir
        self._data_dir = data_dir

    # -- API surface used by client.py / database.py -------------------------

    def idle_add(self, func, *args):
        with self._lock:
            self._next_id += 1
            self._idle.append((self._next_id, func, args))
            return self._next_id

    def timeout_add(self, interval_ms, func, *args):
        return self._add_timeout(interval_ms / 1000.0, func, args)

    def timeout_add_seconds(self, interval_s, func, *args):
        return self._add_timeout(float(interval_s), func, args)

    def source_remove(self, source_id):
        with self._lock:
            self._timeouts.pop(source_id, None)
        return True

    def timestamp(self):
        return int(time.time() * 1_000_000)

    def get_user_config_dir(self):
        return self._config_dir

    def get_user_data_dir(self):
        return self._data_dir

    def get_home_dir(self):
        return os.environ.get("HOME", "/tmp")

    class Error(Exception):
        pass

    # -- driving --------------------------------------------------------------

    def _add_timeout(self, interval_s, func, args):
        with self._lock:
            self._next_id += 1
            self._timeouts[self._next_id] = [
                time.time() + interval_s,
                interval_s,
                func,
                args,
            ]
            return self._next_id

    def pump(self) -> int:
        """Run every queued idle callback + every due timeout. Returns the
        number of callbacks executed (tests use it as a liveness hint)."""
        ran = 0
        for _round in range(50):  # callbacks may re-arm idles; bound it
            with self._lock:
                batch = list(self._idle)
                self._idle.clear()
                due = [
                    (sid, entry)
                    for sid, entry in self._timeouts.items()
                    if entry[0] <= time.time()
                ]
            if not batch and not due:
                break
            for _sid, func, args in batch:
                ran += 1
                func(*args)
            for sid, entry in due:
                _due, interval, func, args = entry
                with self._lock:
                    self._timeouts.pop(sid, None)
                ran += 1
                result = func(*args)
                if result not in (False, ShimGLib.SOURCE_REMOVE, None):
                    self._add_timeout(interval, func, args)
        return ran


class ShimSecret:
    """libsecret stand-in: plain dict keyed by (schema, attributes, coll)."""

    class Schema:
        def __init__(self, id_):
            self.id = id_

        @staticmethod
        def new(id_, flags=None, attrs=None):
            return ShimSecret.Schema(id_)

    class SchemaFlags:
        NONE = 0

    class SchemaAttributeType:
        STRING = "string"

    COLLECTION_DEFAULT = "default"

    _store: dict = {}

    @staticmethod
    def password_store_sync(schema, attributes, collection, label, secret, cancel=None):
        ShimSecret._store[
            (schema.id, tuple(sorted(attributes.items())), collection)
        ] = secret

    @staticmethod
    def password_lookup_sync(schema, attributes, cancel=None):
        # Real libsecret lookup ignores the collection: scan any stored
        # entry matching (schema, attributes), so store/lookup round-trip.
        probe = (schema.id, tuple(sorted(attributes.items())))
        for (sid, attrs, _coll), value in ShimSecret._store.items():
            if (sid, attrs) == probe:
                return value
        return None

    @staticmethod
    def password_clear_sync(schema, attributes, cancel=None):
        probe = (schema.id, tuple(sorted(attributes.items())))
        removed = False
        for key in list(ShimSecret._store):
            if key[:2] == probe:
                ShimSecret._store.pop(key)
                removed = True
        return removed


# ---------------------------------------------------------------------------
# Fake NIP-01 relay (store + REQ matcher + OK acks + kind-5 deletion)
# ---------------------------------------------------------------------------


class FakeRelayServer:
    def __init__(self, url: str):
        self.url = url
        self.events: dict[str, dict] = {}
        self.received: list[dict] = []  # every EVENT seen (incl. deleted)
        self.auth_required = False
        self._apps: list = []
        self._lock = threading.RLock()

    # -- websocket plumbing ----------------------------------------------------

    def attach(self, app):
        with self._lock:
            self._apps.append(app)

    def detach(self, app):
        with self._lock:
            if app in self._apps:
                self._apps.remove(app)

    def send_to(self, app, message):
        # Async delivery: queue the frame; the shim WebSocketApp arms a
        # pump job (see ShimWebSocketModule docstring for why synchronous
        # delivery breaks client.py's snapshot CLOSE bookkeeping).
        inbox = getattr(app, "_inbox", None)
        arm = getattr(app, "_arm", None)
        if inbox is None or arm is None:
            if app.on_message:
                app.on_message(app, json.dumps(message))
            return
        inbox.append(json.dumps(message))
        arm()

    def seed(self, event: dict):
        with self._lock:
            self.events[event["id"]] = event
            self.received.append(event)

    # -- protocol ---------------------------------------------------------------

    def handle(self, app, text: str):
        try:
            msg = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            self.send_to(app, ["NOTICE", "bad json"])
            return
        if not isinstance(msg, list) or not msg:
            return
        verb = msg[0]
        if verb == "EVENT":
            self._on_event(app, msg[1] if len(msg) > 1 else {})
        elif verb == "REQ":
            self._on_req(app, msg[1:] if len(msg) > 1 else [])
        elif verb == "CLOSE":
            self.send_to(app, ["CLOSED", msg[1] if len(msg) > 1 else ""])

    def _on_event(self, app, event):
        if not isinstance(event, dict) or "id" not in event:
            self.send_to(app, ["OK", "", False, "invalid: missing fields"])
            return
        with self._lock:
            self.events[event["id"]] = event
            self.received.append(event)
            if event.get("kind") == 5:  # NIP-09 deletion
                for tag in event.get("tags") or []:
                    if isinstance(tag, list) and len(tag) >= 2 and tag[0] == "e":
                        self.events.pop(tag[1], None)
        self.send_to(app, ["OK", event["id"], True, ""])

    def _on_req(self, app, payload):
        if not payload:
            return
        sub_id = payload[0]
        filters = [f for f in payload[1:] if isinstance(f, dict)]
        with self._lock:
            matched: dict[str, dict] = {}
            for flt in filters:
                hits = [ev for ev in self.events.values() if _matches(ev, flt)]
                hits.sort(key=lambda e: e.get("created_at") or 0)
                limit = flt.get("limit")
                if isinstance(limit, int) and limit > 0:
                    hits = hits[-limit:]
                for ev in hits:
                    matched[ev["id"]] = ev
        for ev in sorted(matched.values(), key=lambda e: e.get("created_at") or 0):
            self.send_to(app, ["EVENT", sub_id, ev])
        self.send_to(app, ["EOSE", sub_id])


def _matches(ev: dict, flt: dict) -> bool:
    def tag_values(name):
        return [
            t[1]
            for t in (ev.get("tags") or [])
            if isinstance(t, list) and len(t) >= 2 and t[0] == name
        ]

    if "kinds" in flt and ev.get("kind") not in flt["kinds"]:
        return False
    if "authors" in flt and ev.get("pubkey") not in flt["authors"]:
        return False
    if "ids" in flt and ev.get("id") not in flt["ids"]:
        return False
    created = ev.get("created_at") or 0
    if "since" in flt and created < flt["since"]:
        return False
    if "until" in flt and created > flt["until"]:
        return False
    for key in ("d", "e", "p", "a", "k", "t"):
        wanted = flt.get("#" + key)
        if wanted is not None and not (set(wanted) & set(tag_values(key))):
            return False
    if "#a" in flt:
        coord = "{}:{}:{}".format(
            ev.get("kind"), ev.get("pubkey"), (tag_values("d") or [""])[0]
        )
        if coord not in flt["#a"]:
            return False
    return True


class ShimWebSocketModule(types.ModuleType):
    """websocket-client stand-in: WebSocketApp.run_forever blocks until
    close(); send() routes into the FakeRelayServer, but server->client
    frames are DELIVERED ASYNCHRONOUSLY through the glib pump (like the
    library's reader thread), never synchronously inside send().

    That async shape is load-bearing: client.py's EOSE handler sends CLOSE
    and then removes the sub_id from snapshot_ids — with synchronous
    delivery the re-entered CLOSED handler deletes the entry first and the
    remove raises KeyError, a shim artifact real deployments never hit."""

    def __init__(self, servers: dict, glib: ShimGLib):
        super().__init__("websocket")
        self.servers = servers
        self.glib = glib

        module = self

        class WebSocketApp:
            def __init__(
                self,
                url,
                on_open=None,
                on_message=None,
                on_error=None,
                on_close=None,
                **kwargs,
            ):
                self.url = url
                self.on_open = on_open
                self.on_message = on_message
                self.on_error = on_error
                self.on_close = on_close
                self.server = module.servers.setdefault(url, FakeRelayServer(url))
                self._closed = threading.Event()
                self._inbox: deque = deque()
                self._armed = False

            def run_forever(self, **kwargs):
                self.server.attach(self)
                try:
                    if self.on_open:
                        self.on_open(self)
                except Exception:
                    pass
                self._closed.wait()
                self.server.detach(self)
                if self.on_close:
                    try:
                        self.on_close(self, None, None)
                    except Exception:
                        pass

            def send(self, text):
                self.server.handle(self, text)

            def _deliver(self):
                """Run one queued frame through on_message (pump context).
                While the inbox stays non-empty the delivery job re-queues
                itself as an idle — mirroring the reader thread delivering
                frames one by one (one pump round per frame). Without the
                re-queue a multi-frame REQ reply (EVENT EVENT EOSE) stalls
                after the first frame."""
                if not self._inbox:
                    self._armed = False
                    return False
                text = self._inbox.popleft()
                if self.on_message:
                    try:
                        self.on_message(self, text)
                    except Exception:
                        pass
                if self._inbox:
                    module.glib.idle_add(self._deliver)
                else:
                    self._armed = False
                return False

            def _arm(self):
                if not self._armed and self._inbox:
                    self._armed = True
                    module.glib.idle_add(self._deliver)

            def close(self):
                self._closed.set()

        self.WebSocketApp = WebSocketApp

    # every server reply lands in the app's inbox and rides the pump
    def _deliver_to(self, app, text):
        app._inbox.append(text)
        app._arm()


# ---------------------------------------------------------------------------
# headless client builder
# ---------------------------------------------------------------------------


class HeadlessHarness:
    def __init__(self, client, glib, servers, tmp_path, keypair):
        self.client = client
        self.glib = glib
        self.servers = servers
        self.tmp_path = tmp_path
        self.keypair = keypair

    def pump(self):
        return self.glib.pump()

    def wait(self, predicate, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.pump()
            if predicate():
                return True
            time.sleep(0.01)
        return bool(predicate())

    def seed_event(self, unsigned: dict, privkey: str) -> dict:
        signed = nostr_utils.sign_event(unsigned, privkey)
        for server in self.servers.values():
            server.seed(signed)
        return signed


def build_headless_client(
    monkeypatch, tmp_path, relays=("wss://fake.test",), keypair=None, config_extra=None
):
    """Exec the real client.py against shims; return a HeadlessHarness with
    every relay connected. monkeypatch (pytest fixture) restores everything.
    """
    import gnostr
    import gnostr.database
    import gnostr.proxy_settings
    import gnostr.trust_settings

    config_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    config_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_dir))
    monkeypatch.setenv("XDG_DATA_HOME", str(data_dir))

    glib = ShimGLib(str(config_dir), str(data_dir))
    gobject = _ShimGObject()
    secret = ShimSecret()
    ShimSecret._store = {}
    servers: dict = {}
    ws_module = ShimWebSocketModule(servers, glib)

    # Neutralize GSettings-backed feature gates (off = gnostr defaults).
    monkeypatch.setattr(
        gnostr.proxy_settings, "proxy_get", lambda key, default=None: default
    )
    monkeypatch.setattr(
        gnostr.trust_settings, "trust_get", lambda key, fallback=None: fallback
    )
    monkeypatch.setattr(gnostr.database, "GLib", glib)

    gi_mod = types.ModuleType("gi")
    # key_manager.py calls gi.require_version("Secret", "1") at import time.
    gi_mod.require_version = lambda *args, **kwargs: None
    repo_mod = types.ModuleType("gi.repository")
    repo_mod.GLib = glib
    repo_mod.GObject = gobject
    repo_mod.Secret = secret
    monkeypatch.setitem(sys.modules, "gi", gi_mod)
    monkeypatch.setitem(sys.modules, "gi.repository", repo_mod)
    monkeypatch.setitem(sys.modules, "gi.repository.GLib", glib)
    monkeypatch.setitem(sys.modules, "gi.repository.GObject", gobject)
    monkeypatch.setitem(sys.modules, "gi.repository.Secret", secret)
    monkeypatch.setitem(sys.modules, "websocket", ws_module)

    # config.json: legacy relays list (normalize_entries migrates it).
    cfg = {"relays": list(relays)}
    if config_extra:
        cfg.update(config_extra)
    (config_dir / "gnostr").mkdir(exist_ok=True)
    (config_dir / "gnostr" / "config.json").write_text(
        json.dumps(cfg), encoding="utf-8"
    )

    client_src = (SRC / "gnostr" / "client.py").read_text(encoding="utf-8")
    ns = {"__name__": "gnostr.client_headless", "__package__": "gnostr"}
    exec(compile(client_src, "client_headless.py", "exec"), ns)

    db = gnostr.database.Database()
    client = ns["NostrClient"](db)
    if keypair:
        priv, pub = keypair
        client.set_keys(pub, priv)
    client.connect_all()

    harness = HeadlessHarness(client, glib, servers, tmp_path, keypair)

    def connected():
        return bool(client.active_relays) and all(
            r.is_connected for r in client.active_relays.values()
        )

    if not harness.wait(connected, timeout=8.0):
        raise RuntimeError("fake relays did not reach CONNECTED state")
    return harness

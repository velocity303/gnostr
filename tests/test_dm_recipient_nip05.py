"""GNOSTR-NIP05-LOOKUP: user@domain -> pubkey in the recipient picker.

DmRecipientView subclasses Gtk.Box, which evaluates to a Mock under the
conftest gi mocks (same situation as test_dm_recipient_view.py), so the
address-resolution logic is ast-extracted from source and bound to a
fake self. The network side runs against a LOCAL http.server stub
(same _NIP05_SCHEME switch as test_dm_protocol_hardening.py):
positive, negative, mismatch-after-round-trip, timeout. Threading is a
synchronous stand-in and the fake GLib captures idle_add/timeout_add,
so every worker->main hop is deterministic with zero sleeps.
"""

import ast
import http.server
import json
import os
import re
import socket
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gnostr import nostr_utils, profile_nips, vocab
from gnostr.nostr_utils import get_public_key, hex_to_npub

_UI_PATH = os.path.abspath(
    os.path.join(
        os.path.dirname(__file__), "..", "src", "gnostr", "ui", "dm_recipient_view.py"
    )
)

BOB_PRIV = "33" * 32
BOB = get_public_key(BOB_PRIV)
CAROL_PRIV = "44" * 32
CAROL = get_public_key(CAROL_PRIV)
OWN = get_public_key("55" * 32)


# ---------------------------------------------------------------------------
# Deterministic harness pieces (no real threads, no real GLib main loop)
# ---------------------------------------------------------------------------


class _SyncThread:
    """threading.Thread stand-in: start() runs the worker inline so the
    worker->idle_add handoff is observable without timing races."""

    def __init__(self, target=None, daemon=None):
        self._target = target

    def start(self):
        self._target()


class _FakeTime:
    """monotonic() advances 1.0 s per call: the bounded round-trip poll
    terminates deterministically (and never really sleeps)."""

    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        v = self.t
        self.t += 1.0
        return v

    def sleep(self, seconds):
        pass


class FakeGLib:
    """Records idle_add/timeout_add instead of touching a main loop."""

    def __init__(self):
        self.idle = []  # [(fn, args)]
        self.timers = []  # [(delay, fn, args, source_id)]
        self.cancelled = set()
        self._next_id = 1

    def idle_add(self, fn, *args):
        self.idle.append((fn, args))
        return True

    def timeout_add(self, delay, fn, *args):
        sid = self._next_id
        self._next_id += 1
        self.timers.append((delay, fn, args, sid))
        return sid

    def source_remove(self, sid):
        self.cancelled.add(sid)

    def fire_timers(self):
        due = [t for t in self.timers if t[3] not in self.cancelled]
        self.timers = []
        for _delay, fn, args, _sid in due:
            fn(*args)

    def drain_idle(self):
        # callbacks queued DURING draining (a re-render) also run
        while self.idle:
            fn, args = self.idle.pop(0)
            fn(*args)


class FakeRow:
    def __init__(self, title=None):
        self.title = title
        self.css = []
        self.suffixes = []
        self.prefixes = []
        self.pubkey = None

    def add_css_class(self, name):
        self.css.append(name)

    def add_suffix(self, widget):
        self.suffixes.append(widget)

    def add_prefix(self, widget):
        self.prefixes.append(widget)

    def set_activatable(self, value):
        pass

    def set_size_request(self, w, h):
        pass


class FakeLabel:
    def __init__(self, label=None):
        self.label = label
        self.css = []

    def add_css_class(self, name):
        self.css.append(name)


class FakeBox:
    def __init__(self):
        self.children = []

    def append(self, child):
        self.children.append(child)

    def remove(self, child):
        self.children.remove(child)


class FakeDb:
    def __init__(self, profiles=None):
        self.profiles = dict(profiles or {})

    def get_profile(self, pubkey):
        return self.profiles.get(pubkey)

    def get_following_list(self, pubkey):
        return []


class FakeClient:
    """fetch_profile records the call; a 'landing' profile is installed
    synchronously so the bounded poll sees it on its first check."""

    def __init__(self, db=None, land=None):
        self.db = db
        self.land = dict(land or {})
        self.fetch_calls = []

    def fetch_profile(self, pubkey, ttl=600):
        self.fetch_calls.append((pubkey, ttl))
        if pubkey in self.land and self.db is not None:
            self.db.profiles[pubkey] = self.land.pop(pubkey)


_METHODS = (
    "_render",
    "_resolve_paste",
    "_matches",
    "_make_pinned_row",
    "_make_row",
    "_append_status_row",
    "_show_empty_follows",
    "_schedule_nip05_lookup",
    "_fire_nip05_lookup",
    "_start_nip05_lookup",
    "_lookup_nip05_sync",
    "_confirm_nip05_roundtrip",
    "_on_nip05_result",
    "_on_entry_activate",
)


def _make_view(text="", db=None, client=None, own_pk=OWN):
    """Fresh exec-ns per view (mirrors test_dm_recipient_view._class_method,
    extended to module-level _NIP05_* constants and _nip05_candidate)."""
    tree = ast.parse(open(_UI_PATH, encoding="utf-8").read())
    cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "DmRecipientView"
    )
    body = []
    for n in tree.body:
        if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "").startswith(
            "_NIP05_"
        ):
            body.append(n)
        elif isinstance(n, ast.FunctionDef) and n.name == "_nip05_candidate":
            body.append(n)
    for n in cls.body:
        if isinstance(n, ast.FunctionDef) and n.name in _METHODS:
            body.append(n)
    glib = FakeGLib()
    ns = {
        "re": re,
        "ROW_MIN_HEIGHT": 64,
        "AVATAR_SIZE": 40,
        "DM_ICON_CANDIDATES": ("mail-message-new-symbolic",),
        "threading": SimpleNamespace(Thread=_SyncThread),
        "time": _FakeTime(),
        "GLib": glib,
        "profile_nips": profile_nips,
        "vocab": vocab,
        "hex_to_npub": hex_to_npub,
        "resolve_profile_identifier": nostr_utils.resolve_profile_identifier,
        "resolve_icon": lambda candidates: candidates[0],
        "PeerActions": lambda mw, pk: SimpleNamespace(
            attach=lambda row: None, long_pressed=lambda: False
        ),
        "make_identity_button": lambda pa, name, npub, pic: SimpleNamespace(label=name),
        "Adw": SimpleNamespace(
            ActionRow=lambda title=None, activatable=True: FakeRow(title),
            StatusPage=lambda **kw: object(),
        ),
        "Gtk": SimpleNamespace(
            Label=lambda label=None: FakeLabel(label), Image=MagicMock()
        ),
    }
    exec(
        compile(ast.Module(body=body, type_ignores=[]), _UI_PATH, "exec"),
        ns,
    )
    view = SimpleNamespace(
        main_window=SimpleNamespace(
            pub_key=own_pk,
            db=db if db is not None else FakeDb(),
            client=client if client is not None else FakeClient(),
            show_dm_thread=lambda pk: None,
        ),
        search_entry=SimpleNamespace(get_text=lambda: text),
        list_box=FakeBox(),
        list_rows=[],
        empty_page=None,
        _all_rows=[],
        _pinned_pk=None,
        _nip05_ok={},
        _nip05_error={},
        _nip05_pending=None,
        _nip05_token=0,
        _nip05_timer=None,
        renders=0,
    )
    for name in _METHODS:
        setattr(view, name, ns[name].__get__(view))
    view._ns = ns
    view._nip05_candidate = ns["_nip05_candidate"]
    orig_render = view._render

    def _counting_render():
        view.renders += 1
        return orig_render()

    view._render = _counting_render
    return view, glib


# ---------------------------------------------------------------------------
# Local NIP-05 directory stub (same switch as test_dm_protocol_hardening)
# ---------------------------------------------------------------------------


class _Nip05Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.hits.append(self.path)
        entry = self.server.routes.get(self.path)
        if entry is None:
            self.send_error(404)
            return
        data = json.dumps(entry).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass  # keep pytest output clean


@pytest.fixture
def nip05_server(monkeypatch):
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Nip05Handler)
    srv.hits = []
    srv.routes = {}  # path -> payload dict (served 200)
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    monkeypatch.setattr(profile_nips, "_NIP05_SCHEME", "http")
    yield srv, f"127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


# ---------------------------------------------------------------------------
# Shape gate
# ---------------------------------------------------------------------------


def test_candidate_accepts_addresses_rejects_identifiers():
    view, _ = _make_view()
    c = view._nip05_candidate
    assert c("Bob@Example.com") == "bob@example.com"
    assert c("bob@127.0.0.1:51234") == "bob@127.0.0.1:51234"
    assert c(hex_to_npub(BOB)) is None
    assert c(BOB) is None
    assert c("bob@localhost") is None  # bare host: never worth a network hit
    assert c("bob@exa mple.com") is None
    assert c("bob@") is None
    assert c("@example.com") is None
    assert c("") is None
    assert c(None) is None


# ---------------------------------------------------------------------------
# Worker body against the local stub: positive / negative / mismatch / timeout
# ---------------------------------------------------------------------------


def test_lookup_positive_roundtrip(nip05_server):
    srv, domain = nip05_server
    addr = f"bob@{domain}"
    srv.routes["/.well-known/nostr.json?name=bob"] = {"names": {"bob": BOB}}
    db = FakeDb({BOB: {"nip05": addr}})
    client = FakeClient(db=db)
    view, _ = _make_view(db=db, client=client)
    pk, err = view._lookup_nip05_sync(addr)
    assert (pk, err) == (BOB, None)
    assert client.fetch_calls == []  # kind-0 already local: no refetch


def test_lookup_negative_is_one_plain_error(nip05_server):
    srv, domain = nip05_server
    addr = f"ghost@{domain}"
    view, _ = _make_view()
    pk, err = view._lookup_nip05_sync(addr)
    assert pk is None
    assert err == vocab.text("dm_nip05_notfound", addr=addr)


def test_lookup_mismatch_after_roundtrip(nip05_server):
    """Directory maps carol@domain -> CAROL, but CAROL's own kind-0 names a
    different address: the directory alone is never trusted."""
    srv, domain = nip05_server
    addr = f"carol@{domain}"
    srv.routes["/.well-known/nostr.json?name=carol"] = {"names": {"carol": CAROL}}
    db = FakeDb({CAROL: {"nip05": "someone@else.example"}})
    client = FakeClient(db=db)
    view, _ = _make_view(db=db, client=client)
    pk, err = view._lookup_nip05_sync(addr)
    assert pk is None
    assert err == vocab.text("dm_nip05_mismatch", addr=addr)
    assert client.fetch_calls == []  # kind-0 present (wrong addr): no refetch


def test_roundtrip_forces_refetch_when_local_kind0_lacks_address(nip05_server):
    """Stale-cache recovery (profile_view verify doctrine): a kind-0 fetched
    before the address was set must not fail forever — one forced ttl=0
    refetch, then re-read."""
    srv, domain = nip05_server
    addr = f"bob@{domain}"
    srv.routes["/.well-known/nostr.json?name=bob"] = {"names": {"bob": BOB}}
    db = FakeDb({BOB: {"name": "stale"}})
    client = FakeClient(db=db, land={BOB: {"name": "bob", "nip05": addr}})
    view, _ = _make_view(db=db, client=client)
    pk, err = view._lookup_nip05_sync(addr)
    assert (pk, err) == (BOB, None)
    assert client.fetch_calls == [(BOB, 0)]


def test_lookup_timeout_is_one_error_not_a_hang(monkeypatch):
    # The 5 s socket timeout is profile_nips' own constant; re-triggering it
    # over a real stalled server would burn 5 s of suite time, so the failure
    # is injected at the opener seam lookup_nip05 wraps in try/except — the
    # same path a socket.timeout lands on.
    def boom(no_redirect=True):
        raise socket.timeout("timed out")

    monkeypatch.setattr(profile_nips.proxy_opener, "proxy_opener", boom)
    view, _ = _make_view()
    pk, err = view._lookup_nip05_sync("bob@example.com")
    assert pk is None
    assert err == vocab.text("dm_nip05_notfound", addr="bob@example.com")


# ---------------------------------------------------------------------------
# Render integration: debounce, status row, success pin, error row, caching
# ---------------------------------------------------------------------------


def test_render_debounces_then_pins_with_check(nip05_server):
    srv, domain = nip05_server
    addr = f"bob@{domain}"
    srv.routes["/.well-known/nostr.json?name=bob"] = {"names": {"bob": BOB}}
    db = FakeDb({BOB: {"nip05": addr}})
    view, glib = _make_view(text=addr, db=db)
    view._render()
    # status row shown, network NOT yet hit — the debounce is armed
    assert [r.title for r in view.list_box.children] == [
        vocab.text("dm_nip05_lookup", addr=addr)
    ]
    assert srv.hits == []
    assert len(glib.timers) == 1
    # typing continues: the stale timer is cancelled and re-armed
    first_sid = glib.timers[0][3]
    view._schedule_nip05_lookup(addr)
    assert glib.cancelled == {first_sid}
    # settle: the worker runs inline (sync thread), the result lands via idle
    glib.fire_timers()
    assert srv.hits == ["/.well-known/nostr.json?name=bob"]
    glib.drain_idle()
    row = view.list_box.children[0]
    # the identity button carries the row title (house row structure)
    assert [row.prefixes[0].label] == [f"Message {hex_to_npub(BOB)[:16]}…"]
    assert row.pubkey == BOB
    assert any(
        isinstance(s, FakeLabel) and s.label == "✓" and "success" in s.css
        for s in row.suffixes
    )


def test_render_shows_one_error_row_not_no_matches(nip05_server):
    srv, domain = nip05_server
    addr = f"ghost@{domain}"
    view, glib = _make_view(text=addr)
    view._render()
    glib.fire_timers()
    glib.drain_idle()
    # exactly one row: the honest error, not "No matches", not a spinner
    assert [r.title for r in view.list_box.children] == [
        vocab.text("dm_nip05_notfound", addr=addr)
    ]
    assert "dim-label" in view.list_box.children[0].css


def test_settled_error_is_cached_no_second_network_hit(nip05_server):
    srv, domain = nip05_server
    addr = f"ghost@{domain}"
    view, glib = _make_view(text=addr)
    view._render()
    glib.fire_timers()
    glib.drain_idle()
    hits_after = len(srv.hits)
    view._render()  # re-typing the same settled address must not re-query
    assert len(srv.hits) == hits_after
    assert [r.title for r in view.list_box.children] == [
        vocab.text("dm_nip05_notfound", addr=addr)
    ]


def test_stale_result_is_cached_but_never_repaints(nip05_server):
    srv, domain = nip05_server
    addr_a = f"bob@{domain}"
    addr_b = f"carol@{domain}"
    srv.routes["/.well-known/nostr.json?name=bob"] = {"names": {"bob": BOB}}
    srv.routes["/.well-known/nostr.json?name=carol"] = {"names": {"carol": CAROL}}
    db = FakeDb({BOB: {"nip05": addr_a}, CAROL: {"nip05": addr_b}})
    view, glib = _make_view(text=addr_a, db=db)
    view._start_nip05_lookup(addr_a)  # token 1
    view.search_entry = SimpleNamespace(get_text=lambda: addr_b)
    view._start_nip05_lookup(addr_b)  # token 2 — input moved on
    renders_before = view.renders
    glib.drain_idle()  # both results land (sync threads queued both idles)
    # settled facts are cached either way...
    assert view._nip05_ok[addr_a] == BOB
    assert view._nip05_ok[addr_b] == CAROL
    # ...but only the live lookup (token match) repaints: exactly one render
    assert view._nip05_pending is None
    assert view.renders == renders_before + 1


def test_enter_opens_thread_only_for_settled_address(nip05_server):
    srv, domain = nip05_server
    addr = f"bob@{domain}"
    srv.routes["/.well-known/nostr.json?name=bob"] = {"names": {"bob": BOB}}
    db = FakeDb({BOB: {"nip05": addr}})
    view, glib = _make_view(text=addr, db=db)
    opened = []
    view.main_window.show_dm_thread = opened.append
    entry = SimpleNamespace(get_text=lambda: addr)
    view._on_entry_activate(entry)
    assert opened == []  # not settled yet: Enter does nothing, no hang
    view._start_nip05_lookup(addr)
    glib.drain_idle()
    view._on_entry_activate(entry)
    assert opened == [BOB]


# ---------------------------------------------------------------------------
# Copy doctrine (failure_copy: plain language, no protocol vocabulary)
# ---------------------------------------------------------------------------


def test_failure_copy_is_plain_language():
    for key in ("dm_nip05_notfound", "dm_nip05_mismatch"):
        body = re.sub(r"\{[a-z_]+\}", "", vocab.GLOSSARY[key]["desktop"])
        assert not re.search(
            r"\b(relays?|npub|nsec|ncryptsec|zaps?|nostr\.json|pubkey)\b",
            body,
            re.IGNORECASE,
        ), key

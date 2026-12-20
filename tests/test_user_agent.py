"""GNOSTR-UA contract: every opener from proxy_opener forces the gnostr
User-Agent, and the definition is central (tests/test_user_agent.py).

Cloudflare rule 1010 answers HTTP 403 to default library agents — live
2026-12-19: same URL on pay.livingonlinux.tech, ``Python-urllib/3.14`` ->
403 'error code: 1010', any explicit app UA -> 200. gnostr's LNURL/zap,
NIP-96, NIP-05 and media paths therefore must never egress as
Python-urllib/X.Y. The opener in proxy_opener.py is the single place the
UA is defined and it OVERWRITES caller-set values (no opt-out).

Tier-1: stdlib only; a local HTTP server echoes the received UA.
"""

import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from gnostr import proxy_opener

SRC_ROOT = Path(__file__).resolve().parent.parent / "src" / "gnostr"


class _UAHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        ua = self.headers.get("User-Agent", "")
        body = json.dumps({"ua": ua}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # silence
        pass


@pytest.fixture()
def ua_server():
    """Local server echoing the received User-Agent header."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _UAHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/"
    srv.shutdown()


def _seen_ua(opener, url):
    with opener.open(urllib.request.Request(url), timeout=5) as resp:
        return json.loads(resp.read().decode())["ua"]


# --- opener behaviour ------------------------------------------------


def test_opener_forces_gnostr_ua(ua_server):
    """Plain Request through the shared opener -> gnostr UA on the wire."""
    ua = _seen_ua(proxy_opener.proxy_opener(), ua_server)
    assert ua.startswith("gnostr/"), ua


def test_caller_cannot_opt_out(ua_server):
    """A caller-set UA (even the blocked default) is overwritten."""
    opener = proxy_opener.proxy_opener()
    req = urllib.request.Request(ua_server, headers={"User-Agent": "Python-urllib/3.14"})
    with opener.open(req, timeout=5) as resp:
        ua = json.loads(resp.read().decode())["ua"]
    assert ua.startswith("gnostr/"), ua


def test_caller_cannot_opt_out_unredirected(ua_server):
    """Same via add_unredirected_header (the dict do_open lets win)."""
    opener = proxy_opener.proxy_opener()
    req = urllib.request.Request(ua_server)
    req.add_unredirected_header("User-Agent", "curl/8.5.0")
    with opener.open(req, timeout=5) as resp:
        ua = json.loads(resp.read().decode())["ua"]
    assert ua.startswith("gnostr/"), ua


def test_no_redirect_opener_carries_ua(ua_server):
    """The no_redirect variant (NIP-05 path) forces the UA too."""
    ua = _seen_ua(proxy_opener.proxy_opener(no_redirect=True), ua_server)
    assert ua.startswith("gnostr/"), ua


def test_enabled_path_carries_ua(ua_server, monkeypatch):
    """Proxy-enabled opener (fake SOCKS stub) carries the same handler."""

    class _FakeProxy:
        def connect(self, dest_host, dest_port, timeout=None):
            import socket

            return socket.create_connection((dest_host, dest_port), timeout=timeout)

    monkeypatch.setattr(proxy_opener, "_make_proxy", lambda h, p, r: _FakeProxy())
    settings = {"proxy-enabled": True, "proxy-host": "x", "proxy-port": 1, "proxy-remote-dns": False}
    opener = proxy_opener.proxy_opener(settings)
    assert any(isinstance(h, proxy_opener._UserAgentHandler) for h in opener.handlers)
    ua = _seen_ua(opener, ua_server)
    assert ua.startswith("gnostr/"), ua


# --- central-definition source scans ---------------------------------


def test_single_ua_definition():
    """USER_AGENT is defined exactly once in the whole package, in
    proxy_opener.py."""
    hits = []
    for py in SRC_ROOT.rglob("*.py"):
        for i, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("USER_AGENT ="):
                hits.append(py.name)
    assert hits == ["proxy_opener.py"], hits


def test_no_bare_urlopen_on_network_paths():
    """No module outside proxy_opener.py calls urlopen()/build_opener():
    every network path must go through the shared opener (which owns the
    UA and the proxy decision)."""
    offenders = []
    for py in SRC_ROOT.rglob("*.py"):
        if py.name == "proxy_opener.py":
            continue
        text = py.read_text(encoding="utf-8")
        for needle in ("urllib.request.urlopen(", "build_opener("):
            if needle in text:
                offenders.append(f"{py.relative_to(SRC_ROOT)}: {needle}")
    assert offenders == [], offenders


def test_no_per_site_user_agent_literals():
    """Only proxy_opener.py may name the User-Agent header; call sites set
    none and inherit the central one."""
    offenders = []
    for py in SRC_ROOT.rglob("*.py"):
        if py.name == "proxy_opener.py":
            continue
        text = py.read_text(encoding="utf-8")
        if "User-Agent" in text or "User-agent" in text:
            offenders.append(str(py.relative_to(SRC_ROOT)))
    assert offenders == [], offenders

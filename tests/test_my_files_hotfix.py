"""Hotfix tier-1 tests (device log 2026-12-19, blade17 + flx1).

Three shipped-code regressions, one test class each:

A. main._live_flush crashed with AttributeError: 'dict' object has no
   attribute 'sort' — db.get_events_by_ids returns {id: event}, the FLX3
   burst flush treated it as a list, so the live-burst prepend died and
   the timer callback raised into the GLib handler.

B. my_files_page._toast rendered BLANK when the message contained angle
   brackets: AdwToast titles are Pango markup, and
   'File server unreachable: <urlopen error ...>' fails the parse
   (Gtk-WARNING 'Failed to set text ... from markup').

C. nip96._request used bare urllib.request.urlopen, which reads ambient
   http_proxy: with Tor ON, proxy_env sets http_proxy=socks5://... for
   libsoup, urllib cannot speak SOCKS, and tor answers '501 Tor is not an
   HTTP Proxy'. Every other gnostr urllib path goes through proxy_opener.

Harness style follows the house ast-extract pattern: the real method body
runs against duck-typed fakes, so assertions bind shipped code.
"""

import ast
import sys
import types
from pathlib import Path

REPO = Path(__file__).parent.parent
SRC = REPO / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

MAIN_PY = SRC / "gnostr" / "main.py"
MY_FILES_PY = SRC / "gnostr" / "ui" / "my_files_page.py"


def _extract(path, class_name, method_name, extra_ns=None):
    """Compile one method body out of a class and return it as a function."""
    tree = ast.parse(Path(path).read_text())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name
    )
    fn = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    mod = ast.Module(body=[fn], type_ignores=[])
    ast.fix_missing_locations(mod)
    ns = dict(extra_ns or {})
    exec(compile(mod, str(path), "exec"), ns)
    return ns[method_name]


# --------------------------------------------------------------- A. live flush
class _FakeDB:
    def __init__(self, rows_by_id):
        self._rows = rows_by_id

    def get_events_by_ids(self, ids):
        # Shipped contract: dict keyed by event id (VID-FLX1-FREEZE).
        return {i: self._rows[i] for i in ids if i in self._rows}


class _FakeFeedView:
    feed_model = object()  # non-None: flush proceeds


class _FlushStub:
    def __init__(self, rows_by_id):
        self.db = _FakeDB(rows_by_id)
        self.feed_view = _FakeFeedView()
        self._live_pending = set(rows_by_id)
        self._live_timer_armed = True
        self.prepended = None

    def _live_accept_prepend(self, rows):
        self.prepended = rows


def test_live_flush_handles_dict_from_get_events_by_ids():
    """Regression: get_events_by_ids returns {id: row}; _live_flush must
    sort a LIST of rows newest-first, not the dict."""
    rows = {
        "a": {"id": "a", "created_at": 100},
        "b": {"id": "b", "created_at": 300},
        "c": {"id": "c", "created_at": 200},
    }
    stub = _FlushStub(rows)
    fn = _extract(MAIN_PY, "MainWindow", "_live_flush")
    assert fn(stub) is False  # timer source consumed
    assert [r["id"] for r in stub.prepended] == ["b", "c", "a"]


def test_live_flush_no_pending_returns_false():
    stub = _FlushStub({})
    stub._live_pending = None
    fn = _extract(MAIN_PY, "MainWindow", "_live_flush")
    assert fn(stub) is False
    assert stub.prepended is None


# ------------------------------------------------------------------ B. toast
class _GLibShim:
    @staticmethod
    def markup_escape_text(s):
        return (
            s.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )


class _AdwShim:
    class Toast:
        def __init__(self, title):
            self.title = title


class _ToastWindow:
    def __init__(self):
        self.toasts = []

    def add_toast(self, toast):
        self.toasts.append(toast)


class _ToastStub:
    def __init__(self):
        self.main_window = _ToastWindow()


def test_toast_escapes_markup_in_title():
    """Regression: raw '<urlopen error ...>' made AdwToast render blank."""
    fn = _extract(
        MY_FILES_PY, "MyFilesPage", "_toast",
        extra_ns={"GLib": _GLibShim, "Adw": _AdwShim},
    )
    stub = _ToastStub()
    msg = "File server unreachable: <urlopen error Tunnel connection failed>"
    fn(stub, msg)
    title = stub.main_window.toasts[0].title
    assert "<" not in title and ">" not in title
    assert "&lt;urlopen error" in title


def test_toast_plain_text_unchanged():
    fn = _extract(
        MY_FILES_PY, "MyFilesPage", "_toast",
        extra_ns={"GLib": _GLibShim, "Adw": _AdwShim},
    )
    stub = _ToastStub()
    fn(stub, "File deleted")
    assert stub.main_window.toasts[0].title == "File deleted"


# ------------------------------------------------------------- C. nip96 proxy
def test_nip96_request_uses_proxy_opener(monkeypatch):
    """Regression: bare urlopen let the libsoup socks5:// env proxy poison
    NIP-96 requests ('501 Tor is not an HTTP Proxy'). The shared
    proxy_opener must be used instead."""
    from gnostr import nip96, proxy_opener

    captured = {}

    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"ok": true}'

    class _Opener:
        def open(self, req, timeout=None, data=None):
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            captured["timeout"] = timeout
            return _Resp()

    def _fail_urlopen(*a, **k):
        raise AssertionError("nip96 must not call bare urlopen")

    monkeypatch.setattr(proxy_opener, "proxy_opener", lambda **k: _Opener())
    monkeypatch.setattr("urllib.request.urlopen", _fail_urlopen)

    status, body = nip96._request("https://files.example.com/x", method="GET")
    assert status == 200
    assert captured["url"] == "https://files.example.com/x"
    assert "ok" in body


def test_nip96_request_error_wrapped(monkeypatch):
    """Transport failures still surface as Nip96Error (toast text path)."""
    from gnostr import nip96, proxy_opener

    class _Boom:
        def open(self, req, timeout=None, data=None):
            raise OSError("Tunnel connection failed: 501 Tor is not an HTTP Proxy")

    monkeypatch.setattr(proxy_opener, "proxy_opener", lambda **k: _Boom())
    try:
        nip96._request("https://files.example.com/x")
    except nip96.Nip96Error as exc:
        assert "File server unreachable" in str(exc)
    else:
        raise AssertionError("expected Nip96Error")

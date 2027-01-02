"""
Media egress proxy env (VID-PROXY-MEDIA).

GStreamer's own network elements (souphttpsrc via libsoup3, playbin3) build
their sockets in C and bypass proxy_opener. libsoup3's SoupSession defaults
to g_proxy_resolver_get_default() = glib-networking's resolver; forcing the
environment resolver (GIO_USE_PROXY_RESOLVER=environment — the registered
extension name, NOT "env") + http_proxy=socks5://host:port
routes every media socket through the SOCKS endpoint. These tests pin the
env contract and the yt-dlp --proxy wiring without touching the network.

Audited facts they lock (glib-networking 2.80.1, GLib GSimpleProxyResolver):
- the env resolver reads http_proxy/https_proxy (+no_proxy), NOT all_proxy;
- GSimpleProxyResolver knows socks4/socks5/http — socks5h is a curl-ism,
  remote DNS is intrinsic to the SOCKS5 command libsoup sends;
- curl-ecosystem consumers (yt-dlp) DO understand socks5h.
"""

import ast
import os

import pytest

OFF = {"proxy-enabled": False}
NO_RDNS = {"proxy-remote-dns": False}


@pytest.fixture(autouse=True)
def _clean_proxy_env():
    """The module mutates os.environ; keep every test isolated.

    Snapshot/restore by hand: monkeypatch.delenv(var, raising=False) records
    NOTHING for a var that is absent at setup, so it cannot undo what the
    test later sets — the vars would leak into every later test in the
    session (and websocket-client honors http_proxy: the NWC wire tests
    started dialing the leaked socks5:// proxy and timing out).
    """
    from gnostr import proxy_env

    names = proxy_env._ENV_VARS + (proxy_env._RESOLVER_VAR, "all_proxy")
    saved = {name: os.environ.pop(name, None) for name in names}
    yield
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def _on(**over):
    """A full proxy-settings dict with the spec defaults, overridden per-test."""
    settings = {
        "proxy-enabled": True,
        "proxy-host": "127.0.0.1",
        "proxy-port": 9050,
        "proxy-remote-dns": True,
    }
    settings.update(over)
    return settings


def test_disabled_proxy_builds_no_url_and_clears_env():
    from gnostr import proxy_env

    proxy_env.apply_proxy_env(OFF)
    assert proxy_env.socks_env_url(OFF) is None
    for var in proxy_env._ENV_VARS + (proxy_env._RESOLVER_VAR,):
        assert var not in os.environ  # spec §4: direct egress, zero residue


def test_enabled_sets_env_resolver_and_socks5():
    from gnostr import proxy_env

    url = proxy_env.apply_proxy_env(_on())
    assert url == "socks5://127.0.0.1:9050"
    assert os.environ["GIO_USE_PROXY_RESOLVER"] == "environment"
    # The env resolver reads http_proxy (its catch-all default) — NOT
    # all_proxy (which glib-networking's env module ignores entirely).
    assert os.environ["http_proxy"] == "socks5://127.0.0.1:9050"
    assert os.environ["https_proxy"] == "socks5://127.0.0.1:9050"
    assert "all_proxy" not in os.environ


def test_custom_host_port_respected():
    from gnostr import proxy_env

    url = proxy_env.apply_proxy_env(
        _on(**{"proxy-host": "192.168.5.107", "proxy-port": 9150})
    )
    assert url == "socks5://192.168.5.107:9150"
    assert os.environ["http_proxy"] == "socks5://192.168.5.107:9150"


def test_env_url_never_uses_socks5h_scheme():
    """GSimpleProxyResolver rejects socks5h (audited scheme list) — the env
    var must carry plain socks5 or the resolver reports NOT_SUPPORTED and
    libsoup silently dials direct."""
    from gnostr import proxy_env

    assert "socks5h" not in proxy_env.socks_env_url(_on())
    assert "socks5h" not in proxy_env.socks_env_url(_on(**NO_RDNS))


def test_dl_url_uses_socks5h_for_remote_dns():
    from gnostr import proxy_env

    assert proxy_env.socks_dl_url(_on()) == "socks5h://127.0.0.1:9050"
    assert proxy_env.socks_dl_url(_on(**NO_RDNS)) == "socks5://127.0.0.1:9050"
    assert proxy_env.socks_dl_url(OFF) is None


def test_toggle_off_then_on_flips_env():
    from gnostr import proxy_env

    proxy_env.apply_proxy_env(_on())
    proxy_env.apply_proxy_env(OFF)
    assert "http_proxy" not in os.environ
    assert "GIO_USE_PROXY_RESOLVER" not in os.environ
    proxy_env.apply_proxy_env(_on())
    assert os.environ["http_proxy"] == "socks5://127.0.0.1:9050"


def test_gsettings_fallback_path_when_no_settings_arg(monkeypatch):
    """No settings dict ⇒ proxy_settings.proxy_get's no-schema path
    (documented conftest mock quirk, same as test_proxy_opener.py):
    fallbacks are disabled ⇒ apply clears, host stays direct."""
    from gnostr import proxy_env, proxy_settings

    monkeypatch.setattr(proxy_settings, "_settings", lambda: None)
    assert proxy_env.apply_proxy_env() is None
    assert "http_proxy" not in os.environ


# ---------------------------------------------------------------------------
# renderer wiring (AST guards — conftest mocks gi, so the methods are not
# constructible; house pattern per test_proxy_opener.py)
# ---------------------------------------------------------------------------


def _renderer_fn(name):
    import gnostr.renderer as r

    with open(r.__file__, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    return next(
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name
    )


def test_youtube_download_passes_socks5h_proxy_when_enabled():
    """yt-dlp understands curl's socks5h; with Tor ON every download must
    carry --proxy socks5h://host:port so .onion hostnames go to tor verbatim,
    and with Tor OFF it must add nothing (spec §4: zero behavior change)."""
    fn = _renderer_fn("_youtube_download")
    body = ast.dump(fn)
    assert "socks_dl_url" in body
    assert "--proxy" in body
    # The video URL must remain the last positional arg of the cmd list.
    src = ast.unparse(fn)
    assert "cmd.append(url)" in src
    assert "'--proxy', dl_proxy" in src


def test_build_and_deliver_applies_proxy_env_before_parse_launch():
    """The env must be (re-)applied BEFORE playbin3 builds its pipeline —
    libsoup reads the resolver per SoupSession; ordering is the whole contract
    and a relaunch is NOT required (env is re-read at each launch).

    MEDIA-PIPELINE-INJECTION: the builder never calls Gst.parse_launch on the
    (untrusted) URL — playbin3 comes from ElementFactory.make and the URI is
    set as a property. The ordering guard follows the set_property("uri", ...)
    call; a separate assertion pins that parse_launch never reappears here.
    """
    fn = _renderer_fn("_build_pipeline")  # VID-FLX1-FREEZE: build half
    apply_lines = [
        node.lineno
        for node in ast.walk(fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "proxy_env"
        and node.func.attr == "apply_proxy_env"
    ]
    uri_lines = [
        node.lineno
        for node in ast.walk(fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "set_property"
        and len(node.args) >= 1
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "uri"
    ]
    parse_lines = [
        node.lineno
        for node in ast.walk(fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "parse_launch"
    ]
    assert apply_lines, "apply_proxy_env must be called in _build_and_deliver"
    assert uri_lines, 'set_property("uri", ...) missing in _build_pipeline'
    assert not parse_lines, (
        "untrusted URLs must never reach Gst.parse_launch (pipeline injection)"
    )
    assert min(apply_lines) < min(uri_lines), (
        "apply_proxy_env must run BEFORE the playbin3 URI is set so the new "
        "pipeline's libsoup session picks up the env resolver"
    )


def test_proxy_env_module_has_no_gi_imports():
    """proxy_env is pure os.environ math so it works on host and inside the
    flatpak alike — no gi import allowed."""
    import gnostr.proxy_env as pe

    src = open(pe.__file__, encoding="utf-8").read()
    assert "gi.repository" not in src


def test_main_applies_proxy_env_before_gst_init():
    """GLib pins the default proxy resolver at its FIRST lookup (per-process
    singleton) and flatpak injects GIO_USE_PROXY_RESOLVER=portal — whatever
    binds first wins forever. do_activate must apply the proxy env BEFORE
    Gst.init (the app's first Gio network init) so Tor ON at startup binds
    the environment module instead of the portal resolver."""
    import gnostr.main as m

    with open(m.__file__, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    activate = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "do_activate"
    )
    apply_lines = [
        node.lineno
        for node in ast.walk(activate)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "proxy_env"
        and node.func.attr == "apply_proxy_env"
    ]
    gst_init_lines = [
        node.lineno
        for node in ast.walk(activate)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "Gst"
        and node.func.attr == "init"
    ]
    assert apply_lines, "do_activate must call proxy_env.apply_proxy_env()"
    assert gst_init_lines, "Gst.init missing from do_activate?"
    assert min(apply_lines) < min(gst_init_lines), (
        "apply_proxy_env must run BEFORE Gst.init so the environment "
        "resolver is pinned before any Gio network use"
    )


def test_renderer_resolver_check_uses_python_class_name():
    """PyGObject does NOT expose get_type() on GObject instances — the
    original check raised AttributeError into its own except branch, which
    defaulted to the expected name and made the restart warning dead code
    (proven in-sandbox: 'GProxyResolverPortal' object has no attribute
    'get_type'). The live check must read type(...).__name__."""
    import gnostr.renderer as r

    with open(r.__file__, encoding="utf-8") as f:
        src = f.read()
    assert "get_default().get_type()" not in src, (
        "resolver check must not call get_type() — PyGObject raises "
        "AttributeError and the except branch silences the warning"
    )
    assert "type(Gio.ProxyResolver.get_default()).__name__" in src

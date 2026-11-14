# src/gnostr/proxy_env.py
"""Media egress proxy env for GStreamer/libsoup3 (spec VID-PROXY-MEDIA).

GStreamer's own network elements (souphttpsrc via libsoup3, playbin3 /
urisourcebin streaming) bypass proxy_opener: they build their own sockets in
C. Verified facts behind this module:

- libsoup3's SoupSession defaults its ``proxy-resolver`` to
  ``g_proxy_resolver_get_default()`` — i.e. glib-networking's resolver.
- The runtime ships no *environment* resolver, so the Flatpak vendors and
  builds glib-networking's ``environment`` module (``flatpak/envmod/`` →
  ``/app/lib/gio/modules/libgioenvironmentproxy.so``). It is forced with
  ``GIO_USE_PROXY_RESOLVER=environment`` (the registered extension name —
  NOT ``env``) and reads ``http_proxy`` / ``https_proxy`` / ``ftp_proxy`` /
  ``no_proxy`` into a GSimpleProxyResolver. It does NOT read ``all_proxy``
  (audited glib-networking 2.80.1 proxy/environment/genvironmentproxyresolver.c)
  — ``http_proxy`` is its documented catch-all default for every protocol.
- GSimpleProxyResolver understands the ``socks5://`` scheme and GSocketClient
  performs the SOCKS5 handshake in GLib itself, so a plain
  ``http_proxy=socks5://host:port`` routes every libsoup connection through
  the SOCKS endpoint. ``socks5h://`` is NOT a recognized scheme — remote-DNS
  semantics come from the socks5 command itself (the hostname is sent to the
  proxy verbatim), which is exactly tor's requirement for `.onion` media.

The env is (re-)applied at every media pipeline build, not at process start:
libsoup reads the resolver per SoupSession and glib caches the default
resolver only by WEAKREF (gio/giomodule.c ``_g_io_module_get_default``), so a
fresh pipeline after the old one is torn down re-reads this env — a Settings
toggle takes effect on the next video without any relaunch. Proxy disabled ⇒
the vars are cleared ⇒ direct egress, zero behavior change (spec §4).
"""

import os

from . import proxy_settings

# env var names glib-networking's env resolver reads (lowercase variants;
# it checks both cases but writes both for belt-and-braces against
# third-party plugins that only look at one).
_ENV_VARS = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")
_RESOLVER_VAR = "GIO_USE_PROXY_RESOLVER"


def socks_env_url(settings=None):
    """SOCKS URL for the env resolver, or None when the proxy is disabled.

    `settings` is an optional plain dict of the proxy-* keys (tests); None
    reads GSettings through proxy_settings.proxy_get with its hard fallback.
    """
    if settings is None:
        values = {
            key: proxy_settings.proxy_get(key)
            for key in (
                "proxy-enabled",
                "proxy-host",
                "proxy-port",
                "proxy-remote-dns",
            )
        }
    else:
        values = dict(
            {
                "proxy-enabled": proxy_settings.DEFAULT_PROXY_ENABLED,
                "proxy-host": proxy_settings.DEFAULT_PROXY_HOST,
                "proxy-port": proxy_settings.DEFAULT_PROXY_PORT,
                "proxy-remote-dns": proxy_settings.DEFAULT_PROXY_REMOTE_DNS,
            }
        )
        values.update(settings)
    if not values["proxy-enabled"]:
        return None
    host = str(values["proxy-host"])
    port = int(values["proxy-port"])
    # socks5h is a curl-ism; GSimpleProxyResolver speaks socks5 and always
    # hands the hostname to the proxy (remote DNS) — the tor requirement.
    # The distinction is kept only for consumers that DO understand it
    # (yt-dlp/curl), see socks_dl_url().
    return f"socks5://{host}:{port}"


def socks_dl_url(settings=None):
    """SOCKS URL for curl-ecosystem consumers (yt-dlp ``--proxy``).

    yt-dlp/curl distinguish socks5 (local DNS) from socks5h (remote DNS);
    with proxy-remote-dns on (the default) we want socks5h so `.onion`
    hostnames never touch a local resolver.
    """
    url = socks_env_url(settings)
    if url is None:
        return None
    remote_dns = (
        proxy_settings.proxy_get("proxy-remote-dns")
        if settings is None
        else settings.get("proxy-remote-dns", proxy_settings.DEFAULT_PROXY_REMOTE_DNS)
    )
    return url.replace("socks5://", "socks5h://", 1) if remote_dns else url


def apply_proxy_env(settings=None):
    """Set (or clear) the proxy env for GStreamer/libsoup media egress.

    Returns the URL that was applied, or None when cleared (proxy disabled).
    Safe to call repeatedly — idempotent per current GSettings state.
    """
    url = socks_env_url(settings)
    if url is None:
        clear_proxy_env()
        return None
    os.environ[_RESOLVER_VAR] = "environment"
    for var in _ENV_VARS:
        os.environ[var] = url
    return url


def clear_proxy_env():
    """Remove every var this module may have set (proxy OFF path)."""
    for var in _ENV_VARS + (_RESOLVER_VAR,):
        os.environ.pop(var, None)

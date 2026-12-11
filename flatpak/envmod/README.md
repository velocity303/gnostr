# Vendored: glib-networking environment proxy resolver

Source: glib-networking 2.80.1, `proxy/environment/` (upstream GNOME/gitlab,
`https://gitlab.gnome.org/GNOME/glib-networking`). Files copied verbatim:
`environmentproxy-module.c`, `genvironmentproxyresolver.c`,
`genvironmentproxyresolver.h`. License: LGPL-2.1-or-later (`LICENSE`).
`config.h` / `visibility.h` are minimal shims replacing glib-networking's
meson-generated headers (GETTEXT_PACKAGE, LOCALE_DIR, export macro).

## Why this exists

The GNOME flatpak runtime ships glib-networking's `libproxy` and `gnome`
proxy-resolver modules but NOT the `environment` module, and glib ≥ 2.80
defaults `g_proxy_resolver_get_default()` to the built-in `portal` resolver.
libsoup3 (and therefore GStreamer's souphttpsrc / playbin3 streaming) reads
its proxy from that resolver, so `http_proxy=socks5://…` had no effect on
media egress. Building this module into the app and setting
`GIO_USE_PROXY_RESOLVER=environment` (done in-process by
`src/gnostr/proxy_env.py` when the Tor toggle is on) makes libsoup honor
`http_proxy`/`https_proxy`/`no_proxy` via a GSimpleProxyResolver.

## Build/install rules (hard-won)

- The output file MUST be named `libgioenvironmentproxy.so` and installed to
  `/app/lib/gio/modules/` (the runtime's compiled-in GIO module dir).
  glib's module scanner only loads files matching `lib*.so`
  (`is_valid_module_name` in gio/giomodule.c); a file named
  `gioenvironmentproxy.so` is silently skipped. The entry symbol stays
  `g_io_environmentproxy_load` (glib strips both `lib` and `gio` prefixes
  when deriving the symbol name).
- The extension registers under the name `environment` — the env var value
  is `GIO_USE_PROXY_RESOLVER=environment`, not `env`.
- The resolver reads the proxy env vars at construction; glib caches the
  default resolver in a WEAKREF, so it is re-created (and re-reads the env)
  whenever the previous pipeline's SoupSessions are gone. That is what makes
  the Settings toggle take effect on the next video without a relaunch.
- `socks5h://` is NOT a valid scheme for GSimpleProxyResolver/GSocketClient
  (lookup succeeds but the connect fails); plain `socks5://` already sends
  the hostname to the proxy (remote DNS), which is what Tor needs.

The manifest module `glib-env-proxy-resolver` in
`../tech.livingonlinux.gnostr.json` builds this directory with one gcc
command; leak-test procedure: `docs/tor-setup.md` §6.

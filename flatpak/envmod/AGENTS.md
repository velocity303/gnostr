# DOX — flatpak/envmod/

## Purpose
Vendored glib-networking `environment` GIO proxy-resolver module, built into
the Flatpak so libsoup3/GStreamer media egress honors `http_proxy`
(`socks5://`) when the in-app Tor toggle is on. See `README.md` for
provenance and the hard-won build rules (lib*.so filename, `environment`
extension name, weakref re-creation semantics, no `socks5h`).

## Ownership
- `*.c` / `*.h` — upstream glib-networking 2.80.1 sources + shims; do not
  edit logic here — upstream drift or app-side needs go through the manifest
  build command or `src/gnostr/proxy_env.py`
- `LICENSE` — LGPL-2.1 (upstream copy; keep)
- Built by manifest module `glib-env-proxy-resolver` →
  `/app/lib/gio/modules/libgioenvironmentproxy.so`

## Local Contracts
- Consumer contract lives in `src/gnostr/proxy_env.py` (sets
  `GIO_USE_PROXY_RESOLVER=environment` + `http_proxy`/`https_proxy` before
  each pipeline build; clears when the toggle is off)
- Verified end-to-end with the `ss` leak matrix in `docs/tor-setup.md` §6

## Verification
- Rebuild: `flatpak-builder --repo=repo build-dir tech.livingonlinux.gnostr.json`
  then check `build-dir/files/app/lib/gio/modules/libgioenvironmentproxy.so`
  exists
- Inside the sandbox: `flatpak run --command=python3 tech.livingonlinux.gnostr
  -c 'import gi; from gi.repository import Gio; Gio.ProxyResolver.get_default()'`
  with `--env=GIO_USE_PROXY_RESOLVER=environment --env=http_proxy=socks5://127.0.0.1:9050`
  must pick `GEnvironmentProxyResolver`

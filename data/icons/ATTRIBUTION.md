# Icon attribution

Gnostr ships its icons in `data/icons/hicolor/` (installed by
`data/icons/meson.build` into the system hicolor theme).

All artwork is **original** to this project (no vendored third-party icon
sets), licensed MIT with the repository (see `LICENSE`).

| File | Role |
|---|---|
| `scalable/apps/tech.livingonlinux.gnostr.svg` | Brand app icon — ostrich, source of record. PNG exports (128/512) are generated from it at build time by `rsvg-convert` (see `data/icons/meson.build`); replace the SVG and everything regenerates. |
| `symbolic/apps/tech.livingonlinux.gnostr-symbolic.svg` | Symbolic app icon — 16px monochrome silhouette mirroring the brand ostrich shape. Rewritten 2026-12 (GNOSTR-ICON pass): the previous file was a copy of the full-color app icon, which GTK cannot recolor. |
| `symbolic/apps/gnostr-goal-symbolic.svg` | Sidebar "Goals" nav glyph (NIP-75 funding goals). Added 2026-12 — replaces `money-symbolic`, which does not exist in the GNOME runtime (icon-pass lesson from FireFinance). |
| `symbolic/apps/gnostr-zap-symbolic.svg` | Zap (LN payment) fallback glyph. Added 2026-12 — replaces the `battery-level`/`emblem-money` fallback pair, both absent from the GNOME runtime. |
| `symbolic/apps/gnostr-globe-symbolic.svg` | Sidebar "Global Feed" nav glyph (world/earth). Added 2026-12 (GNOSTR-RELAYSTATUS) — the feed moved off `network-server` (which now marks the relay-status indicator); no globe/earth glyph exists in the GNOME 50 runtime, so it ships app-local like the goal/zap glyphs. |

Symbolic contract (enforced by `tests/test_icons.py`): 16×16 canvas, root
fill `#2e3436` — the Adwaita symbolic base color GTK's recoloring matches,
so the icons adapt to light **and** dark themes.

`hicolor/index.theme` in this tree is a test-harness fixture for
pre-install IconTheme lookups only; it is deliberately not installed (the
distro owns the system hicolor index).

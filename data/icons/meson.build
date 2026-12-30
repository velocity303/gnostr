# SPDX-License-Identifier: MIT
# Copyright 2026 James E. Jones <jamesjones@librem.one>

application_id = 'tech.livingonlinux.gnostr'

# The brand SVGs are the source of record; every other icon artifact is
# derived from them at build time. scripts/icon_swap_proof.sh demonstrates in
# CI that replacing the SVGs with any valid placeholders regenerates the whole
# tree with zero code changes.
scalable_dir = 'hicolor' / 'scalable' / 'apps'
app_icon_svg = scalable_dir / (application_id + '.svg')
install_data(
  app_icon_svg,
  install_dir: get_option('datadir') / 'icons' / scalable_dir,
)

# Symbolic icons: the app icon plus the app-local nav glyphs referenced in
# src (sidebar Goals row, zap fallback). App-local names are deliberate —
# stock symbolic names drift/disappear between releases (FireFinance
# icon-pass lesson; tests/test_icons.py + tests/runtime-icons-51.txt freeze
# which names are allowed).
symbolic_dir = 'hicolor' / 'symbolic' / 'apps'
install_data(
  symbolic_dir / (application_id + '-symbolic.svg'),
  symbolic_dir / 'gnostr-goal-symbolic.svg',
  symbolic_dir / 'gnostr-zap-symbolic.svg',
  symbolic_dir / 'gnostr-globe-symbolic.svg',
  install_dir: get_option('datadir') / 'icons' / symbolic_dir,
)

# PNG exports of the app icon (128/512) generated from the SVG
# (Fire-family icon-pipeline parity, fit-7). rsvg-convert ships with the
# GNOME flatpak SDK and is apt-installed in CI; when it is absent the export
# is skipped — the SVG remains the source of record either way.
#
# Export mechanics: custom_targets build the PNGs into the build tree
# (data/icons/), and install-icon-pngs.sh copies them into
# hicolor/<px>x<px>/apps/<app-id>.png at install time. install_data() cannot
# take a CustomTarget as input (meson 1.12 rejects it, and custom_target
# cannot rename its installed output), so the install script mirrors the
# family-proven scripts/prune_pycache.sh pattern from firechef: meson/CI
# staging passes DESTDIR as $1; flatpak-builder runs install scripts with no
# args and exports $FLATPAK_DEST instead.
rsvg_convert = find_program('rsvg-convert', required: false)
if rsvg_convert.found()
  foreach px : [128, 512]
    custom_target(
      'app-icon-@0@px'.format(px),
      input: app_icon_svg,
      output: 'gnostr-appicon-@0@.png'.format(px),
      command: [
        rsvg_convert,
        '-w', px.to_string(),
        '-h', px.to_string(),
        '-o', '@OUTPUT@',
        '@INPUT@',
      ],
      build_by_default: true,
    )
  endforeach
  meson.add_install_script('install-icon-pngs.sh')
endif

# NOTE: hicolor/index.theme in this tree is a test-harness fixture for
# pre-install IconTheme lookups only; it is deliberately NOT installed (the
# distro owns the system hicolor index). Desktop/schema validation tests
# live in ../meson.build.

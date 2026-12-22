subdir('icons')

# Desktop File
desktop_file = i18n.merge_file(
  input: 'tech.livingonlinux.gnostr.desktop',
  output: 'tech.livingonlinux.gnostr.desktop',
  type: 'desktop',
  po_dir: '../po',
  install: true,
  install_dir: datadir / 'applications'
)

# Hard CI gate (GNOSTR-ICON pass, fit-7/ff-17 parity): the staged desktop
# entry must pass desktop-file-validate. On hosts without the tool the test
# is absent; CI installs desktop-file-utils so the gate is live in CI.
desktop_utils = find_program('desktop-file-validate', required: false)
if desktop_utils.found()
  test('Validate desktop file', desktop_utils, args: [desktop_file])
endif

# AppData / Metainfo
appdata_file = i18n.merge_file(
  input: 'tech.livingonlinux.gnostr.metainfo.xml',
  output: 'tech.livingonlinux.gnostr.metainfo.xml',
  po_dir: '../po',
  install: true,
  install_dir: datadir / 'metainfo'
)

appstreamcli = find_program('appstreamcli', required: false, disabler: true)
test('Validate appstream file', appstreamcli,
     args: ['validate', '--no-net', '--explain', appdata_file])

# GSettings Schema
install_data('tech.livingonlinux.gnostr.gschema.xml',
  install_dir: datadir / 'glib-2.0/schemas'
)
# Compile schemas locally for testing (optional but good practice)
gnome.compile_schemas(
  depend_files: 'tech.livingonlinux.gnostr.gschema.xml'
)

# Schema round-trip validation (ff-17 parity): --strict --dry-run over the
# source dir catches bad keys/paths before install.
compile_schemas = find_program('glib-compile-schemas', required: false, disabler: true)
test('Validate schema file', compile_schemas,
     args: ['--strict', '--dry-run', meson.current_source_dir()])

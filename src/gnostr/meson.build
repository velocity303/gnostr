# The launcher (src/gnostr) adds pkgdatadir/gnostr to sys.path at runtime

pkg_name = 'gnostr'

install_data(
  [
    # Core modules
    '__init__.py',
    'main.py',
    'client.py',
    'database.py',
    'feed_classify.py',
    'dialogs.py',
    'markup.py',
    'uploader.py',
    'nip96.py',
    'proxy_settings.py',
    'proxy_opener.py',
    'media_resolver.py',
    'video_probe.py',
    'video_policy.py',
    'yt_cookies.py',
    'debug_resize.py',
    'proxy_env.py',
    'key_manager.py',
    'nip49.py',
    'nostr_utils.py',
    'verify.py',
    'vocab.py',
    'event_explain.py',
    # NIPW1126-P1: relay capability sentinel + NIP-51 pure planner (gi-free)
    'nip51.py',
    # GNOSTR-CWFILTER: content-warning detection helpers (gi-free)
    'nip36.py',
    'relay_sentinel.py',
    'relay_quiet.py',
    'auth42.py',
    'relay_entries.py',
    # RELAY-AUTOSYNC: pure two-way drift merge rule (gi-free)
    'relay_autosync.py',
    'outbox.py',
    'groups.py',
    'longform.py',
    'goals.py',
    # spam-rungs-v1 (NIPW-1210-P3): shield text normalizer (gi-free)
    'textnorm.py',
    # search-ux-v1 P1 (GNOSTR-SEARCH2): classifier + quality core (gi-free)
    'search_core.py',
    'profile_nips.py',
    'trust_shield.py',
    'reputation.py',
    'trust_settings.py',
    'shield_sync.py',
    # keyword-filter-v1 §6: bundled preset loader + local enable/disable
    'keyword_presets.py',
    # NIPW-2026-12-03 P1: Community Shield settings (gi-free read/write)
    'shield_settings.py',
    'renderer.py',
    'connection_status.py',
    'window.py',
    'nip44.py',
    'libcrypto.py',
    'nip06.py',
    'key_health.py',
    'appdata.py',
    'packs.py',
    'failure_copy.py',
    # t_9776bfb7: toast title clamp (gi-free)
    'toast_text.py',
    # GNOSTR-AGT (gn-15): agent-facing CLI (gi-free until _open_session)
    'cli.py',
    'bip39_wordlist_english.txt',
  ],
  install_dir: pkgdatadir / pkg_name
)

# Install sub-packages (directories)
subdir('util')
subdir('gateway')
subdir('service')
subdir('signer')
subdir('ui')
subdir('wallet')
subdir('zaps')

# Compile and install the GResource bundle (GTK UI files)
gnome.compile_resources(
  pkg_name,
  'gnostr.gresource.xml',
  gresource_bundle: true,
  install: true,
  install_dir: pkgdatadir,
)

# Configure and install the application launcher script
conf = configuration_data()
conf.set('PYTHON', python_installation.full_path())
conf.set('VERSION', meson.project_version())
conf.set('pkgdatadir', pkgdatadir)
conf.set('localedir', datadir / 'locale')

configure_file(
  input: 'gnostr.in',
  output: 'gnostr',
  configuration: conf,
  install_dir: get_option('bindir'),
  install_mode: 'rwxr-xr-x'
)

# GNOSTR-AGT (gn-15): agent-facing CLI launcher (docs/agent-contract.md).
# Headless, non-TTY safe; never loads GResource/GTK — see gnostr-cli.in.
configure_file(
  input: 'gnostr-cli.in',
  output: 'gnostr-cli',
  configuration: conf,
  install_dir: get_option('bindir'),
  install_mode: 'rwxr-xr-x'
)

# gnostr - Flatpak application build configuration
#
# This meson.build configures the project for GNOME-style Flatpak builds.
# Python source files are installed to pkgdatadir/gnostr so the launcher
# script can import them at runtime using sys.path manipulation.
project(
  'gnostr',
  [],
  version: '0.3.0',
  meson_version: '>= 1.4.0',
  default_options: [
    'buildtype=debugoptimized',
    'warning_level=2'
  ]
)
gnome = import('gnome')
i18n = import('i18n')
datadir = get_option('datadir')
pkgdatadir = get_option('prefix') / datadir
# Python installation for use by src/gnostr.in launcher
py_mod = import('python')
python_installation = py_mod.find_installation('python3')

# Sub-projects (order matters: po→data→src)
subdir('po')
subdir('data')
subdir('src')

# Tor setup guide (tor-v1-docs): installed beside the app modules;
# dialogs.py opens <pkgdatadir>/gnostr/docs/tor-setup.md at runtime.
# Must live here — meson's sandbox forbids install_data('../..') from src/.
install_data('docs/tor-setup.md', install_dir: pkgdatadir / 'gnostr' / 'docs')
# GNOSTR-AGT (gn-15): the agent contract ships beside the CLI it documents.
install_data('docs/agent-contract.md', install_dir: pkgdatadir / 'gnostr' / 'docs')
# Keyword Filter v1 (spec keyword-filter-v1 §6.1): curated preset wordlists +
# manifest, read at runtime (wizard/shield integration). fp-allowlist.json is
# curator/CI review data and is deliberately NOT installed.
install_data('data/wordlists/presets.json',
             'data/wordlists/sexual-content-v1.json',
             'data/wordlists/slurs-v1.json',
             install_dir: pkgdatadir / 'gnostr' / 'wordlists')

# Run unit tests via pytest (per-file targets for Builder granularity)
pytest_prog = find_program('pytest', required: false)
if pytest_prog.found()
  test_env = {
    'PYTHONPATH': meson.project_source_root(),
  }
  test('test_gateway', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_gateway.py'], env: test_env, timeout: 120)
  test('test_profile_service', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_profile_service.py'], env: test_env, timeout: 120)
  test('test_profile_metadata', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_profile_metadata_service.py'], env: test_env, timeout: 120)
  test('test_resource_management', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_resource_management.py'], env: test_env, timeout: 120)
  test('test_following', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_following.py'], env: test_env, timeout: 120)
  test('test_nip_builders', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_nip_builders.py'], env: test_env, timeout: 120)
  test('test_publish_ack', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_publish_ack.py'], env: test_env, timeout: 120)
  test('test_feed_pagination', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_feed_pagination.py'], env: test_env, timeout: 120)
  test('test_feed_model', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_feed_model.py'], env: test_env, timeout: 120)
  test('test_infinite_scroll', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_infinite_scroll.py'], env: test_env, timeout: 120)
  test('test_backfill_phase2', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_backfill_phase2.py'], env: test_env, timeout: 120)
  test('test_scroll_gate', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_scroll_gate.py'], env: test_env, timeout: 120)
  test('test_scroll_gate_wiring', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_scroll_gate_wiring.py'], env: test_env, timeout: 120)
  test('test_main_init_order', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_main_init_order.py'], env: test_env, timeout: 120)
  test('test_startup_keyring_async', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_startup_keyring_async.py'], env: test_env, timeout: 120)
  test('test_video_probe', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_video_probe.py'], env: test_env, timeout: 120)
  test('test_video_stage', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_video_stage.py'], env: test_env, timeout: 120)
  # VID-S2 Tier-1: fullscreen toggle / idle inhibit / Escape+back interlock
  # wiring, headless (mocked gi, ast-extracted handlers, real renderer logic).
  test('test_video_fullscreen', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_video_fullscreen.py'], env: test_env, timeout: 120)
  test('test_media_resolver', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_media_resolver.py'], env: test_env, timeout: 120)
  test('test_video_nv12_tier', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_video_nv12_tier.py'], env: test_env, timeout: 120)
  test('test_dmabuf_renderer_env', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_dmabuf_renderer_env.py'], env: test_env, timeout: 120)
  test('test_settings_no_sync_secrets', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_settings_no_sync_secrets.py'], env: test_env, timeout: 120)
  test('test_zap_flood_pipeline', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_zap_flood_pipeline.py'], env: test_env, timeout: 120)
  test('test_markup', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_markup.py'], env: test_env, timeout: 120)
  # nipw1126-p1 client-side sentinel seams (chunk guard, gates, republish).
  test('test_nipw1126_p1_client_seams', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_nipw1126_p1_client_seams.py'], env: test_env, timeout: 120)
  # nipw1126-p1 fixback: groups_page NIP-11 fetch routes through proxy_opener.
  test('test_nipw1126_p1_groups_page_opener', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_nipw1126_p1_groups_page_opener.py'], env: test_env, timeout: 120)
  test('test_feed_collapse', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_feed_collapse.py'], env: test_env, timeout: 120)
  test('test_trust_shield', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_trust_shield.py'], env: test_env, timeout: 120)
  test('test_community_shield', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_community_shield.py'], env: test_env, timeout: 120)
  # KWV1-PRESETS (keyword-filter-v1 §6.1/§10): preset data integrity (V7),
  # §3.4 curation policy, FP probe over shipped presets, mute-wizard-seen key.
  test('test_keyword_presets', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_keyword_presets.py'], env: test_env, timeout: 120)
  test('test_mute_carrier_bridge', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_mute_carrier_bridge.py'], env: test_env, timeout: 120)
  test('test_uploader', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_uploader.py'], env: test_env, timeout: 120)
  # VID-1: mobile video buffering — prefill props, threshold-gated play,
  # BUFFERING UX transitions + mid-playback pause-and-resume (mocked bus).
  test('test_video_buffering', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_video_buffering.py'], env: test_env, timeout: 120)
  test('test_video_decode_overlay', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_video_decode_overlay.py'], env: test_env, timeout: 120)
  test('test_video_viewport_pause', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_video_viewport_pause.py'], env: test_env, timeout: 120)
  test('test_video_perf_cap', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_video_perf_cap.py'], env: test_env, timeout: 120)
  test('test_dm_relay_targeting', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_dm_relay_targeting.py'], env: test_env, timeout: 120)
  test('test_dm_protocol_hardening', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_dm_protocol_hardening.py'], env: test_env, timeout: 120)
  test('test_dm_recipient_view', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_dm_recipient_view.py'], env: test_env, timeout: 120)
  test('test_dm_gtk422_api', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_dm_gtk422_api.py'], env: test_env, timeout: 120)
  test('test_relay_log_wrap', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_relay_log_wrap.py'], env: test_env, timeout: 120)
  # HYGIENE t_1c40a299: NIP-01 sub_id <64-char clamp (REQ/CLOSE parity).
  test('test_subid_nip01', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_subid_nip01.py'], env: test_env, timeout: 120)
  # NIPW1126-P1 (spec nipw1126-p1-final-v1): 19 vector groups + byte-exact
  # fixtures run against the shipped relay_sentinel / nip51 / house verifier.
  test('test_nipw1126_p1_vectors', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_nipw1126_p1_vectors.py'], env: test_env, timeout: 300)
  # RELSET-2 (spec relays-and-settings-v1 §A): relay_entries pure data model
  # + client wiring (legacy migration, role routing, NIP-65 10002 markers,
  # parking, reorder persistence, import merge, activity-log role tags).
  test('test_relay_entries', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_relay_entries.py'], env: test_env, timeout: 120)
  # BADGES (spec badges-ux-v1): NIP-58 fetch dedupe, chip ladder, dialogs.
  test('test_badges', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_badges.py'], env: test_env, timeout: 120)
  test('test_relay_roles_client', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_relay_roles_client.py'], env: test_env, timeout: 120)
  test('test_outbox', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_outbox.py'], env: test_env, timeout: 120)
  # THREAD-TRUNC regression lives in test_feed_collapse (util.collapse is
  # the single token-safe truncation helper for hero + feed).
  test('test_tor_docs', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_tor_docs.py'], env: test_env, timeout: 120)
  test('test_clipboard_api', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_clipboard_api.py'], env: test_env, timeout: 120)
  # Startup feed-freshness (spec Phase B): bounded freshness REQ window,
  # EOSE auto-close registration, pill routing during the hold, and the
  # FeedModel freshness-merge/echo-back dedup regression.
  test('test_feed_freshness', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_feed_freshness.py'], env: test_env, timeout: 120)
  # Relay usage economy (issue #26): REQ token bucket, queue dedup, CLOSED
  # handling, reconnect backoff, live-sub replay, idle parking.
  test('test_relay_usage_economy', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_relay_usage_economy.py'], env: test_env, timeout: 120)
  # tor-v1-status (spec gnostr-tor-onion-support-v1): host_is_onion vectors,
  # SOCKS5 greeting probe (mock server + sent-bytes capture), skip gate,
  # state transitions, toast dedup, sidebar icon contract.
  test('test_tor_state', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_tor_state.py'], env: test_env, timeout: 120)
  # Tor/.onion relay WS (tor-v1-ws): socks_proxy_kwargs contract, websocket-client
  # socks5h proxy_info, host-based .onion check, ws:// scheme policy hard-fail.
  test('test_tor_ws_proxy', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_tor_ws_proxy.py'], env: test_env, timeout: 120)
  # Media egress env resolver (VID-PROXY-MEDIA): socks5 env contract,
  # socks5h curl dialect for yt-dlp, apply-before-parse_launch ordering.
  test('test_media_proxy_env', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_media_proxy_env.py'], env: test_env, timeout: 120)
  # tor-v1-tests (spec §6): V1 onion v3 derivation fixture + validator,
  # V2 mock-SOCKS remote-DNS CONNECT capture, V3 python-socks-absent guard.
  test('test_tor_v1_vectors', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_tor_v1_vectors.py'], env: test_env, timeout: 120)
  # tor-v1-tests V4 (spec §6): docker-compose onion e2e (tor + strfry).
  # Self-skips without GNOSTR_TOR_E2E=1 / a docker daemon — nightly opt-in.
  test('test_tor_e2e_compose', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_tor_e2e_compose.py'], env: test_env, timeout: 600)
  # GNOSTR-CONV (CONV-1): rename-migration tool verified against fabricated
  # old-layout fixtures (dconf dump parse/write plan, data-dir moves + split-db
  # merge, idempotence, schema-mismatch refusal), stdlib-only Tier-1.
  test('test_gnconv_rename', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_gnconv_rename.py'], env: test_env, timeout: 120)
  endif

# Real-GTK feed harness (tier 2): exercises ui.feed_view.FeedView against a
# real Gtk.ScrolledWindow + real FeedModel + real Database. Needs a display
# (xvfb-run) and real GTK4/Adw (the Flatpak SDK python3 in Builder). The
# script self-skips with exit code 77 (meson "skip") when either is
# unavailable, so it is safe to register unconditionally; only registered
# when both programs exist so a build without them stays quiet.
xvfb_run = find_program('xvfb-run', required: false)
gtk_python = find_program('python3', required: false)
if xvfb_run.found() and gtk_python.found()
  test('test_feed_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_feed_gtk_real.py'],
    timeout: 120)
  # Real-GTK EMPTYFEED harness (t_7d656db9): zero-follow discovery swap —
  # FeedView swap-slot mechanics + the manual matrix (new acct / one follow
  # / unfollow-all / navigate-away / re-entry) on real widgets, with
  # root-window evidence shots (EMPTYFEED_SHOTS). 768-tall screen so the
  # 360x720 phone-shaped window is not clamped.
  test('test_emptyfeed_gtk_real', xvfb_run,
    args: ['-a', '-s', '-screen 0 1024x768x24', gtk_python,
           meson.project_source_root() / 'tests/test_emptyfeed_gtk_real.py'],
    timeout: 120)
  # Real-GTK layout-fill harness (FLX1 half-height regression): the
  # main_stack inside the banner root box must allocate the full window.
  test('test_layout_fill_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_layout_fill_gtk_real.py'],
    timeout: 120)
  # Real-GTK clipboard harness (issue #33): ExportKeyDialog.on_copy ->
  # real Gdk clipboard -> read_text_async read-back.
  test('test_clipboard_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_clipboard_gtk_real.py'],
    timeout: 120)
  # Real-GTK badge sheet scroll harness (GNOSTR-BADGESCROLL): a 24-row sheet
  # must fit the monitor, expose scroll range, and reveal its last row on
  # bottom scroll; a 2-row sheet must have zero scroll range (no 0-3
  # badge regression). Prints measurements + evidence PNGs.
  test('test_badge_list_scroll_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_badge_list_scroll_gtk_real.py'],
    timeout: 120)
  # Real-GTK Blossom-wiring harness (NIPW-P1-FIX): real GObject emit of
  # 'blossom-servers-updated' must reach the resolver; double media
  # delivery must leave exactly one child on a real Gtk.Box.
  test('test_blossom_wiring_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_blossom_wiring_gtk_real.py'],
    timeout: 120)
  # Real-GTK reputation harness (GNOSTR-REP): real signed kind-38384/38386
  # events -> real verifier/parser/db rows -> the real ProfileView chip +
  # attribution dialog on real widgets, incl. trust_shield collapse
  # composition (chip drops collapsed sources; none survive -> no chip).
  test('test_reputation_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_reputation_gtk_real.py'],
    timeout: 120)
  # Real-GTK Trust Shield wiring harness (NIPW-P2-FIX): a real
  # notify::active emission on an Adw.SwitchRow built by the real
  # _build_trust_group must reach trust_set (the FLX1 1-arg-lambda bug
  # made the toggle never persist).
  test('test_trust_shield_wiring_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_trust_shield_wiring_gtk_real.py'],
    timeout: 120)
  # Real-GLib main-loop guard (GNOSTR-MAINSTALL): the mute-sets recompute's
  # debounce + worker + idle hand-back must run every DB read off the main
  # thread (FLX1 STALL dumps; the mock harness cannot prove the real seam).
  test('test_mainstall_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_mainstall_gtk_real.py'],
    timeout: 120)
  # Real-GTK group timeline harness (NIPW-P3-FIX): real 'group-event-received'
  # emission on a real GroupDetailPage must append kind-1/7/9 rows (the FLX1
  # get_subtitle_label AttributeError killed every row before the append).
  test('test_group_timeline_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_group_timeline_gtk_real.py'],
    timeout: 120)
  # Real-GTK revisit harness (NIPW-P3-FIX-3 + FIX-4): a pre-populated gateway
  # row must render the group description at construction (no sub_meta wait);
  # EOSE-without-events classifies once as empty/fail-with-Retry, never a
  # re-REQ loop; join OK-ack shows 'requested' until a 39002 confirms;
  # membership (member + pending) survives an app restart and renders before
  # any relay event, across relay-string forms (NIPW-P3-FIX-4).
  test('test_group_revisit_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_group_revisit_gtk_real.py'],
    timeout: 120)
  # Real-GTK long-post collapse harness (issue #81): a >cap post must fold to
  # cap + ellipsis + 'Show more' in the feed timeline, profile timeline and
  # thread hero (profile View posts previously skipped the fold entirely),
  # expand to exactly the full body on toggle, survive rapid toggles, and
  # honor the feed-collapse-chars GSettings cap (0 = no fold). Self-skips 77.
  test('test_longpost_collapse_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_longpost_collapse_gtk_real.py'],
    timeout: 180)
  # Real-GTK content-warning harness (GNOSTR-CWFILTER): a content-warning/
  # spoiler tagged note renders the collapsed stub card (body absent from
  # the tree, 44px Reveal), a real 'clicked' runs the cw_reveal in-place
  # swap (full PostWidget at the same feed position, id pinned session-
  # wide), a spoiler tag with empty text shows the generic NIP-36 label,
  # and the real DB row shape (JSON-string tags) decides collapse.
  # Self-skips 77.
  test('test_cw_filter_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_cw_filter_gtk_real.py'],
    timeout: 120)
  # Real-GTK Communities contract (NIPW-LFUX-3, brief §2.1–§2.4.4): the
  # GroupDetailPage header card (title-2, dim relay/status/flags), verb
  # semantics (Join suggested / Leave destructive / Post suggested), apply-
  # driven posting, recipe IDENTITY between a group activity row and a
  # longform comment row, and the GroupsPage list idiom + navigation —
  # all on real widgets driven by real signals.
  test('test_groups_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_groups_gtk_real.py'],
    timeout: 120)
  # Real-GTK recipient-picker smoke (Phase A2): construct + filter +
  # paste-pin + activate against real Gtk/Adw.
  test('test_dm_recipient_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_dm_recipient_gtk_real.py'],
    timeout: 120)
  # Real-GTK DM back-affordance harness (DM-2): exactly one visible back
  # control per DM navigation state on a real Adw.NavigationView.
  test('test_dm_thread_back_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_dm_thread_back_gtk_real.py'],
    timeout: 120)
  # Real-GTK compose-box harness (rich editor phase 1): marker wrap/unwrap,
  # selection sensitivity, link insert against a real Gtk.TextBuffer.
  test('test_compose_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_compose_gtk_real.py'],
    timeout: 120)
  # Real-GTK DM composer harness (rich editor phase 2): DMThreadView builds
  # with RichComposeBox(compact), Send enable/disable + publish_dm(extra_tags).
  test('test_dm_composer_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_dm_composer_gtk_real.py'],
    timeout: 120)
  # Real-GTK settings harness (RELSET-3): 4-page RelayPreferencesWindow at
  # 360px with no h-overflow, role toggle/reorder/remove wiring, AC6 page.
  test('test_relay_settings_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_relay_settings_gtk_real.py'],
    timeout: 120)
  # Real-GTK article reader harness (NIPW1123-P1-C1): fixture 30023 renders
  # all fields in a real reader tree; scroll (ScrolledWindow+Clamp) and
  # NavigationPage docking verified; cover https-only on real widgets;
  # comments offline-first paint + merged dedup.
  test('test_longform_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_longform_gtk_real.py'],
    timeout: 120)
  # Real-GTK article width harness (AW-BLOCKS): the reader built from a
  # fixture 30023 carrying EVERY overflow vector (120-char URL, 200-char
  # code-fence line, ASCII table, <img width=800>, nested quotes, base64
  # blob) must audit ZERO min-width offenders at phone and desktop limits.
  test('test_article_width_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_article_width_gtk_real.py'],
    timeout: 120)
  # Real-GTK RTL direction harness (MOBILE-ART-P1, mobile-articles-v1 §2.4):
  # Arabic reader content box get_direction()==RTL + title/byline follow it,
  # Latin resolves LTR, code labels pinned LTR in both documents, card rows
  # match the reader.
  test('test_article_rtl_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_article_rtl_gtk_real.py'],
    timeout: 120)
  # Real-GTK nlog blog-card harness (NLOG-BLOGPOST): pending raw-text state +
  # d-tag fetch, local-hit rich card with reader handoff on real click, and
  # the arrival-swap contract (raw text drained, card appended).
  test('test_nlogpost_card_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_nlogpost_card_gtk_real.py'],
    timeout: 120)
  # Real-GTK mute UX harness (mute-ux-v1): profile pill states + Undo toast
  # restore + muted-list manager rows/empty-state + Unmute-all confirm dialog.
  test('test_mute_ux_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_mute_ux_gtk_real.py'],
    timeout: 120)
  # Real-GTK thread long-press copy harness (fix/thread-copy-longpress): the
  # thread hero must carry the long-press gesture and copy the FULL post to
  # the real clipboard (pre-fix the hero had no gesture at all).
  test('test_thread_copy_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_thread_copy_gtk_real.py'],
    timeout: 120)
  # Real-Gst videorate abort harness (VID-VIDEORATE-ABORT): child processes
  # run the capped CPU chain against framerate-less sources — the unguarded
  # control reproduces the g_abort (SIGABRT), the guarded one drains cleanly.
  # Aborts happen in subprocesses only; the harness self-skips (77) without gi.
  test('test_videorate_framerateless_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_videorate_framerateless_gtk_real.py'],
    timeout: 120)
  # Real-GTK/Gst VID-S2 Tier-2 harness: reparent-safety across the VideoStage
  # enter/exit with a real videotestsrc -> gtk4paintablesink pipeline (PLAYING
  # + position advance across reparent, sweep/evict pinning, position timer on
  # stage, Escape/Alt+Left interlock, fullscreen calls). Self-skips (77) without
  # a display or videotestsrc/gtk4paintablesink. The authoritative //51-runtime
  # run is the dedicated flatpak step in .gitea/workflows/ci.yaml.
  test('test_video_fullscreen_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_video_fullscreen_gtk_real.py'],
    timeout: 180)
  # Real-GTK NAV-BACKBUTTON harness: ui/nav.make_nav_page guarantees one
  # automatic back per pushed page (wrap / embedded toolbar / bare toolbar)
  # and pop_to_root lands the sidebar feed switch back on the feed root.
  test('test_nav_back_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_nav_back_gtk_real.py'],
    timeout: 120)
  # Real-GTK DB-SEEDED-METRICS harness: a real PostWidget over a real
  # Database renders stored kind-6/7/1 tallies on its footer labels at
  # construction (before any thread open); unlike nets to zero; clean
  # post keeps 0 labels.
  test('test_db_seeded_metrics_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_db_seeded_metrics_gtk_real.py'],
    timeout: 120)
  # Real-GTK NIP-30 palette harness: a real PostWidget's like-button
  # long-press opens the real emoji popover; a real button 'clicked' emits
  # publish_reaction(content=emoji, emj=':fire:'), pops down, toasts, and
  # never touches the heart counter; the tap path still sends plain '+'.
  test('test_nip30_palette_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_nip30_palette_gtk_real.py'],
    timeout: 120)
  # Real-GTK GNOSTR-EVI harness: the Explain-this-event dialog renders the
  # verdict, vocab kind, signer, Details drawer and raw JSON for a good and
  # a tampered event under real GTK.
  test('test_event_explain_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_event_explain_gtk_real.py'],
    timeout: 120)
  # GNOSTR-BOLT11 real-GTK harness: real InvoiceCard/InvoiceConfirmDialog/
  # InvoiceQRDialog objects; proves confirm-before-pay ordering, dismiss==
  # cancel, and exactly-one dispatch with the invoice amount (fake backend).
  test('test_invoice_card_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_invoice_card_gtk_real.py'],
    timeout: 120)
  # Real-GTK WW-FYP-1 harness: wizard W1 boxed Go row (real Adw.ActionRow
  # in a real Gtk.ListBox) click-routes to show_find_people with the
  # wizard already closed; FindPeopleView first-boot auto-fetch fires
  # fetch_interest_packs exactly once on zero follows/zero applied packs.
  test('test_ww_fyp1_gtk_real', xvfb_run,
    args: ['-a', gtk_python, meson.project_source_root() / 'tests/test_ww_fyp1_gtk_real.py'],
    timeout: 120)
  # Real-GTK IMGZOOM harness: the fullscreen ImageViewStage opens on a real
  # tap, pinch-zooms about the focal point, clamps pan to the image edges,
  # pages a multi-image gallery on horizontal swipe, and closes on tap/Esc.
  test('test_image_viewer_gtk_real', xvfb_run,
    args: ['-a', '-s', '-screen 0 540x1170x24', gtk_python, meson.project_source_root() / 'tests/test_image_viewer_gtk_real.py'],
    timeout: 120)
endif
  test('test_vocab_layer', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_vocab_layer.py'], env: test_env, timeout: 120)
  test('test_event_explain', pytest_prog, args: ['--verbose', meson.project_source_root() / 'tests/test_event_explain.py'], env: test_env, timeout: 120)

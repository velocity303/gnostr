# DOX — tests/

## Purpose
Test suite for gnostr — pytest-based with xvfb for GTK rendering. Covers service logic, gateway connections, cache management, and codec support.

## Ownership
- `conftest.py` — test fixtures: mock GTK modules, mock client, mock database, xvfb setup
- `test_gateway.py` — gateway connection and event parsing tests
- `test_profile_service.py` — profile service tests
- `test_profile_metadata_service.py` — profile metadata service tests
- `test_resource_management.py` — cache manager and resource tests
- `test_codec_support.py` — codec/format support tests
- `test_nip_builders.py` — protocol-layer NIP tag structure (reaction/repost/reply) — imports real `nostr_utils` (GTK-free) and asserts exact tag layout
- `test_nostr_types.py` — NIP-19/NIP-21 bech32 decoding (naddr/nevent/nprofile against spec examples) + `database.get_event_by_a` addressable-coordinate lookup — imports real `nostr_utils` (GTK-free) and the mocked-GLib Database
- `test_publish_ack.py` — NIP-01 OK ack parsing — imports real `nostr_utils.parse_ok_message` and covers accepted/rejected/string-bool/not-OK/short paths
- `test_following.py` — follow/unfollow DB persistence + `user_reaction` like-toggle query
- `test_feed_pagination.py` — following-feed keyset pagination (`database.get_feed_following`): first page, full coverage exactly-once, stability under new events mid-scroll, equal-created_at tiebreak, short-page end-of-DB, no-OFFSET source guard, EXPLAIN QUERY PLAN index usage — imports the mocked-GLib Database
- `test_feed_model.py` — FeedModel (workstream #0, task 2): widget-agnostic feed window. load_first/load_older keyset cursor, end-of-DB sentinel, newest-side eviction that never touches the cursor, live-prepend buffer + flush, reset, max_window=1 / page_size=1 boundaries — fully mocked Database (no SQLite, no GTK)
- `test_infinite_scroll.py` — infinite-scroll phase 1: `database.get_feed_global` keyset contract (newest-first without a following JOIN, exact-once page coverage, id tiebreak, `pubkey=` author narrowing for the me feed, kind-1 filter) + FeedSource plumbing (model pages global/me through the shared state machine, 'me' `accepts()` drops other authors' live events, default source stays 'following')
- `test_backfill_phase2.py` — infinite-scroll phase 2: `backfill_filter` REQ shapes (until=tail, authors cap 300, None cases), `client.request_backfill` courtesy (one in flight, 2 s min interval, EOSE fan-in settles exactly once, stale-batch timeout settle, no-relay False), `FeedModel.is_live` history/new-post split, FeedView backfill plumbing (REQ + "Loading more…" sentinel, single-flight + throttle no-arm, done retries at bottom, stale sub_id ignored) — ast-extracts client/feed_view methods onto fakes (house pattern)
- `test_feed_gtk_real.py` — tier-2 real-GTK feed harness: drives the actual `FeedView` + `FeedModel` under a real `Gtk.Application` (xvfb) — load_first, load_older, near-top re-pull + anchor restore, live pill/flush, end-of-DB sentinel, window invariants. Self-skips (exit 77) when GTK4/Adw or a display is absent, so it is a no-op in CI without xvfb
- `test_clipboard_gtk_real.py` — tier-2 real-GTK clipboard harness (issue #33): `ExportKeyDialog.on_copy` against the real Gdk clipboard under xvfb. Same self-skip (exit 77) rule
- `test_trust_shield_wiring_gtk_real.py` — tier-2 real-GTK Trust Shield wiring harness (NIPW-P2-FIX): ast-extracts the real `_build_trust_group` onto a fake self with real Adw widgets + a recording `trust_settings` stub, then flips the real `Adw.SwitchRow` — a real `notify::active` emission (object, GParamSpec) must reach `trust_set` (the FLX1 1-arg-lambda bug made the toggle never persist while every mock stayed green). Same self-skip (exit 77) rule
- `test_group_timeline_gtk_real.py` — tier-2 real-GTK group timeline harness (NIPW-P3-FIX): constructs the real `GroupDetailPage` (stub `gnostr` package + real `groups.py`, `fetch_nip11` patched offline) with a real-GObject client stub declaring `group-event-received`/`publish-result`, then EMITS real kind-1/7/9 events — the full path (signal signature → handler → `Adw.ActionRow` build → append) must land 3 rows with the 4-line subtitle cap; dedup/malformed/foreign-relay events ignored. The FLX1 `get_subtitle_label` AttributeError killed every row before the append while all 52 mocks stayed green. Same self-skip (exit 77) rule
- `test_group_revisit_gtk_real.py` — tier-2 real-GTK revisit harness (NIPW-P3-FIX-3 + FIX-4): real `GroupDetailPage` + REAL `SQLiteGroupsGateway` over a temp db + real-GObject `FakeClient` carrying the `sub-eose` signal. Cached gateway row renders the FULL preview at construction (no sub_meta wait); EOSE-without-events classifies once (`empty` when cached, exactly one fail+Retry when not, never a re-REQ sweep); join OK-ack = 'Join requested' persisted, a 39002 carrying us flips to '✓ Member' (member_confirm), absence stays requested; persisted pending survives revisit. FIX-4 adds: app-restart persistence (close gateway → new gateway same db → status renders BEFORE any relay event) and relay-key form reconciliation (row written via a trailing-slash relay is visible from the bare form and back — the silent-None path behind 'membership regresses on revisit'). Same self-skip (exit 77) rule
- `test_adw_actionrow_api.py` — static guard: source-scans `src/gnostr/` for `Adw.ActionRow` accessors that do not exist (`get_subtitle_label`/`get_title_label` — the label is private; the line-cap API is `set_subtitle_lines(n)`). CI runs only pytest, so this scan (not the meson-only gtk_real harness) is what keeps CI meaningful for this bug class
- `test_dm_recipient_gtk_real.py` — tier-2 real-GTK recipient-picker harness (Phase A fixback): `DmRecipientView` constructed under real GTK — filter, paste-pin, activate, own-key rejection, empty-follows restore. Same self-skip (exit 77) rule
- `test_dm_thread_back_gtk_real.py` — tier-2 real-GTK DM back-affordance harness (DM-2): pushes the real inbox/thread/recipient views onto a real `Adw.NavigationView` and asserts EXACTLY ONE visible back control in every DM navigation state (inbox, inbox→thread, thread-back-click pops to inbox, new-message flow, thread re-entry). This is the guard against a manual back button coexisting with Adw's automatic NavigationView back button. Same self-skip (exit 77) rule
- `test_compose_gtk_real.py` — tier-2 real-GTK compose harness (rich editor phase 1): `RichComposeBox` against a real `Gtk.TextBuffer` — selection sensitivity, marker wrap/toggle-off, caret placement, link insert. Loads ONLY markup/icons/compose_box via importlib stub packages: importing the real `gnostr` package runs `__init__` → `main` → `window.ui` (a compiled GResource absent outside an installed build), which fails even under a good Adw. Same self-skip (exit 77) rule; on the Librem 5 run it inside the app flatpak (`flatpak run --command=python3 --filesystem=host tech.livingonlinux.gnostr tests/test_compose_gtk_real.py`) — the device system Adw predates `Adw.NavigationView`
- `test_dm_composer_gtk_real.py` — tier-2 real-GTK DM composer harness (rich editor phase 2): builds a real `DMThreadView` with a stub main-window/client/db (importlib stub packages, same GResource-avoidance trick) and asserts the composer is a `RichComposeBox`, Send enables only on non-blank text, `_on_send` clears + refocuses and calls `publish_dm(peer, text, extra_tags=[])`. Same self-skip + run-inside-flatpak rules as above
- `test_longform.py` — tier-1 longform core (NIPW1123-P1): byte-exact canonical
  vectors — recomputes the pinned spec event ids `559359243e57…c5616` (30023
  article) and `c283978aa351…33d7` (kind-1111 comment) from fixture events via
  `nostr_utils.compute_event_id()` (a serialization regression changes the
  recomputed id and fails here). Covers 30023/1111/31234 parsing (incl. NIP-37
  self↔self NIP-44 wraps, the NIP-37 empty-wrap deleted-draft signal, and legacy
  30024), the comment REQ shapes (#E+#A primary — the spec's `#K` filter is
  probe-killed: khatru relays resolve #K against the K-tag kind slot, 0 results;
  fallback = client-side K-tag filtering riding an `authors=[article author]` +
  broad recent-1111 REQ, `fallback_used` surfacing NIP-26-style UPPERCASE binding
  captions), article/comment/draft dedupe rules, feed filter + stable sub ids
  (`article_sub_id`/`comments_sub_id`/`drafts_sub_id` — gateway-side sub tracking
  is not client state), unsigned draft builders, and client relay attribution
  (`_longform_seen_for`) + signed-then-gated fan-out (`publish_article_comment`;
  `publish_draft_article` sends the kind-5 draft supersede ONLY after the 30023
  OK-ack; `delete_draft` kind-5 after OK-ack). Real client functions are extracted
  via `ast` (NostrClient subclasses GObject, so a real import breaks under the mock
  conftest). One live-relay test is gated behind `GNOSTR_LIVE=1` (skipped by
  default). Runs in CI through the wholesale `pytest tests/` step (no per-file
  meson target).
- `test_longform_ui.py` — tier-1 longform UI: articles gate (sidebar row hidden
  until first 30023 evidence — `set_articles_visible` asserted called/not-called
  per scenario), reader rendering, comments merged by id OLDEST-first with the
  optimistic signed-then-gated post (the row is inserted only after the client
  accepted the dispatch) and relay-echo dedup, draft-mode reader (preview banner,
  comments thread hidden), DraftsPage rows (legacy 30024 label, word counts,
  View/Publish/Delete handoffs — UI never signs: asserts the UNSIGNED 30023
  template + wrap id handed to `client.publish_draft_article`, and the wrap id
  handed to `client.delete_draft`).
- `test_longform_gtk_real.py` — tier-2 real-GTK longform harness (NIPW1123-P1
  C1–C4): real reader tree (full fields, ScrolledWindow+Clamp, Adw.NavigationPage
  docking), real Database→FeedModel→rows end-to-end, 30 fixture comments rendered
  oldest-first + composer gating + post click through real widgets (30 comments +
  full article under the 2 s scroll budget), DraftsPage 31234 decrypt through REAL
  `nip44` parse + a legacy 30024 row labelled 'legacy' + real View/Publish/Delete
  button clicks (unsigned 30023 rebuild proof signed+verified with the harness key;
  kind-5 delete proof; confirmation toasts on a real Adw.ToastOverlay), draft-mode
  reader banner + comments hidden on a real Adw.NavigationView. Registered as a
  meson test target (`xvfb_run` + `find_program('python3')`); self-skips with exit
  77 (meson "skip") when gi/GTK4/Adw/display are missing — never a false green.
  Run standalone: `xvfb-run /usr/bin/python3 tests/test_longform_gtk_real.py` —
  HOST python has gi + GTK 4.20.4; the Flatpak SDK/venv python may lack gi. Runs
  on its own sys.path, never inside the mock conftest.
- `test_markup.py` — tier-1 markdown-lite tests (rich editor phase 1): table-driven `emphasis_to_pango` rules (whitespace hugging, no nesting, no newline crossing, snake_case intra-word guard, code spans consumed atomically), `apply_marker` wrap/toggle/caret semantics, `SUPPORTED_FEATURES` lock (the bar can't offer what the spec forbids), plus a format-INDEPENDENT source-scan guard that every renderer plain-text fragment passes through `emphasis_to_pango(escape(...))` (whitespace-collapsed scan — black's line wrapping defeats naive substring counts)
- `test_profile_db.py` — profiles table persistence: full NIP-01/NIP-24 field round-trip, deprecated-field handling, schema migration, NIP-39 external identities + NIP-58 badges + badge-definition storage — imports the mocked-GLib Database
- `test_profile_nips.py` — profile NIP protocol helpers: NIP-05 verification (mocked urllib), NIP-39 external identities, NIP-58 profile badges, LUD-16 resolution — imports real `profile_nips` (GTK-free)
- `test_search_resolver.py` — search identifier resolver: npub/nprofile/nsec/hex/nostr: → pubkey — imports real `nostr_utils` (GTK-free)
- `test_search_dialog.py` — SearchDialog construction smoke test (mocked gi)
- `test_sign_funnel_pubkey.py` — signing funnel contract: `NostrClient._sign` fills a missing `event["pubkey"]` from `my_pubkey` on a copy (blossom BUD-01 auth events arrive without one; `compute_event_id` KeyErrors otherwise), keeps an existing pubkey, never mutates the caller's dict, backend path unaffected — ast-extracts `_sign` onto a FakeClient (house pattern)
- `test_follow_sync.py` — follower sync: kind-3 pull reconciliation (`_handle_event` → `save_contacts`, ANY author reconciles that owner's rows) + `sync_followers` push (DB list → kind-3, OK-ack tracked) + `fetch_contacts_for` (any author's kind-3 sub). NostrClient subclasses mocked GObject (imported class is a Mock), so tests extract the real methods from client.py via ast and bind them to a FakeClient
- `test_nipw1210_nip42_auth.py` — NIP-42 state machine (spec nipw2026-1210-nip42-auth-v1): signed-challenge AUTH frames verified via auth42 before answering, single-use challenge tokens, per-connection auth state, NIP-11 phishing guard, auth_required NOTICE solicitation gate, OK-true re-REQ / CLOSE-during-inflight re-subscribe race — ast-extracts NostrRelay/NostrClient methods onto fakes (house pattern)
- `test_auth42_buzz_upfront.py` — buzz-shaped fake relay (up-front bare-token AUTH at socket open + 5 s auth_timeout semantics): answers the token with no prior CLOSED (relay tag binds the reply, so the unverified token never acts beyond answering), CLOSED race parks the live sub and OK re-REQs it, OK-false-no-auth_required = membership rejection (sub stays closed, no solicitation storm), sticky-upfront mode, per-relay identity (`set_relay_auth_key` override wins, unknown relay refused, default = signing funnel, re-auth on reconnect with fresh token, no AUTH storm after authenticated) — extracts client.py code via ast
- `test_unlike_metrics.py` — kind-7 metrics counter contract (engagement audit item 1): content `-` (NIP-25 unlike) is SKIPPED — no increment, no `metrics-updated` emit, lone `-` arrivals can never go negative; `+` and emoji reactions still count + emit; kind-6 repost counter unaffected. ast-extracts the real `_handle_event` onto a FakeClient (house pattern)
- `test_1111_on_kind1.py` — NIP-22 comments on regular kind-1 posts (audit item 4): `fetch_thread` REQ shape (f4 filter `{kinds:[1111], #e:[root], limit:50}`), 1111 counts into `metrics[target]["replies"]` once (no double-count with kind-1, re-delivery deduped), `event-received` fires for 1111 with save-before-emit, thread_view live re-REQ filter `{kinds:[1, 1111]}`, `get_replies` returns stored 1111 beside kind-1 newest-first (kind-7 + foreign threads excluded)
- `test_relay_entries.py` — relay entry parsing + `DEFAULT_RELAYS` order pin: responsive relays lead the first-boot list (nos.lol, relay.primal.net; relay.nostr.band last — handshake timeout during the 2026-12-13 engagement probe), AST-extracts the constant from client.py; also pins `entries_from_legacy` fresh-boot order
- `test_multi_account_keyring.py` / `test_account_registry.py` / `test_global_relays.py` / `test_account_switch.py` / `test_account_switch_ui.py` — spec multi-account-switching-v1 §A–§E: AccountKey keyring slots + legacy migration (fake Secret layer), accounts_registry/current_account device-state persistence + list_accounts ordering, global-relay flag (wire-marker absence, replace-preservation, merge precedence global-wins), the set_keys→pull-armed/CONNECTED-consumed switch contract, and the UI orchestration (flush-before-teardown, forced `fetch_user_relays(replace=True)` on switch, logout flush, one-tap unlock, Global SwitchRow wiring) via ast-bound client/main fakes
- `test_follows_view.py` — FollowersListView logic: ast-extracts the real methods from followers_list_view.py (the gi mocks make the imported widget class a Mock) and binds them to a FakeView — reload builds one row per followed pubkey, owner-matched `contacts-updated` self-refresh (foreign owners ignored), refresh → `fetch_contacts_for(owner)`, row activation → `show_profile`, own-vs-foreign title wording
- `test_dm_relay_targeting.py` — G15 NIP-17 relay targeting (spec req 4): ast-extracts NostrClient/MainWindow/DMThreadView methods onto a FakeClient with FakeRelays — no-10050 peer aborts with ZERO publish calls + `dm-unreachable` → MainWindow toast "Recipient is not reachable for DMs" + failed optimistic bubble; peer with 10050 publishes ONLY to those relays; TTL cache (no re-fetch; negatives not cached); concurrent sends share one lookup; own 10050 default = 2 write relays. GLib stub must be installed AFTER exec(client.py) — client.py's own `from gi.repository import GLib` rebinds the name to conftest's Mock.
- `test_dm_gtk422_api.py` — static guard: source-scans `dm_inbox_view.py`/`dm_thread_view.py` for GTK/Adw APIs removed in the Librem 5's GTK 4.22 runtime (`set_tightening_ratio`, `set_scroll_on_focus`, `set_enable_ime`, `.get_children(`) — each one raised AttributeError on-device despite the mocked suite passing; extend BANNED when a new removed API is hit.
- `test_dm_ui_wiring.py` — G3 DM UI wiring (headless): ast-extracts real methods from dm_inbox_view.py / dm_thread_view.py / client.py / main.py and binds them to Fakes — inbox skeleton removed on first gateway result only, rows from `get_conversations`, row tap → `show_dm_thread`; thread Send disabled-while-blank, optimistic sending bubble (opacity 0.6, keyed by event id) solid-on-ack / failed+retry-on-reject, mark-read on open; `client.publish_dm` stores the self-copy under the RECIPIENT's conversation (unread 0) + emits `dm-conversations-updated` (needs a real-curve-point peer hex — NIP-44 rejects off-curve keys); `ensure_dm` opens the kind-4 sub; sidebar badge show/hide + `MainWindow.update_dm_badge` reads `gateway.total_unread`
- `test_onboarding_keys.py` — generate_keypair (SEC2 range, nsec round-trip, randomness) + `dialogs.resolve_login_input` (hex/nsec/ncryptsec/wrong-password) — pure pytest
- `test_nip49.py` — NIP-49 ncryptsec: official NIP decryption vector, wrong-password/tamper raises, round-trip incl. unicode password — pure pytest
- `test_nip06.py` — NIP-06 derivation: 6 official BIP-39 vectors (trezor vectors.json, passphrase TREZOR), entropy round-trip, 2 official NIP-06 keypair vectors, BIP-32 test vector 1, checksum/unknown-word/word-count rejection, pubkey + nsec agreement with nostr_utils — pure pytest
- `test_key_health.py` — key_health store round-trip (GLib.get_user_data_dir monkeypatched to tmp), no-key-material assertion, corrupt-file reads as None, plus sidebar backup-reminder copy via ast-extracted `_refresh_key_health` + FakeView
- `test_onboarding_wizard.py` — CreateAccountWindow gate rule: ast-extracts `_on_gate_confirmed` (gi mocks make the class unconstructable) + FakeView; type-back gate must block/allow the stack advance
- `test_relay_log_wrap.py` — Sidebar Relay Activity wrap regression (G13 mobile overflow): AST-reads the `relay_log_label` construction contract (wrap=True, wrap_mode WORD_CHAR, max_width_chars + hexpand, selectable, no ellipsis, ScrolledWindow NEVER/AUTOMATIC + max_content_height 180) and ast-extracts `append_relay_log` onto a fake self — a 100+ char relay line must append intact, newest on top
- `test_relay_usage_economy.py` — relay usage economy (issue #26): ast-extracts NostrRelay/NostrClient methods onto a fake self with a fake WebSocketApp — token-bucket REQ pacing (burst free, then 18/s), queue dedup (same sub_id twice = 1 REQ, window expiry lets TTL refetch through), CLOSED handling (refused sub dropped everywhere, rate-limit reason surfaced once), randomized exponential reconnect backoff (reset on CONNECTED, never wakes a parked relay), live-sub replay on reconnect (snapshots never replay; a sub made while down is recorded and replayed at CONNECTED), idle parking + wake (streaming relays never parked; a park is silent in connection status), and the check_connections sweep driving both
- `test_proxy_settings.py` — proxy GSettings (tor-v1-settings): gschema key/type/default contract parsed from data/*.gschema.xml, proxy_get/proxy_set round-trip against a FakeSettings (typed get/set per GVariant code), hard-fallback with no schema, unknown-key KeyError, and AST guards that RelayPreferencesWindow builds the Proxy group, prefills + saves all four keys, and never uses Adw.StringList (phone runtime)
- `test_feed_collapse.py` — FEED-TRUNC: `safe_truncate` unit rules (word-boundary cut + ellipsis, URL/domain/@mention/nostr:-ref never split, cap 0 = never collapse, long-first-token hard cut), `normalize_cap` clamping, GSettings hard-fallback without gi, gschema `feed-collapse-chars` default/range parse, source guards that BOTH slice sites (main.py feed cards, thread_view hero) route through the shared helper with no `[:500]` slice left, PostWidget full-content + Show-more contract (44px flat row, gesture skip, AST-extracted one-way expand), and the single preferences row
- `test_tor_docs.py` — tor-v1-docs source-level guard: `docs/tor-setup.md` exists and covers distro install lines, minimal torrc, verification one-liners, the Librem 5/Orbot note, and the empirical V6 probe wording (no leftover TODO); README links the guide; Settings builds the tor group; meson installs the doc
- `test_proxy_opener.py` — shared SOCKS5 urllib opener (tor-v1-http): disabled ⇒ plain opener; enabled ⇒ end-to-end GET against a real local HTTP server through a FakeProxy (connect() records origin host:port), env http_proxy cannot leak (no ProxyHandler in the chain), opener cached per endpoint, HTTPS connect order = SOCKS first then wrap_socket(server_hostname=origin), socks5h semantics asserted at Proxy.from_url(rdns=True) (importorskip — flatpak-only dep), hard RuntimeError without python-socks, LUD-16 onion ⇒ http:// (V5, incl. case-insensitive + lookalike-domain guard), and an AST guard that renderer `_worker_fetch` uses the shared opener and no longer calls urlopen directly
- `test_media_proxy_env.py` — media egress env (VID-PROXY-MEDIA): env-resolver contract (`GIO_USE_PROXY_RESOLVER=environment` + `http_proxy=socks5://`, never `all_proxy`/`socks5h` in the env var), toggle off ⇒ env fully cleared (spec §4 zero residue), yt-dlp `--proxy socks5h` + apply-before-parse_launch ordering via AST guards on renderer
- `test_startup_keyring_async.py` — startup-hang fix (no sync libsecret lookup on the GTK main thread): AST guard that `MainWindow.__init__` touches no `Secret.*_sync`/`load_key`/`load_session` and schedules `load_key_async`, that `_try_restore_bunker_session`'s `load_session()` lives inside its worker; behaviour tests (ast-extracted methods + FakeWindow, real `key_manager` module) for worker-thread dispatch, GLib.idle_add hand-back, the `_on_startup_key` login/fallback/double-activation-guard paths, and the bunker-restore worker read
- `test_simple.py` — basic import/smoke tests
- `test_goals.py` — NIP-75 goal core: parse (amount_msat, closed_at, malformed
  handling), `goal_receipt_matches` (9735 receipt with goal id in the top-level
  e tag), tally arithmetic over verified receipts
- `test_article_goals.py` — Fund this article (nipw2026-1210-article-goals-v1):
  byte-exact spec vector (event id + signature rebuilt from `sk=11…11`, tag
  order amount/relays/closed_at/a), `a`-tag semantics (30023 binding; goals
  whose `a` names another kind prefix never offered), REQ shape + in-flight
  join per article, client-side leak guard (goal `a` re-matched against the
  article address), publish fan-out (write ∪ goal relays), kind-5 deletion
  wire form incl. the `created_at` signing regression, progress-card tally
  (signature-verified bolt11-deduped receipts only; 0-sat receipts not counted
  as supporters), composer validation, static guard: `articles_page.py`
  contains no signing call, and the `GNOSTR_GOALS_TALLY` kill switch

## Local Contracts
- `conftest.py` MUST mock `gi.repository` modules (Gtk, Adw, GLib, Gdk, Gst, Gio) before any test imports real modules
- `conftest.py` sets `collect_ignore_glob = ["*_gtk_real.py"]` (issue #35): tier-2 real-GTK harnesses call `sys.exit(77)` at import time when GTK4/Adw or a display is absent, and pytest imports every `test_*.py` during collection — the SystemExit aborts the whole run as INTERNALERROR. Real-GTK harnesses are NEVER collected by pytest; they run standalone under `xvfb-run` via their `meson.build` test targets. Every new `test_*_gtk_real.py` harness inherits this rule automatically.
- Tests never import real GTK — all GTK objects are mocked via unittest.MagicMock
- Mock objects must provide the attribute/property access that real GTK objects would
- `xvfb-run` is required for GTK tests — CI pipeline runs under xvfb
- Test files follow pytest conventions: `test_<name>.py` with `test_<function>` functions

## Work Guidance
- Use `monkeypatch` and `unittest.mock` for module-level mocking — never patch after import
- Mock scope: `conftest.py` defines `mock_gi_modules` fixture that patches sys.modules before test collection
- Database tests use temp files or in-memory SQLite — never production DB
- Gateway tests mock WebSocket connections — never connect to real relays
- Service tests mock both Database and Client — test logic, not integration
- Resource management tests verify cache eviction, not real file I/O
- Add new test files as `test_<feature>.py` and register in `meson.build` test targets

## Verification
- All tests pass under `xvfb-run pytest tests/`
- No test imports real GTK/GStreamer modules
- CI pipeline runs tests before build
- Test coverage targets: service layer (high), gateway (medium), UI (pending)

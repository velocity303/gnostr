"""Real-GTK group timeline harness (NIPW-P3-FIX, FLX1 device log).

The FLX1 log showed, on EVERY group timeline event:

  AttributeError: 'ActionRow' object has no attribute 'get_subtitle_label'

Adw.ActionRow has no subtitle-label accessor; the call died BEFORE
self.timeline.append(row), so the timeline was always empty. The 52 mocked
tier-1 tests never built a real row, so the suite stayed green (third
device-only bug in three cards that a real-widget test would have caught —
same class as NIPW-P1 Bug A / NIPW-P2 notify::).

Harness: construct the REAL GroupDetailPage under real GTK with a real
GObject client stub, then emit the real 'group-event-received' signal with
kind-1/7/9 events (full path: signal signature + handler + row build +
append). Assert rows land in the timeline as comment-shape rows (NIPW-LFUX-3,
brief §2.4.4): dim-label meta line `{verb} · {author8} · {ago}` over a
normal-weight body, body capped at 4 lines (set_lines + ellipsize END) and
500 chars. A swallowed error inside the handler means zero rows appended —
the check fails on the count.

Runs standalone (NOT under the pytest suite: conftest mocks gi).
Skips cleanly with exit code 77 (meson "skip") when real GTK4/Adw or a
display is unavailable.

Usage:  xvfb-run -a python3 tests/test_group_timeline_gtk_real.py
"""

import importlib.util
import json
import os
import sys
import time
import types

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, GLib, GObject, Gtk, Pango
except Exception as e:
    print("SKIP: real GTK4/Adw unavailable (%s)" % e)
    sys.exit(77)

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    print("SKIP: no display (run under xvfb-run)")
    sys.exit(77)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "gnostr")

# GTK criticals/warnings captured through the log handler (4-arg form —
# the 1-arg binding raises TypeError in PyGObject).
criticals = []


def _log_handler(domain, level, message, user_data):
    criticals.append("%s: %s" % (domain, message.strip()))


GLib.log_set_handler(
    None,
    GLib.LogLevelFlags.LEVEL_ERROR | GLib.LogLevelFlags.LEVEL_CRITICAL,
    _log_handler,
    None,
)

# Stub the gnostr package so the REAL groups.py / groups_page.py load
# without running gnostr/__init__ (which needs a compiled GResource).
_gp = types.ModuleType("gnostr")
_gp.__path__ = [SRC]
sys.modules["gnostr"] = _gp
_ui = types.ModuleType("gnostr.ui")
_ui.__path__ = [os.path.join(SRC, "ui")]
sys.modules["gnostr.ui"] = _ui

import gnostr.groups as groups  # noqa: E402  (real logic layer, GTK-free)
import gnostr.nostr_utils as nostr_utils  # noqa: E402


def _load_groups_page():
    spec = importlib.util.spec_from_file_location(
        "gnostr.ui.groups_page", os.path.join(SRC, "ui", "groups_page.py")
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["gnostr.ui.groups_page"] = mod
    spec.loader.exec_module(mod)
    return mod


groups_page = _load_groups_page()

# No network in the harness: the resolve worker gets an instant None doc
# (machine aborts; the timeline path is independent of the preview gate).


def _no_nip11(relay_url, opener=None, timeout=10):
    return None


groups.fetch_nip11 = _no_nip11

RELAY = "wss://relay.invalid"
SELF_PK = "a" * 64
AUTHOR_PK = "b" * 64

# Real keypairs for the NIPW-P3-FIX-2 checks: the 39000 must really verify
# against the NIP-11 self pubkey, and the join 9021 must really sign.
RELAY_PRIV, RELAY_PK = nostr_utils.generate_keypair()
USER_PRIV, USER_PK = nostr_utils.generate_keypair()
NIP11_DOC = {"name": "harness relay", "supported_nips": [29], "pubkey": RELAY_PK}


def _signed(ev, priv):
    return nostr_utils.sign_event(dict(ev), priv)


def _meta_event():
    return _signed(
        {
            "pubkey": RELAY_PK,
            "created_at": 1763000000,
            "kind": groups.KIND_GROUP_METADATA,
            "tags": [["d", "test-group"], ["name", "Blossom Garden"],
                     ["about", "growing together"]],
            "content": "",
        },
        RELAY_PRIV,
    )


class FakeClient(GObject.Object):
    """Real GObject so connect()/emit() exercise real signal machinery —
    a plain-object stub cannot catch a handler-signature mismatch."""

    __gsignals__ = {
        "group-event-received": (GObject.SignalFlags.RUN_LAST, None, (str, str)),
        "publish-result": (
            GObject.SignalFlags.RUN_LAST,
            None,
            (str, bool, str, str, str),
        ),
        "relay-connected": (GObject.SignalFlags.RUN_LAST, None, (str,)),
    }

    def __init__(self):
        super().__init__()
        self.my_pubkey = SELF_PK
        self.dispatched = []
        self.subs_opened = []
        self.sub_open_ok = False  # flip to True to simulate a live relay

    def subscribe_on_relay(self, url, sub_id, filters, snapshot=False):
        self.subs_opened.append((sub_id, snapshot))
        return self.sub_open_ok

    def dispatch_signed_to_relay(self, event, url, label=""):
        # Signer fake: sign the template the way the real client's internal
        # _sign does, so tests can assert on the SIGNED event's id.
        self.dispatched.append(nostr_utils.sign_event(dict(event), USER_PRIV))
        return True


def _mw(client):
    return types.SimpleNamespace(
        client=client,
        pub_key=SELF_PK,
        content_nav=None,
        toasts=[],
        add_toast=lambda t: None,
    )


def _pump(seconds=0.3):
    """Let the resolve worker's GLib.idle_add hand-back run."""
    deadline = time.time() + seconds
    ctx = GLib.MainContext.default()
    while time.time() < deadline:
        while ctx.pending():
            ctx.iteration(False)
        time.sleep(0.01)


def _build_page():
    client = FakeClient()
    page = groups_page.GroupDetailPage(_mw(client), RELAY, "test-group", name="Test Group")
    _pump()
    return client, page


def _timeline_rows(page):
    rows = []
    child = page.timeline.get_first_child()
    while child is not None:
        rows.append(child)
        child = child.get_next_sibling()
    return rows


def _ev(eid, kind, content="hello group"):
    return {"id": eid, "kind": kind, "pubkey": AUTHOR_PK, "content": content}


def _row_parts(row):
    """(meta_label, body_label_or_None) of a comment-shape timeline row
    (NIPW-LFUX-3, brief §2.4.4): ListBoxRow -> vertical Box -> dim-label
    meta Label first, normal-weight body Label second (absent when the verb
    carries no body, e.g. reactions/zaps)."""
    box = row.get_child()
    assert isinstance(box, Gtk.Box), (
        "timeline row is not a content Box — the comment-shape recipe "
        "(dim meta over normal body) was not applied"
    )
    meta = box.get_first_child()
    assert isinstance(meta, Gtk.Label), "timeline meta line is not a Label"
    assert "dim-label" in meta.get_css_classes(), (
        "timeline meta line must be dim-label (longform row weights)"
    )
    body = meta.get_next_sibling()
    if body is not None:
        assert "dim-label" not in body.get_css_classes(), (
            "timeline body must be normal weight — body text is never "
            "dim-label (brief §1.1, same rule as longform bodies)"
        )
    return meta, body


def _short(pk):
    return f"{pk[:8]}…{pk[-4:]}"


def check_timeline_appends_rows():
    """Real signal emission of kind-1/7/9 events must land one comment-shape
    row per event in the timeline (the FLX1 bug appended zero).
    NIPW-P3-ACTIVITY: rows are verb-labelled and NEWEST FIRST (insert 0), so
    the live tail is under the "Recent activity" header on a phone.
    NIPW-LFUX-3 (brief §2.4.4 consistency pass): the row shape is the longform
    comment recipe — dim-label meta line over a normal-weight body."""
    client, page = _build_page()
    client.emit("group-event-received", RELAY, json.dumps(_ev("a1", 1)))
    client.emit("group-event-received", RELAY, json.dumps(_ev("a2", 7, "+")))
    client.emit("group-event-received", RELAY, json.dumps(_ev("a3", 9, "")))
    rows = _timeline_rows(page)
    assert len(rows) == 3, "expected 3 timeline rows, got %d" % len(rows)
    assert all(isinstance(r, Gtk.ListBoxRow) for r in rows)
    author = _short(AUTHOR_PK)
    meta0, _ = _row_parts(rows[0])
    meta1, body1 = _row_parts(rows[1])
    meta2, body2 = _row_parts(rows[2])
    assert meta0.get_text() == "📁 shared a file · %s" % author
    assert meta1.get_text() == "❤ reacted · %s" % author
    assert body1 is None, "a reaction carries no body — no body label at all"
    assert meta2.get_text() == "posted · %s" % author
    assert body2 is not None, "kind-1 post must carry a body label"
    assert body2.get_text() == "hello group"
    # The 4-line cap the old (crashing) subtitle-label calls intended: now a
    # Gtk.Label cap — set_lines(4) with ellipsize END (GTK4 multi-line
    # ellipsis mode, the same visual cap the ActionRow subtitle gave).
    assert body2.get_lines() == 4, "body line cap not applied"
    assert body2.get_ellipsize() == Pango.EllipsizeMode.END, (
        "body cap must ellipsize (set_lines only bites with ellipsize END)"
    )
    print("PASS: kind-1/7/9 emit comment-shape rows, newest first")


def check_activity_kinds_from_live_audit():
    """NIPW-P3-ACTIVITY: the kinds the field-test groups actually use
    (nak audit 2026-11-22: blossom = kind-9 Blossom file events, wisp =
    kind-11 videos + kind-1111 comments; zaps = 9734) must render labelled
    rows with a relative timestamp — the empty-page complaint's root cause."""
    client, page = _build_page()
    now = int(time.time())
    evs = [
        {"id": "k6", "kind": 6, "pubkey": AUTHOR_PK, "created_at": now - 7200,
         "content": "reposted note text"},
        {"id": "k9", "kind": 9, "pubkey": AUTHOR_PK, "created_at": now - 3600,
         "content": json.dumps({"file": {"name": "release.iso", "size": 42},
                                "blobs": []})},
        {"id": "k11", "kind": 11, "pubkey": AUTHOR_PK, "created_at": now - 600,
         "tags": [["h", "test-group"], ["title", "jensen huang dancing"]],
         "content": "https://r2a.primal.net/uploads2/7/a4/2e/clip.mp4"},
        {"id": "k1111", "kind": 1111, "pubkey": AUTHOR_PK, "created_at": now - 30,
         "content": "this is really good!"},
        {"id": "kzap", "kind": 9734, "pubkey": AUTHOR_PK, "created_at": now - 10,
         "content": "lnbc1...invoice-never-echoed"},
    ]
    for e in evs:
        client.emit("group-event-received", RELAY, json.dumps(e))
    rows = _timeline_rows(page)
    assert len(rows) == 5, "activity kinds emitted %d rows" % len(rows)
    parts = [_row_parts(r) for r in rows]
    metas = [m.get_text() for m, _ in parts]
    # newest first: zap(10s) at top ... repost(2h) at bottom
    assert metas[0].startswith("⚡ zapped ·") and "just now" in metas[0], metas[0]
    assert metas[1].startswith("💬 commented ·") and metas[1].endswith("just now")
    assert metas[2].startswith("🎥 shared a video ·") and "10m ago" in metas[2]
    assert parts[2][1].get_text() == "jensen huang dancing"
    assert metas[3].startswith("📁 shared a file ·")
    assert parts[3][1].get_text() == "release.iso"
    assert metas[4].startswith("🔁 reposted ·") and "2h ago" in metas[4], metas[4]
    assert parts[0][1] is None, "9734 body must never be built"
    assert "invoice" not in metas[0], "9734 invoice leaked"
    print("PASS: kind 6/9/11/1111/9734 render labelled rows, newest first, invoice hidden")


def check_dedup_and_bad_events_ignored():
    """Re-delivery of a seen id adds nothing; an id-less event is skipped."""
    client, page = _build_page()
    client.emit("group-event-received", RELAY, json.dumps(_ev("b1", 1)))
    client.emit("group-event-received", RELAY, json.dumps(_ev("b1", 1)))
    client.emit("group-event-received", RELAY, json.dumps(_ev("", 1)))
    client.emit("group-event-received", RELAY, "{not json")
    client.emit("group-event-received", "wss://other.relay", json.dumps(_ev("b2", 1)))
    rows = _timeline_rows(page)
    assert len(rows) == 1, "dedup/relay-filter failed, rows=%d" % len(rows)
    print("PASS: dedup, malformed JSON, and foreign-relay events ignored")


def check_long_subtitle_row_survives():
    """A 500-char post body (the [:500] slice) builds without error —
    the crash path the device hit on every real post."""
    client, page = _build_page()
    client.emit("group-event-received", RELAY, json.dumps(_ev("c1", 1, "x" * 600)))
    rows = _timeline_rows(page)
    assert len(rows) == 1
    _, body = _row_parts(rows[0])
    assert len(body.get_text()) == 500, "content not capped at 500"
    print("PASS: long post body renders capped at 500 chars")


def check_join_click_publishes_signed_join():
    """NIPW-P3-FIX-2 Bug 1 (FLX1: KeyError 'id' on every Join click). Real
    button click on a real preview-gated page: the machine gate must receive
    the id the SIGNED 9021 carries (OK-ack matches on it) and dispatch must
    fire exactly once."""
    groups.fetch_nip11 = lambda relay_url, opener=None, timeout=10: dict(NIP11_DOC)
    try:
        client, page = _build_page()
        assert page.machine.state == "resolving", page.machine.state
        client.my_pubkey = USER_PK
        client.emit(
            "group-event-received", RELAY, json.dumps(_meta_event())
        )
        assert page.machine.state == "preview", page.machine.state
        assert page.join_btn.get_sensitive(), "join button not enabled in preview"
        page.join_btn.emit("clicked")
        assert len(client.dispatched) == 1, "dispatch not called on Join click"
        signed = client.dispatched[0]
        assert signed["kind"] == groups.KIND_GROUP_JOIN_REQUEST
        assert signed["pubkey"] == USER_PK and signed.get("sig")
        assert page.machine.state == "join_sent"
        assert page.machine.join_event_id == signed["id"], (
            "machine gate got %r, signed event carries %r"
            % (page.machine.join_event_id, signed["id"])
        )
        # OK-ack for that exact id must be recognized. NIPW-P3-FIX-3 (Bug C):
        # accepted != member — the status must say REQUESTED, awaiting the
        # 39002 confirmation, never a silent member/pending ambiguity.
        client.emit("publish-result", signed["id"], True, "", RELAY, "Group join")
        assert page.machine.state == "pending", page.machine.state
        assert page.status_lbl.get_text() == "Join requested — awaiting approval", (
            page.status_lbl.get_text()
        )
        print("PASS: Join click gates on signed 9021 id + dispatch fires")
    finally:
        groups.fetch_nip11 = _no_nip11


def check_first_search_preview_race():
    """NIPW-P3-FIX-2 Bug 2 (FLX1: first search half-rendered). kind-1 +
    kind-39000 snapshot events land BEFORE the NIP-11 idle hand-back; they
    must be buffered, not dropped, and the preview must fully populate when
    the pk resolves — no second search."""
    groups.fetch_nip11 = lambda relay_url, opener=None, timeout=10: dict(NIP11_DOC)
    try:
        client = FakeClient()
        page = groups_page.GroupDetailPage(
            _mw(client), RELAY, "test-group", name="Test Group"
        )
        # No pump yet: the worker's GLib.idle_add hand-back has not run.
        client.emit("group-event-received", RELAY, json.dumps(_ev("d1", 1)))
        client.emit("group-event-received", RELAY, json.dumps(_meta_event()))
        assert page.machine.state == "resolving"
        assert page.about_lbl.get_text() == "Loading group info…", (
            "preview populated before NIP-11 resolved (gate leak)"
        )
        _pump(0.4)  # NIP-11 hand-back runs -> buffered events replay
        assert page.machine.state == "preview"
        assert page.title_lbl.get_text() == "Blossom Garden"
        assert page.about_lbl.get_text() == "growing together"
        assert page.join_btn.get_sensitive()
        assert len(_timeline_rows(page)) == 1, "replay duplicated timeline rows"
        print("PASS: first-search events buffered + replayed on NIP-11 resolve")
    finally:
        groups.fetch_nip11 = _no_nip11


def check_resolve_failure_shows_retry_state():
    """t_627822be (revised from NIPW-P3-HARDEN, FLX1 ms=13304): a failed
    NIP-11 fetch is NOT a group verdict — the doc is OPTIONAL. The page must
    stay 'resolving' behind the 39000 snapshot + resolve deadline (no
    premature Retry after a slow/blocked fetch), and land on an explicit
    retryable resolve_failed + Retry when the metadata window closes —
    never a silent stall, never the wrong terminal 'does not support
    groups'. Empty-EOSE classification has its own harness in
    test_group_revisit_gtk_real.py; the deadline stands in here."""
    client, page = _build_page()  # _no_nip11 -> None
    assert page.machine.state == "resolving", page.machine.state
    assert not page.retry_btn.get_visible(), "no premature Retry after fetch fail"
    page._on_resolve_deadline()  # metadata window closes with nothing seen
    assert page.machine.state == "resolve_failed", page.machine.state
    assert page.retry_btn.get_visible(), "Retry button not shown on failure"
    assert "Retry" in page.about_lbl.get_text(), page.about_lbl.get_text()
    assert not page.join_btn.get_sensitive()
    print(
        "PASS: NIP-11 failure stays resolving; closed metadata window -> "
        "retryable resolve_failed + Retry (no silent stall, no false abort)"
    )


def check_retry_recovers_preview():
    """Retry after a transient failure re-resolves and reaches preview once
    the metadata event lands."""
    client, page = _build_page()
    # t_627822be: fetch failure settled the page WITHOUT failing it — still
    # 'resolving' behind the deadline; Retry re-fetches with a now-good
    # NIP-11, then the metadata event lands.
    assert page.machine.state == "resolving"
    groups.fetch_nip11 = lambda relay_url, opener=None, timeout=10: dict(NIP11_DOC)
    try:
        page.retry_btn.emit("clicked")
        _pump(0.4)
        assert page.machine.state == "resolving", page.machine.state
        client.my_pubkey = USER_PK
        client.emit("group-event-received", RELAY, json.dumps(_meta_event()))
        assert page.machine.state == "preview", page.machine.state
        assert not page.retry_btn.get_visible()
        print("PASS: Retry recovers: resolve_failed -> resolving -> preview")
    finally:
        groups.fetch_nip11 = _no_nip11


def check_join_timeout_reverts_ui():
    """Join with no OK/39002 inside the confirm window must revert to
    preview with the Join button live again — never stuck on
    'Join requested…' forever (FLX1: join sometimes never activated)."""
    groups.fetch_nip11 = lambda relay_url, opener=None, timeout=10: dict(NIP11_DOC)
    try:
        client = FakeClient()
        mw = _mw(client)
        toasts = []
        mw.add_toast = lambda t: toasts.append(t)
        page = groups_page.GroupDetailPage(
            mw, RELAY, "test-group", name="Test Group"
        )
        _pump()
        client.my_pubkey = USER_PK
        client.emit("group-event-received", RELAY, json.dumps(_meta_event()))
        assert page.machine.state == "preview"
        page.join_btn.emit("clicked")
        assert page.machine.state == "join_sent"
        assert page.status_lbl.get_text() == "Join requested…"
        # Fire the confirm deadline directly (no 10s wait in a test).
        assert page._on_join_timeout() is False
        assert page.machine.state == "preview"
        assert page.join_btn.get_sensitive(), "Join not re-enabled after timeout"
        assert toasts, "no failure toast on join timeout"
        print("PASS: join timeout reverts to preview + toast")
    finally:
        groups.fetch_nip11 = _no_nip11


def check_subs_queued_and_flushed_on_relay_up():
    """Sub opens that fail while the relay is down queue and flush the moment
    relay-connected fires — the FLX1 cold-open silently lost the 39000 REQ
    when the page opened before the relay finished connecting."""
    client, page = _build_page()
    assert client.subs_opened, "subs were not even attempted"
    assert page._pending_subs, "failed subs were silently dropped"
    client.sub_open_ok = True
    client.emit("relay-connected", RELAY)
    assert page._pending_subs == [], "relay-connected did not flush the queue"
    print("PASS: failed subs queued and flushed on relay-connected")


def check_composer_member_flow():
    """NIPW-P3-IMPL-B (real GTK, real widgets): the composer is hidden for
    every non-member state and shown for members; a Post click on a member
    page dispatches a SIGNED kind-1 carrying h + first-8-hex previous refs
    (others-only, gateway-ordered) and clears the entry."""
    groups.fetch_nip11 = lambda relay_url, opener=None, timeout=10: dict(NIP11_DOC)
    try:
        client, page = _build_page()
        client.my_pubkey = USER_PK
        client.emit("group-event-received", RELAY, json.dumps(_meta_event()))
        assert page.machine.state == "preview", page.machine.state
        assert not page.post_row.get_visible(), "composer shown to a non-member"
        page.join_btn.emit("clicked")
        signed_join = client.dispatched[0]
        client.emit("publish-result", signed_join["id"], True, "", RELAY, "Group join")
        page.machine.on_membership("member")
        page._render_status()
        assert page.machine.state == "member", page.machine.state
        assert page.post_row.get_visible(), "composer hidden from a member"
        stored = [
            {"id": "a1" * 32, "pubkey": "bb" * 32, "kind": 1},
            {"id": "b2" * 32, "pubkey": USER_PK, "kind": 1},   # own -> excluded
            {"id": "c3" * 32, "pubkey": "cc" * 32, "kind": 7},
        ]
        client._groups_gateway = types.SimpleNamespace(
            get_events=lambda r, g: stored,
            set_membership=lambda r, g, s: None,
        )
        page.post_entry.set_text("hello from gtk")
        page.post_btn.emit("clicked")
        post = client.dispatched[-1]
        assert post["kind"] == 1, post
        assert post["content"] == "hello from gtk"
        assert post.get("sig"), "post dispatched through the signer path"
        assert [t for t in post["tags"] if t[0] == "h"] == [["h", "test-group"]]
        prevs = [t[1] for t in post["tags"] if t[0] == "previous"]
        assert prevs == ["a1" * 4, "c3" * 4], prevs
        assert page.post_entry.get_text() == "", "entry must clear on dispatch"
        print("PASS: composer gates on membership; post = signed kind-1 + h + previous")
    finally:
        groups.fetch_nip11 = _no_nip11


def main():
    Adw.init()
    checks = [
        check_timeline_appends_rows,
        check_activity_kinds_from_live_audit,
        check_dedup_and_bad_events_ignored,
        check_long_subtitle_row_survives,
        check_join_click_publishes_signed_join,
        check_first_search_preview_race,
        check_resolve_failure_shows_retry_state,
        check_retry_recovers_preview,
        check_join_timeout_reverts_ui,
        check_subs_queued_and_flushed_on_relay_up,
        check_composer_member_flow,
    ]
    failed = 0
    for check in checks:
        try:
            check()
        except Exception as e:
            failed += 1
            print("FAIL: %s: %s" % (check.__name__, e))
    if criticals:
        failed += 1
        print("FAIL: GTK criticals captured: %r" % criticals)
    if failed:
        return 1
    print("PASS: all %d group timeline checks green" % len(checks))
    return 0


if __name__ == "__main__":
    sys.exit(main())

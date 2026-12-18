"""GNOSTR-REP: portable reputation reader (Miku proposal P3, approved 2026-12-17).

Wire pattern (reader-only card): addressable feedback events under the
SUBJECT — Mostro rating snapshots (kind 38384, service-signed, `d` = rated
user pubkey, aggregate tags total_reviews/total_rating) and gnostr-native
endorsements (kind 38386, rater-signed, optional rating/t tags). The digest's
NIP-88 cite was wrong (NIP-88 is Polls); Mostro's own docs/code are the
reference (MostroP2P/mostro src/nip33.rs new_rating_event, mostro-core
src/rating.rs Rating.to_tags).

Tier-1 here: real-schnorr fixture events (nostr_utils.sign_event) through
the real verifier path (reputation.parse_feedback_event ->
zaps.request.verify_event_sig), aggregation vectors, the real Database
round-trip, the client REQ shape + TTL dedup, the _handle_event ingest
branch (ast-extracted, house pattern), and the profile_view render +
attribution methods (ast-extracted onto fakes). Tier-2
(test_reputation_gtk_real.py) renders the chip + attribution dialog with
real GTK widgets and captures the PR screenshots.
"""

import ast
import json
import re
import threading
import types
from unittest.mock import MagicMock

import pytest

import gnostr  # noqa: F401 — forces the real module into sys.modules (skill rule)
from gnostr import reputation
from gnostr.database import Database
from gnostr.nostr_utils import compute_event_id, hex_to_npub, sign_event

# conftest's gi mock is fine here; ecdsa is a real host dep (skill: local
# pytest requires python3-ecdsa) — the verifier needs it for real vectors.
ecdsa = pytest.importorskip("ecdsa")

SRC = __import__("pathlib").Path(__file__).resolve().parent.parent / "src" / "gnostr"

SUBJECT = "12" * 32  # valid hex64 (the parser gates the d tag on _HEX64)
# 32-byte (64 hex) secret keys, all well below the secp256k1 group order.
SERVICE_SK = "ab" * 32
RATER_SK = "cd" * 32
RATER2_SK = "ef" * 32


def _pk(sk):
    return (
        ecdsa.SigningKey.from_string(bytes.fromhex(sk), curve=ecdsa.SECP256k1)
        .get_verifying_key()
        .pubkey.point.x()
        .__format__("064x")
    )


SERVICE_PK = _pk(SERVICE_SK)
RATER_PK = _pk(RATER_SK)
RATER2_PK = _pk(RATER2_SK)


def _signed(sk, kind, tags, content="", created_at=1763000000):
    """A real schnorr-signed event (id recomputed by sign_event)."""
    ev = {
        "pubkey": _pk(sk),
        "kind": kind,
        "created_at": created_at,
        "tags": tags,
        "content": content,
    }
    return sign_event(ev, sk)


def _mostro(
    reviews=9,
    rating="4.7",
    subject=SUBJECT,
    sk=SERVICE_SK,
    created_at=1763000000,
    last=None,
):
    tags = [["d", subject]]
    if reviews is not None:
        tags.append(["total_reviews", str(reviews)])
    if rating is not None:
        tags.append(["total_rating", str(rating)])
    if last is not None:
        tags.append(["last_rating", str(last)])
    return _signed(sk, 38384, tags, "", created_at)


def _endorse(
    subject=SUBJECT,
    sk=RATER_SK,
    rating=None,
    etype=None,
    content="",
    created_at=1763000000,
):
    tags = [["d", subject]]
    if rating is not None:
        tags.append(["rating", str(rating)])
    if etype is not None:
        tags.append(["t", etype])
    return _signed(sk, 38386, tags, content, created_at)


# -- parse: Mostro 38384 snapshot vectors ------------------------------------


def test_parse_valid_mostro_snapshot():
    ev = _mostro(reviews=9, rating="4.7", last=5)
    row = reputation.parse_feedback_event(ev)
    assert row is not None
    assert row["subject"] == SUBJECT
    assert row["source"] == SERVICE_PK
    assert row["kind"] == 38384
    assert row["reviews"] == 9
    assert row["avg"] == pytest.approx(4.7)
    assert row["last_rating"] == 5
    assert row["event_id"] == ev["id"]


def test_parse_zero_review_snapshot_is_clean():
    # A snapshot with no reviews yet is valid but contributes nothing.
    row = reputation.parse_feedback_event(_mostro(reviews=0, rating=None))
    assert row is not None and row["reviews"] == 0 and row["avg"] is None


def test_parse_rejects_tampered_sig():
    ev = _mostro()
    ev["content"] = "tampered"  # id/sig now stale
    assert reputation.parse_feedback_event(ev) is None


def test_parse_rejects_forged_pubkey_fields():
    # A lying relay copies the snapshot but flips the d tag (id no longer
    # matches the signed payload -> verifier drops it).
    ev = _mostro()
    ev["tags"] = [["d", "f" * 64]]
    ev["id"] = compute_event_id(ev)  # recompute id, cannot re-sign
    assert reputation.parse_feedback_event(ev) is None


def test_parse_rejects_wrong_kind_and_dirty_d():
    assert (
        reputation.parse_feedback_event(_signed(RATER_SK, 1, [["d", SUBJECT]])) is None
    )
    assert reputation.parse_feedback_event(_signed(RATER_SK, 38384, [])) is None
    assert (
        reputation.parse_feedback_event(_signed(RATER_SK, 38384, [["d", "not-hex"]]))
        is None
    )
    dup = _signed(RATER_SK, 38384, [["d", SUBJECT], ["d", SUBJECT]])
    assert reputation.parse_feedback_event(dup) is None


def test_parse_rejects_out_of_range_numbers():
    assert reputation.parse_feedback_event(_mostro(rating="7.0")) is None
    assert reputation.parse_feedback_event(_mostro(reviews=3, rating=None)) is None
    assert reputation.parse_feedback_event(_mostro(reviews=-1, rating=None)) is None
    assert reputation.parse_feedback_event(_mostro(rating="0")) is None
    assert reputation.parse_feedback_event(_mostro(last=0)) is None


# -- parse: gnostr-native 38386 endorsement vectors ---------------------------


def test_parse_endorsement_full():
    row = reputation.parse_feedback_event(
        _endorse(rating=4, etype="traded", content="smooth trade, fast escrow")
    )
    assert row is not None
    assert row["reviews"] == 1
    assert row["avg"] == 4.0
    assert row["last_rating"] == 4
    assert row["etype"] == "traded"
    assert row["comment"] == "smooth trade, fast escrow"
    assert row["source"] == RATER_PK


def test_parse_endorsement_bare_is_countable_unrated():
    row = reputation.parse_feedback_event(_endorse())
    assert row is not None and row["avg"] is None and row["reviews"] == 1


def test_parse_endorsement_rejects_bad_rating_and_truncates_text():
    assert reputation.parse_feedback_event(_endorse(rating=0)) is None
    assert reputation.parse_feedback_event(_endorse(rating=6)) is None
    long_ev = _endorse(content="x" * 400)
    row = reputation.parse_feedback_event(long_ev)
    assert row is not None and len(row["comment"]) == reputation.MAX_COMMENT_LEN


# -- aggregation vectors --------------------------------------------------------


def _row(source, reviews, avg, created_at, kind=38384, event_id=None):
    return {
        "event_id": event_id or f"{source[:8]}{created_at}",
        "subject": SUBJECT,
        "source": source,
        "kind": kind,
        "reviews": reviews,
        "avg": avg,
        "last_rating": None,
        "created_at": created_at,
        "comment": "",
        "etype": "",
    }


def test_aggregate_latest_snapshot_per_source_wins():
    rows = [
        _row(SERVICE_PK, 2, 3.0, 100),
        _row(SERVICE_PK, 9, 4.7, 200),  # newer snapshot replaces
        _row(RATER_PK, 1, 5.0, 150, kind=38386),
    ]
    agg = reputation.aggregate(rows)
    assert agg["count"] == 10
    assert agg["avg"] == pytest.approx((4.7 * 9 + 5.0) / 10)
    assert [s["source"] for s in agg["sources"]] == [SERVICE_PK, RATER_PK]


def test_aggregate_unrated_endorsements_count_but_not_weight():
    rows = [
        _row(RATER_PK, 1, None, 100, kind=38386),
        _row(RATER2_PK, 1, None, 110, kind=38386),
    ]
    agg = reputation.aggregate(rows)
    assert agg["count"] == 2 and agg["avg"] is None
    assert reputation.chip_label(agg) == "2 endorsements"


def test_aggregate_empty_and_chip_shapes():
    assert reputation.aggregate([]) == {"count": 0, "avg": None, "sources": []}
    assert reputation.chip_label(reputation.aggregate([])) == ""
    one = reputation.aggregate([_row(SERVICE_PK, 1, 5.0, 100)])
    assert reputation.chip_label(one) == "★ 5.0 · 1 rating"
    many = reputation.aggregate([_row(SERVICE_PK, 12, 4.6, 100)])
    assert reputation.chip_label(many) == "★ 4.6 · 12 ratings"


# -- real Database round-trip ---------------------------------------------------


def _patch_glib_dirs(monkeypatch, tmp_path):
    from gi.repository import GLib

    monkeypatch.setattr(
        GLib, "get_user_data_dir", lambda: str(tmp_path / "data"), raising=False
    )


def test_db_roundtrip_and_idempotent_reingest(tmp_path, monkeypatch):
    _patch_glib_dirs(monkeypatch, tmp_path)
    db = Database()
    row = reputation.parse_feedback_event(_mostro())
    assert db.save_reputation_event(row) is None
    assert db.save_reputation_event(row) is None  # replay replaces, no dup
    endorse = reputation.parse_feedback_event(_endorse(rating=5))
    db.save_reputation_event(endorse)
    rows = db.get_reputation_events(SUBJECT)
    assert len(rows) == 2
    assert {r["source"] for r in rows} == {SERVICE_PK, RATER_PK}
    assert db.get_reputation_events("f" * 64) == []


# -- client: fetch_reputation REQ shape + TTL (ast-extract, house pattern) ------

_CLIENT_PATH = SRC / "client.py"
_client_src = _CLIENT_PATH.read_text(encoding="utf-8")


def _client_unbound(method_name):
    tree = ast.parse(_client_src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    ns = {
        "json": json,
        "time": __import__("time"),
        "gnostr": gnostr,
        # __package__ lets the ingest branch's `from . import reputation`
        # resolve inside the exec'd namespace (house exec-ns rule).
        "__package__": "gnostr",
        "GLib": types.SimpleNamespace(idle_add=lambda fn, *a: fn(*a)),
        # Module-level constant _buffer_event reads; parsed from source so
        # the fake can never drift from production.
        "EVENT_BATCH_SIZE": int(
            re.search(r"^EVENT_BATCH_SIZE\s*=\s*(\d+)", _client_src, re.M).group(1)
        ),
    }
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(_CLIENT_PATH), "exec"), ns)
    return ns[method_name]


class FakeRelay:
    def __init__(self):
        self.reqs = []

    def request_once(self, sub_id, filter_dict):
        self.reqs.append((sub_id, filter_dict))


class FakeClient:
    """Minimal self for the reputation paths; unknown methods auto-bind from
    client.py source (house pattern, cf. test_unlike_metrics)."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        try:
            fn = _client_unbound(name)
        except StopIteration:
            raise AttributeError(name)
        bound = fn.__get__(self)
        object.__setattr__(self, name, bound)
        return bound

    def __init__(self):
        self.db = MagicMock()
        self.seen_events = set()
        self.metrics = {}
        self.signals = []
        self.requested_reputation = {}
        self.active_relays = {"r1": FakeRelay()}
        # _buffer_event mutates these on self: pre-assign per the house rule
        # (mutating methods need instance attrs, auto-bind only covers defs).
        self._event_buffer_lock = threading.Lock()
        self._event_buffer = []
        self._flush_scheduled = False

    def emit(self, *a):
        self.signals.append(a)

    def get_ref_id(self, tags):
        return None


def test_fetch_reputation_req_shape_and_ttl():
    c = FakeClient()
    c.fetch_reputation(SUBJECT)
    relay = c.active_relays["r1"]
    assert len(relay.reqs) == 1
    sub_id, f = relay.reqs[0]
    assert sub_id == f"rep_{SUBJECT[:8]}"
    assert f["kinds"] == [38384, 38386]
    # The whole point of the pattern: filter on the SUBJECT via #d, never
    # authors (the signer is the service or the rater).
    assert f["#d"] == [SUBJECT]
    assert "authors" not in f
    # TTL dedup: a second profile open inside the window sends nothing.
    c.fetch_reputation(SUBJECT)
    assert len(relay.reqs) == 1
    c.requested_reputation[SUBJECT] -= 601
    c.fetch_reputation(SUBJECT)
    assert len(relay.reqs) == 2


# -- client: _handle_event ingest branch ----------------------------------------


def test_ingest_valid_feedback_persists_and_emits():
    c = FakeClient()
    ev = _mostro()
    c._handle_event(ev)
    saved = c.db.save_reputation_event.call_args[0][0]
    assert saved["subject"] == SUBJECT and saved["reviews"] == 9
    assert ("reputation-updated", SUBJECT) in c.signals

    c2 = FakeClient()
    c2._handle_event(_endorse(rating=5, etype="traded"))
    saved2 = c2.db.save_reputation_event.call_args[0][0]
    assert saved2["kind"] == 38386 and saved2["avg"] == 5.0
    assert ("reputation-updated", SUBJECT) in c2.signals


def test_ingest_drops_unverified_and_malformed():
    def rep_signals(c):
        # quote-event-received fires for EVERY kind (house contract); only
        # reputation-* emissions would mean the reader ingested the event.
        return [s for s in c.signals if s[0].startswith("reputation-")]

    for ev in (
        _mostro(subject="z" * 64),  # dirty d (not hex)
        _signed(RATER_SK, 38384, []),  # missing d
    ):
        c = FakeClient()
        c._handle_event(ev)
        c.db.save_reputation_event.assert_not_called()
        assert rep_signals(c) == []
    tampered = _mostro()
    tampered["content"] = "tampered"
    c = FakeClient()
    c._handle_event(tampered)
    c.db.save_reputation_event.assert_not_called()
    assert rep_signals(c) == []


def test_ingest_branch_is_reader_only():
    """No writes/publishing in this card: the ingest branch may only save +
    emit — a publish call here would mean the reader is authoring events."""
    tree = ast.parse(_client_src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
    )
    fn = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "_handle_event"
    )
    for node in ast.walk(fn):
        if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name):
            pass
    branch_src = None
    for node in ast.walk(fn):
        if isinstance(node, ast.If):
            head = ast.get_source_segment(_client_src, node)
            if head and "38384" in head.split("\n", 1)[0]:
                # An elif-chain If node spans every LATER branch too (its
                # orelse), so assert only on the branch's own body.
                branch_src = "\n".join(
                    ast.get_source_segment(_client_src, stmt) or ""
                    for stmt in node.body
                )
                break
    assert branch_src is not None, "reputation ingest branch not found in _handle_event"
    assert "publish" not in branch_src
    assert "sign" not in branch_src


# -- client signal contract (source pins) ---------------------------------------


def test_client_signal_and_ttl_source_pins():
    assert (
        '"reputation-updated": (GObject.SignalFlags.RUN_FIRST, None, (str,))'
        in _client_src
    )
    assert "self.requested_reputation = {}" in _client_src


# -- profile_view: wiring pins + render/attribution (ast-extract) ----------------

_VIEW_PATH = SRC / "ui" / "profile_view.py"
_view_src = _VIEW_PATH.read_text(encoding="utf-8")


def test_profile_view_wiring_pins():
    assert "self.main_window.client.fetch_reputation(pubkey)" in _view_src
    assert '"reputation-updated", self._on_reputation_updated' in _view_src
    assert "self.main_window.client.disconnect(self._rep_sig)" in _view_src
    assert "self.rep_box = Gtk.Box(" in _view_src


class FakeBox:
    """Drain-safe fake container (skill: get_first_child/remove loops must
    terminate under fakes)."""

    def __init__(self):
        self.children = []

    def get_first_child(self):
        return self.children[0] if self.children else None

    def remove(self, child):
        self.children.remove(child)

    def append(self, child):
        self.children.append(child)


class FakeButton:
    def __init__(self, label=None, css_classes=None):
        self.label = label
        self.css_classes = css_classes
        self.halign = None
        self.clicked = None

    def set_halign(self, a):
        self.halign = a

    def connect(self, name, fn):
        self.clicked = fn


class FakeGtk:
    Align = types.SimpleNamespace(CENTER="center")
    Button = FakeButton


class FakeAdw:
    ResponseAppearance = types.SimpleNamespace(SUGGESTED="suggested")

    def __init__(self):
        self.dialogs = []

    class _Dialog:
        def __init__(self, heading=None, body=None):
            self.heading = heading
            self.body = body
            self.responses = []
            self.presented_to = None

        def add_response(self, *a):
            self.responses.append(a)

        def set_response_appearance(self, *a):
            pass

        def present(self, parent):
            self.presented_to = parent

    def AlertDialog(self, **kw):
        d = FakeAdw._Dialog(**kw)
        self.dialogs.append(d)
        return d


def _view_unbound(method_name):
    tree = ast.parse(_view_src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ProfileView"
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    adw = FakeAdw()
    ns = {
        "Gtk": FakeGtk,
        "Adw": adw,
        "reputation": reputation,
        "hex_to_npub": hex_to_npub,
    }
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(_VIEW_PATH), "exec"), ns)
    return ns[method_name], adw


class FakeView:
    def __init__(self, rows, collapse_sources=()):
        self.pubkey = SUBJECT
        self.rep_box = FakeBox()
        self.get_realized = lambda: True
        db = MagicMock()
        db.get_reputation_events.return_value = rows
        db.get_profile.return_value = None
        client = MagicMock()
        client.trust_shield_decide.side_effect = lambda pk, event=None: (
            "collapse" if pk in collapse_sources else "normal"
        )
        self.main_window = types.SimpleNamespace(db=db, client=client)

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        fn, _ = _view_unbound(name)
        bound = fn.__get__(self)
        object.__setattr__(self, name, bound)
        return bound


def test_render_chip_aggregates_with_attribution():
    rows = [
        reputation.parse_feedback_event(_mostro()),
        reputation.parse_feedback_event(_endorse(rating=5)),
    ]
    v = FakeView(rows)
    v._render_reputation()
    assert len(v.rep_box.children) == 1
    # weighted: (4.7*9 + 5*1)/10 = 4.73 -> "★ 4.7 · 10 ratings"
    assert v.rep_box.children[0].label == "★ 4.7 · 10 ratings"


def test_render_chip_trust_shield_composition():
    # A source the ladder would collapse contributes nothing (same decision
    # the feed makes for that author).
    rows = [
        reputation.parse_feedback_event(_mostro()),
        reputation.parse_feedback_event(_endorse(rating=5)),
    ]
    v = FakeView(rows, collapse_sources={SERVICE_PK})
    v._render_reputation()
    assert len(v.rep_box.children) == 1
    assert v.rep_box.children[0].label == "★ 5.0 · 1 rating"
    # Every source collapsed -> no chip at all (absent == unverified).
    v2 = FakeView(rows, collapse_sources={SERVICE_PK, RATER_PK})
    v2._render_reputation()
    assert v2.rep_box.children == []


def test_render_chip_absent_without_rows():
    v = FakeView([])
    v._render_reputation()
    assert v.rep_box.children == []


def test_attribution_dialog_lists_sources():
    rows = [
        reputation.parse_feedback_event(_mostro()),
        reputation.parse_feedback_event(_endorse(rating=5, etype="traded")),
    ]
    v, adw = FakeView(rows), None
    render, _ = _view_unbound("_render_reputation")
    render(v)
    assert len(v.rep_box.children) == 1  # chip exists before opening it
    open_dialog, adw = _view_unbound("_open_reputation_dialog")
    agg = reputation.aggregate(rows)
    dialog = open_dialog(v, agg)
    assert dialog.heading == "★ 4.7 · 10 ratings"
    lines = dialog.body.split("\n")
    assert len(lines) == 2
    # Unknown profiles fall back to the npub handle shard.
    assert hex_to_npub(SERVICE_PK)[:16] in lines[0]
    assert "9 ratings" in lines[0]
    assert hex_to_npub(RATER_PK)[:16] in lines[1]
    assert "traded" in lines[1] and "★5" in lines[1]
    assert dialog.presented_to is v.main_window


def test_kind_choice_is_addressable_and_distinct():
    # 38384 is Mostro's rating kind; the gnostr-native kind must be an
    # addressable kind (30000-39999) that is NOT Mostro's adjacent 38385
    # (Mostro info events) and not claimed by any NIP (38383 = NIP-69).
    assert reputation.MOSTRO_RATING_KIND == 38384
    assert 30000 <= reputation.ENDORSE_KIND <= 39999
    assert reputation.ENDORSE_KIND not in (38383, 38384, 38385)

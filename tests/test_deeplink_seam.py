"""MOBILE-ART-P2 tier-1: the open_article_address deep-link seam (V3 vectors).

Extracted-method contract (test_dm_ui_wiring.py / test_nlogpost_card.py
pattern): open_article_address is a pure seam — ast-extract it, run it
against FakeWindow/FakeDb/FakeClient, pin the spec §8 V3 vectors exactly:
DB hit -> True + reader pushed with that card; malformed coordinate ->
False silently with zero pushes; valid miss -> exactly ONE one-shot REQ
with the spec's sub_id/filter shape. Arrival side: on_quote_event_received
opens a pending deep-link reader exactly once and stays inert on duck-typed
windows with no pending set (the test_nlogpost_card FillWindow contract).
"""

import ast
import json
from pathlib import Path

import pytest

from gnostr import main as main_mod

PK = "a" * 64  # the V3 vector pubkey (64*'a' per spec §8)
D = "my-post"
ADDRESS = f"30023:{PK}:{D}"


def _extract_method(module, cls_name, meth_name, extra_ns=None):
    """Exec one method's ClassDef body against a copy of the module globals.

    House pattern: tier-1 seam tests drive the real code without a real
    GTK window — the extracted method runs against duck-typed fakes.
    """
    tree = ast.parse(Path(module.__file__).read_text())
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == cls_name:
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef) and sub.name == meth_name:
                    sub.decorator_list = []
                    ns = dict(vars(module))
                    if extra_ns:
                        ns.update(extra_ns)
                    exec(
                        compile(ast.Module(body=[sub], type_ignores=[]), "<x>", "exec"),
                        ns,
                    )
                    return ns[meth_name]
    raise AssertionError(f"{cls_name}.{meth_name} not found")


def _seam():
    return _extract_method(main_mod, "MainWindow", "open_article_address")


def _handler():
    return _extract_method(main_mod, "MainWindow", "on_quote_event_received")


def article_event(pk=PK, d=D):
    return {
        "id": "c" * 64,
        "pubkey": pk,
        "kind": 30023,
        "created_at": 1798283274,
        "content": "# Body\n\nthe long-form markdown body",
        "tags": [["d", d], ["title", "The Landauer Article"]],
    }


class FakeDb:
    def __init__(self, event=None):
        self.event = event
        self.by_a_calls = []

    def get_event_by_a(self, kind, pk, d):
        self.by_a_calls.append((kind, pk, d))
        return self.event


class FakeClient:
    def __init__(self):
        self.requests = []

    def request_once(self, sub_id, filters):
        self.requests.append((sub_id, filters))


class BoomClient:
    """Client whose request_once raises — REQ-path rollback vector."""

    def request_once(self, sub_id, filters):
        raise RuntimeError("no relays connected")


class FakeWindow:
    def __init__(self, db=None, client=None):
        self.db = db if db is not None else FakeDb()
        self.client = client if client is not None else FakeClient()
        self.readers = []

    def show_article_reader(self, card):
        self.readers.append(card)


class ArrivalWindow:
    """Duck-typed window driving the extracted on_quote_event_received pump:
    no quote_widgets, no event_widgets — only a pending deep-link set."""

    def __init__(self, pending):
        self.event_widgets = {}
        self.readers = []
        self._deeplink_pending = pending

    def show_article_reader(self, card):
        self.readers.append(card)


# --- V3 vector: DB hit opens the reader with that card -------------------------


def test_v3_hit_db_opens_reader():
    ev = article_event()
    db = FakeDb(event=ev)
    win = FakeWindow(db=db)
    assert _seam()(win, ADDRESS) is True
    # §4.3: the DB lookup is exactly get_event_by_a(30023, pubkey, d)
    assert db.by_a_calls == [(30023, PK, D)]
    assert win.client.requests == []  # hit never REQs
    assert len(win.readers) == 1
    card = win.readers[0]
    assert (card.pubkey, card.d, card.title) == (PK, D, "The Landauer Article")
    assert getattr(win, "_deeplink_pending", set()) == set()


# --- V3 vectors: malformed coordinates -> False silently ------------------------

# The spec's three malformed shapes verbatim: '30023:short:slug', '1:hex:x', ''
MALFORMED = ["30023:short:slug", "1:hex:x", ""]


@pytest.mark.parametrize("bad", MALFORMED)
def test_v3_malformed_rejected_silently(bad):
    db = FakeDb()
    win = FakeWindow(db=db)
    assert _seam()(win, bad) is False
    assert db.by_a_calls == []  # rejected before any DB touch
    assert win.client.requests == []  # no push, no REQ
    assert win.readers == []  # zero pushes
    assert not hasattr(win, "_deeplink_pending")  # no state created either


def test_malformed_uppercase_hex_empty_d_nonstring():
    # Uppercase hex is rejected: longform._HEX64 is lowercase-only, so an
    # uppercase coordinate could never hit or match a relay-stored pubkey.
    win = FakeWindow()
    seam = _seam()
    assert seam(win, f"30023:{'A' * 64}:slug") is False
    assert seam(win, f"30023:{PK}:") is False  # empty d-tag
    assert seam(win, None) is False
    assert seam(win, 30023) is False
    assert win.client.requests == []


def test_valid_coordinate_with_colons_in_d():
    # d-tags may contain ':' — split(":", 2) keeps the tail intact.
    d = "a:b:c"
    win = FakeWindow()
    assert _seam()(win, f"30023:{PK}:{d}") is True
    assert win.client.requests[0][1]["#d"] == [d]


# --- V3 vector: valid miss issues exactly ONE one-shot REQ ----------------------


def test_v3_valid_miss_one_req_exact_shape():
    win = FakeWindow(db=FakeDb(event=None))
    assert _seam()(win, ADDRESS) is True  # True = pending, per §4.3
    assert win.readers == []  # reader waits for the arrival pump
    assert win.client.requests == [
        (
            f"deeplink_{D[:8]}",
            {"kinds": [30023], "authors": [PK], "#d": [D], "limit": 1},
        )
    ]  # exactly one, exact shape
    assert win._deeplink_pending == {ADDRESS}


def test_miss_sub_id_is_deeplink_d8():
    win = FakeWindow()
    assert _seam()(win, f"30023:{PK}:landauer-article-1974") is True
    sub_id, _ = win.client.requests[0]
    assert sub_id == "deeplink_landauer"  # f"deeplink_<d8>" per §4.3


def test_valid_miss_uses_longform_article_kind():
    # The REQ pins kind 30023 — same constant longform uses for articles.
    from gnostr import longform

    assert longform.KIND_ARTICLE == 30023


def test_second_open_while_pending_issues_no_second_req():
    win = FakeWindow()
    seam = _seam()
    assert seam(win, ADDRESS) is True
    assert seam(win, ADDRESS) is True
    assert len(win.client.requests) == 1  # exactly-one invariant holds


def test_req_failure_rolls_back_pending():
    win = FakeWindow(client=BoomClient())
    assert _seam()(win, ADDRESS) is False
    assert win._deeplink_pending == set()  # pending discarded on REQ failure
    assert win.readers == []


def test_db_hit_unparseable_row_returns_false():
    ev = article_event()
    ev["tags"] = []  # stored row without a d-tag is not a parseable article
    win = FakeWindow(db=FakeDb(event=ev))
    assert _seam()(win, ADDRESS) is False
    assert win.readers == []
    assert win.client.requests == []


# --- arrival side: on_quote_event_received opens the pending reader ------------


def test_arrival_opens_reader_exactly_once():
    handler = _handler()
    win = ArrivalWindow(pending={ADDRESS})
    ev = article_event()
    handler(win, None, json.dumps(ev))
    assert len(win.readers) == 1
    assert (win.readers[0].pubkey, win.readers[0].d) == (PK, D)
    assert win._deeplink_pending == set()
    handler(win, None, json.dumps(ev))  # relay re-delivery opens nothing more
    assert len(win.readers) == 1


def test_arrival_different_coordinate_stays_pending():
    handler = _handler()
    win = ArrivalWindow(pending={ADDRESS})
    handler(win, None, json.dumps(article_event(d="other-post")))
    assert win.readers == []
    assert win._deeplink_pending == {ADDRESS}


def test_arrival_kind1_leaves_pending_untouched():
    handler = _handler()
    win = ArrivalWindow(pending={ADDRESS})
    ev1 = {"id": "a" * 64, "kind": 1, "pubkey": PK, "content": "hi", "tags": []}
    handler(win, None, json.dumps(ev1))
    assert win.readers == []
    assert win._deeplink_pending == {ADDRESS}


def test_handler_inert_without_pending_set():
    # Regression guard for the duck-typed FillWindow contract
    # (test_nlogpost_card.py): windows without _deeplink_pending are untouched.
    handler = _handler()

    class PlainWindow:
        def __init__(self):
            self.event_widgets = {}

        def _reveal_articles_for_author(self, pk):
            pass

    win = PlainWindow()
    handler(win, None, json.dumps(article_event()))  # no AttributeError
    assert not hasattr(win, "_deeplink_pending")


# --- source guards ---------------------------------------------------------------


def test_seam_present_on_mainwindow_with_contract_signature():
    tree = ast.parse(Path(main_mod.__file__).read_text())
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "MainWindow":
            for sub in node.body:
                if (
                    isinstance(sub, ast.FunctionDef)
                    and sub.name == "open_article_address"
                ):
                    assert sub.args.args[1].arg == "coordinate"
                    assert (
                        isinstance(sub.returns, ast.Name) and sub.returns.id == "bool"
                    )
                    return
    raise AssertionError("MainWindow.open_article_address not found")


def test_feed_dispatcher_still_never_opens_deeplinks():
    # The kind-1 feed pump must not grow the deep-link seam (30023 leak rule,
    # same posture as test_longform_ui's dispatcher guards).
    src = Path(main_mod.__file__).read_text()
    seg = src[
        src.index("def on_event_received") : src.index("def on_quote_event_received")
    ]
    assert "open_article_address" not in seg
    assert "_deeplink_pending" not in seg

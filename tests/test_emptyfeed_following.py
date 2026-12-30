"""GNOSTR-EMPTYFEED (t_7d656db9): a zero-follow 'following' feed swaps the
find-your-people view into the feed area in-place instead of a dead-end
empty timeline.

Tier-1 (headless): the follow-set-empty predicate is imported directly
(service/feed_model.py is GTK-free). The MainWindow/FeedView wiring is
exercised with the house ast-extraction pattern (test_dm_ui_wiring.py):
under the conftest gi mocks MainWindow/FeedView evaluate against a Mock
base, so the real methods are extracted from source and bound to a
lightweight fake self. Real rendering is verified by the tier-2 harness
(test_emptyfeed_gtk_real.py) and on-device screenshots.

Contract points covered:
- predicate: empty follow set True; any follow False; None-safe.
- switch_feed('following'): 0 follows -> discovery swap, NO model feed;
  >=1 follow -> model feed, NO swap (established-account regression pin).
- FeedView.show_discovery: scrolled feed hidden, view parented, idempotent
  re-show; end_feed always restores the scrolled area and detaches.
- _reconcile_emptyfeed_state: flips only on state/predicate mismatch, no-op
  otherwise (no re-subscribe churn, no loop after exactly one follow).
- on_contacts_updated calls the hook guarded (shared-handler rule).
"""

import ast
import os
from types import SimpleNamespace

from gnostr.service.feed_model import follow_set_is_empty

_HERE = os.path.dirname(os.path.abspath(__file__))
_MAIN_PATH = os.path.normpath(os.path.join(_HERE, "..", "src", "gnostr", "main.py"))
_FEED_VIEW_PATH = os.path.normpath(
    os.path.join(_HERE, "..", "src", "gnostr", "ui", "feed_view.py")
)
PUB = "a" * 64
OTHER = "b" * 64


def _class_method(path, class_name, method_name, extra_ns=None):
    """Extract the real <class>.<method> function from source, unbound."""
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    ns = {"follow_set_is_empty": follow_set_is_empty}
    if extra_ns:
        ns.update(extra_ns)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), path, "exec"), ns)
    return ns[method_name]


# ----------------------------------------------------------------- predicate


def test_predicate_empty_follow_set():
    assert follow_set_is_empty([]) is True


def test_predicate_none_safe():
    assert follow_set_is_empty(None) is True


def test_predicate_one_follow_is_not_empty():
    # Edge case from the card: exactly ONE follow is a normal feed.
    assert follow_set_is_empty([PUB]) is False


def test_predicate_many_follows():
    assert follow_set_is_empty([PUB, OTHER]) is False


# ------------------------------------------------------- switch_feed wiring


class _RecWidget:
    def __init__(self):
        self.visible = True

    def set_visible(self, v):
        self.visible = v


class _FakeBox:
    def __init__(self):
        self.children = []
        self.removed = []

    def append(self, w):
        self.children.append(w)

    def remove(self, w):
        self.children.remove(w)
        self.removed.append(w)


class _FakeView:
    """Ducktype of the discovery widget surface show_discovery touches."""

    def __init__(self):
        self.vexpand = False
        self.visible = True

    def set_vexpand(self, v):
        self.vexpand = v

    def set_visible(self, v):
        self.visible = v


class _FakeFeedView:
    """Real swap-slot methods (ast-bound) + recording shell for the rest."""

    def __init__(self):
        self.calls = []
        # real FeedView internals for the extracted methods
        self.box = _FakeBox()
        self._scrolled = _RecWidget()
        self._pill = _RecWidget()
        self._discovery_view = None
        self.show_discovery = _bind(self, "show_discovery")
        self.discovery_active = _bind(self, "discovery_active")
        self._detach_discovery = _bind(self, "_detach_discovery")

        # GNOSTR-CURATE-P1: pill refresh is out of scope for these tests —
        # silent no-op (the exact-match call assertions must not see it).
        self.update_raw_pill = lambda: None
        # FILTER-ICON: reveal-toggle push likewise out of scope here.
        self.update_filter_toggle = lambda: None
        # GNOSTR-EMPTYFEED-PULL: the one-shot empty-pull arm is out of
        # scope for the discovery-branch tests (pinned in
        # test_emptyfeed_autopull.py) — silent no-op for the same reason.
        self.arm_empty_autopull = lambda arm=True: None

    # surface used by MainWindow (the real end_feed needs model/db plumbing;
    # the EMPTYFEED-relevant half — detach + restore — is reproduced exactly)
    def end_feed(self):
        self.calls.append("end_feed")
        self._detach_discovery()
        self._scrolled.set_visible(True)

    def start_model_feed(self, kind):
        self.calls.append(("start_model_feed", kind))


def _bind(fake_self, method_name, path=_FEED_VIEW_PATH, cls="FeedView", extra_ns=None):
    fn = _class_method(path, cls, method_name, extra_ns)
    import functools

    return functools.partial(fn, fake_self)


def _fake_mw(contacts, pub_key=PUB):
    mw = SimpleNamespace()
    mw.pub_key = pub_key
    mw.active_feed_type = "following"
    mw.db = SimpleNamespace(get_following_list=lambda pk: list(contacts))
    mw.subs = []
    mw.zaps = []
    mw.client = SimpleNamespace(
        subscribe=lambda *a, **k: mw.subs.append(a),
        subscribe_zaps=lambda lst: mw.zaps.append(list(lst)),
        # GNOSTR-OUTBOX: switch_feed now routes the following REQ through
        # client.subscribe_following; mirror its flat-mode (outbox OFF)
        # behavior so the 'sub_following' assertion below still holds.
        subscribe_following=lambda contacts, limit=50: mw.subs.append(
            ("sub_following", {"kinds": [1], "authors": list(contacts),
                               "limit": limit})
        ),
    )
    mw.feed_view = _FakeFeedView()
    mw.discovery_shown = 0
    mw._switch_calls = []

    def _show_following_discovery():
        # mirrors the real helper's effect on the fake feed view
        mw.discovery_shown += 1
        mw.feed_view.show_discovery(_FakeView())

    mw._show_following_discovery = _show_following_discovery
    return mw


def _switch_feed(mw, feed_type):
    _class_method(_MAIN_PATH, "MainWindow", "switch_feed")(mw, feed_type)


def test_switch_feed_zero_follows_swaps_discovery():
    mw = _fake_mw([])
    _switch_feed(mw, "following")
    assert mw.feed_view.calls == ["end_feed"]
    assert mw.discovery_shown == 1
    assert mw.feed_view.discovery_active() is True
    # scrolled feed area hidden in-place (feed state, not a pushed page)
    assert mw.feed_view._scrolled.visible is False


def test_switch_feed_with_follows_unchanged():
    # Established-account regression pin: model feed, no swap.
    mw = _fake_mw([OTHER])
    _switch_feed(mw, "following")
    assert mw.feed_view.calls == ["end_feed", ("start_model_feed", "following")]
    assert mw.discovery_shown == 0
    assert mw.feed_view._scrolled.visible is True
    # the following REQ still goes out for the follow set
    assert mw.subs and mw.subs[0][0] == "sub_following"


def test_switch_feed_zero_follows_still_subscribes_zaps():
    # Pre-existing behavior kept: own zaps land even with no follows.
    mw = _fake_mw([])
    _switch_feed(mw, "following")
    assert mw.zaps == [[PUB]]


def test_switch_feed_global_untouched():
    mw = _fake_mw([])
    _switch_feed(mw, "global")
    assert mw.discovery_shown == 0
    assert ("start_model_feed", "global") in mw.feed_view.calls


# ------------------------------------------------------- FeedView swap slot


def test_feed_view_show_discovery_hides_scrolled_and_parents_view():
    fv = _FakeFeedView()
    view = _FakeView()
    fv.show_discovery(view)
    assert fv.discovery_active() is True
    assert view in fv.box.children
    assert view.vexpand is True
    assert fv._scrolled.visible is False
    assert fv._pill.visible is False


def test_feed_view_show_discovery_idempotent_reattach():
    fv = _FakeFeedView()
    view = _FakeView()
    fv.show_discovery(view)
    fv.show_discovery(view)
    assert fv.box.children.count(view) == 1


def test_feed_view_detach_restores_on_next_feed():
    fv = _FakeFeedView()
    view = _FakeView()
    fv.show_discovery(view)
    fv._detach_discovery()
    assert fv.discovery_active() is False
    assert view in fv.box.removed
    assert fv.box.children == []


# ------------------------------------------------- reconcile (transitions)


def _reconcile(mw):
    _class_method(_MAIN_PATH, "MainWindow", "_reconcile_emptyfeed_state")(mw)


def test_reconcile_noop_when_state_matches_empty():
    # discovery shown + still zero follows -> nothing happens (no loop).
    mw = _fake_mw([])
    _switch_feed(mw, "following")
    before = list(mw.feed_view.calls)
    _reconcile(mw)
    assert mw.feed_view.calls == before
    assert mw._switch_calls == []


def test_reconcile_noop_when_state_matches_nonempty():
    mw = _fake_mw([OTHER])
    _reconcile(mw)
    assert mw._switch_calls == []


def test_reconcile_restores_feed_after_first_follow():
    # The "no infinite loop once the user follows exactly one person" edge:
    # discovery shown, follow set becomes non-empty -> one switch_feed,
    # then state matches and further churn is inert.
    mw = _fake_mw([])
    _switch_feed(mw, "following")
    assert mw.feed_view.discovery_active() is True
    mw.db = SimpleNamespace(get_following_list=lambda pk: [OTHER])
    mw.switch_feed = lambda ft: mw._switch_calls.append(ft) or _switch_feed(mw, ft)
    _reconcile(mw)
    assert mw._switch_calls == ["following"]
    assert mw.feed_view.discovery_active() is False
    assert ("start_model_feed", "following") in mw.feed_view.calls
    # second reconcile after the flip: no-op (loop guard)
    n = len(mw.feed_view.calls)
    _reconcile(mw)
    assert len(mw.feed_view.calls) == n
    assert len(mw._switch_calls) == 1


def test_reconcile_redirects_on_unfollow_all():
    # Unfollow-all while the following feed is active -> discovery again.
    mw = _fake_mw([OTHER])
    mw.switch_feed = lambda ft: mw._switch_calls.append(ft) or _switch_feed(mw, ft)
    mw.db = SimpleNamespace(get_following_list=lambda pk: [])
    _reconcile(mw)
    assert mw._switch_calls == ["following"]
    assert mw.feed_view.discovery_active() is True


def test_reconcile_inert_on_other_feeds():
    mw = _fake_mw([])
    mw.active_feed_type = "global"
    mw.switch_feed = lambda ft: mw._switch_calls.append(ft)
    _reconcile(mw)
    assert mw._switch_calls == []


# ------------------------------------------------------- handler wiring pin


def test_contacts_updated_calls_guarded_reconcile():
    # Shared-handler rule: the hook must be getattr-guarded so tier-1
    # ducktypes without the helper survive on_contacts_updated.
    src = open(_MAIN_PATH, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MainWindow"
    )
    fn = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "on_contacts_updated"
    )
    body = ast.dump(fn)
    assert "_reconcile_emptyfeed_state" in body
    # guarded: getattr + callable, not a bare call
    assert "getattr" in body and "callable" in body

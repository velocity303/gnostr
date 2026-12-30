"""GNOSTR-EMPTYFEED-PULL (t_cc5753e9) tier-1: a feed page that opens
rendering zero posts fires the manual-refresh pull path EXACTLY ONCE per
open — and a still-empty result after that pull never re-fires (no relay
hammering). Also covers the sentinel loading state + watchdog restore.

The gi mocks make the imported FeedView/MainWindow classes unconstructable
(house pattern), so the real methods are ast-extracted from source and
bound onto recording fakes. The real end-to-end timer path (arm -> fire ->
pull -> re-render) is covered by tests/test_emptyfeed_autopull_gtk_real.py.
"""

import ast
import functools
import os

from gnostr.service.feed_model import follow_set_is_empty

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FEED_VIEW_PATH = os.path.join(ROOT, "src", "gnostr", "ui", "feed_view.py")
MAIN_PATH = os.path.join(ROOT, "src", "gnostr", "main.py")

OWNER = "c" * 64
FOLLOWEE = "d" * 64


def _class_method(path, class_name, method_name, extra_ns=None):
    """ast-extract the real <class>.<method> from source (importing the
    module would run the app / drag the GResource chain)."""
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    ns = {"__package__": "gnostr"}
    if extra_ns:
        ns.update(extra_ns)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), path, "exec"), ns)
    return ns[method_name]


class FakeGLib:
    """Records timeout_add/source_remove; tests fire timers explicitly."""

    def __init__(self):
        self.timers = {}
        self.removed = []
        self._next = 1

    def timeout_add(self, ms, func):
        tid = self._next
        self._next += 1
        self.timers[tid] = (ms, func)
        return tid

    def source_remove(self, tid):
        self.removed.append(tid)
        return self.timers.pop(tid, None) is not None

    def fire(self, tid):
        _ms, func = self.timers.pop(tid)
        return func()


class FakeWidget:
    """Linked-list node like a real Gtk widget child walk."""

    def __init__(self, name):
        self.name = name
        self._next = None

    def get_next_sibling(self):
        return self._next


class FakeSentinel(FakeWidget):
    def __init__(self):
        super().__init__("sentinel")
        self.label = "You're all caught up"
        self.visible = False

    def set_label(self, label):
        self.label = label

    def set_visible(self, visible):
        self.visible = visible


class FakePostsBox:
    def __init__(self, sentinel):
        self.sentinel = sentinel
        self.kids = [sentinel]

    def add_post(self):
        w = FakeWidget("post%d" % len(self.kids))
        self.kids.insert(-1, w)
        self._relink()
        return w

    def _relink(self):
        for a, b in zip(self.kids, self.kids[1:]):
            a._next = b
        if self.kids:
            self.kids[-1]._next = None

    def get_first_child(self):
        return self.kids[0] if self.kids else None


class FakeView:
    """Host for the ast-extracted FeedView autopull methods."""

    EMPTY_PULL_DELAY_MS = 2000
    EMPTY_PULL_RESTORE_MS = 10000

    def __init__(self, main_window, glib):
        self.main_window = main_window
        self.feed_model = object()  # non-None sentinel value
        self._sentinel = FakeSentinel()
        self.posts_box = FakePostsBox(self._sentinel)
        self._autopull_armed = False
        self._autopull_timer = None
        self._autopull_restore_timer = None
        self.chrome_calls = []
        self.glib = glib
        ns = {"GLib": glib}
        for name in (
            "arm_empty_autopull",
            "_rendered_post_count",
            "_autopull_check",
            "_autopull_restore",
        ):
            method = _class_method(FEED_VIEW_PATH, "FeedView", name, ns)
            setattr(self, name, functools.partial(method, self))

    def _update_chrome(self, backfill=True):
        self.chrome_calls.append(backfill)

    # test helper: what start_model_feed does after sync_window
    def schedule_like_open(self):
        if self._autopull_armed and self._autopull_timer is None:
            self._autopull_timer = self.glib.timeout_add(
                self.EMPTY_PULL_DELAY_MS, self._autopull_check
            )


class RecordingMW:
    """main_window stand-in: records the pull handler calls."""

    def __init__(self, populate=False):
        self.pulls = 0
        self.populate = populate
        self.view = None

    def on_empty_feed_autopull(self):
        self.pulls += 1
        if self.populate and self.view is not None:
            self.view.posts_box.add_post()


def _make_view(mw=None):
    glib = FakeGLib()
    mw = mw or RecordingMW()
    view = FakeView(mw, glib)
    mw.view = view
    return view, mw, glib


# ---------------------------------------------------------------------------
# one-shot semantics
# ---------------------------------------------------------------------------


def test_empty_open_fires_exactly_one_pull():
    view, mw, glib = _make_view()
    view.arm_empty_autopull(True)
    view.schedule_like_open()
    assert len(glib.timers) == 1
    glib.fire(list(glib.timers)[0])
    assert mw.pulls == 1
    # a second empty result within the same open must NOT re-trigger:
    # the arm was consumed and no new autopull timer was scheduled (the
    # only timer left is the blank-after-pull sentinel watchdog)
    assert view._autopull_timer is None
    assert view._autopull_restore_timer is not None
    view._autopull_check()
    assert mw.pulls == 1


def test_populated_open_does_not_pull():
    view, mw, glib = _make_view()
    view.posts_box.add_post()
    view.arm_empty_autopull(True)
    view.schedule_like_open()
    glib.fire(list(glib.timers)[0])
    assert mw.pulls == 0
    # arm retired even though nothing fired
    assert view._autopull_armed is False


def test_arm_false_suppresses():
    view, mw, glib = _make_view()
    view.arm_empty_autopull(False)
    view.schedule_like_open()
    assert not glib.timers
    view._autopull_check()
    assert mw.pulls == 0


def test_rearm_cancels_pending_timer():
    view, _mw, glib = _make_view()
    view.arm_empty_autopull(True)
    view.schedule_like_open()
    old = list(glib.timers)[0]
    view.arm_empty_autopull(True)  # a new open replaces the pending check
    assert old in glib.removed
    assert view._autopull_armed is True


def test_torn_down_feed_retires():
    view, mw, glib = _make_view()
    view.arm_empty_autopull(True)
    view.feed_model = None
    view._autopull_check()
    assert mw.pulls == 0


def test_fallback_to_manual_refresh_handler():
    class OldMW:
        def __init__(self):
            self.calls = 0

        def on_refresh_clicked(self):
            self.calls += 1

    mw = OldMW()
    glib = FakeGLib()
    view = FakeView(mw, glib)
    view.arm_empty_autopull(True)
    view._autopull_check()
    assert mw.calls == 1


# ---------------------------------------------------------------------------
# loading indicator + watchdog
# ---------------------------------------------------------------------------


def test_loading_shown_while_still_blank():
    view, mw, glib = _make_view()  # pull leaves the box empty
    view.arm_empty_autopull(True)
    view._autopull_check()
    assert mw.pulls == 1
    assert view._sentinel.label == "Loading…"
    assert view._sentinel.visible is True
    assert view._autopull_restore_timer is not None


def test_no_loading_when_pull_populates():
    view, mw, glib = _make_view(RecordingMW(populate=True))
    view.arm_empty_autopull(True)
    view._autopull_check()
    assert mw.pulls == 1
    assert view._sentinel.visible is False
    assert view._autopull_restore_timer is None


def test_watchdog_restores_chrome():
    view, _mw, glib = _make_view()
    view.arm_empty_autopull(True)
    view._autopull_check()
    assert view._sentinel.label == "Loading…"
    glib.fire(view._autopull_restore_timer)
    assert view._sentinel.label == "You're all caught up"
    assert view._autopull_restore_timer is None
    # chrome handed back WITHOUT a new engagement REQ
    assert view.chrome_calls == [False]


# ---------------------------------------------------------------------------
# MainWindow side (main.py, ast-extracted)
# ---------------------------------------------------------------------------


class FakeClient:
    def __init__(self):
        self.checks = 0
        self.subs = []

    def check_connections(self):
        self.checks += 1

    def subscribe(self, *args, **kwargs):
        self.subs.append(args)

    def subscribe_following(self, contacts, limit=50):
        self.subs.append(("following", limit))

    def subscribe_zaps(self, lst):
        self.subs.append(("zaps",))


class FakeFeedView:
    def __init__(self):
        self.arms = []
        self.opens = []
        self.ends = 0

    def update_raw_pill(self):
        pass

    def update_filter_toggle(self):
        pass

    def end_feed(self):
        self.ends += 1

    def arm_empty_autopull(self, arm=True):
        self.arms.append(arm)

    def start_model_feed(self, kind):
        self.opens.append(kind)


class FakeMW:
    def __init__(self, contacts=(FOLLOWEE,)):
        self.pub_key = OWNER
        self.active_feed_type = "global"
        self.client = FakeClient()
        self.db = type("DB", (), {"get_following_list": lambda s, o: list(contacts)})()
        self.feed_view = FakeFeedView()
        self.switch_calls = []
        self.flags_during_switch = []
        self.discovery_shown = 0

    def switch_feed(self, feed_type):
        self.switch_calls.append(feed_type)
        self.flags_during_switch.append(getattr(self, "_autopull_in_progress", False))

    def _show_following_discovery(self):
        self.discovery_shown += 1


def _bind(mw, name, path=MAIN_PATH, extra_ns=None):
    method = _class_method(path, "MainWindow", name, extra_ns)
    setattr(mw, name, functools.partial(method, mw))


def test_autopull_body_pulls_once_with_guard():
    mw = FakeMW()
    _bind(mw, "on_empty_feed_autopull")
    mw.on_empty_feed_autopull()
    assert mw.client.checks == 1
    assert mw.switch_calls == ["global"]
    # the switch_feed performed by the pull saw the in-progress flag...
    assert mw.flags_during_switch == [True]
    # ...and it is cleared afterwards
    assert getattr(mw, "_autopull_in_progress", False) is False


def test_switch_feed_arms_per_open():
    mw = FakeMW()
    _bind(mw, "switch_feed", extra_ns={"follow_set_is_empty": follow_set_is_empty})
    mw.switch_feed("global")
    assert mw.feed_view.arms == [True]
    assert mw.feed_view.opens == ["global"]


def test_switch_feed_in_progress_pass_does_not_rearm():
    mw = FakeMW()
    _bind(mw, "switch_feed", extra_ns={"follow_set_is_empty": follow_set_is_empty})
    mw._autopull_in_progress = True
    mw.switch_feed("global")
    assert mw.feed_view.arms == [False]


def test_switch_feed_discovery_branch_never_arms():
    mw = FakeMW(contacts=[])
    _bind(mw, "switch_feed", extra_ns={"follow_set_is_empty": follow_set_is_empty})
    mw.switch_feed("following")
    assert mw.discovery_shown == 1
    assert mw.feed_view.arms == []
    assert mw.feed_view.opens == []


# ---------------------------------------------------------------------------
# GNOSTR-FEEDFIX (t_db2e0171): an exhausted empty feed shows the empty state,
# never a dead blank viewport; a throwing pull still arms the watchdog.
# ---------------------------------------------------------------------------


class FakePill:
    def __init__(self):
        self.label = ""
        self.visible = False

    def set_label(self, label):
        self.label = label

    def set_visible(self, visible):
        self.visible = visible


class FakeModel:
    def __init__(self, exhausted, event_ids, new_ids=()):
        self.exhausted = exhausted
        self.event_ids = list(event_ids)
        self.new_ids = list(new_ids)


class ChromeHost:
    """Minimal host for the ast-extracted FeedView._update_chrome."""

    def __init__(self, model):
        self.feed_model = model
        self._pill = FakePill()
        self._sentinel = FakeSentinel()
        self.backfill_calls = []

    def _maybe_engagement_backfill(self, ids):
        self.backfill_calls.append(list(ids))


def _update_chrome(host, backfill=True):
    method = _class_method(FEED_VIEW_PATH, "FeedView", "_update_chrome")
    method(host, backfill)


def test_update_chrome_empty_exhausted_shows_empty_state():
    # The reported regression: a feed that loaded ZERO events (relays
    # erroring / fresh sync) rendered a dead blank box because the old
    # guard hid the sentinel whenever event_ids was empty.
    host = ChromeHost(FakeModel(exhausted=True, event_ids=[]))
    _update_chrome(host, backfill=False)
    assert host._sentinel.visible is True
    assert host._sentinel.label == "You're all caught up"


def test_update_chrome_nonempty_exhausted_shows_sentinel():
    host = ChromeHost(FakeModel(exhausted=True, event_ids=["a" * 64]))
    _update_chrome(host, backfill=False)
    assert host._sentinel.visible is True


def test_update_chrome_not_exhausted_hides_sentinel():
    # Mid-load (not settled) must stay hidden — no premature empty state.
    host = ChromeHost(FakeModel(exhausted=False, event_ids=[]))
    _update_chrome(host, backfill=False)
    assert host._sentinel.visible is False


def test_throwing_pull_still_arms_watchdog():
    # A relay error surfacing through the pull must not abort the sentinel
    # path: the loading state + watchdog still arm, so the sentinel always
    # resolves within the watchdog instead of sticking dead.
    class RaisingMW(RecordingMW):
        def on_empty_feed_autopull(self):
            self.pulls += 1
            raise RuntimeError("relay exploded")

    view, mw, glib = _make_view(RaisingMW())
    view.arm_empty_autopull(True)
    view._autopull_check()  # must not propagate the handler exception
    assert mw.pulls == 1
    assert view._sentinel.label == "Loading…"
    assert view._sentinel.visible is True
    assert view._autopull_restore_timer is not None
    # and the watchdog resolves it back to the empty state
    glib.fire(view._autopull_restore_timer)
    assert view._autopull_restore_timer is None
    assert view._sentinel.label == "You're all caught up"

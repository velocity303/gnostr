"""Slice D tier-1 vectors (link-enrichment-v1 §6.3): the ThumbScheduler
debounce + visibility contract, headless with a fake timer — the
test_scroll_gate.py pattern (decision layer GTK-free by injection).

Also pins the reader wiring as tier-1 source guards (the gtk_real harness
test_link_thumb_gtk_real.py covers the real-widget behavior).
"""

import os

from gnostr.ui.thumb_scheduler import SCROLL_SETTLE_MS, ThumbScheduler

_SRC = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr")
)


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------


class FakeTimer:
    """Records scheduled one-shots; tests fire them manually."""

    def __init__(self):
        self.scheduled = []  # [(ms, cb, handle)]
        self.cancelled = 0

    def schedule(self, ms, callback):
        handle = object()
        self.scheduled.append((ms, callback, handle))
        return handle

    def cancel(self, handle):
        self.cancelled += 1
        self.scheduled = [s for s in self.scheduled if s[2] is not handle]

    def fire_all(self):
        pending, self.scheduled = self.scheduled, []
        for _ms, cb, _h in pending:
            cb()


class FakeAdj:
    def __init__(self):
        self.handlers = {}

    def connect(self, signal, handler):
        self.handlers.setdefault(signal, []).append(handler)

    def tick(self, signal="value-changed"):
        for h in self.handlers.get(signal, []):
            h(self)


class FakeScrolled:
    def __init__(self, height=600):
        self._height = height
        self.adj = FakeAdj()

    def get_vadjustment(self):
        return self.adj

    def get_height(self):
        return self._height


class FakeCard:
    def __init__(self, y, height=68, alive=True):
        self.y = y
        self._height = height
        self.alive = alive
        self.fetched = 0

    def get_parent(self):
        return object() if self.alive else None

    def translate_coordinates(self, _widget, _x, _y):
        return (0, self.y) if self._height > 0 else None

    def get_height(self):
        return self._height

    def ensure_thumb(self):
        self.fetched += 1


def _sched(height=600):
    scrolled = FakeScrolled(height)
    timer = FakeTimer()
    return ThumbScheduler(scrolled, timer=timer), scrolled, timer


# ---------------------------------------------------------------------------
# debounce (the §6.3 contract)
# ---------------------------------------------------------------------------


def test_settle_ms_is_150():
    assert SCROLL_SETTLE_MS == 150  # spec §6.3


def test_debounce_coalesces_ticks():
    sched, _scrolled, timer = _sched()
    card = FakeCard(100)
    sched.register(card)
    for _ in range(5):  # a scroll flick: five ticks
        sched.note_scroll()
    assert len(timer.scheduled) == 1  # one pending one-shot, not five
    assert timer.cancelled == 4
    timer.fire_all()
    assert card.fetched == 1  # exactly one sweep


def test_zero_fetch_during_scroll():
    sched, _scrolled, timer = _sched()
    card = FakeCard(100)
    sched.register(card)
    for _ in range(10):
        sched.note_scroll()
    assert card.fetched == 0  # nothing fetched while ticks keep arriving
    timer.fire_all()
    assert card.fetched == 1  # ...only after the settle


def test_value_changed_wires_the_debounce():
    sched, scrolled, timer = _sched()
    card = FakeCard(100)
    sched.register(card)
    scrolled.adj.tick("value-changed")
    scrolled.adj.tick("value-changed")
    assert len(timer.scheduled) == 1
    assert timer.scheduled[0][0] == SCROLL_SETTLE_MS
    assert card.fetched == 0
    timer.fire_all()
    assert card.fetched == 1


def test_changed_signal_also_debounces():
    # "changed" fires when `upper` grows at first allocation (map-time) —
    # it must feed the same debounce so the initial sweep is not blind.
    sched, scrolled, timer = _sched()
    card = FakeCard(100)
    sched.register(card)
    scrolled.adj.tick("changed")
    assert len(timer.scheduled) == 1
    timer.fire_all()
    assert card.fetched == 1


def test_settle_is_one_shot_and_rearms():
    sched, _scrolled, timer = _sched()
    sched.register(FakeCard(100))
    sched.note_scroll()
    timer.fire_all()
    assert timer.scheduled == []  # nothing left armed
    sched.note_scroll()
    assert len(timer.scheduled) == 1  # re-armed


# ---------------------------------------------------------------------------
# visibility: viewport +/- one viewport height (scan_viewport pattern)
# ---------------------------------------------------------------------------


def test_visibility_window_one_viewport_margin():
    sched, _scrolled, _timer = _sched(height=600)
    # visible band: y < 600 + 600 and y + 68 > -600
    inside = [FakeCard(100), FakeCard(1150), FakeCard(-500), FakeCard(0)]
    outside = [FakeCard(1300), FakeCard(-700)]
    for c in inside + outside:
        sched.register(c)
    sched.sweep()
    assert all(c.fetched == 1 for c in inside)
    assert all(c.fetched == 0 for c in outside)


def test_unlaid_out_widgets_are_not_visible():
    sched, _scrolled, _timer = _sched()
    no_alloc = FakeCard(100, height=0)  # translate -> None (unmapped)
    sched.register(no_alloc)
    sched.sweep()
    assert no_alloc.fetched == 0  # retried on the next settle sweep


def test_dead_cards_pruned():
    sched, _scrolled, _timer = _sched()
    gone = FakeCard(100, alive=False)
    live = FakeCard(200)
    sched.register(gone)
    sched.register(live)
    sched.sweep()
    assert gone.fetched == 0
    assert live.fetched == 1
    assert sched._cards == [live]  # dead ref dropped


def test_ensure_thumb_idempotent_across_sweeps():
    sched, _scrolled, _timer = _sched()
    card = FakeCard(100)
    sched.register(card)
    sched.sweep()
    sched.sweep()
    assert card.fetched == 2  # scheduler may re-ask; the CARD dedupes
    # (LinkCard.ensure_thumb guards with _thumb_requested — pinned below)


# ---------------------------------------------------------------------------
# wiring source guards (tier-1 mirror of the gtk_real harness contract)
# ---------------------------------------------------------------------------


def _read(rel):
    with open(os.path.join(_SRC, rel)) as f:
        return f.read()


def test_link_card_ensure_thumb_contract():
    src = _read("ui/link_card.py")
    assert "def ensure_thumb(self):" in src
    assert "if self._thumb_requested:" in src  # idempotent
    assert "thumb_url" in src  # only services with a deterministic thumb URL
    assert "ImageLoader.load_thumb(" in src
    # the swap overlays the fixed slot (zero layout shift), never re-packs
    assert "add_overlay(pic)" in src
    assert "set_size_request(THUMB_WIDTH, THUMB_HEIGHT)" in src


def test_reader_wires_scheduler_per_scroll_window():
    src = _read("ui/articles_page.py")
    assert "ThumbScheduler(scroll)" in src  # one per reader scroll window
    assert 'connect("map"' in src and "note_scroll()" in src  # one sweep on map
    # S6 lifted the block builder to module-level render_blocks; the reader
    # hands its scheduler through the thumb_scheduler kwarg.
    assert "thumb_scheduler.register(card)" in src  # cards register at build
    assert 'thumb_scheduler=getattr(self, "_thumb_scheduler", None)' in src


def test_image_loader_thumb_budget_wiring():
    src = _read("renderer.py")
    assert "def load_thumb(" in src
    assert "_THUMB_TIMEOUT_S = 10" in src
    assert "_THUMB_MAX_BYTES = 512 * 1024" in src
    assert "new_from_filename" in src  # disk hit decodes via filename
    assert "mark_negative" in src

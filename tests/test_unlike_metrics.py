"""NIP-25 unlike regression (engagement audit t_f330cafe item 1).

client.py's metrics counter incremented ``likes`` for EVERY kind-7 event,
so a ``"-"`` unlike (NIP-25 retraction) inflated the like count — and
gnostr's own unlikes came back as likes when the thread was re-opened.
The counter must skip ``content == "-"`` while ``"+"`` and emoji
reactions still increment.

NostrClient subclasses the mocked GObject under conftest, so these tests
ast-extract the real ``_handle_event`` from client.py and bind it to a
fake self (house pattern, cf. tests/test_follow_sync.py).
"""

import ast
import os
import threading
import types
from unittest.mock import MagicMock

import gnostr.nip51  # noqa: F401  (elif-chain in _handle_event reads gnostr.nip51)

_CLIENT_PATH = os.path.normpath(
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr", "client.py"
    )
)

_client_src = open(_CLIENT_PATH, encoding="utf-8").read()

# module-level constants (EVENT_BATCH_SIZE, ...) that extracted methods
# reference; exec'd from source so values never drift (test_follow_sync pattern).
_MODULE_CONSTS = {}
for _node in ast.parse(_client_src).body:
    if isinstance(_node, ast.Assign) and any(
        isinstance(t, ast.Name) and t.id.startswith("EVENT_BATCH")
        for t in _node.targets
    ):
        exec(
            compile(ast.Module(body=[_node], type_ignores=[]), _CLIENT_PATH, "exec"),
            _MODULE_CONSTS,
        )


def _unbound(method_name):
    """Extract the real function object for NostrClient.<method_name> from
    client.py source without importing it under the mocked GObject."""
    import json as _json
    import time as _time

    tree = ast.parse(_client_src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    mod = ast.Module(body=[fn], type_ignores=[])
    ns = {
        "json": _json,
        "time": _time,
        "threading": __import__("threading"),
        "gnostr": __import__("gnostr"),
        "GLib": types.SimpleNamespace(idle_add=lambda fn, *a: fn(*a)),
        **_MODULE_CONSTS,
    }
    exec(compile(mod, _CLIENT_PATH, "exec"), ns)
    return ns[method_name]


class FakeClient:
    """Minimal self for the kind-7 metrics path. Unknown real methods are
    auto-bound from client.py source on first access (house pattern)."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        try:
            fn = _unbound(name)
        except StopIteration:
            raise AttributeError(name)
        bound = fn.__get__(self)
        object.__setattr__(self, name, bound)
        return bound

    def __init__(self):
        self.db = MagicMock()
        self.my_pubkey = "a" * 64
        self.my_privkey = "b" * 64
        self.seen_events = set()
        self.metrics = {}
        self.signals = []
        # buffer state for _buffer_event/_flush_event_buffer (auto-bound)
        self._event_buffer = []
        self._event_buffer_lock = threading.Lock()
        self._flush_scheduled = False

    def emit(self, *a):
        self.signals.append(a)

    def _log_relay(self, line):
        pass

    def _merge_relays(self, urls):
        pass


TARGET = "t" * 64
_counter = [0]


def _reaction(content, target=TARGET, kind=7):
    """A kind-7 reaction event with a unique id (dedup is id-keyed)."""
    _counter[0] += 1
    return {
        "id": f"{_counter[0]:064x}",
        "pubkey": "d" * 64,
        "created_at": 1700000000,
        "kind": kind,
        "tags": [["e", target], ["p", "a" * 64]],
        "content": content,
    }


def _likes(client):
    return client.metrics.get(TARGET, {}).get("likes", 0)


def test_unlike_does_not_count_as_like():
    """THE regression: a '-' reaction must not move the like count."""
    c = FakeClient()
    c._handle_event(_reaction("-"))
    assert _likes(c) == 0


def test_unlike_emits_no_metrics_update():
    """A lone unlike must not fire metrics-updated (nothing changed)."""
    c = FakeClient()
    c._handle_event(_reaction("-"))
    assert not any(s[0] == "metrics-updated" for s in c.signals)


def test_unlike_cannot_drive_count_negative():
    """Skip (not decrement): a '-' arriving with no '+' in this session
    (the like predates app start) must floor at 0, never go negative."""
    c = FakeClient()
    for _ in range(3):
        c._handle_event(_reaction("-"))
    assert _likes(c) == 0


def test_plus_like_still_counts():
    c = FakeClient()
    c._handle_event(_reaction("+"))
    assert _likes(c) == 1
    assert any(s[0] == "metrics-updated" for s in c.signals)


def test_emoji_reaction_rides_reactions_tally():
    """EMOJI-TALLY (audit t_f330cafe item 3): an emoji reaction must NOT
    fold into the heart integer anymore — it lands in the per-emoji
    'reactions' tally (VS16-normalized key) and fires reactions-updated.
    This supersedes the old 'emoji counts as a like' behavior the #126
    fix preserved; the audit's 24h probe (710 emoji vs 678 '+') is the
    rationale."""
    c = FakeClient()
    c._handle_event(_reaction("\u2764\ufe0f"))
    assert _likes(c) == 0
    assert c.metrics[TARGET]["reactions"] == {"\u2764": 1}
    rx_signals = [s for s in c.signals if s[0] == "reactions-updated"]
    assert rx_signals and rx_signals[0][1] == TARGET
    import json as _json

    assert _json.loads(rx_signals[0][2]) == {"\u2764": 1}
    assert not any(s[0] == "metrics-updated" for s in c.signals)


def test_like_then_unlike_nets_to_zero():
    """Rebase-port semantics (t_a13738ef stacking of #126 x #129): once the
    metrics base is DB-seeded (engagement_tallies_for_events resolves
    latest-per-author), decrementing a retraction is the consistent live
    semantics — a like followed by its own '-' now nets to zero instead of
    the pre-seeding documented skip (the old behavior resurfaced gnostr's
    own unlikes as likes on thread reopen). The negative-count guard
    survives: the decrement applies only when the count is above zero."""
    c = FakeClient()
    c._handle_event(_reaction("+"))
    c._handle_event(_reaction("-"))
    assert _likes(c) == 0


def test_repost_counter_unaffected():
    """Guard the elif-chain: kind 6 still increments reposts."""
    c = FakeClient()
    c._handle_event(_reaction("", kind=6))
    assert c.metrics[TARGET]["reposts"] == 1

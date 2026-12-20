"""t_9776bfb7: AdwToastOverlay width overflow + publish-skip notice spam.

FLX1 log evidence (2026-12-12): repeated "AdwToastOverlay ... exceeds
MainWindow width: requested 650 px, 540 px available" plus ~20
"publish skipped: relay not connected" lines across 19 relays.

Two fixes guarded here:

1. Toast width clamp — every toast routed through MainWindow.add_toast
   gets its title clamped (toast_text.clamp_toast_title, gi-free), and
   the failure card's headline/body/state carry the G13 wrap contract
   (WORD_CHAR + max_width_chars(1)) so no publish-failure text can
   force AdwToastOverlay's width request past the 540 px viewport.

2. Publish fan-out filters disconnected relays BEFORE Relay.publish()
   (which printed once per relay); the fan-out now emits at most one
   aggregated skip line per publish.

Tier-1 only: the clamp is a pure module, the fan-out test AST-extracts
NostrClient.publish onto a fake (house pattern — conftest mocks gi).
"""

import ast
import io
import os
import types
from contextlib import redirect_stdout

import gnostr  # real package (gi-free attributes used below)

from gnostr.toast_text import clamp_toast_title

_SRC = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr")
)


# --- 1. toast title clamp (pure) ---------------------------------------------


def test_short_titles_pass_through_unchanged():
    for title in (
        "Post Published",
        "Copied npub",
        "Failed to Publish Post",
        "Could not save (settings schema unavailable)",
    ):
        assert clamp_toast_title(title) == title


def test_long_title_is_bounded():
    long_title = (
        "Publish failed: relay rejected our event: too many events in the "
        "last minute: please wait a bit before sending a new event"
    )
    out = clamp_toast_title(long_title)
    assert len(out) <= 89  # max_total + ellipsis
    assert out.endswith("…")
    assert long_title.startswith(out[:-1])


def test_long_token_is_cut():
    token = "a" * 64
    out = clamp_toast_title(f"sig invalid for {token}")
    assert token not in out
    for tok in out.split(" "):
        assert len(tok) <= 32


def test_empty_and_none_safe():
    assert clamp_toast_title("") == ""
    assert clamp_toast_title(None) is None


# --- 2. every toast routes through the clamped helper ------------------------


def test_main_window_add_toast_applies_clamp():
    src = open(os.path.join(_SRC, "main.py"), encoding="utf-8").read()
    cls = next(
        n
        for n in ast.parse(src).body
        if isinstance(n, ast.ClassDef) and n.name == "MainWindow"
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "add_toast"
    )
    body = ast.dump(fn)
    assert (
        "clamp_toast_title" in body
    ), "MainWindow.add_toast must clamp titles before the overlay sees them"


def test_no_overlay_bypass_outside_helper():
    """No widget may call toast_overlay.add_toast directly — that bypasses
    the width clamp. Only MainWindow.add_toast itself may touch the
    overlay."""
    offenders = []
    for root, _dirs, files in os.walk(_SRC):
        for name in files:
            if not name.endswith(".py"):
                continue
            path = os.path.join(root, name)
            for i, line in enumerate(open(path, encoding="utf-8"), 1):
                if ".toast_overlay.add_toast(" in line:
                    if path.endswith("main.py"):
                        continue  # MainWindow.add_toast's own line
                    offenders.append(f"{path}:{i}")
    assert not offenders, f"toasts bypassing the clamped helper: {offenders}"


# --- 3. failure card carries the G13 wrap contract ---------------------------


def test_failure_card_labels_wrap_contract():
    """headline/body/state must use Pango WORD_CHAR + max_width_chars(1):
    a long unbreakable token in publish-failure text would otherwise set
    the label MIN width to the token width and stretch AdwToastOverlay
    past the 540 px viewport (the exact FLX1 warning mechanism)."""
    src = open(os.path.join(_SRC, "ui", "failure_card.py"), encoding="utf-8").read()
    for label in ("_headline", "_body", "_state", "_details_label"):
        assert f"{label}.set_wrap_mode(Pango.WrapMode.WORD_CHAR)" in src, label
        assert f"{label}.set_max_width_chars(1)" in src, label


def test_no_gtk_wrapmode_on_labels():
    """Gtk.WrapMode is the GTK3 legacy enum; passing it to
    GtkLabel.set_wrap_mode silently disables the G13 wrap contract
    (label min width becomes the full natural width — measured 756 px
    vs 17 px on GTK 4.20.4). Only Pango.WrapMode is valid for labels;
    Gtk.WrapMode.WORD on Gtk.TextView is fine and not matched here."""
    offenders = []
    for root, _dirs, files in os.walk(_SRC):
        for name in files:
            if not name.endswith(".py"):
                continue
            path = os.path.join(root, name)
            for i, line in enumerate(open(path, encoding="utf-8"), 1):
                if "Gtk.WrapMode.WORD_CHAR" in line:
                    offenders.append(f"{path}:{i}")
    assert not offenders, f"wrong wrap enum (use Pango.WrapMode): {offenders}"


# --- 4. publish fan-out: one aggregated notice, no per-relay spam ------------

_CLIENT_PATH = os.path.join(_SRC, "client.py")


def _client_globals():
    src = open(_CLIENT_PATH, encoding="utf-8").read()
    ns = {"__name__": "gnostr.client", "__package__": "gnostr"}
    exec(compile(ast.parse(src), _CLIENT_PATH, "exec"), ns)
    ns["GLib"] = types.SimpleNamespace(
        idle_add=lambda fn, *a: fn(*a),
        timeout_add=lambda ms, fn, *a: None,
        timeout_add_seconds=lambda s, fn, *a: 1,
        source_remove=lambda t: None,
        get_user_config_dir=lambda: "/tmp/gnostr-test",
    )
    return ns


_NS = _client_globals()


def _publish_unbound():
    src = open(_CLIENT_PATH, encoding="utf-8").read()
    cls = next(
        n
        for n in ast.parse(src).body
        if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "publish"
    )
    ns = dict(_NS)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), _CLIENT_PATH, "exec"), ns)
    return ns["publish"]


class _FakeRelay:
    def __init__(self, connected):
        self.is_connected = connected
        self.published = []

    def publish(self, event):
        self.published.append(event)
        return True


class _FakeClient:
    def __init__(self, relays):
        self.relays = relays
        self.relay_entries = None
        self._publish_totals = {}
        self.log_lines = []

    def _write_relays(self):
        return self.relays

    def _log_relay(self, line):
        self.log_lines.append(line)


def _event():
    return {"id": "ab" * 32, "kind": 1, "content": "hello"}


def test_disconnected_relays_never_see_publish_and_notice_is_aggregated():
    relays = {f"wss://down{i}.example": _FakeRelay(False) for i in range(18)}
    up = _FakeRelay(True)
    relays["wss://up.example"] = up
    client = _FakeClient(relays)

    buf = io.StringIO()
    with redirect_stdout(buf):
        sent = _publish_unbound()(client, _event())
    printed = buf.getvalue()

    assert sent == {"wss://up.example"}
    assert up.published == [_event()]
    for url, r in relays.items():
        if url == "wss://up.example":
            continue
        assert r.published == [], f"disconnected relay {url} was published to"
    # No per-relay skip spam: Relay.publish() was never reached, so its
    # 'publish skipped' print never fired.
    assert "publish skipped" not in printed
    # At most ONE aggregated notice naming the reason and the count.
    skip_lines = [ln for ln in client.log_lines if "gate skipped" in ln]
    assert len(skip_lines) == 1, client.log_lines
    assert "relay-not-connected" in skip_lines[0]
    assert "18" in skip_lines[0]


def test_all_connected_produces_no_skip_notice():
    relays = {f"wss://up{i}.example": _FakeRelay(True) for i in range(3)}
    client = _FakeClient(relays)
    sent = _publish_unbound()(client, _event())
    assert sent == set(relays)
    assert not [ln for ln in client.log_lines if "gate skipped" in ln]


def test_fakes_without_is_connected_still_publish():
    """Harness fakes that lack the attribute (getattr default True) keep
    the pre-fix behavior — no silent drop."""

    class _NoAttrRelay:
        def __init__(self):
            self.published = []

        def publish(self, event):
            self.published.append(event)
            return True

    r = _NoAttrRelay()
    client = _FakeClient({"wss://legacy.example": r})
    sent = _publish_unbound()(client, _event())
    assert sent == {"wss://legacy.example"}
    assert r.published == [_event()]

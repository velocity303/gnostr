"""GNOSTR-DMNAV tier-1: DM counterparty -> profile navigation + copy npub.

Real friction fixed: an OTP DM from a never-followed peer (nostrcheck.me) had
no way to reach the sender's profile or copy their npub.

Contracts pinned here (headless; mock-gi per conftest):
- the identity block (avatar + name + npub) in both DM views is a button
  whose click opens the counterparty profile via MainWindow.show_profile
  (which fires client.fetch_profile -> works for non-follows);
- long-press (touch) / right-click (desktop) open the peer menu with exactly
  View Profile / Copy npub / Copy pubkey (hex);
- a tap released right after a long-press NEVER activates the row or the
  identity button (suppression window);
- copy uses the house Gdk.ContentProvider idiom (test_clipboard_api scans
  this file too) and toasts;
- the DM views' row-activation handlers honour the suppression flag;
- search: resolve_profile_identifier maps pasted npub/hex of ANY pubkey
  (not follows-only) and SearchDialog routes it to show_profile;
- show_profile pushes via _push_page (back returns to the conversation).
"""

import ast
import os
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from gnostr import nostr_utils
from gnostr.nostr_utils import hex_to_npub
from gnostr.ui import peer_actions
from gnostr.ui.peer_actions import PeerActions, copy_to_clipboard, make_identity_button

_ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
_UI_DIR = os.path.join(_ROOT, "src", "gnostr", "ui")
_INBOX = os.path.join(_UI_DIR, "dm_inbox_view.py")
_RECIPIENT = os.path.join(_UI_DIR, "dm_recipient_view.py")

PEER_PK = (
    "22" * 32
)  # 64-hex deterministic key (off-curve-free, see test_dm_recipient_view)
PEER_NPUB = hex_to_npub(PEER_PK)


def _class_method(path, class_name, method_name, extra_ns=None):
    """Extract the real <class>.<method> from source, unbound (house pattern)."""
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    ns = {"Adw": MagicMock(), "Gtk": MagicMock(), "Pango": MagicMock()}
    if extra_ns:
        ns.update(extra_ns)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), path, "exec"), ns)
    return ns[method_name]


def _fresh_gtk(monkeypatch):
    """Per-test MagicMock Gtk/Adw for peer_actions (mock-gi return_value
    children are SHARED between calls; a fresh mock keeps the recording
    unambiguous)."""
    gtk = MagicMock()
    adw = MagicMock()
    monkeypatch.setattr(peer_actions, "Gtk", gtk, raising=False)
    monkeypatch.setattr(peer_actions, "Adw", adw, raising=False)
    return gtk, adw


def _signal_handler(connect_mock, signal):
    """Pull the handler connected to `signal` off a Mock widget/controller."""
    for call in connect_mock.connect.call_args_list:
        args = call[0]
        if args and args[0] == signal:
            return args[1]
    raise AssertionError(f"no handler connected to {signal!r}")


# ---------------------------------------------------------------------------
# identity button -> profile
# ---------------------------------------------------------------------------


def test_identity_button_click_opens_peer_profile(monkeypatch):
    gtk, _adw = _fresh_gtk(monkeypatch)
    main_window = MagicMock()
    pa = PeerActions(main_window, PEER_PK)
    btn = make_identity_button(pa, "nostrcheck", PEER_NPUB)
    handler = _signal_handler(btn, "clicked")
    handler(btn)
    main_window.show_profile.assert_called_once_with(PEER_PK)


def test_identity_button_click_suppressed_after_long_press(monkeypatch):
    """The button's click fires on release of the long-press itself — it must
    NOT also navigate (the menu owns that tap)."""
    gtk, _adw = _fresh_gtk(monkeypatch)
    main_window = MagicMock()
    pa = PeerActions(main_window, PEER_PK)
    btn = make_identity_button(pa, "nostrcheck", PEER_NPUB)
    # stamp a fresh menu-open (what attach() does on long-press)
    pa._lp_at = time.monotonic()
    handler = _signal_handler(btn, "clicked")
    handler(btn)
    main_window.show_profile.assert_not_called()


def test_long_press_on_identity_opens_peer_menu(monkeypatch):
    gtk, _adw = _fresh_gtk(monkeypatch)
    main_window = MagicMock()
    pa = PeerActions(main_window, PEER_PK)
    make_identity_button(pa, "nostrcheck", PEER_NPUB)
    # the long-press gesture attached inside make_identity_button
    gesture = gtk.GestureLongPress.return_value
    pressed = _signal_handler(gesture, "pressed")
    pressed(gesture, 10, 10)
    popover = gtk.Popover.return_value
    popover.popup.assert_called()
    assert pa.long_pressed() is True


def test_long_press_on_row_opens_peer_menu(monkeypatch):
    gtk, _adw = _fresh_gtk(monkeypatch)
    main_window = MagicMock()
    pa = PeerActions(main_window, PEER_PK)
    row = MagicMock()
    pa.attach(row)
    gesture = gtk.GestureLongPress.return_value
    pressed = _signal_handler(gesture, "pressed")
    pressed(gesture, 10, 10)
    gtk.Popover.return_value.set_parent.assert_called_once_with(row)
    gtk.Popover.return_value.popup.assert_called()


def test_right_click_opens_peer_menu(monkeypatch):
    """Desktop affordance: secondary button (right-click) opens the same menu."""
    gtk, _adw = _fresh_gtk(monkeypatch)
    main_window = MagicMock()
    pa = PeerActions(main_window, PEER_PK)
    row = MagicMock()
    pa.attach(row)
    click_gesture = gtk.GestureClick.return_value
    # right-click button selector: GestureClick.set_button(3)
    click_gesture.set_button.assert_called_once_with(3)
    pressed = _signal_handler(click_gesture, "pressed")
    pressed(click_gesture, 1, 10, 10)
    gtk.Popover.return_value.popup.assert_called()


def test_peer_menu_has_exactly_the_three_actions(monkeypatch):
    gtk, _adw = _fresh_gtk(monkeypatch)
    pa = PeerActions(MagicMock(), PEER_PK)
    pa._build_menu()
    labels = [
        c.kwargs.get("label") or (c.args[0] if c.args else None)
        for c in gtk.Button.call_args_list
    ]
    assert labels == ["View Profile", "Copy npub", "Copy pubkey (hex)"]


# ---------------------------------------------------------------------------
# copy idiom + toast
# ---------------------------------------------------------------------------


def _fake_gdk(monkeypatch, recorded):
    clipboard = SimpleNamespace(
        set_content=lambda p: recorded.setdefault("sets", []).append(p)
    )
    display = SimpleNamespace(get_clipboard=lambda: clipboard)
    gdk = SimpleNamespace(
        Display=SimpleNamespace(get_default=lambda: display),
        ContentProvider=SimpleNamespace(new_for_value=None),
    )

    # the provider value must be captured AND passed to set_content
    def new_for_value(text):
        recorded.setdefault("values", []).append(text)
        return f"prov:{text}"

    gdk.ContentProvider.new_for_value = new_for_value
    adw = SimpleNamespace(Toast=lambda title=None: SimpleNamespace(title=title))
    monkeypatch.setattr(peer_actions, "Gdk", gdk, raising=False)
    monkeypatch.setattr(peer_actions, "Adw", adw, raising=False)
    return clipboard


def test_copy_npub_uses_content_provider_idiom(monkeypatch):
    recorded = {}
    clipboard = _fake_gdk(monkeypatch, recorded)
    main_window = MagicMock()
    pa = PeerActions(main_window, PEER_PK)
    copy_to_clipboard(main_window, pa.npub(), "Copied npub")
    assert recorded["values"] == [PEER_NPUB]
    assert clipboard.set_content is not None
    assert recorded["sets"] == [f"prov:{PEER_NPUB}"]
    toast = main_window.add_toast.call_args[0][0]
    assert toast.title == "Copied npub"


def test_copy_pubkey_hex_and_npub_fallback(monkeypatch):
    recorded = {}
    _fake_gdk(monkeypatch, recorded)
    main_window = MagicMock()
    # valid key: npub() is the bech32 form
    pa = PeerActions(main_window, PEER_PK)
    assert pa.npub() == PEER_NPUB
    copy_to_clipboard(main_window, pa.pubkey, "Copied pubkey")
    assert recorded["values"] == [PEER_PK]
    # off-curve/invalid hex: npub() falls back to the hex string, never None
    bad = PeerActions(main_window, "zz" * 32)
    assert bad.npub() == "zz" * 32


# ---------------------------------------------------------------------------
# suppression window semantics
# ---------------------------------------------------------------------------


def test_suppression_window_open_then_expired():
    pa = PeerActions(MagicMock(), PEER_PK)
    assert pa.long_pressed() is False
    pa._lp_at = time.monotonic()
    assert pa.long_pressed() is True
    pa._lp_at = time.monotonic() - peer_actions.LP_SUPPRESS_S - 0.1
    assert pa.long_pressed() is False


# ---------------------------------------------------------------------------
# row-activation handlers honour the suppression flag
# ---------------------------------------------------------------------------


def test_inbox_row_activation_skips_after_long_press():
    act = _class_method(_INBOX, "DMInboxView", "_on_row_activated")
    view = SimpleNamespace(main_window=MagicMock())
    pa = PeerActions(view.main_window, PEER_PK)
    row = SimpleNamespace(pubkey=PEER_PK, _peer_actions=pa)
    pa._lp_at = time.monotonic()
    act(view, None, row)
    view.main_window.show_dm_thread.assert_not_called()
    # window expired -> normal tap opens the thread again
    pa._lp_at = 0.0
    act(view, None, row)
    view.main_window.show_dm_thread.assert_called_once_with(PEER_PK)


def test_recipient_row_activation_skips_after_long_press():
    act = _class_method(_RECIPIENT, "DmRecipientView", "_on_row_activated")
    view = SimpleNamespace(main_window=MagicMock())
    pa = PeerActions(view.main_window, PEER_PK)
    row = SimpleNamespace(pubkey=PEER_PK, _peer_actions=pa)
    pa._lp_at = time.monotonic()
    act(view, None, row)
    view.main_window.show_dm_thread.assert_not_called()
    pa._lp_at = 0.0
    act(view, None, row)
    view.main_window.show_dm_thread.assert_called_once_with(PEER_PK)


# ---------------------------------------------------------------------------
# DM views wire PeerActions into every row (source pins)
# ---------------------------------------------------------------------------


def test_dm_views_build_peer_actions_on_rows():
    for path, cls_name in ((_INBOX, "DMInboxView"), (_RECIPIENT, "DmRecipientView")):
        src = open(path, encoding="utf-8").read()
        tree = ast.parse(src)
        cls = next(
            n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls_name
        )
        body_src = "\n".join(ast.get_source_segment(src, n) or "" for n in cls.body)
        assert "PeerActions(self.main_window, pk)" in body_src, path
        assert "make_identity_button(" in body_src, path
        assert "row._peer_actions = pa" in body_src, path


# ---------------------------------------------------------------------------
# search path: pasted npub/hex of a STRANGER resolves, follows-only rule gone
# ---------------------------------------------------------------------------


def test_resolve_accepts_stranger_npub_and_hex():
    # never-followed pubkey: both pasted forms resolve to the hex key
    assert nostr_utils.resolve_profile_identifier(PEER_NPUB) == PEER_PK
    assert nostr_utils.resolve_profile_identifier(PEER_PK) == PEER_PK
    assert nostr_utils.resolve_profile_identifier("nostr:" + PEER_NPUB) == PEER_PK


def test_search_dialog_routes_resolved_pubkey_to_show_profile():
    src = open(
        os.path.join(_ROOT, "src", "gnostr", "dialogs.py"), encoding="utf-8"
    ).read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SearchDialog"
    )
    on_search = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "on_search"
    )
    seg = ast.get_source_segment(src, on_search)
    # no follow-list filtering here: any resolved pubkey goes straight to
    # show_profile, which fires client.fetch_profile(pubkey) itself.
    assert "resolve_profile_identifier(text)" in seg
    assert "show_profile(pubkey)" in seg
    assert "get_following" not in seg


def test_show_profile_pushes_nav_page_and_fetches_kind0():
    """Back from a profile opened from a DM returns to the conversation: the
    profile is PUSHED on content_nav (on top of the thread page) via the
    NAV-BACKBUTTON _push_page contract, and the kind-0 REQ fires for ANY
    pubkey — non-follow reachable."""
    src = open(os.path.join(_ROOT, "src", "gnostr", "main.py"), encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MainWindow"
    )
    fn = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "show_profile"
    )
    seg = ast.get_source_segment(src, fn)
    assert "_push_page(" in seg
    assert "fetch_profile(pubkey)" in seg


def test_peer_actions_installed_by_meson():
    meson = open(os.path.join(_UI_DIR, "meson.build"), encoding="utf-8").read()
    assert "'peer_actions.py'," in meson

"""
Root conftest.py - MUST load before any tests import gnostr modules.
"""

import os
import sys
from unittest.mock import Mock

# Tier-2 real-GTK harnesses (test_*_gtk_real.py) call sys.exit(77) at
# import time when real GTK4/Adw or a display is absent. pytest imports
# every test_*.py module during collection, so that SystemExit aborts
# the whole run as an INTERNALERROR ("no tests ran"). Exclude them from
# collection here; they are executed standalone under xvfb-run via the
# meson test targets, never imported by pytest.
collect_ignore_glob = ["*_gtk_real.py"]

# CRITICAL: Mock gi BEFORE any other imports that might trigger renderer.py
mock_gi = Mock()
mock_gi.require_version = lambda x, y: None
mock_gi.Gst = Mock()
mock_gi.Gst.State = Mock(PLAYING=1)
mock_gi.Gst.Format = Mock(TIME=1)
mock_gi.Gst.SeekFlags = Mock(FLUSH=1)
mock_gi.Gst.MessageType = Mock(EOS=1, ERROR=2)
mock_gi.Gtk = Mock()
mock_gi.Adw = Mock()
# These plain Mock()s are patched by many tests. pytest>=9.2 monkeypatch
# teardown delattr()s a patched attr off the instance dict, and unittest.mock
# then stops auto-creating that name — so patches on these mocks must be
# tolerant of a missing attr (raising=False with monkeypatch; create=True with
# patch.object — and only where upstream tests may already have removed the
# attr, since create=True deletes a healthy attr on exit).
mock_gi.GLib = Mock()
# Pin idle_add into the instance dict: a monkeypatch teardown delattr on a
# merely auto-created attr stops unittest.mock auto-creating it again for
# the rest of the session (client.py's GLib.idle_add then explodes in
# unrelated later tests).
mock_gi.GLib.idle_add = Mock()
mock_gi.Gdk = Mock()
mock_gi.GdkPixbuf = Mock()
mock_gi.Pango = Mock()

# Patch the actual import path used by renderer.py
sys.modules["gi"] = mock_gi
sys.modules["gi.repository"] = mock_gi
sys.modules["gi.repository.Gst"] = mock_gi.Gst
sys.modules["gi.repository.Gtk"] = mock_gi.Gtk
sys.modules["gi.repository.Adw"] = mock_gi.Adw
sys.modules["gi.repository.GLib"] = mock_gi.GLib
sys.modules["gi.repository.Gdk"] = mock_gi.Gdk
sys.modules["gi.repository.GdkPixbuf"] = mock_gi.GdkPixbuf
sys.modules["gi.repository.Pango"] = mock_gi.Pango

# Set up mocks for Gst and Gtk
mock_gst = mock_gi.Gst
mock_gtk = mock_gi.Gtk

mock_box_instance = Mock()
mock_box_instance.get_children.return_value = [Mock()]
mock_box_instance.append.return_value = None
# Pre-assign every widget class that any test monkeypatches on this shared
# mock (test_goals: ProgressBar/Box/Label/Button/ListBoxRow;
# test_video_decode_overlay: Label). Auto-created children live in
# _mock_children, not the instance __dict__, so pytest>=9.2 tears them down
# with delattr and unittest.mock records a permanent deletion: the first
# monkeypatched-then-removed name poisons every later reader (the video
# tests' "Mock Gtk has no attribute 'Label'" failures). Names already in
# __dict__ are restored by setattr instead.
mock_gtk.Box = Mock()
mock_gtk.Box.return_value = mock_box_instance
mock_gtk.Label = Mock()
mock_gtk.Button = Mock()
mock_gtk.ProgressBar = Mock()
mock_gtk.ListBoxRow = Mock()
mock_gtk.Picture.return_value = Mock()
mock_gtk.Spinner.return_value = Mock()
# YT-THUMB: test_media_resolver monkeypatches Gtk.Image with raising=False;
# its teardown delattr poisons the auto-created name for every later reader
# (renderer._add_video's placeholder icon). Pre-assign so teardown restores
# via setattr instead (same remedy as Box/Label/Button above).
mock_gtk.Image = Mock()

mock_gst.parse_launch.return_value = Mock()
mock_gst.State = Mock(PLAYING=1)
mock_gst.Format = Mock(TIME=1)
mock_gst.SeekFlags = Mock(FLUSH=1)
mock_gst.MessageType = Mock(EOS=1, ERROR=2)
mock_gst.parse_error.return_value = (Mock(message="test error"), "debug")

# Add src to PYTHONPATH so gnostr package is importable
project_root = os.path.dirname(os.path.abspath(__file__))
src_path = os.path.join(project_root, "src")
if src_path not in sys.path:
    sys.path.insert(0, src_path)

# Ensure the gnostr package is importable
# This must come AFTER mocking gi to avoid import errors
try:
    import gnostr
except Exception as e:
    print(f"Warning: Could not import gnostr during conftest setup: {e}")

# Fixture to ensure gi is mocked
import pytest


@pytest.fixture(autouse=True)
def ensure_gi_mocked():
    """Ensure gi is mocked for all tests."""
    pass


@pytest.fixture(scope="function")
def mock_renderer_modules(monkeypatch):
    """Provides mock renderer modules for video player tests."""
    # VID-FLX1-FREEZE: pipeline builds are async (executor build +
    # GLib.idle_add delivery). Tests assert synchronously, so run idle
    # callbacks inline; tests also drain the executor via
    # VideoPlayer.drain_for_test().
    monkeypatch.setattr(mock_gi.GLib, "idle_add", lambda fn, *a, **k: fn(*a, **k))
    return (mock_gi.Gst, mock_gi.Gtk)


@pytest.fixture(scope="function")
def mock_db():
    """Provides a mock database repository."""
    return Mock()


@pytest.fixture(scope="function")
def mock_kv():
    """Provides a mock key-value store."""
    return Mock()


@pytest.fixture(autouse=True)
def _reset_relay_quiet():
    """relay-roles-v2 §5: the quiet layer is a session singleton (shared by
    client + settings UI); give every test a clean slate so refusal state
    (badges / rate windows / suspensions) never leaks across tests."""
    try:
        from gnostr import relay_quiet

        relay_quiet.reset_session_state()
    except Exception:
        pass
    yield

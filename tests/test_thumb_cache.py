"""Slice D tier-1 vectors (link-enrichment-v1 §6): ThumbCache write/hit/
evict/negative-cache with a temp dir + fake fetcher, the ImageLoader thumb
disk-tier wiring, and the thumb network budget.

Same tier and pattern as test_image_stage.py: ImageLoader imports for real
under the conftest gi mocks (no GTK base class); Gdk/GdkPixbuf are faked per
test so decode results are deterministic; the byte-level tier logic lives in
GTK-free ThumbCache and runs for real against tmp_path.
"""

import hashlib
import os
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gnostr import renderer
from gnostr.renderer import ImageLoader, _thumb_get
from gnostr.util.thumb_cache import ThumbCache, default_cache_dir

URL = "https://i.ytimg.com/vi/dQw4w9WgXcQ/mqdefault.jpg"


@pytest.fixture(autouse=True)
def _clean_loader_state():
    """ImageLoader caches are class-level and shared across the suite."""
    with ImageLoader._cache_lock:
        ImageLoader._cache.clear()
    with ImageLoader._ongoing_lock:
        ImageLoader._ongoing.clear()
    ImageLoader._thumb_disk_cache = False  # disabled unless a test injects
    yield
    with ImageLoader._cache_lock:
        ImageLoader._cache.clear()
    with ImageLoader._ongoing_lock:
        ImageLoader._ongoing.clear()
    ImageLoader._thumb_disk_cache = None


# ---------------------------------------------------------------------------
# spec constants (the §6.1/§6.2 contract, pinned)
# ---------------------------------------------------------------------------


def test_spec_constants():
    assert ThumbCache.MAX_FILES == 256
    assert ThumbCache.MAX_BYTES == 8 * 1024 * 1024
    assert ThumbCache.NEGATIVE_MAX == 512
    assert ThumbCache.SWEEP_EVERY_WRITES == 32
    assert ThumbCache.MAX_RESPONSE_BYTES == 512 * 1024


# ---------------------------------------------------------------------------
# paths
# ---------------------------------------------------------------------------


def test_path_for_is_sha256_prefix(tmp_path):
    cache = ThumbCache(tmp_path)
    path = cache.path_for(URL)
    assert (
        os.path.basename(path) == hashlib.sha256(URL.encode()).hexdigest()[:16] + ".jpg"
    )
    assert os.path.dirname(path) == str(tmp_path)
    assert cache.path_for(URL) == path  # deterministic
    assert cache.path_for(URL + "x") != path


def test_default_cache_dir_fallback_and_glib():
    # Under the conftest gi mocks get_user_cache_dir() is a Mock -> the
    # isinstance guard falls back to ~/.cache/gnostr/thumbs.
    assert default_cache_dir().endswith(os.path.join("gnostr", "thumbs"))
    import sys

    mod = sys.modules["gi.repository"]  # what `from gi.repository import` reads
    real = mod.GLib
    mod.GLib = SimpleNamespace(get_user_cache_dir=lambda: "/tmp/gcache")
    try:
        assert default_cache_dir() == os.path.join("/tmp/gcache", "gnostr", "thumbs")
    finally:
        mod.GLib = real


# ---------------------------------------------------------------------------
# write / hit
# ---------------------------------------------------------------------------


def test_put_get_roundtrip_atomic(tmp_path):
    cache = ThumbCache(tmp_path)
    assert cache.put(URL, b"JPEGDATA") is True
    assert cache.get(URL) == b"JPEGDATA"
    # atomic write: no tmp litter, exactly one file
    assert sorted(os.listdir(tmp_path)) == [os.path.basename(cache.path_for(URL))]


def test_get_miss_is_none(tmp_path):
    assert ThumbCache(tmp_path).get(URL) is None


# ---------------------------------------------------------------------------
# eviction (mtime-LRU)
# ---------------------------------------------------------------------------


def _write_n(cache, n, size=10):
    for i in range(n):
        cache.put("https://e.test/%d" % i, b"x" * size)
        # guarantee distinct mtimes (LRU order must be write order)
        p = cache.path_for("https://e.test/%d" % i)
        os.utime(p, (1_000_000 + i, 1_000_000 + i))


def test_sweep_evicts_oldest_by_count(tmp_path, monkeypatch):
    monkeypatch.setattr(ThumbCache, "MAX_FILES", 4)
    cache = ThumbCache(tmp_path)
    _write_n(cache, 6)
    cache.sweep()
    left = sorted(e.name for e in os.scandir(tmp_path))
    assert len(left) == 4
    # the two oldest (0, 1) are gone; the newest survive
    assert cache.get("https://e.test/0") is None
    assert cache.get("https://e.test/5") is not None


def test_sweep_evicts_by_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(ThumbCache, "MAX_BYTES", 250)
    cache = ThumbCache(tmp_path)
    _write_n(cache, 4, size=100)
    cache.sweep()
    total = sum(e.stat().st_size for e in os.scandir(tmp_path))
    assert total <= 250
    assert cache.get("https://e.test/0") is None  # oldest first


def test_sweep_runs_every_32_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(ThumbCache, "MAX_FILES", 1)
    cache = ThumbCache(tmp_path)
    _write_n(cache, 31)
    assert len(list(os.scandir(tmp_path))) == 31  # no sweep yet
    cache.put("https://e.test/31", b"x" * 10)  # the 32nd write
    assert cache._writes == 32
    assert len(list(os.scandir(tmp_path))) == 1  # sweep fired


def test_startup_sweep(tmp_path, monkeypatch):
    monkeypatch.setattr(ThumbCache, "MAX_FILES", 3)
    for i in range(6):
        p = tmp_path / ("%016x.jpg" % i)
        p.write_bytes(b"x")
        os.utime(p, (1_000_000 + i, 1_000_000 + i))
    ThumbCache(tmp_path)  # construction sweeps
    assert len(list(os.scandir(tmp_path))) == 3


def test_hit_touches_mtime_lru(tmp_path, monkeypatch):
    monkeypatch.setattr(ThumbCache, "MAX_FILES", 1)
    cache = ThumbCache(tmp_path)
    _write_n(cache, 2)  # 0 older, 1 newer
    cache.get("https://e.test/0")  # touch the OLDER file
    cache.sweep()
    assert cache.get("https://e.test/0") is not None  # survived: recently used
    assert cache.get("https://e.test/1") is None


# ---------------------------------------------------------------------------
# negative cache
# ---------------------------------------------------------------------------


def test_negative_cache_mark_and_check(tmp_path):
    cache = ThumbCache(tmp_path)
    assert cache.is_negative(URL) is False
    cache.mark_negative(URL)
    assert cache.is_negative(URL) is True


def test_negative_cache_fifo_512(tmp_path, monkeypatch):
    monkeypatch.setattr(ThumbCache, "NEGATIVE_MAX", 4)
    cache = ThumbCache(tmp_path)
    for i in range(5):
        cache.mark_negative("https://n.test/%d" % i)
    assert cache.is_negative("https://n.test/0") is False  # FIFO-evicted
    assert cache.is_negative("https://n.test/4") is True


# ---------------------------------------------------------------------------
# tiered fetch with a fake fetcher (spec §6.2 steps 1-4)
# ---------------------------------------------------------------------------


def test_fetch_miss_then_disk_hit(tmp_path):
    cache = ThumbCache(tmp_path)
    calls = []

    def fake_fetch(url):
        calls.append(url)
        return b"JPEGBYTES"

    assert cache.fetch(URL, fake_fetch) == b"JPEGBYTES"
    assert cache.get(URL) == b"JPEGBYTES"  # written to disk
    assert cache.fetch(URL, fake_fetch) == b"JPEGBYTES"
    assert calls == [URL]  # second call served from disk, no network


def test_fetch_failure_negative(tmp_path):
    cache = ThumbCache(tmp_path)
    calls = []

    def dead(url):
        calls.append(url)
        return None

    assert cache.fetch(URL, dead) is None
    assert cache.is_negative(URL)
    assert cache.fetch(URL, dead) is None
    assert calls == [URL]  # negative-cached: never retried this session


def test_fetch_exception_negative(tmp_path):
    cache = ThumbCache(tmp_path)

    def boom(url):
        raise OSError("connection reset")

    assert cache.fetch(URL, boom) is None
    assert cache.is_negative(URL)


def test_fetch_over_cap_rejected(tmp_path):
    cache = ThumbCache(tmp_path)
    big = b"x" * (512 * 1024 + 1)
    assert cache.fetch(URL, lambda u: big) is None
    assert cache.is_negative(URL)
    assert cache.get(URL) is None  # over-cap bytes never hit disk


def test_fetch_empty_rejected(tmp_path):
    cache = ThumbCache(tmp_path)
    assert cache.fetch(URL, lambda u: b"") is None
    assert cache.is_negative(URL)


# ---------------------------------------------------------------------------
# ImageLoader thumb-class wiring (real ImageLoader, faked Gdk/decode)
# ---------------------------------------------------------------------------


class _FakePix:
    def get_width(self):
        return 10

    def get_height(self):
        return 10

    def scale_simple(self, w, h, interp):
        return self


class _FakePixbuf:
    """GdkPixbuf stand-in: decode always succeeds with a 10x10 pixbuf."""

    class PixbufLoader:
        def write(self, data):
            pass

        def close(self):
            pass

        def get_pixbuf(self):
            return _FakePix()

    InterpType = SimpleNamespace(BILINEAR=1)


FAKE_GDK = SimpleNamespace(
    Texture=SimpleNamespace(
        new_for_pixbuf=lambda pix: "TEX",
        new_from_filename=lambda path: "TEX",
    )
)


def _wire_fakes(monkeypatch, tmp_path):
    cache = ThumbCache(tmp_path)
    ImageLoader._thumb_disk_cache = cache
    monkeypatch.setattr(renderer, "Gdk", FAKE_GDK)
    monkeypatch.setattr(renderer, "GdkPixbuf", _FakePixbuf)
    idle = []
    monkeypatch.setattr(renderer.GLib, "idle_add", lambda fn, *a: idle.append((fn, a)))
    return cache, idle


def test_worker_thumb_miss_writes_disk(monkeypatch, tmp_path):
    cache, idle = _wire_fakes(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(
        renderer, "_thumb_get", lambda u: calls.append(u) or b"JPEGBYTES"
    )
    ImageLoader._worker_fetch(URL, thumb=True)
    assert calls == [URL]
    assert cache.get(URL) == b"JPEGBYTES"  # stored on disk
    assert idle and idle[-1][1] == ((URL, "cap"), "TEX")  # main-thread handoff


def test_worker_thumb_disk_hit_skips_network(monkeypatch, tmp_path):
    cache, idle = _wire_fakes(monkeypatch, tmp_path)
    cache.put(URL, b"DISKBYTES")

    def never(url):
        raise AssertionError("network must not be touched on a disk hit")

    monkeypatch.setattr(renderer, "_thumb_get", never)
    ImageLoader._worker_fetch(URL, thumb=True)
    assert idle and idle[-1][1] == ((URL, "cap"), "TEX")


def test_worker_thumb_failure_marks_negative(monkeypatch, tmp_path):
    cache, idle = _wire_fakes(monkeypatch, tmp_path)

    def dead(url):
        return None

    monkeypatch.setattr(renderer, "_thumb_get", dead)
    ImageLoader._worker_fetch(URL, thumb=True)
    assert cache.is_negative(URL)
    assert idle and idle[-1][1] == ((URL, "cap"), None)  # placeholder kept


def test_worker_thumb_undecodable_marks_negative(monkeypatch, tmp_path):
    cache, idle = _wire_fakes(monkeypatch, tmp_path)
    monkeypatch.setattr(renderer, "_thumb_get", lambda u: b"NOTANIMAGE")

    class _BadPixbuf(_FakePixbuf):
        class PixbufLoader:
            def write(self, data):
                raise ValueError("corrupt jpeg")

            def close(self):
                pass

            def get_pixbuf(self):
                return None

    monkeypatch.setattr(renderer, "GdkPixbuf", _BadPixbuf)
    ImageLoader._worker_fetch(URL, thumb=True)
    assert cache.is_negative(URL)


def test_request_image_negative_short_circuits(monkeypatch, tmp_path):
    cache, _idle = _wire_fakes(monkeypatch, tmp_path)
    cache.mark_negative(URL)
    submitted = []
    monkeypatch.setattr(
        ImageLoader._executor, "submit", lambda *a, **k: submitted.append(a)
    )
    got = []
    ImageLoader.load_thumb(URL, got.append)
    assert got == [None]  # caller keeps its placeholder
    assert submitted == []  # no worker, no network


def test_request_image_mem_hit_no_worker(monkeypatch, tmp_path):
    _wire_fakes(monkeypatch, tmp_path)
    with ImageLoader._cache_lock:
        ImageLoader._cache[(URL, "cap")] = "MEMTEX"
    submitted = []
    monkeypatch.setattr(
        ImageLoader._executor, "submit", lambda *a, **k: submitted.append(a)
    )
    got = []
    ImageLoader.load_thumb(URL, got.append)
    assert got == ["MEMTEX"]
    assert submitted == []


# ---------------------------------------------------------------------------
# thumb network budget (spec §6.2 step 3): 10 s timeout + 512 KB cap
# ---------------------------------------------------------------------------


class _FakeResp:
    def __init__(self, data):
        self._d = data

    def read(self, n=-1):
        return self._d if n is None or n < 0 else self._d[:n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeOpener:
    def __init__(self, data):
        self.data = data
        self.timeouts = []

    def open(self, req, timeout=None):
        self.timeouts.append(timeout)
        return _FakeResp(self.data)


def test_thumb_get_timeout_and_cap(monkeypatch):
    opener = _FakeOpener(b"small")
    monkeypatch.setattr(renderer.proxy_opener, "proxy_opener", lambda: opener)
    assert _thumb_get(URL) == b"small"
    assert opener.timeouts == [10]  # spec §6.2: 10 s timeout

    big = _FakeOpener(b"x" * (512 * 1024 + 1))
    monkeypatch.setattr(renderer.proxy_opener, "proxy_opener", lambda: big)
    assert _thumb_get(URL) is None  # over the 512 KB cap: abort

    exact = _FakeOpener(b"x" * (512 * 1024))
    monkeypatch.setattr(renderer.proxy_opener, "proxy_opener", lambda: exact)
    assert _thumb_get(URL) == b"x" * (512 * 1024)  # exactly at cap: keep


def test_non_thumb_path_untouched(monkeypatch):
    """The disk tier is thumb-class only: the plain path keeps its 15 s
    timeout and no response cap (inline photos are routinely > 512 KB)."""
    opener = _FakeOpener(b"y" * (600 * 1024))
    monkeypatch.setattr(renderer.proxy_opener, "proxy_opener", lambda: opener)
    monkeypatch.setattr(renderer, "Gdk", FAKE_GDK)
    monkeypatch.setattr(renderer, "GdkPixbuf", _FakePixbuf)
    idle = []
    monkeypatch.setattr(renderer.GLib, "idle_add", lambda fn, *a: idle.append(a))
    ImageLoader._worker_fetch(URL)  # thumb=False
    assert opener.timeouts == [15]
    assert idle[-1] == ((URL, "cap"), "TEX")  # 600 KB response still fine

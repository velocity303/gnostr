"""On-disk JPEG cache for link-preview thumbnails (spec
docs/specs/link-enrichment-v1.md §6.1).

Why a disk tier at all: the in-memory ImageLoader LRU dies with the process,
so every app start re-fetches every visible thumbnail over Tor (~1-2 s each).
The disk tier makes a restart free (spec §6.4: "network per thumb: <= 1 GET
/session (mem + disk + single-flight + negative cache)").

Layout (spec §6.1):
  - dir: ``GLib.get_user_cache_dir()/gnostr/thumbs/`` — flatpak-correct by
    construction (same precedent as ``renderer._youtube_cache_dir``);
  - file: ``sha256(url)[:16] + ".jpg"`` — flat, no subdirs, no metadata file;
  - write: atomic (tmp file + ``os.replace``) so a crash mid-write can never
    leave a half JPEG that decodes wrong;
  - caps: 256 files AND 8 MB, mtime-LRU sweep at startup + every 32 writes
    (one scandir per sweep — cheap by design, mirrors the ``_YT_KEEP``
    doctrine);
  - negative cache: in-memory FIFO of 512 URLs that failed this session —
    scrolling must not re-hit broken thumbnails (never persisted: a dead
    thumbnail today is a live one after the next upload).

The class is deliberately GTK-free and display-free so the whole contract is
testable headless (tests/test_thumb_cache.py); the only GLib touch is the
lazy, guarded cache-dir lookup — the ``collapse.py`` GSettings exception
pattern (util/AGENTS.md).
"""

import hashlib
import os
import tempfile
from collections import deque

__all__ = ["ThumbCache", "default_cache_dir"]


def default_cache_dir():
    """``GLib.get_user_cache_dir()/gnostr/thumbs`` (spec §6.1).

    GLib is imported lazily inside a try (util stays display-free and
    importable without gi installed — the collapse.py exception pattern);
    the ``isinstance`` guard rejects mocked/None returns so the fallback
    also holds under the test-suite gi mocks.
    """
    try:
        from gi.repository import GLib

        base = GLib.get_user_cache_dir()
        if not isinstance(base, str) or not base:
            raise TypeError("GLib.get_user_cache_dir() returned %r" % (base,))
    except Exception:
        base = os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "gnostr", "thumbs")


class ThumbCache:
    """Flat capped JPEG dir + in-session negative cache (spec §6.1)."""

    MAX_FILES = 256
    MAX_BYTES = 8 * 1024 * 1024
    MAX_RESPONSE_BYTES = 512 * 1024  # §6.2 step 3: abort a larger response
    NEGATIVE_MAX = 512
    SWEEP_EVERY_WRITES = 32

    def __init__(self, cache_dir=None):
        self.dir = default_cache_dir() if cache_dir is None else str(cache_dir)
        self._negative = deque(maxlen=self.NEGATIVE_MAX)
        self._writes = 0
        try:
            os.makedirs(self.dir, exist_ok=True)
        except OSError:
            pass  # unwritable dir: every put() fails silently, still correct
        self.sweep()  # startup sweep (spec §6.1)

    # ------------------------------------------------------------------
    # paths
    # ------------------------------------------------------------------

    def path_for(self, url):
        """``sha256(url)[:16] + ".jpg"`` inside the cache dir (spec §6.1)."""
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        return os.path.join(self.dir, digest + ".jpg")

    # ------------------------------------------------------------------
    # raw tier
    # ------------------------------------------------------------------

    def get(self, url):
        """Cached bytes for ``url``, or None. A hit touches mtime so the
        sweep is a true LRU (recently-used files survive)."""
        path = self.path_for(url)
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return None
        if not data:
            return None
        try:
            os.utime(path, None)
        except OSError:
            pass
        return data

    def put(self, url, data):
        """Atomic write (tmp + ``os.replace``, spec §6.1). Returns True on
        success; a failed cache write is never an error. Sweeps every
        ``SWEEP_EVERY_WRITES`` writes."""
        path = self.path_for(url)
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(dir=self.dir, suffix=".tmp")
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
            tmp = None
        except OSError:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            return False
        self._writes += 1
        if self._writes % self.SWEEP_EVERY_WRITES == 0:
            self.sweep()
        return True

    def discard(self, url):
        """Remove a cached file (corrupt decode: refetch next time)."""
        try:
            os.unlink(self.path_for(url))
        except OSError:
            pass

    def sweep(self):
        """mtime-LRU: delete oldest files until <= MAX_FILES and <=
        MAX_BYTES (spec §6.1). One scandir per sweep."""
        entries = []
        try:
            with os.scandir(self.dir) as it:
                for entry in it:
                    try:
                        if entry.is_file() and entry.name.endswith(".jpg"):
                            st = entry.stat()
                            entries.append((st.st_mtime, st.st_size, entry.path))
                    except OSError:
                        continue
        except OSError:
            return
        total = sum(sz for _mt, sz, _p in entries)
        count = len(entries)
        if count <= self.MAX_FILES and total <= self.MAX_BYTES:
            return
        entries.sort(key=lambda t: t[0])  # oldest first
        for _mtime, size, path in entries:
            if count <= self.MAX_FILES and total <= self.MAX_BYTES:
                break
            try:
                os.unlink(path)
                count -= 1
                total -= size
            except OSError:
                pass

    # ------------------------------------------------------------------
    # negative cache (in-memory only, spec §6.1)
    # ------------------------------------------------------------------

    def is_negative(self, url):
        return url in self._negative

    def mark_negative(self, url):
        self._negative.append(url)

    # ------------------------------------------------------------------
    # tiered fetch (spec §6.2 steps 1-4, fetcher injected for tests)
    # ------------------------------------------------------------------

    def fetch(self, url, fetch):
        """Bytes for ``url`` through the tiers: disk hit wins; else
        ``fetch(url)`` runs (network GET), a good response is stored on
        disk, and a failed / empty / over-cap response is negative-cached
        for the session. ``fetch`` raising counts as failure. Returns
        bytes or None — None means the caller keeps its placeholder
        (spec §6.2 step 4: no error UI)."""
        data = self.get(url)
        if data is not None:
            return data
        if self.is_negative(url):
            return None
        try:
            data = fetch(url)
        except Exception:
            data = None
        if not data or len(data) > self.MAX_RESPONSE_BYTES:
            self.mark_negative(url)
            return None
        self.put(url, data)
        return data

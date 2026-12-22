"""Ingest throughput benchmark (GNOSTR-VERIFY acceptance).

Feeds a burst of signed kind-1 events through the REAL relay entry point:
_ingest_event when the verify-on-ingest gate exists (branch), else
_handle_event (pre-gate baseline). Reports events/s + drop count. Run with
the host python (real gi + ecdsa): /usr/bin/python3 bench_ingest.py [N]
"""

import os
import sys
import tempfile
import time

TMP = tempfile.mkdtemp(prefix="gnostr-bench-")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from gi.repository import Gio, GLib  # noqa: E402

# The package __init__ loads Gtk templates from GResource (normally compiled
# by meson at build time) — compile + register for the from-source bench.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_RES = os.path.join(TMP, "gnostr.gresource")
if os.system(  # nosemgrep: gnostr-subprocess-shell, house-python-subprocess-shell-true -- dev bench script; fixed argv, no untrusted input
    f"glib-compile-resources {os.path.join(_ROOT, 'src/gnostr/gnostr.gresource.xml')}"
    f" --sourcedir={os.path.join(_ROOT, 'src/gnostr')} --target={_RES}"
) != 0:
    sys.exit("glib-compile-resources failed")
Gio.resources_register(Gio.Resource.load(_RES))

# Database caches XDG dirs on first call — pin the tmp dir BEFORE Database().
GLib.get_user_data_dir = lambda: TMP

from gnostr.database import Database  # noqa: E402
from gnostr.nostr_utils import generate_keypair, sign_event  # noqa: E402
from gnostr.client import NostrClient  # noqa: E402

N = int(sys.argv[1]) if len(sys.argv) > 1 else 1000

db = Database()
assert db.db_path.startswith(TMP), f"DB escaped tmp: {db.db_path}"
client = NostrClient(db)

sk, pk = generate_keypair()
events = []
now = int(time.time())
for i in range(N):
    ev = {
        "pubkey": pk,
        "created_at": now + i,
        "kind": 1,
        "tags": [["e", "%064x" % i], ["p", pk]],
        "content": f"benchmark note {i} " + "x" * 200,
    }
    sign_event(ev, sk)
    events.append(ev)


def pump():
    ctx = GLib.MainContext.default()
    while ctx.pending():
        ctx.iteration(False)


# The real relay entry point: the verify gate when present, else the
# pre-gate direct handler (baseline trees).
ingest = getattr(client, "_ingest_event", None) or client._handle_event
gated = hasattr(client, "_ingest_event")

# warm-up (table build, caches)
ingest(dict(events[0]), relay_url="wss://bench.invalid")
pump()
client.seen_events.discard(events[0]["id"])

t0 = time.perf_counter()
for ev in events:
    ingest(ev, relay_url="wss://bench.invalid")
    if len(client._event_buffer) == 0:
        pump()
# drain: gated mode verifies on a worker thread; poll until every event has
# reached the DB (buffer flushes ride the main-thread pump).
deadline = time.time() + 60
while time.time() < deadline:
    pump()
    saved = db.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    if saved >= N:
        break
    time.sleep(0.005)
client._flush_event_buffer()
pump()
dt = time.perf_counter() - t0
saved = db.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
mode = "verify-gate" if gated else "no-gate"
drops = getattr(client, "dropped_invalid_events", 0)
print(
    f"ingest[{mode}]: {N} events in {dt:.2f}s = {N/dt:.0f}/s "
    f"(db rows: {saved}, dropped: {drops})"
)

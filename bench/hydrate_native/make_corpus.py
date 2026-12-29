# Generate the signed corpus on the fast rig (x86) once; benches consume it.
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bench_common import HOUSE, NU, make_corpus  # noqa: E402

evs = make_corpus(2048)
ok = HOUSE.batch_verify(evs[:256])
assert ok, "corpus must batch-verify with the shipped verifier"
out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "events.json")
with open(out, "w") as f:
    json.dump(evs, f)
print("corpus", len(evs), "->", out, "sha256 ok:", ok)

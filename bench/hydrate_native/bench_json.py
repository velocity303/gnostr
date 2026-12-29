# bench_json.py — relay-frame parse + canonical-JSON candidates on aarch64.
import json
import os
import time

import orjson

from bench_common import NU, load_corpus

R = {}
N = 2048


def main():
    evs = load_corpus(os.path.join(os.path.dirname(__file__), "events.json"))[:N]
    frames = [json.dumps(["EVENT", "sub1", ev]) for ev in evs]

    def timeit(fn, label, n=N):
        best = None
        out = 0
        for _ in range(3):
            t0 = time.perf_counter()
            out = fn()
            dt = time.perf_counter() - t0
            best = dt if best is None else min(best, dt)
        R[label] = {
            "frames": n,
            "burst_ms": round(best * 1000, 1),
            "us_per_frame": round(best / n * 1e6, 1),
        }
        print(label, R[label], flush=True)
        return out

    timeit(lambda: sum(1 for f in frames if json.loads(f)[0] == "EVENT"), "stdlib_json_loads")
    timeit(lambda: sum(1 for f in frames if orjson.loads(f)[0] == "EVENT"), "orjson_loads")

    # canonicalization half of compute_event_id (the verify worker's other GIL
    # consumer): stdlib json.dumps(ensure_ascii=False) vs orjson.dumps —
    # orjson must be BYTE-IDENTICAL to pass.
    same = 0
    for ev in evs:
        data = [0, ev["pubkey"], ev["created_at"], ev["kind"], ev["tags"], ev["content"]]
        a = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        b = orjson.dumps(data)
        if a == b:
            same += 1
    R["canonical_byte_identical"] = f"{same}/{N}"
    print("canonical byte-identical:", R["canonical_byte_identical"], flush=True)

    def canon_stdlib():
        out = 0
        for ev in evs:
            data = [0, ev["pubkey"], ev["created_at"], ev["kind"], ev["tags"], ev["content"]]
            out += len(json.dumps(data, separators=(",", ":"), ensure_ascii=False))
        return out

    def canon_orjson():
        import hashlib

        out = 0
        for ev in evs:
            data = [0, ev["pubkey"], ev["created_at"], ev["kind"], ev["tags"], ev["content"]]
            out += len(hashlib.sha256(orjson.dumps(data)).hexdigest())
        return out

    canon_orjson()  # warm
    timeit(canon_stdlib, "canonical_stdlib_dumps")
    timeit(canon_orjson, "canonical_orjson_dumps_plus_sha")

    # REQ serialize direction (subscribe burst)
    filt = {"kinds": [1], "#p": [evs[0]["pubkey"]], "limit": 200}
    req = json.dumps(["REQ", "sub1", filt])
    R["req_frame_bytes"] = len(req)

    def req_stdlib():
        return sum(len(json.dumps(["REQ", "s", filt])) for _ in range(1000))

    def req_orjson():
        return sum(len(orjson.dumps(["REQ", "s", filt])) for _ in range(1000))

    req_orjson()
    timeit(req_stdlib, "req_dumps_stdlib", 1000)
    timeit(req_orjson, "req_dumps_orjson", 1000)

    with open(os.path.join(os.path.dirname(__file__), "results_json.json"), "w") as f:
        json.dump(R, f, indent=2)
    print("DONE json")


if __name__ == "__main__":
    main()

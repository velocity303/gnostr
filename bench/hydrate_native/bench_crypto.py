# bench_crypto.py — signature-verification candidates on aarch64 (FuriPhone).
# House paths measured byte-for-byte: gnostr.verify.verify_event / batch_verify.
import json
import os
import statistics
import sys
import threading
import time

from bench_common import HOUSE, NU, load_corpus

RESULTS = {}
N = 2048


def burst_wall(fn, label, iters=1):
    best = None
    oks = 0
    for _ in range(iters):
        t0 = time.perf_counter()
        oks = fn()
        dt = time.perf_counter() - t0
        best = dt if best is None else min(best, dt)
    RESULTS[label] = {
        "events": N,
        "verified_ok": oks,
        "burst_s": round(best, 4),
        "events_per_s": round(N / best, 1),
        "us_per_event": round(best / N * 1e6, 1),
    }
    print(label, RESULTS[label], flush=True)


def main():
    evs = load_corpus(os.path.join(os.path.dirname(__file__), "events.json"))
    assert len(evs) >= N

    # A) shipping per-event verify (verify.py verify_event: id recompute +
    # ecdsa Jacobian single schnorr)
    def a():
        ok = 0
        for ev in evs[:N]:
            ok += 1 if HOUSE.verify_event(ev) else 0
        return ok

    burst_wall(a, "A_house_single_verify")

    # B) shipping batch_verify (Jacobian batch MSM) at burst-realistic sizes
    for size in (256, 512, 1024, 2048):
        def b(size=size):
            ok = 0
            for i in range(0, N, size):
                ok += HOUSE.batch_verify(evs[i : i + size])
            return ok

        burst_wall(b, f"B_house_batch_{size}")

    # C) coincurve — DEAD END on 21.0.0: PublicKey exposes only ECDSA
    # verify(), no BIP-340 schnorr API. Importing it also loads a second
    # vendored libsecp256k1 that interposes ctypes symbols (segfault), so
    # skip the import entirely unless explicitly probed.
    if os.environ.get("PROBE_COINCURVE"):
        import coincurve

        pk0 = coincurve.PublicKey(b"\x02" + bytes.fromhex(evs[0]["pubkey"]))
        method = None
        for name in ("schnorr_verify", "verify_schnorr"):
            if hasattr(pk0, name):
                method = name
                break
        if method is None:
            RESULTS["C_coincurve"] = {"unavailable": dir(pk0)[:20]}
            print("C_coincurve unavailable:", RESULTS["C_coincurve"], flush=True)
        else:
            def c():
                ok = 0
                for ev in evs[:N]:
                    eid = NU.compute_event_id(ev)
                    if eid != ev["id"]:
                        continue
                    # nostr pubkeys are x-only; BIP-340 implies even-Y
                    pk = coincurve.PublicKey(b"\x02" + bytes.fromhex(ev["pubkey"]))
                    if getattr(pk, method)(
                        bytes.fromhex(ev["sig"]), bytes.fromhex(eid)
                    ):
                        ok += 1
                return ok

            burst_wall(c, "C_coincurve_schnorr")

    # D) direct ctypes -> libsecp256k1.so schnorrsig_verify (flatpak-runtime
    # path: no new wheel, no compile; ctypes releases the GIL during the call)
    import ctypes

    lib = ctypes.CDLL("libsecp256k1.so")
    lib.secp256k1_context_create.restype = ctypes.c_void_p
    lib.secp256k1_context_create.argtypes = [ctypes.c_uint]
    lib.secp256k1_xonly_pubkey_parse.restype = ctypes.c_int
    lib.secp256k1_xonly_pubkey_parse.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
    ]
    lib.secp256k1_schnorrsig_verify.restype = ctypes.c_int
    lib.secp256k1_schnorrsig_verify.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_size_t,
        ctypes.c_char_p,
    ]
    ctx = lib.secp256k1_context_create(257)  # CONTEXT_VERIFY
    assert ctx

    def schnorr_ok(ev):
        # PITFALL (measured on FuriPhone, Debian libsecp256k1 0.2.0):
        # xonly_pubkey_parse writes 64 bytes into the output buffer; a
        # 32-byte buffer silently corrupts the heap and segfaults later.
        xonly = ctypes.create_string_buffer(64)
        if (
            lib.secp256k1_xonly_pubkey_parse(
                ctx, xonly, bytes.fromhex(ev["pubkey"])
            )
            != 1
        ):
            return False
        return (
            lib.secp256k1_schnorrsig_verify(
                ctx,
                bytes.fromhex(ev["sig"]),
                bytes.fromhex(ev["id"]),
                32,
                xonly,
            )
            == 1
        )

    def d():
        ok = 0
        for ev in evs[:N]:
            if NU.compute_event_id(ev) == ev["id"] and schnorr_ok(ev):
                ok += 1
        return ok

    burst_wall(d, "D_ctypes_libsecp256k1")

    # sanity: a flipped signature bit must fail through the same path
    bad = dict(evs[0])
    sig = bytearray(bytes.fromhex(bad["sig"]))
    sig[0] ^= 1
    bad["sig"] = sig.hex()
    RESULTS["D_sanity_reject"] = not schnorr_ok(bad)

    # E) GIL contention probe: main-thread UI-like ticks (small json.loads
    # frames, the per-scroll frame parsing) while a worker churns a 2048-event
    # verification burst — house pure-Python vs ctypes C.
    frame = json.dumps(["EVENT", "sub1", evs[0]])

    def ticks(seconds):
        lat = []
        end = time.perf_counter() + seconds
        while time.perf_counter() < end:
            t0 = time.perf_counter()
            for _ in range(20):
                json.loads(frame)
            lat.append((time.perf_counter() - t0) * 1000.0)
        return lat

    def probe(name, bg):
        stop = threading.Event()

        def loop():
            while not stop.is_set():
                for i in range(0, N, 256):
                    HOUSE.batch_verify(evs[i : i + 256]) if bg == "house" else [
                        schnorr_ok(ev) for ev in evs[i : i + 256]
                    ]

        th = threading.Thread(target=loop, daemon=True)
        th.start()
        time.sleep(0.2)  # bg reaches steady-state load
        lat = ticks(3)
        stop.set()
        th.join(timeout=5)
        RESULTS[f"E_gil_{name}"] = {
            "tick_median_ms": round(statistics.median(lat), 2),
            "tick_p95_ms": round(sorted(lat)[int(len(lat) * 0.95) - 1], 2),
            "tick_max_ms": round(max(lat), 2),
        }
        print(f"E_gil_{name}", RESULTS[f"E_gil_{name}"], flush=True)

    probe("idle", None)
    probe("house_purepython_batch", "house")
    probe("ctypes_libsecp256k1", "ctypes")

    with open(os.path.join(os.path.dirname(__file__), "results_crypto.json"), "w") as f:
        json.dump(RESULTS, f, indent=2)
    print("DONE crypto")


if __name__ == "__main__":
    main()

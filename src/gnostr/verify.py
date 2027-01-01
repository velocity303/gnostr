"""GNOSTR-VERIFY (t_74ae6ce2): verify-on-ingest primitives.

Every event arriving from a relay must pass id-recompute + BIP-340
verification BEFORE it reaches the DB or the UI (spec: this card; the
single-event path reuses zaps.request.verify_event_sig so the canonical
serializer is byte-identical to every other verify call site — no
false drops from serializer drift on addressable/encrypted kinds).

Why a batch verifier: pure-Python single schnorr verify is ~2.2 ms
(VID-FLX1-FREEZE already moved this off affine pow-modinv onto ecdsa
Jacobian arithmetic; that is the floor for the pure-Python path). At
relay burst rates that starves ingest, so bursts are verified with the
standard randomized batch equation (Bitcoin Core's SchnorrBatchVerifier
construction): pick random a_i, check

    sum a_i * (s_i*G - e_i*P_i - C_i) == O

where C_i = lift_x(r_i). A batch that fails is re-checked per event so
the exact bad events are identified (and so a malformed input can never
poison the verdict of a valid sibling). Randomized coefficients make a
forged batch-pass require solving a discrete log (Add-Dekker-Bosma class
attacks are defeated by the per-batch randomness).

No native libsecp256k1 exists in the GNOME flatpak runtime or on the
dev hosts (verified 2026-12-18), so this is pure Python on ecdsa
PointJacobi arithmetic. A fixed-window bucket MSM amortizes the 2n
scalar multiplications into ~one pass of point additions per window.
"""

import hashlib
import secrets

from ecdsa import SECP256k1
from ecdsa.ellipticcurve import INFINITY, PointJacobi

from gnostr.nostr_utils import compute_event_id
from gnostr.zaps.request import _N as _CURVE_N
from gnostr.zaps.request import _P as _CURVE_P
from gnostr.zaps.request import _tagged as _bip340_tagged
from gnostr.zaps.request import verify_event_sig

# Curve arithmetic shortcuts (same params as zaps/request.py).
_G = SECP256k1.generator


def _lift_x_even(x):
    """BIP-340 lift_x: even-y point with abscissa x, or None."""
    if x >= _CURVE_P:
        return None
    y2 = (pow(x, 3, _CURVE_P) + 7) % _CURVE_P
    y = pow(y2, (_CURVE_P + 1) // 4, _CURVE_P)
    if (y * y) % _CURVE_P != y2:
        return None
    return PointJacobi(SECP256k1.curve, x, y if y % 2 == 0 else _CURVE_P - y, 1)


def _challenge(r_x, pubkey_x, msg32):
    """BIP-340 tagged challenge e = int(tagged('BIP0340/challenge', ...))."""
    return (
        int.from_bytes(
            _bip340_tagged(
                "BIP0340/challenge",
                r_x.to_bytes(32, "big") + pubkey_x.to_bytes(32, "big") + msg32,
            ),
            "big",
        )
        % _CURVE_N
    )


# Fixed MSM window width; desktop sweep (256/512-event batches,
# bench_ingest.py): w=6 measured fastest correct at ~1.1-1.2k ev/s drain
# (w=4: ~950, w=5: ~1.05k, w=7: ~1.15k but 128 buckets — w=6 is the
# scatter/accumulate optimum for our 256-event batches).
_MSM_WINDOW = 6


def _msm(points, scalars):
    """Fixed-window bucket multi-scalar multiplication: sum k_i * P_i.

    Each of the 256//w windows costs one scatter pass (len(points) adds)
    plus <=(2^w-1) accumulate adds, instead of a full scalar
    multiplication per point.
    """
    w = _MSM_WINDOW
    mask = (1 << w) - 1
    buckets = [INFINITY] * (1 << w)
    total = INFINITY
    # ceil(256/w) windows so the top bits are covered for any w.
    for win in range((256 + w - 1) // w - 1, -1, -1):
        for i in range(len(buckets)):
            buckets[i] = INFINITY
        for pt, k in zip(points, scalars):
            d = (k >> (win * w)) & mask
            if d:
                buckets[d] = buckets[d] + pt
        running = INFINITY
        for b in range(mask, 0, -1):
            if buckets[b] is not INFINITY:
                running = running + buckets[b]
            # running == sum of buckets[b..2^w-1] here; every window step
            # contributes it once (Pippinger), NOT only on non-empty b.
            total = total + running
        if win:  # shift between windows only — never after the last
            for _ in range(w):
                total = total.double()
    return total


def parse_event_fields(event):
    """Cheap shape check + field extraction. Returns (ok, reason).

    Never raises on malformed input — relay bytes are hostile.
    """
    if not isinstance(event, dict):
        return False, "not-a-dict"
    for f, want in (("id", 64), ("pubkey", 64), ("sig", 128)):
        v = event.get(f)
        # Lowercase-only hex: NIP-01 mandates lowercase, and batch_verify
        # lowercases ev["id"] while verify_event_sig compares the digest
        # against the exact string — accepting uppercase here would give the
        # two paths different verdicts for the same event.
        if (
            not isinstance(v, str)
            or len(v) != want
            or any(c not in "0123456789abcdef" for c in v)
        ):
            return False, f"bad-{f}"
    kind = event.get("kind")
    created_at = event.get("created_at")
    # bool is an int subclass: `kind: true` / `created_at: false` must not
    # pass the shape check (JSON true/false are not valid kind/timestamps).
    if not (
        isinstance(kind, int)
        and not isinstance(kind, bool)
        and isinstance(created_at, int)
        and not isinstance(created_at, bool)
    ):
        return False, "bad-kind-or-created_at"
    if not isinstance(event.get("content"), str) or not isinstance(
        event.get("tags"), list
    ):
        return False, "bad-content-or-tags"
    return True, ""


def verify_event(event):
    """Single-event verdict: id recompute + BIP-340 (canonical path)."""
    ok, _ = parse_event_fields(event)
    if not ok:
        return False
    return verify_event_sig(event)


def batch_verify(events):
    """True iff every event in the batch verifies.

    Returns False on ANY failure (including malformed inputs); the caller
    MUST then fall back to per-event verify_event() to identify which
    events are bad. Never raises.
    """
    try:
        g_scalar = 0
        points = []
        scalars = []
        for ev in events:
            ok, _ = parse_event_fields(ev)
            if not ok:
                return False
            if compute_event_id(ev) != ev["id"].lower():
                return False  # id does not match canonical serialization
            pk_x = int(ev["pubkey"], 16)
            p_pt = _lift_x_even(pk_x)
            if p_pt is None:
                return False
            sig = ev["sig"]
            r = int(sig[:64], 16)
            s = int(sig[64:], 16)
            if r >= _CURVE_P or s >= _CURVE_N:
                return False
            c_pt = _lift_x_even(r)
            if c_pt is None:
                return False
            e = _challenge(r, pk_x, bytes.fromhex(ev["id"]))
            a = secrets.randbelow(_CURVE_N - 1) + 1
            g_scalar = (g_scalar + a * s) % _CURVE_N
            # Negation folded into the scalars (PointJacobi has no __sub__):
            # check (sum a_i s_i) G + MSM({P_i,C_i}, {N-a_i e_i, N-a_i}) == O
            points.append(p_pt)
            scalars.append((-a * e) % _CURVE_N)
            points.append(c_pt)
            scalars.append((-a) % _CURVE_N)
        total = g_scalar * _G + _msm(points, scalars)
        # ecdsa returns the PointInfinity singleton (no to_affine) when the
        # sum cancels; affine infinity has x() is None.
        aff = total.to_affine() if hasattr(total, "to_affine") else total
        return aff.x() is None
    except Exception:
        return False

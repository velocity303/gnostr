"""VID-CODEC: runtime video codec policy for yt-dlp format selection.

Why this exists
---------------
The Librem 5-class Cortex-A53 has no AV1 hardware decode and the
runtime's software AV1 (libaom) cannot sustain 720p — yet yt-dlp's
old height-only selector resolved dQw4w9WgXcQ to 398+251 (AV1 720p +
Opus, verified on-device 2026-12-31). A hardcoded H.264 selector
would over-restrict runtimes that CAN decode AV1/VP9, so instead we
probe the GStreamer element registry at startup, map what we find onto
a ranked (codec, max-height) policy, and build the yt-dlp ``-f`` chain
from that ranking.

Policy mapping (James, 2026-12-31 scope update):
  * hardware decoder present  -> codec allowed <=720p
  * software-only, ARM little cores -> avc1 <=480, vp9 <=360, av1 off
    (presence != real-time: avdec_av1/av1dec exist on some images but
    cannot sustain playback on a53)
  * software-only, x86_64     -> av1 allowed <=720 (and vp9/avc1 <=720)
  * nothing detected          -> conservative avc1<=480 + vp9<=360

Probe results are cached in the client_state kv store under a runtime
signature key (machine + GStreamer version — the runtime factors that
actually determine decoder availability; flatpak exposes no runtime ID
from inside the sandbox), so the probe is one-shot per runtime, not
per launch.

Module discipline: stays importable WITHOUT gi (pytest suite + the
on-device CLI probe). All gi imports happen inside probe_decoders().
"""

import json
import os
import platform

# yt-dlp vcodec tokens, best-first within each capability class.
# H.264 in MP4 streams reports as avc1*; vp9/av1 report verbatim.
CODEC_PRIORITY = ("avc1", "vp9", "av1")

# Hardware decoder element-name rules (matched case-insensitively):
# family prefix + codec token + "dec" suffix. v4l2 stateless/stateful,
# vaapi, and rockchip mpp are the families that matter on ARM boards.
_HW_PREFIXES = ("v4l2", "vaapi", "mpp")
_HW_CODEC_TOKENS = {"avc1": "h264", "vp9": "vp9", "av1": "av1"}

# Software decoder element names (exact). av1dec = libaom wrapper;
# present on some runtimes but NOT usable for sustained playback on
# ARM little cores — hence the policy mapping above, not the probe.
_SW_ELEMENTS = {
    "avc1": ("avdec_h264",),
    "vp9": ("avdec_vp9",),
    "av1": ("avdec_av1", "av1dec"),
}

# Candidate decoder elements per codec, hardware first (the 2026-12-31
# scope-update probe list). The default probe path checks these with
# Gst.ElementFactory.find(): registry ENUMERATION drifts across PyGObject
# versions — ElementFactory.list() is absent on the librem5 runtime's
# GStreamer 1.28 binding (verified on-device 2026-12-31) — while find()
# is stable. Injected factory_names (tests) skip this entirely.
_HW_CANDIDATES = {
    "avc1": ("v4l2h264dec", "vaapih264dec", "mpph264dec"),
    "vp9": ("v4l2vp9dec", "vaapivp9dec", "mppvp9dec"),
    "av1": ("v4l2av1dec", "vaapiav1dec", "mppav1dec"),
}
_ALL_CANDIDATES = tuple(
    name
    for group in (_HW_CANDIDATES, _SW_ELEMENTS)
    for names in group.values()
    for name in names
)

# Conservative fallback when the probe finds nothing (broken registry,
# non-flatpak dev shell without gstreamer plugins): the verified
# interim H.264-480 policy that played on librem5 (.236).
_CONSERVATIVE_TIERS = [("avc1", 480), ("vp9", 360)]

_state = None  # {"tiers", "selector", "probe", "source", "sig"}
_logged = False


def _is_hw(factory_names, codec):
    token = _HW_CODEC_TOKENS[codec]
    for name in factory_names:
        low = str(name).lower()
        if low.endswith("dec") and token in low and low.startswith(_HW_PREFIXES):
            return True
    return False


def probe_decoders(factory_names=None):
    """Map each codec to "hw" / "sw" / None from the GStreamer registry.

    ``factory_names`` may be injected (tests, device probes); the
    default checks _ALL_CANDIDATES with Gst.ElementFactory.find() and
    returns {} on any failure (missing gi, uninitialised registry).
    """
    if factory_names is None:
        try:
            import gi

            gi.require_version("Gst", "1.0")
            from gi.repository import Gst

            # Idempotent: the app inits in do_activate before this runs;
            # calling again is a no-op, and it makes the probe work even
            # standalone (find() needs an initialised registry).
            Gst.init(None)
            ef = Gst.ElementFactory
            factory_names = [
                n for n in _ALL_CANDIDATES if ef.find(n) is not None
            ]
        except Exception:
            return {}
    names = [str(n) for n in factory_names]
    low = {n.lower() for n in names}
    probe = {}
    for codec in CODEC_PRIORITY:
        if _is_hw(names, codec):
            probe[codec] = "hw"
        elif low & set(_SW_ELEMENTS[codec]):
            probe[codec] = "sw"
        else:
            probe[codec] = None
    return probe


def policy_from_probe(probe, machine=None):
    """Rank the probe result into (codec_token, max_height) tiers."""
    machine = machine or platform.machine()
    is_x86 = machine.startswith(("x86_64", "i386", "i686"))
    tiers = []
    # Hardware decoders first: any codec they cover is safe at 720p.
    for codec in CODEC_PRIORITY:
        if probe.get(codec) == "hw":
            tiers.append((codec, 720))
    # Software-only tiers, per the ARM-little-core reality.
    for codec in CODEC_PRIORITY:
        if probe.get(codec) == "sw":
            if is_x86:
                tiers.append((codec, 720))
            elif codec == "avc1":
                tiers.append((codec, 480))
            elif codec == "vp9":
                tiers.append((codec, 360))
            # av1: disabled on ARM — libaom cannot sustain playback.
    return tiers or list(_CONSERVATIVE_TIERS)


def format_selector(tiers):
    """Build the yt-dlp -f chain: per-tier split A/V, bare fallback last.

    Each tier: ``bv*[vcodec^=tok][height<=H]+ba/b[vcodec^=tok][height<=H]``.
    yt-dlp tries ``/``-separated branches best-first, so a video whose
    top tier is unavailable falls through to the next codec. The bare
    ``b`` catches progressive-only streams; the final ``bv*+ba/b`` is an
    absolute last resort (any best-video+best-audio pair, else any
    progressive) so a video whose served formats match no tier still
    plays instead of hard-failing with "Requested format is not
    available" (IlzBYQDDuNU, 2027-01-01). Last-resort picks may be a
    codec the runtime cannot decode — the playback-error toast from
    VID-CODEC surfaces those cases.
    """
    parts = [
        f"bv*[vcodec^={tok}][height<={h}]+ba/b[vcodec^={tok}][height<={h}]"
        for tok, h in tiers
    ]
    parts.append("b")
    parts.append("bv*+ba/b")
    return "/".join(parts)


def runtime_signature():
    """Cache key component: app + machine + GStreamer version.

    GStreamer version tracks the flatpak runtime's decoder plugins;
    flatpak exposes no runtime ID from inside the sandbox, so this is
    the functional equivalent for cache invalidation.
    """
    app = os.environ.get("FLATPAK_ID") or "dev"
    machine = platform.machine()
    gst = "nogst"
    try:
        import gi

        gi.require_version("Gst", "1.0")
        from gi.repository import Gst

        # version_string() -> "GStreamer 1.28.6"; getVersion() does not
        # exist in the PyGObject bindings (verified on librem5 runtime).
        ver = str(Gst.version_string()).split()[-1]
        gst = ".".join(ver.split(".")[:2])
    except Exception:
        pass
    return f"{app}:{machine}:gst{gst}"


def describe(tiers, probe=None):
    """One-line human summary of a policy (startup log + device evidence)."""
    parts = []
    for tok, h in tiers:
        kind = (probe or {}).get(tok) or "cons"
        parts.append(f"{tok}\u2264{h}({kind})")
    return ", ".join(parts)


def _default_log(msg):
    """Default logger. flush=True: the startup ranking line must land in
    redirected logs (dm4-run.log) immediately, not at stdout buffer-fill."""
    print(msg, flush=True)


def init(kv_get=None, kv_set=None, log=_default_log, machine=None, factory_names=None):
    """One-shot startup probe with kv cache. Never raises.

    Cache hit -> reuse tiers (no probe). Miss -> probe, rank, store.
    Logs the detected ranking exactly once per process.
    """
    global _state, _logged
    sig = runtime_signature()
    key = f"video_policy:{sig}"
    tiers, probe, source = None, None, None
    if kv_get is not None:
        try:
            raw = kv_get(key)
            if raw:
                data = json.loads(raw) if isinstance(raw, str) else raw
                tiers = [(str(t), int(h)) for t, h in data.get("tiers", [])]
                if tiers:
                    source = "cache"
        except Exception:
            tiers = None
    if not tiers:
        probe = probe_decoders(factory_names)
        tiers = policy_from_probe(probe, machine)
        source = "probe"
        if kv_set is not None:
            try:
                kv_set(key, json.dumps({"tiers": tiers}))
            except Exception:
                pass
    _state = {
        "tiers": tiers,
        "selector": format_selector(tiers),
        "probe": probe,
        "source": source,
        "sig": sig,
    }
    if not _logged:
        _logged = True
        machine_s = machine or platform.machine()
        log(
            f"\U0001F3AC[POLICY] video codec policy ({machine_s}, {source}): "
            f"{describe(tiers, probe)} -> {key}"
        )
    return tiers


def selector():
    """Active yt-dlp format chain. Lazily probes if init() was skipped."""
    if _state is None:
        init()
    return _state["selector"]


def tiers():
    """Active ranked policy as [(codec, max_height), ...]."""
    if _state is None:
        init()
    return list(_state["tiers"])


def reset():
    """Clear module state (tests only)."""
    global _state, _logged
    _state = None
    _logged = False
"""
VID-CODEC: runtime codec policy — probe → ranked tiers → yt-dlp -f chain.

Pins the policy mapping from the 2026-12-31 scope update:
  * hardware decoder present -> codec allowed <=720p
  * software-only ARM little cores -> avc1 <=480, vp9 <=360, av1 off
  * software-only x86_64 -> av1 allowed <=720
  * nothing detected -> conservative avc1<=480 + vp9<=360

The verified device picks (dQw4w9WgXcQ -> 135+251, jNQXAC9IVRw -> 133+251
on librem5 .236, 2026-12-31) come from the FIRST branch of the ARM
SW-only chain asserted in test_selector_chain_shape.
"""

import pytest

import gnostr.video_policy as vp


@pytest.fixture(autouse=True)
def _reset_policy_state():
    vp.reset()
    yield
    vp.reset()


# --- probe ---------------------------------------------------------------


def test_probe_detects_hw_and_sw():
    names = ["v4l2h264dec", "avdec_vp9", "av1dec", "vp9dec", "queue"]
    probe = vp.probe_decoders(names)
    assert probe["avc1"] == "hw"  # v4l2h264dec
    assert probe["vp9"] == "sw"  # avdec_vp9 ("vp9dec" is not a real element)
    assert probe["av1"] == "sw"  # av1dec (libaom)


def test_probe_vaapi_vp9_case_insensitive():
    assert vp.probe_decoders(["vaapiVP9dec"])["vp9"] == "hw"


def test_probe_mpp_and_av1_hw():
    probe = vp.probe_decoders(["mpph264dec", "v4l2av1dec"])
    assert probe["avc1"] == "hw"
    assert probe["av1"] == "hw"
    assert probe["vp9"] is None


def test_probe_sw_only_avc1():
    probe = vp.probe_decoders(["avdec_h264"])
    assert probe == {"avc1": "sw", "vp9": None, "av1": None}


def test_probe_empty_names():
    assert vp.probe_decoders([]) == {"avc1": None, "vp9": None, "av1": None}


def test_probe_default_gi_failure_returns_empty(monkeypatch):
    """Un-importable gi.repository (no GStreamer) must degrade to {}."""
    import sys

    # None in sys.modules makes `from gi.repository import Gst` raise
    # ImportError — the real headless/no-GStreamer failure mode.
    monkeypatch.setitem(sys.modules, "gi.repository", None)
    assert vp.probe_decoders() == {}


# --- policy mapping ------------------------------------------------------


def test_policy_arm_sw_only_matches_verified_interim():
    probe = {"avc1": "sw", "vp9": "sw", "av1": None}
    assert vp.policy_from_probe(probe, "aarch64") == [("avc1", 480), ("vp9", 360)]


def test_policy_arm_sw_av1_disabled_even_if_present():
    """av1dec exists on some images but cannot sustain a53 playback."""
    probe = {"avc1": "sw", "vp9": "sw", "av1": "sw"}
    assert vp.policy_from_probe(probe, "armv7l") == [("avc1", 480), ("vp9", 360)]


def test_policy_x86_sw_av1_allowed_720():
    probe = {"avc1": "sw", "vp9": "sw", "av1": "sw"}
    assert ("av1", 720) in vp.policy_from_probe(probe, "x86_64")


def test_policy_hw_wins_at_720():
    probe = {"avc1": "hw", "vp9": None, "av1": None}
    assert vp.policy_from_probe(probe, "aarch64") == [("avc1", 720)]


def test_policy_hw_tiers_first_then_sw():
    probe = {"avc1": "sw", "vp9": "hw", "av1": None}
    assert vp.policy_from_probe(probe, "aarch64") == [("vp9", 720), ("avc1", 480)]


def test_policy_empty_probe_conservative():
    assert vp.policy_from_probe({}, "aarch64") == [("avc1", 480), ("vp9", 360)]


# --- selector chain ------------------------------------------------------


def test_selector_chain_shape():
    sel = vp.format_selector([("avc1", 480), ("vp9", 360)])
    assert sel == (
        "bv*[vcodec^=avc1][height<=480]+ba/b[vcodec^=avc1][height<=480]"
        "/bv*[vcodec^=vp9][height<=360]+ba/b[vcodec^=vp9][height<=360]"
        "/b/bv*+ba/b"
    )
    # First branch = the verified interim selector's first branch; on the
    # phone it resolves dQw4w9WgXcQ -> 135+251 (H.264 480p + Opus).
    assert sel.split("/")[0] == "bv*[vcodec^=avc1][height<=480]+ba"
    # Progressive before the unrestricted last resort; the catch-all
    # guarantees the chain matches whenever ANY format exists, so
    # "Requested format is not available" cannot be user-visible.
    # (Note: the "/" inside "bv*+ba/b" is itself a yt-dlp branch
    # separator: ... / b / bv*+ba / b — progressive, then best-video
    # +best-audio, then progressive-only as the absolute last resort.)
    assert sel.endswith("/b/bv*+ba/b")


# --- init / caching ------------------------------------------------------


def test_init_caches_in_kv_and_probes_once():
    calls = {"probe": 0}
    real_probe = vp.probe_decoders

    def counting_probe(factory_names=None):
        calls["probe"] += 1
        return real_probe(factory_names)

    kv = {}
    logs = []
    vp.probe_decoders = counting_probe
    try:
        vp.init(
            kv_get=kv.get,
            kv_set=lambda k, v: kv.__setitem__(k, v),
            log=logs.append,
            machine="aarch64",
            factory_names=["v4l2h264dec", "avdec_vp9"],
        )
        assert calls["probe"] == 1
        assert len(logs) == 1 and "[POLICY]" in logs[0]
        assert vp.tiers() == [("avc1", 720), ("vp9", 360)]
        assert any(k.startswith("video_policy:") for k in kv)

        # Second init on the same runtime = cache hit, no re-probe,
        # and the ranking logs exactly once per process.
        vp.init(
            kv_get=kv.get,
            kv_set=lambda k, v: kv.__setitem__(k, v),
            log=logs.append,
            machine="aarch64",
            factory_names=["v4l2h264dec"],
        )
        assert calls["probe"] == 1
        assert vp.tiers() == [("avc1", 720), ("vp9", 360)]
        assert len(logs) == 1
    finally:
        vp.probe_decoders = real_probe


def test_init_survives_corrupt_cache():
    logs = []
    vp.init(
        kv_get=lambda k: "{not json",
        kv_set=lambda k, v: None,
        log=logs.append,
        machine="aarch64",
        factory_names=["avdec_h264"],
    )
    assert vp.tiers() == [("avc1", 480)]
    assert len(logs) == 1


def test_init_without_kv_still_works():
    logs = []
    vp.init(log=logs.append, machine="aarch64", factory_names=[])
    assert vp.tiers() == [("avc1", 480), ("vp9", 360)]  # conservative
    assert "[POLICY]" in logs[0]


def test_lazy_selector_without_init():
    """renderer may call selector() before any init (tests, headless)."""
    sel = vp.selector()
    assert sel.endswith("/b")
    assert "vcodec^=avc1" in sel
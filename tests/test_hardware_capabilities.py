from concurrent.futures import ThreadPoolExecutor
import struct
import zlib

import pytest

from shiyi_desktop_pet import hardware_capabilities as hardware
from shiyi_desktop_pet._mf_video_decoder import CompactHitmask


def _profile(*, software=False, video=True, dcomp=True, av1_mft=True, hevc_mft=True):
    return hardware._make_profile(
        "NVIDIA GeForce RTX 4070 SUPER", 0x10DE, 12 << 30, software, video, dcomp,
        {"av1": (True, True), "hevc": (True, False), "h264": (True, False), "vp9": (True, True)},
        {"av1": av1_mft, "hevc": hevc_mft, "h264": True, "vp9": True},
    )


def test_capability_requires_profile_format_and_mft():
    profile = _profile()
    assert profile.hw_codecs == frozenset({"av1_8", "av1_10", "hevc_8", "h264_8"})
    assert profile.recommended_tier == "tier_s_av1_hw"
    assert profile.summary_label == "AV1 10-bit 硬解就绪 (RTX 4070 SUPER)"
    legacy = _profile(av1_mft=False, hevc_mft=False)
    assert legacy.hw_codecs == frozenset({"h264_8"})
    assert legacy.recommended_tier == "tier_a_legacy_hw"


def test_software_adapter_and_missing_video_device_cannot_enable_hardware_decoding():
    for profile in (_profile(software=True), _profile(video=False)):
        assert not profile.hw_codecs
        assert profile.recommended_tier == "tier_b_webp_compat"
        assert profile.summary_label == "兼容模式 (WebP)"


def test_dcomp_unavailable_recommends_webp():
    profile = _profile(dcomp=False)
    assert "av1_10" in profile.hw_codecs
    assert profile.recommended_tier == "tier_b_webp_compat"


def test_non_windows_is_safe_cached_and_refreshable(monkeypatch):
    monkeypatch.setattr(hardware.sys, "platform", "linux")
    monkeypatch.setattr(hardware, "_default_profile", None)
    first = hardware.probe_hardware_capabilities()
    assert hardware.probe_hardware_capabilities() is first
    refreshed = hardware.probe_hardware_capabilities(force_refresh=True)
    assert refreshed == first and refreshed is not first
    assert not refreshed.hw_codecs


def test_windows_probe_failure_returns_compatibility_profile(monkeypatch):
    monkeypatch.setattr(hardware.sys, "platform", "win32")
    monkeypatch.setattr(hardware, "_default_profile", None)

    def fail():
        raise OSError("Missing D3D11")

    monkeypatch.setattr(hardware, "_new_video_device", fail)
    failed = hardware.probe_hardware_capabilities(force_refresh=True)
    assert failed.recommended_tier == "tier_b_webp_compat"
    assert failed.gpu_profiles == dict.fromkeys(("av1", "hevc", "h264", "vp9"), (False, False))
    assert failed.mf_decoders == dict.fromkeys(("av1", "hevc", "h264", "vp9"), False)


def test_webp_only_and_circuit_breaker_skip_probe(monkeypatch):
    probe_devices = []

    def probe(device):
        probe_devices.append(device)
        return _profile()

    monkeypatch.setattr(hardware, "probe_hardware_capabilities", probe)
    breaker = hardware.VideoDecodeCircuitBreaker()
    assert not hardware.can_use_hardware_video("av1", 10, decode_mode="webp_only", breaker=breaker)
    breaker.record_failure("AV1", "CPU buffer")
    assert breaker.is_tripped("av1")
    assert breaker.failure_reason("av1") == "CPU buffer"
    assert not hardware.can_use_hardware_video("av1", 10, breaker=breaker)
    assert probe_devices == []
    breaker.reset()
    assert breaker.failure_reason("av1") == ""
    assert hardware.can_use_hardware_video("AV1", 10, d3d_device=200, breaker=breaker)
    assert not hardware.can_use_hardware_video("h264", 10, d3d_device=200, breaker=breaker)
    assert probe_devices == [200, 200]


def test_circuit_breaker_accepts_concurrent_failure_reports():
    breaker = hardware.VideoDecodeCircuitBreaker()
    codecs = ["av1", "hevc", "h264"]
    with ThreadPoolExecutor(max_workers=3) as workers:
        list(workers.map(lambda codec: breaker.record_failure(codec, codec + " failed"), codecs))
    assert all(breaker.is_tripped(codec) for codec in codecs)
    assert [breaker.failure_reason(codec) for codec in codecs] == [codec + " failed" for codec in codecs]


def test_hitmask_msb_first_stride_and_mirroring():
    frame_pixels = [True, False, False, False, False, False, False, False, True]
    encoded = CompactHitmask.encode_frames((frame_pixels, b"\x20\x00"), 3, 3, scale_div=4)
    assert struct.unpack_from("<4sHHHHI", encoded) == (b"DCHM", 1, 3, 3, 4, 2)
    assert zlib.decompress(encoded[16:]) == b"\x80\x80\x20\x00"
    mask = CompactHitmask.from_bytes(encoded)
    assert mask.hit_test(0, 0, 0)
    assert mask.hit_test(0, 0.99, 0.99)
    assert mask.hit_test(0, 0.99, 0, mirrored=True)
    assert not mask.hit_test(0, 0.99, 0)
    assert mask.hit_test(1, 0.99, 0)
    for frame, x, y in ((-1, 0, 0), (2, 0, 0), (0, 1, 0), (0, 0, float("nan")), (0, -0.1, 0)):
        assert not mask.hit_test(frame, x, y)


def test_hitmask_missing_file_and_corrupt_bitmap(tmp_path):
    assert not CompactHitmask.load(tmp_path / "missing.bin").hit_test(0, 0.5, 0.5)
    assert not CompactHitmask.load(None).hit_test(0, 0.5, 0.5)
    encoded = CompactHitmask.encode_frames([b"\x80"], 1, 1)
    for broken in (encoded[:-1], encoded + b"trailing", b"BAD!" + encoded[4:]):
        with pytest.raises(ValueError):
            CompactHitmask.from_bytes(broken)
    oversized = struct.pack("<4sHHHHI", b"DCHM", 1, 65535, 65535, 8, 10) + zlib.compress(b"")
    with pytest.raises(ValueError, match="size limit"):
        CompactHitmask.from_bytes(oversized)

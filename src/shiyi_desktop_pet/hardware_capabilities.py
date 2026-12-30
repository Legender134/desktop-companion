"""Detect Windows video playback capabilities on the active D3D11 adapter."""

from __future__ import annotations

import ctypes as C
from dataclasses import dataclass, replace
import logging
import sys
from threading import Lock, Thread
from time import monotonic

from ._video_native import (
    BOOL,
    DXGI_FORMAT_NV12,
    DXGI_FORMAT_P010,
    GUID,
    HRESULT,
    PGUID,
    PPTR,
    PTR,
    UINT,
    VIDEO_SUBTYPES,
    MediaFoundation,
    check_hr,
    com_call,
    dll_function,
    load_library,
    media_guid,
    query_interface,
    release,
)

_LOG = logging.getLogger(__name__)
_IDXGI_DEVICE = GUID.from_str("54ec77fa-1377-44e6-8c32-88fd5f44c84c")
_IDXGI_ADAPTER1 = GUID.from_str("29038f61-3839-4626-91fd-086879011a05")
_ID3D11_VIDEO_DEVICE = GUID.from_str("10ec4d5b-975a-4689-b9e4-d0aac30fe333")
_IDCOMPOSITION_DEVICE = GUID.from_str("c37ea93a-e7aa-450d-b16f-9746cb0407f3")
_MFT_CATEGORY_VIDEO_DECODER = GUID.from_str("d6c02d4b-6833-45b4-971a-05a4b04bab91")
_MFT_ENUM_FLAGS = 0x01 | 0x02 | 0x10  # SYNCMFT | ASYNCMFT | LOCALMFT
_DXGI_ADAPTER_FLAG_SOFTWARE = 0x02

_VIDEO_FORMATS = (DXGI_FORMAT_NV12, DXGI_FORMAT_P010)
_CODEC_PROFILES = {
    # AV1 Main supports both 8-bit and 10-bit 4:2:0.
    "b8be4ccb-cf53-46ba-8d59-d6b8a6da5d2a": ("av1", _VIDEO_FORMATS),
    "5b11d51b-2f4c-4452-bcc3-09f2a1160cc0": ("hevc", (DXGI_FORMAT_NV12,)),
    "107af0e0-ef1a-4d19-aba8-67a163073d13": ("hevc", (DXGI_FORMAT_P010,)),
    "1b81be68-a0c7-11d3-b984-00c04f2e73c5": ("h264", (DXGI_FORMAT_NV12,)),
    "1b81be69-a0c7-11d3-b984-00c04f2e73c5": ("h264", (DXGI_FORMAT_NV12,)),
    "463707f8-a1d0-4585-876d-83aa6d60b89e": ("vp9", (DXGI_FORMAT_NV12,)),
    "a4c749ef-6ecf-48aa-8448-50a7a1165ff7": ("vp9", (DXGI_FORMAT_P010,)),
}
_CODEC_PROFILES = {bytes(GUID.from_str(guid)): value for guid, value in _CODEC_PROFILES.items()}
_SUPPORTED_CODECS = (
    ("av1", 10, "AV1"),
    ("av1", 8, "AV1"),
    ("hevc", 10, "HEVC"),
    ("hevc", 8, "HEVC"),
    ("h264", 8, "H.264"),
)


@dataclass(frozen=True)
class HardwareCapabilityProfile:
    adapter_name: str
    vendor_id: int
    dedicated_vram_bytes: int
    is_software_adapter: bool
    d3d11_video_available: bool
    dcomp_available: bool
    gpu_profiles: dict[str, tuple[bool, bool]]
    mf_decoders: dict[str, bool]
    hw_codecs: frozenset[str]
    recommended_tier: str
    summary_label: str


class _Luid(C.Structure):
    _fields_ = [("low", UINT), ("high", C.c_int32)]


class _AdapterDesc1(C.Structure):
    _fields_ = [
        ("description", C.c_wchar * 128),
        ("vendor_id", UINT),
        ("device_id", UINT),
        ("subsys_id", UINT),
        ("revision", UINT),
        ("dedicated_video_memory", C.c_size_t),
        ("dedicated_system_memory", C.c_size_t),
        ("shared_system_memory", C.c_size_t),
        ("adapter_luid", _Luid),
        ("flags", UINT),
    ]


class _MftTypeInfo(C.Structure):
    _fields_ = [("major_type", GUID), ("subtype", GUID)]


def _make_profile(
    adapter_name: str,
    vendor_id: int,
    dedicated_vram_bytes: int,
    is_software_adapter: bool,
    d3d11_video_available: bool,
    dcomp_available: bool,
    gpu_profiles: dict[str, tuple[bool, bool]],
    mf_decoders: dict[str, bool],
) -> HardwareCapabilityProfile:
    hw_codecs = frozenset(
        f"{codec}_{depth}"
        for codec, depth, _ in _SUPPORTED_CODECS
        if not is_software_adapter
        and d3d11_video_available
        and gpu_profiles[codec][depth == 10]
        and mf_decoders[codec]
    )
    tier = "tier_b_webp_compat"
    summary = "兼容模式 (WebP)"
    if dcomp_available:
        for codec, depth, label in _SUPPORTED_CODECS:
            if f"{codec}_{depth}" in hw_codecs:
                tier = "tier_s_av1_hw" if codec == "av1" else "tier_a_legacy_hw"
                adapter = adapter_name.removeprefix("NVIDIA GeForce ").removeprefix("AMD Radeon ")
                summary = f"{label} {depth}-bit 硬解就绪"
                if adapter:
                    summary += f" ({adapter})"
                break
    return HardwareCapabilityProfile(
        adapter_name, vendor_id, dedicated_vram_bytes, is_software_adapter,
        d3d11_video_available, dcomp_available, gpu_profiles, mf_decoders,
        hw_codecs, tier, summary,
    )


def _fallback_profile() -> HardwareCapabilityProfile:
    return _make_profile(
        "", 0, 0, False, False, False,
        dict.fromkeys(VIDEO_SUBTYPES, (False, False)),
        dict.fromkeys(VIDEO_SUBTYPES, False),
    )


def _new_video_device() -> PTR:
    create = dll_function(
        load_library("d3d11"), "D3D11CreateDevice",
        PTR, UINT, PTR, UINT, PTR, UINT, UINT, PPTR, C.POINTER(UINT), PPTR,
    )
    device = PTR()
    # Hardware, BGRA support | video support, default feature levels, SDK 7.
    check_hr(create(None, 1, None, 0x20 | 0x800, None, 0, 7, C.byref(device), None, None),
             "D3D11CreateDevice")
    return device


def _adapter_desc(dxgi_device: PTR) -> _AdapterDesc1:
    adapter = PTR()
    adapter1 = PTR()
    try:
        check_hr(com_call(dxgi_device, 7, HRESULT, (PPTR,), C.byref(adapter)), "IDXGIDevice::GetAdapter")
        adapter1 = query_interface(adapter, _IDXGI_ADAPTER1, "QueryInterface(IDXGIAdapter1)")
        desc = _AdapterDesc1()
        check_hr(com_call(adapter1, 10, HRESULT, (C.POINTER(_AdapterDesc1),), C.byref(desc)),
                 "IDXGIAdapter1::GetDesc1")
        return desc
    finally:
        release(adapter1)
        release(adapter)


def _dcomp_available(dxgi_device: PTR) -> bool:
    output = PTR()
    try:
        create = dll_function(load_library("dcomp"), "DCompositionCreateDevice", PTR, PGUID, PPTR)
        return create(dxgi_device, C.byref(_IDCOMPOSITION_DEVICE), C.byref(output)) >= 0 and bool(output)
    except (AttributeError, OSError):
        return False
    finally:
        release(output)


def _gpu_decoder_profiles(device: PTR) -> tuple[bool, dict[str, tuple[bool, bool]]]:
    formats = {codec: set() for codec in VIDEO_SUBTYPES}
    try:
        video = query_interface(device, _ID3D11_VIDEO_DEVICE, "QueryInterface(ID3D11VideoDevice)")
    except OSError:
        return False, dict.fromkeys(VIDEO_SUBTYPES, (False, False))
    try:
        profile_count = com_call(video, 11, UINT, ())
        for index in range(profile_count):
            guid = GUID()
            check_hr(com_call(video, 12, HRESULT, (UINT, PGUID), index, C.byref(guid)),
                     "ID3D11VideoDevice::GetVideoDecoderProfile")
            profile = _CODEC_PROFILES.get(bytes(guid))
            if profile is None:
                continue
            codec, valid_formats = profile
            for fmt in valid_formats:
                supported = BOOL()
                check_hr(com_call(video, 13, HRESULT, (PGUID, UINT, C.POINTER(BOOL)),
                                  C.byref(guid), fmt, C.byref(supported)),
                         "ID3D11VideoDevice::CheckVideoDecoderFormat")
                if supported.value:
                    formats[codec].add(fmt)
        return True, {
            codec: (DXGI_FORMAT_NV12 in values, DXGI_FORMAT_P010 in values)
            for codec, values in formats.items()
        }
    finally:
        release(video)


def _mf_decoder_availability() -> dict[str, bool]:
    decoders = {}
    with MediaFoundation() as mf:
        enumerate_mfts = dll_function(
            mf.platform, "MFTEnumEx", GUID, UINT, C.POINTER(_MftTypeInfo),
            C.POINTER(_MftTypeInfo), C.POINTER(PPTR), C.POINTER(UINT),
        )
        free = dll_function(mf.ole32, "CoTaskMemFree", PTR, restype=None)
        video_type = media_guid("vids")
        for codec, subtype in VIDEO_SUBTYPES.items():
            input_type = _MftTypeInfo(video_type, subtype)
            activate_list = PPTR()
            count = UINT()
            try:
                check_hr(enumerate_mfts(_MFT_CATEGORY_VIDEO_DECODER, _MFT_ENUM_FLAGS,
                                        C.byref(input_type), None, C.byref(activate_list),
                                        C.byref(count)), "MFTEnumEx")
                decoders[codec] = count.value > 0
            finally:
                if activate_list:
                    for i in range(count.value):
                        release(PTR(activate_list[i]))
                    free(activate_list)
    return decoders


_probe_lock = Lock()
_default_profile: HardwareCapabilityProfile | None = None
_pending_profile = replace(_fallback_profile(), summary_label="正在检测硬件能力…")
_prewarm_started = False
_video_prewarm_started = False
_adapter_profiles: dict[tuple[int, int, int, int], HardwareCapabilityProfile] = {}


@dataclass
class _LiveDevice:
    profile: HardwareCapabilityProfile | None = None


# Only the presenter can guarantee a borrowed pointer's lifetime. A new slot
# on every creation prevents pointer reuse or a late worker from reviving it.
_live_devices: dict[int, _LiveDevice] = {}


def register_video_device(address: int) -> None:
    _live_devices[address] = _LiveDevice()


def unregister_video_device(address: int) -> None:
    _live_devices.pop(address, None)
    DEFAULT_VIDEO_BREAKER.forget_device(address)


def cached_hardware_capabilities() -> HardwareCapabilityProfile:
    """Return the last published default snapshot without entering the probe lock."""
    return _default_profile or (_pending_profile if _prewarm_started else _fallback_profile())


def prewarm_hardware_capabilities(*, video: bool = False) -> None:
    """Start from the GUI thread. The first video pet can arrive after a raster pet."""
    global _prewarm_started, _video_prewarm_started
    probe = not _prewarm_started and _default_profile is None
    warm_video = video and not _video_prewarm_started
    if sys.platform != "win32" or not (probe or warm_video):
        return

    def prepare() -> None:
        profile = probe_hardware_capabilities()
        if warm_video and profile.hw_codecs and profile.dcomp_available:
            # Reuse the cached probe result when available. No D3D object or borrowed
            # device pointer crosses threads, even if the window closes now.
            try:
                from ._video_shader import video_shader_bytecode

                video_shader_bytecode()
            except Exception:
                # The presenter retains its normal retry and fallback path.
                _LOG.debug("Could not warm video shaders", exc_info=True)

    if probe:
        _prewarm_started = True
    if warm_video:
        _video_prewarm_started = True
    try:
        Thread(target=prepare, daemon=True, name="VideoCapabilities").start()
    except RuntimeError:
        if probe:
            _prewarm_started = False
        if warm_video:
            _video_prewarm_started = False


def _probe_device(device: PTR, force_refresh: bool) -> HardwareCapabilityProfile:
    if not device:
        raise ValueError("A live D3D11 device is required")
    # Never reuse readiness for a removed device, even on the same adapter.
    check_hr(com_call(device, 39, HRESULT, ()), "ID3D11Device::GetDeviceRemovedReason")
    dxgi_device = query_interface(device, _IDXGI_DEVICE, "QueryInterface(IDXGIDevice)")
    try:
        desc = _adapter_desc(dxgi_device)
        key = (desc.adapter_luid.low, desc.adapter_luid.high,
               com_call(device, 37, UINT, ()), com_call(device, 38, UINT, ()))
        if not force_refresh and key in _adapter_profiles:
            return _adapter_profiles[key]
        d3d_video, gpu_profiles = _gpu_decoder_profiles(device)
        profile = _make_profile(
            desc.description, desc.vendor_id, desc.dedicated_video_memory,
            bool(desc.flags & _DXGI_ADAPTER_FLAG_SOFTWARE), d3d_video,
            _dcomp_available(dxgi_device), gpu_profiles, _mf_decoder_availability(),
        )
        _adapter_profiles[key] = profile
        return profile
    finally:
        release(dxgi_device)


def probe_hardware_capabilities(
    d3d_device: int | PTR | None = None, *, force_refresh: bool = False,
) -> HardwareCapabilityProfile:
    """Probe a borrowed D3D11 device, or create one on the default adapter."""
    global _default_profile
    address = d3d_device.value if isinstance(d3d_device, PTR) else d3d_device
    live = _live_devices.get(address)
    if live is not None and not force_refresh and live.profile is not None:
        return live.profile
    with _probe_lock:
        if live is not None and not force_refresh and live.profile is not None:
            return live.profile
        if d3d_device is None and not force_refresh and _default_profile is not None:
            return _default_profile
        profile = _fallback_profile()
        if sys.platform == "win32":
            temporary = PTR()
            try:
                if d3d_device is None:
                    temporary = _new_video_device()
                    device = temporary
                else:
                    device = d3d_device if isinstance(d3d_device, PTR) else PTR(d3d_device)
                profile = _probe_device(device, force_refresh)
            except Exception:
                _LOG.debug("Windows video capability probe failed", exc_info=True)
            finally:
                release(temporary)
        if d3d_device is None:
            _default_profile = profile
        elif live is not None:
            live.profile = profile
        return profile


class VideoDecodeCircuitBreaker:
    """Keep a process-local set of codecs that failed hardware playback."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._failures: dict[str, str] = {}
        self._device_failures: dict[str, tuple[int, float, str]] = {}

    def record_failure(self, codec: str, reason: str) -> None:
        with self._lock:
            self._failures[codec.lower()] = str(reason)

    def record_device_failure(self, codec: str, device: int, reason: str) -> None:
        """Back off this device briefly. A replacement can be tried immediately."""
        _live_devices.pop(device, None)
        with self._lock:
            self._device_failures[codec.lower()] = device, monotonic() + 1.0, str(reason)

    def forget_device(self, device: int) -> None:
        with self._lock:
            self._device_failures = {
                key: failure for key, failure in self._device_failures.items() if failure[0] != device
            }

    def is_tripped(self, codec: str, *, device: int | None = None) -> bool:
        with self._lock:
            key = codec.lower()
            if key in self._failures:
                return True
            failure = self._device_failures.get(key)
            return bool(failure and (device is None or device == failure[0]) and monotonic() < failure[1])

    def failure_reason(self, codec: str) -> str:
        with self._lock:
            key = codec.lower()
            failure = self._device_failures.get(key)
            return self._failures.get(key, failure[2] if failure else "")

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()
            self._device_failures.clear()


DEFAULT_VIDEO_BREAKER = VideoDecodeCircuitBreaker()


def can_use_hardware_video(
    codec: str,
    bit_depth: int = 8,
    *,
    decode_mode: str = "auto",
    d3d_device: int | PTR | None = None,
    breaker: VideoDecodeCircuitBreaker | None = None,
) -> bool:
    codec = codec.lower()
    active_breaker = DEFAULT_VIDEO_BREAKER if breaker is None else breaker
    address = d3d_device.value if isinstance(d3d_device, PTR) else d3d_device
    if decode_mode == "webp_only" or active_breaker.is_tripped(codec, device=address):
        return False
    return f"{codec}_{bit_depth}" in probe_hardware_capabilities(d3d_device).hw_codecs

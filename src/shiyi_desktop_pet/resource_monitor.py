"""Lightweight real-time CPU, RAM, and GPU VRAM telemetry for DesktopCompanion."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import os
import sys
import time
import uuid

if sys.platform == "win32":
    from ctypes import wintypes

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

        @classmethod
        def from_str(cls, text: str) -> "_GUID":
            guid = cls()
            ctypes.memmove(ctypes.byref(guid), uuid.UUID(text).bytes_le, 16)
            return guid

    class _FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

        def to_int(self) -> int:
            return (int(self.dwHighDateTime) << 32) | int(self.dwLowDateTime)

    class _PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivateUsage", ctypes.c_size_t),
        ]

    class _DXGI_QUERY_VIDEO_MEMORY_INFO(ctypes.Structure):
        _fields_ = [
            ("Budget", ctypes.c_uint64),
            ("CurrentUsage", ctypes.c_uint64),
            ("AvailableForReservation", ctypes.c_uint64),
            ("CurrentReservation", ctypes.c_uint64),
        ]

    _IID_IDXGIFactory4 = _GUID.from_str("{1bc6ea02-ef36-464f-bf0c-21ca39e5168a}")
    _IID_IDXGIAdapter3 = _GUID.from_str("{645967A4-1392-4310-A798-8053CE3E93FD}")
    _DXGI_SEGMENT_LOCAL = 0
    _DXGI_SEGMENT_NON_LOCAL = 1

    def _com_call(ptr: ctypes.c_void_p, index: int, restype, argtypes: tuple, *args):
        vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0]
        fn_addr = ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[index]
        fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(fn_addr)
        return fn(ptr, *args)

    def _com_release(ptr: ctypes.c_void_p) -> None:
        if ptr.value:
            try:
                _com_call(ptr, 2, wintypes.ULONG, ())
            except Exception:
                pass
            ptr.value = None


@dataclass(frozen=True, slots=True)
class ResourceSnapshot:
    cpu_percent: float
    ram_working_set_bytes: int
    ram_private_bytes: int
    vram_dedicated_bytes: int | None
    vram_shared_bytes: int | None
    vram_budget_bytes: int | None
    surface_cache_bytes: int
    surface_cache_budget_bytes: int
    resident_cache_bytes: int
    pet_count: int
    hardware_count: int
    raster_count: int
    video_hw_active: bool = False
    hw_summary: str = ""


def format_memory_bytes(num_bytes: int | None) -> str:
    """Format byte counts concisely for compact resource displays."""
    if num_bytes is None or num_bytes < 0:
        return "—"
    mib = num_bytes / (1024 * 1024)
    if mib >= 1024:
        return f"{mib / 1024:.2f} GB"
    if mib >= 100:
        return f"{mib:.0f} MB"
    return f"{mib:.1f} MB"


def format_backend_label(snapshot: ResourceSnapshot, *, compact: bool = False) -> str:
    if snapshot.hardware_count > 0 and snapshot.raster_count > 0:
        return "GPU+CPU" if compact else "混合合成 (DComp + 光栅)"
    if snapshot.hardware_count > 0:
        return "GPU" if compact else "GPU 硬件合成 (DComp)"
    if snapshot.raster_count > 0:
        return "CPU" if compact else "CPU 软件光栅"
    return "待机" if compact else "无活跃桌宠"


def format_compact_summary(snapshot: ResourceSnapshot) -> str:
    vram = format_memory_bytes(snapshot.vram_dedicated_bytes)
    ram = format_memory_bytes(snapshot.ram_working_set_bytes)
    backend = format_backend_label(snapshot, compact=True)
    video = " · 视频硬解" if snapshot.video_hw_active else ""
    return f"CPU {snapshot.cpu_percent:.1f}% · 内存 {ram} · 显存 {vram} · {backend}{video}"


class ProcessResourceSampler:
    """Zero-dependency, sub-millisecond sampler for current process CPU/RAM/VRAM and cache stats."""

    def __init__(self) -> None:
        self._cpu_count = max(1, int(os.cpu_count() or 1))
        self._last_wall_ns: int | None = None
        self._last_cpu_100ns: int | None = None
        self._last_cpu_percent: float = 0.0
        self._dxgi_attempted = False
        self._adapter3 = ctypes.c_void_p() if sys.platform == "win32" else None
        if sys.platform == "win32":
            self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self._psapi = ctypes.WinDLL("psapi", use_last_error=True)
            self._kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            self._kernel32.GetProcessTimes.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_FILETIME),
                ctypes.POINTER(_FILETIME),
                ctypes.POINTER(_FILETIME),
                ctypes.POINTER(_FILETIME),
            ]
            self._kernel32.GetProcessTimes.restype = wintypes.BOOL
            self._psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_PROCESS_MEMORY_COUNTERS_EX),
                wintypes.DWORD,
            ]
            self._psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            self._proc_handle = self._kernel32.GetCurrentProcess()
        else:
            self._kernel32 = None
            self._psapi = None
            self._proc_handle = None

    def _ensure_dxgi_adapter(self) -> ctypes.c_void_p | None:
        if sys.platform != "win32":
            return None
        if self._dxgi_attempted:
            return self._adapter3 if self._adapter3 and self._adapter3.value else None
        self._dxgi_attempted = True
        factory = ctypes.c_void_p()
        adapter = ctypes.c_void_p()
        adapter3 = ctypes.c_void_p()
        try:
            dxgi = ctypes.WinDLL("dxgi")
            dxgi.CreateDXGIFactory1.argtypes = [
                ctypes.POINTER(_GUID),
                ctypes.POINTER(ctypes.c_void_p),
            ]
            dxgi.CreateDXGIFactory1.restype = ctypes.c_long
            if dxgi.CreateDXGIFactory1(ctypes.byref(_IID_IDXGIFactory4), ctypes.byref(factory)) < 0:
                return None
            # IDXGIFactory1::EnumAdapters1 is vtable index 12.
            if _com_call(
                factory, 12, ctypes.c_long,
                (wintypes.UINT, ctypes.POINTER(ctypes.c_void_p)),
                0, ctypes.byref(adapter),
            ) < 0:
                return None
            if _com_call(
                adapter, 0, ctypes.c_long,
                (ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)),
                ctypes.byref(_IID_IDXGIAdapter3), ctypes.byref(adapter3),
            ) < 0:
                return None
            self._adapter3 = adapter3
            return self._adapter3
        except Exception:
            _com_release(adapter3)
            return None
        finally:
            _com_release(adapter)
            _com_release(factory)

    def _sample_cpu_percent(self) -> float:
        now_ns = time.perf_counter_ns()
        if sys.platform == "win32" and self._kernel32 is not None:
            creation, exit_t, kernel_t, user_t = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
            if self._kernel32.GetProcessTimes(
                self._proc_handle,
                ctypes.byref(creation),
                ctypes.byref(exit_t),
                ctypes.byref(kernel_t),
                ctypes.byref(user_t),
            ):
                cpu_100ns = kernel_t.to_int() + user_t.to_int()
            else:
                return self._last_cpu_percent
        else:
            cpu_100ns = int(time.process_time_ns() // 100)

        if self._last_wall_ns is not None and self._last_cpu_100ns is not None:
            wall_100ns = (now_ns - self._last_wall_ns) / 100.0
            if wall_100ns > 0:
                delta_cpu = max(0, cpu_100ns - self._last_cpu_100ns)
                pct = (delta_cpu / wall_100ns) * (100.0 / self._cpu_count)
                self._last_cpu_percent = max(0.0, min(100.0, pct))
        self._last_wall_ns = now_ns
        self._last_cpu_100ns = cpu_100ns
        return self._last_cpu_percent

    def _sample_ram_bytes(self) -> tuple[int, int]:
        if sys.platform == "win32" and self._psapi is not None:
            counters = _PROCESS_MEMORY_COUNTERS_EX()
            counters.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS_EX)
            if self._psapi.GetProcessMemoryInfo(
                self._proc_handle, ctypes.byref(counters), counters.cb
            ):
                return int(counters.WorkingSetSize), int(counters.PrivateUsage)
        return 0, 0

    def _sample_vram_bytes(self) -> tuple[int | None, int | None, int | None]:
        adapter3 = self._ensure_dxgi_adapter()
        if adapter3 is None or not adapter3.value:
            return None, None, None
        local_info = _DXGI_QUERY_VIDEO_MEMORY_INFO()
        nonlocal_info = _DXGI_QUERY_VIDEO_MEMORY_INFO()
        try:
            # IDXGIAdapter3::QueryVideoMemoryInfo is vtable index 14.
            hr_local = _com_call(
                adapter3, 14, ctypes.c_long,
                (wintypes.UINT, wintypes.UINT, ctypes.POINTER(_DXGI_QUERY_VIDEO_MEMORY_INFO)),
                0, _DXGI_SEGMENT_LOCAL, ctypes.byref(local_info),
            )
            hr_nonlocal = _com_call(
                adapter3, 14, ctypes.c_long,
                (wintypes.UINT, wintypes.UINT, ctypes.POINTER(_DXGI_QUERY_VIDEO_MEMORY_INFO)),
                0, _DXGI_SEGMENT_NON_LOCAL, ctypes.byref(nonlocal_info),
            )
            dedicated = int(local_info.CurrentUsage) if hr_local >= 0 else None
            budget = int(local_info.Budget) if hr_local >= 0 else None
            shared = int(nonlocal_info.CurrentUsage) if hr_nonlocal >= 0 else None
            return dedicated, shared, budget
        except Exception:
            return None, None, None

    def sample(self, app=None, *, include_capabilities: bool = True) -> ResourceSnapshot:
        cpu = self._sample_cpu_percent()
        ws, priv = self._sample_ram_bytes()
        vram_ded, vram_shr, vram_budget = self._sample_vram_bytes()

        surface_bytes = 0
        surface_budget = 0
        resident_bytes = 0
        pet_count = 0
        hw_count = 0
        raster_count = 0
        video_hw_active = False

        if app is not None:
            resources = getattr(app, "render_resources", None)
            if resources is not None:
                try:
                    metrics = resources.metrics()
                    surface_bytes = int(metrics.get("surface_bytes", 0))
                except Exception:
                    pass
                cache = getattr(resources, "surface_cache", None)
                if cache is not None:
                    surface_budget = int(getattr(cache, "max_bytes", 0))
                    resident_bytes = int(getattr(cache, "resident_bytes", 0))
            instances = getattr(app, "instances", None)
            if isinstance(instances, dict):
                pet_count = len(instances)
                for inst in instances.values():
                    win = getattr(inst, "window", None)
                    if win is None:
                        continue
                    is_visible = getattr(win, "isVisible", None)
                    is_minimized = getattr(win, "isMinimized", None)
                    if (callable(is_visible) and not is_visible()) or (callable(is_minimized) and is_minimized()):
                        continue
                    if getattr(win, "hardware_accelerated", False):
                        hw_count += 1
                        video_hw_active |= bool(getattr(win, "video_hw_active", False))
                    else:
                        raster_count += 1

        summary = ""
        if include_capabilities:
            from .hardware_capabilities import cached_hardware_capabilities

            summary = cached_hardware_capabilities().summary_label
        return ResourceSnapshot(
            cpu_percent=cpu,
            ram_working_set_bytes=ws,
            ram_private_bytes=priv,
            vram_dedicated_bytes=vram_ded,
            vram_shared_bytes=vram_shr,
            vram_budget_bytes=vram_budget,
            surface_cache_bytes=surface_bytes,
            surface_cache_budget_bytes=surface_budget,
            resident_cache_bytes=resident_bytes,
            pet_count=pet_count,
            hardware_count=hw_count,
            raster_count=raster_count,
            video_hw_active=video_hw_active,
            hw_summary=summary,
        )

    def close(self) -> None:
        if sys.platform == "win32" and self._adapter3 is not None:
            _com_release(self._adapter3)
            self._adapter3 = None
        self._dxgi_attempted = False

"""Windows DirectComposition + D3D11 transparent presenter with a ctypes fallback."""

from __future__ import annotations

import ctypes
from functools import cached_property
import logging
import math
import sys
from threading import RLock, Thread
import time
import uuid
from typing import TYPE_CHECKING, Callable

from ._video_native import com_call as _com_call, d3d11_function, device_lost
from .hardware_capabilities import register_video_device, unregister_video_device

if TYPE_CHECKING:
    from PySide6.QtGui import QImage

    from ._dcomp_idle import IdleAtlas, IdleClock, IdlePose
    from ._video_shader import _VideoShader

_LOGGER = logging.getLogger(__name__)
_mirror_bgra = d3d11_function(
    "dc_mirror_bgra_v1", ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint,
)

_DXGI_FORMAT_B8G8R8A8_UNORM = 87
_DXGI_USAGE_RENDER_TARGET_OUTPUT = 0x20
_DXGI_SCALING_STRETCH = 0
_DXGI_SWAP_EFFECT_FLIP_SEQUENTIAL = 3
_DXGI_ALPHA_MODE_PREMULTIPLIED = 1
_DXGI_STATUS_OCCLUDED = 0x087A0001
_DXGI_ERROR_DEVICE_REMOVED = 0x887A0005
_DXGI_ERROR_DEVICE_RESET = 0x887A0007

_D3D_DRIVER_TYPE_HARDWARE = 1
_D3D11_CREATE_DEVICE_BGRA_SUPPORT = 0x20
_D3D11_CREATE_DEVICE_VIDEO_SUPPORT = 0x800
_D3D11_SDK_VERSION = 7

_DCOMP_INTERP_LINEAR = 1
_DCOMP_BORDER_SOFT = 0

_WS_POPUP = 0x80000000
_WS_EX_TOPMOST = 0x00000008
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_LAYERED = 0x00080000
_WS_EX_NOACTIVATE = 0x08000000
_WS_EX_NOREDIRECTIONBITMAP = 0x00200000

_GWL_EXSTYLE = -20
_LWA_ALPHA = 0x00000002

_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SWP_SHOWWINDOW = 0x0040
_SWP_HIDEWINDOW = 0x0080
_SWP_NOOWNERZORDER = 0x0200
_SWP_NOSENDCHANGING = 0x0400
_SWAPCHAIN_BUFFER_COUNT = 3
_SW_HIDE = 0
_SW_SHOWNA = 8
_GW_HWNDNEXT = 2
_RETIRE_DELAY_S = 0.05
_MAX_RETIRED_VISUALS = 2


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

    class _DXGI_SAMPLE_DESC(ctypes.Structure):
        _fields_ = [("Count", wintypes.UINT), ("Quality", wintypes.UINT)]

    class _DXGI_SWAP_CHAIN_DESC1(ctypes.Structure):
        _fields_ = [
            ("Width", wintypes.UINT),
            ("Height", wintypes.UINT),
            ("Format", wintypes.UINT),
            ("Stereo", wintypes.BOOL),
            ("SampleDesc", _DXGI_SAMPLE_DESC),
            ("BufferUsage", wintypes.UINT),
            ("BufferCount", wintypes.UINT),
            ("Scaling", wintypes.UINT),
            ("SwapEffect", wintypes.UINT),
            ("AlphaMode", wintypes.UINT),
            ("Flags", wintypes.UINT),
        ]

    class _D2D_MATRIX_3X2_F(ctypes.Structure):
        _fields_ = [
            ("_11", ctypes.c_float),
            ("_12", ctypes.c_float),
            ("_21", ctypes.c_float),
            ("_22", ctypes.c_float),
            ("_31", ctypes.c_float),
            ("_32", ctypes.c_float),
        ]

    class _Py_buffer(ctypes.Structure):
        _fields_ = [
            ("buf", ctypes.c_void_p),
            ("obj", ctypes.py_object),
            ("len", ctypes.c_ssize_t),
            ("itemsize", ctypes.c_ssize_t),
            ("readonly", ctypes.c_int),
            ("ndim", ctypes.c_int),
            ("format", ctypes.c_char_p),
            ("shape", ctypes.POINTER(ctypes.c_ssize_t)),
            ("strides", ctypes.POINTER(ctypes.c_ssize_t)),
            ("suboffsets", ctypes.POINTER(ctypes.c_ssize_t)),
            ("internal", ctypes.c_void_p),
        ]

    _WNDPROC = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t,
        wintypes.HWND,
        wintypes.UINT,
        ctypes.c_size_t,
        ctypes.c_ssize_t,
    )

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", _WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    _IID_IDXGIDevice = _GUID.from_str("54ec77fa-1377-44e6-8c32-88fd5f44c84c")
    _IID_IDXGIFactory2 = _GUID.from_str("50c83a1c-e072-4c48-87b0-3630fa36a6d0")
    _IID_ID3D11Texture2D = _GUID.from_str("6f15aaf2-d208-4e89-9ab4-489535d34f9c")
    _IID_ID3D10Multithread = _GUID.from_str("9b7e4e00-342c-4106-a19f-4f2704f689f0")
    _IID_IDCompositionDevice = _GUID.from_str("C37EA93A-E7AA-450D-B16F-9746CB0407F3")

    _VISUAL_CLASS_NAME = "DesktopCompanionDCompVisual"
    _CLASS_REGISTERED = False
    _DEF_WNDPROC_CB: object | None = None

    def _com_release(ptr: ctypes.c_void_p | None) -> None:
        if ptr is not None and ptr.value:
            try:
                _com_call(ptr, 2, ctypes.c_ulong, ())
            except Exception:
                pass
            ptr.value = None

    def _check_hr(hr: int, label: str) -> None:
        if hr < 0:
            error = OSError(f"{label} failed: HRESULT={hr & 0xFFFFFFFF:#010x}")
            error.hresult = hr & 0xFFFFFFFF
            raise error

    class _Win32Api:
        """Lazily bound Win32 / D3D11 / DirectComposition DLL entry points."""

        _instance: "_Win32Api | None" = None

        @classmethod
        def get(cls) -> "_Win32Api":
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

        def __init__(self) -> None:
            self.user32 = ctypes.WinDLL("user32", use_last_error=True)
            self.gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
            self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self.d3d11 = ctypes.WinDLL("d3d11", use_last_error=True)
            self.dcomp = ctypes.WinDLL("dcomp", use_last_error=True)

            ptr_size = ctypes.sizeof(ctypes.c_void_p)
            self.get_window_long = (
                self.user32.GetWindowLongPtrW if ptr_size == 8 else self.user32.GetWindowLongW
            )
            self.set_window_long = (
                self.user32.SetWindowLongPtrW if ptr_size == 8 else self.user32.SetWindowLongW
            )
            self.get_window_long.argtypes = [wintypes.HWND, ctypes.c_int]
            self.get_window_long.restype = ctypes.c_ssize_t
            self.set_window_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
            self.set_window_long.restype = ctypes.c_ssize_t

            self.user32.SetLayeredWindowAttributes.argtypes = [
                wintypes.HWND, wintypes.DWORD, ctypes.c_ubyte, wintypes.DWORD,
            ]
            self.user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
            self.user32.GetLayeredWindowAttributes.argtypes = [
                wintypes.HWND,
                ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(ctypes.c_ubyte),
                ctypes.POINTER(wintypes.DWORD),
            ]
            self.user32.GetLayeredWindowAttributes.restype = wintypes.BOOL

            self.user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
            self.user32.GetWindowRect.restype = wintypes.BOOL

            self.user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
            self.user32.GetWindow.restype = wintypes.HWND

            self.user32.SetWindowPos.argtypes = [
                wintypes.HWND, wintypes.HWND,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                wintypes.UINT,
            ]
            self.user32.SetWindowPos.restype = wintypes.BOOL

            self.user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            self.user32.ShowWindow.restype = wintypes.BOOL

            self.user32.CreateWindowExW.argtypes = [
                wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
            ]
            self.user32.CreateWindowExW.restype = wintypes.HWND

            self.user32.DestroyWindow.argtypes = [wintypes.HWND]
            self.user32.DestroyWindow.restype = wintypes.BOOL

            self.user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
            self.user32.RegisterClassExW.restype = wintypes.ATOM

            self.user32.DefWindowProcW.argtypes = [
                wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t,
            ]
            self.user32.DefWindowProcW.restype = ctypes.c_ssize_t

            self.user32.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN, wintypes.BOOL]
            self.user32.SetWindowRgn.restype = ctypes.c_int
            self.user32.GetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN]
            self.user32.GetWindowRgn.restype = ctypes.c_int

            self.gdi32.CreateRectRgn.argtypes = [
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ]
            self.gdi32.CreateRectRgn.restype = wintypes.HRGN
            self.gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
            self.gdi32.DeleteObject.restype = wintypes.BOOL

            self.kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            self.kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE

            self.d3d11.D3D11CreateDevice.argtypes = [
                ctypes.c_void_p, wintypes.UINT, wintypes.HMODULE, wintypes.UINT,
                ctypes.c_void_p, wintypes.UINT, wintypes.UINT,
                ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT),
                ctypes.POINTER(ctypes.c_void_p),
            ]
            self.d3d11.D3D11CreateDevice.restype = ctypes.c_long

            self.dcomp.DCompositionCreateDevice.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
            ]
            self.dcomp.DCompositionCreateDevice.restype = ctypes.c_long

            self.py_get_buffer = ctypes.pythonapi.PyObject_GetBuffer
            self.py_get_buffer.argtypes = [ctypes.py_object, ctypes.POINTER(_Py_buffer), ctypes.c_int]
            self.py_get_buffer.restype = ctypes.c_int
            self.py_release_buffer = ctypes.pythonapi.PyBuffer_Release
            self.py_release_buffer.argtypes = [ctypes.POINTER(_Py_buffer)]
            self.py_release_buffer.restype = None

        def ensure_visual_class(self) -> int:
            global _CLASS_REGISTERED, _DEF_WNDPROC_CB
            hinst = self.kernel32.GetModuleHandleW(None)
            if _CLASS_REGISTERED:
                return hinst
            if _DEF_WNDPROC_CB is None:
                _DEF_WNDPROC_CB = _WNDPROC(
                    lambda hwnd, msg, wp, lp: self.user32.DefWindowProcW(hwnd, msg, wp, lp)
                )
            wc = _WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
            wc.lpfnWndProc = _DEF_WNDPROC_CB
            wc.hInstance = hinst
            wc.lpszClassName = _VISUAL_CLASS_NAME
            atom = self.user32.RegisterClassExW(ctypes.byref(wc))
            if atom == 0:
                err = ctypes.get_last_error()
                # ERROR_CLASS_ALREADY_EXISTS = 1410
                if err != 1410:
                    raise ctypes.WinError(err)
            _CLASS_REGISTERED = True
            return hinst


def _release_devices(
    devices: list[ctypes.c_void_p], *, worker: bool = False, images: list[QImage] | None = None,
) -> None:
    uninitialize = None
    if worker and sys.platform == "win32":
        from ._video_native import dll_function, load_library

        try:
            ole = load_library("ole32")
            initialize = dll_function(ole, "CoInitializeEx", ctypes.c_void_p, ctypes.c_uint32)
            close = dll_function(ole, "CoUninitialize", restype=None)
            if initialize(None, 0) >= 0:  # COINIT_MULTITHREADED, including S_FALSE.
                uninitialize = close
        except (AttributeError, OSError):
            _LOGGER.debug("COM initialization unavailable during device release", exc_info=True)
    try:
        if images:
            # list.clear() can hold the GIL across hundreds of image frees.
            # Drop small batches so input and other windows can run between them.
            while images:
                del images[-8:]
                if images:
                    time.sleep(0)
        for device in devices:
            _com_release(device)
    finally:
        if uninitialize is not None:
            uninitialize()


class DCompPresenter:
    """Present premultiplied ARGB32 QImages via D3D11 + DXGI Flip-Model + DirectComposition.

    Architecture:
    - Owns a dedicated click-through `WS_EX_NOREDIRECTIONBITMAP | WS_EX_LAYERED | WS_EX_TRANSPARENT`
      Win32 host HWND positioned strictly immediately below the Qt `PetWindow` HWND via
      `SetWindowPos(visual_hwnd, pet_hwnd, ...)` using exact physical screen pixels from
      `GetWindowRect(pet_hwnd)`.
    - `WS_EX_NOREDIRECTIONBITMAP` guarantees zero GDI redirection surface (never a black box)
      and pure premultiplied-alpha hardware composition over any desktop/app behind it.
    - Placing `visual_hwnd` directly below `pet_hwnd` preserves topmost/non-topmost Z-order
      and guarantees Qt child popups (`PetQuickPopover`, `SpeechBubbleWindow`) stay above it.
    - Uploads `Format_ARGB32_Premultiplied` (BGRA8888 LE) straight into the swapchain backbuffer
      (`DXGI_FORMAT_B8G8R8A8_UNORM`, `DXGI_ALPHA_MODE_PREMULTIPLIED`, `FLIP_SEQUENTIAL`) via
      `UpdateSubresource`, and lets DirectComposition hardware (`IDCompositionVisual::SetTransform`
      with `DCOMPOSITION_BITMAP_INTERPOLATION_MODE_LINEAR`) perform arbitrary fractional-DPR
      scaling and horizontal mirroring. Canonical strips use pixels in display order to
      avoid changing the visual transform while alternating with video samples.
    - Manages per-pixel cross-process click-through on `pet_hwnd` via `WS_EX_TRANSPARENT` +
      empty/hit `SetWindowRgn` so transparent pixels pass clicks through to apps behind while
      opaque pet body pixels receive all Qt mouse/drag events natively.
    """

    _idle_atlas: IdleAtlas | None = None
    _saved_idle: IdleAtlas | None = None
    _clip_retry_after = 0.0
    _idle_retry_after = 0.0
    _idle_device_check = 0.0
    _showing_snapshot = False
    _mirror_buffer: QImage | None = None

    @cached_property
    def _draw_lock(self):
        return RLock()

    def _dxgi(self, pointer, slot, types, *args) -> int:
        # The worker must not use the immediate context during DXGI operations.
        # Windows can reenter the window procedure on this same UI thread.
        with self._draw_lock:
            return _com_call(pointer, slot, ctypes.c_long, types, *args)

    def _commit(self) -> int:
        # DirectComposition rejects commits between BeginDraw and EndDraw.
        with self._draw_lock:
            return _com_call(self._dcomp_dev, 3, ctypes.c_long, ())

    def __init__(self, pet_hwnd: int) -> None:
        if sys.platform != "win32":
            raise RuntimeError("DCompPresenter is only supported on Windows")
        self._api = _Win32Api.get()
        self._pet_hwnd = int(pet_hwnd)
        self._visual_hwnd: int = 0
        self._dev = ctypes.c_void_p()
        self.device_generation = 0
        self.video_device_lost = False
        self._ctx = ctypes.c_void_p()
        self._multithread = ctypes.c_void_p()
        self._video_support_enabled = False
        self._video_active = False
        self._video_shader: _VideoShader | None = None
        self._video_shader_failed = False
        self._dxgi_dev = ctypes.c_void_p()
        self._adapter = ctypes.c_void_p()
        self._factory = ctypes.c_void_p()
        self._dcomp_dev = ctypes.c_void_p()
        self._dcomp_target = ctypes.c_void_p()
        self._dcomp_visual = ctypes.c_void_p()
        self._swapchain = ctypes.c_void_p()
        self.creation_hresult: int | None = None
        self._sc_size: tuple[int, int] = (0, 0)
        self._last_matrix: tuple[float, float, float, float, float, float] | None = None
        self._commit_pending = False
        self._last_rect: tuple[int, int, int, int] | None = None
        self._physical_offset = (0, 0)
        self._geometry_dirty = True
        self._visible = False
        self._click_through: bool | None = None
        self._pet_layered_configured = False
        self._original_exstyle: int | None = None
        self._original_region = None
        self._region_changed = False
        self._style_changed = False
        self._retired_visuals: list[
            tuple[float, int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        ] = []
        self._closed = False

        try:
            self._create_visual_window()
            self._create_device_resources()
            self._configure_pet_hit_window()
        except Exception:
            self.close()
            raise

    @property
    def active(self) -> bool:
        return not self._closed and bool(self._visual_hwnd) and bool(self._dcomp_dev.value)

    @property
    def visual_hwnd(self) -> int:
        return self._visual_hwnd

    @property
    def d3d_device(self) -> int:
        """Borrowed ID3D11Device address, valid until resource recreation or close."""
        return self._dev.value or 0

    @property
    def d3d_context(self) -> int:
        """Borrowed immediate context address, valid for the current device."""
        return self._ctx.value or 0

    @property
    def video_support_enabled(self) -> bool:
        return self._video_support_enabled and not self._video_shader_failed

    @property
    def video_active(self) -> bool:
        """Whether the most recent successful presentation used the video path."""
        return self._video_active

    def _create_visual_hwnd(self, rect: tuple[int, int, int, int] | None = None) -> int:
        hinst = self._api.ensure_visual_class()
        if rect is None:
            rect = self._pet_physical_rect()
        x, y, w, h = rect if rect is not None else (0, 0, 1, 1)
        ex_style = (
            _WS_EX_NOREDIRECTIONBITMAP
            | _WS_EX_LAYERED
            | _WS_EX_TRANSPARENT
            | _WS_EX_NOACTIVATE
            | _WS_EX_TOOLWINDOW
        )
        pet_ex = self._api.get_window_long(self._pet_hwnd, _GWL_EXSTYLE)
        if pet_ex & _WS_EX_TOPMOST:
            ex_style |= _WS_EX_TOPMOST
        hwnd = self._api.user32.CreateWindowExW(
            ex_style,
            _VISUAL_CLASS_NAME,
            "",
            _WS_POPUP,
            x,
            y,
            max(1, w),
            max(1, h),
            None,
            None,
            hinst,
            None,
        )
        if not hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        return int(hwnd)

    def _create_visual_window(self) -> None:
        self._visual_hwnd = self._create_visual_hwnd()

    def _create_device_resources(self) -> None:
        feature_level = wintypes.UINT()
        for video_flag in (_D3D11_CREATE_DEVICE_VIDEO_SUPPORT, 0):
            hr = self._api.d3d11.D3D11CreateDevice(
                None, _D3D_DRIVER_TYPE_HARDWARE, None,
                _D3D11_CREATE_DEVICE_BGRA_SUPPORT | video_flag,
                None, 0, _D3D11_SDK_VERSION,
                ctypes.byref(self._dev), ctypes.byref(feature_level), ctypes.byref(self._ctx),
            )
            if hr >= 0:
                break
            _com_release(self._ctx)
            _com_release(self._dev)
        _check_hr(hr, "D3D11CreateDevice")
        self.device_generation += 1
        self.video_device_lost = False
        register_video_device(self.d3d_device)

        hr = _com_call(
            self._dev, 0, ctypes.c_long,
            (ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)),
            ctypes.byref(_IID_ID3D10Multithread), ctypes.byref(self._multithread),
        )
        if hr >= 0:
            _com_call(self._multithread, 5, wintypes.BOOL, (wintypes.BOOL,), True)
            self._video_support_enabled = bool(video_flag)
        elif video_flag:
            _LOGGER.debug("D3D11 device lacks ID3D10Multithread (%#010x)", hr & 0xFFFFFFFF)

        _check_hr(
            _com_call(
                self._dev, 0, ctypes.c_long,
                (ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)),
                ctypes.byref(_IID_IDXGIDevice), ctypes.byref(self._dxgi_dev),
            ),
            "QueryInterface(IDXGIDevice)",
        )
        _check_hr(
            _com_call(
                self._dxgi_dev, 7, ctypes.c_long,
                (ctypes.POINTER(ctypes.c_void_p),),
                ctypes.byref(self._adapter),
            ),
            "IDXGIDevice::GetAdapter",
        )
        _check_hr(
            _com_call(
                self._adapter, 6, ctypes.c_long,
                (ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)),
                ctypes.byref(_IID_IDXGIFactory2), ctypes.byref(self._factory),
            ),
            "IDXGIAdapter::GetParent(IDXGIFactory2)",
        )
        _check_hr(
            self._api.dcomp.DCompositionCreateDevice(
                self._dxgi_dev,
                ctypes.byref(_IID_IDCompositionDevice),
                ctypes.byref(self._dcomp_dev),
            ),
            "DCompositionCreateDevice",
        )
        _check_hr(
            _com_call(
                self._dcomp_dev, 6, ctypes.c_long,
                (wintypes.HWND, wintypes.BOOL, ctypes.POINTER(ctypes.c_void_p)),
                self._visual_hwnd, True, ctypes.byref(self._dcomp_target),
            ),
            "IDCompositionDevice::CreateTargetForHwnd",
        )
        _check_hr(
            _com_call(
                self._dcomp_dev, 7, ctypes.c_long,
                (ctypes.POINTER(ctypes.c_void_p),),
                ctypes.byref(self._dcomp_visual),
            ),
            "IDCompositionDevice::CreateVisual",
        )
        _check_hr(
            _com_call(self._dcomp_visual, 11, ctypes.c_long, (wintypes.UINT,), _DCOMP_INTERP_LINEAR),
            "IDCompositionVisual::SetBitmapInterpolationMode",
        )
        _check_hr(
            _com_call(self._dcomp_visual, 12, ctypes.c_long, (wintypes.UINT,), _DCOMP_BORDER_SOFT),
            "IDCompositionVisual::SetBorderMode",
        )
        _check_hr(
            _com_call(self._dcomp_target, 3, ctypes.c_long, (ctypes.c_void_p,), self._dcomp_visual),
            "IDCompositionTarget::SetRoot",
        )
        _check_hr(self._commit(), "IDCompositionDevice::Commit")

    def _destroy_retired_entry(
        self,
        entry: tuple[float, int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p],
    ) -> None:
        _, old_hwnd, old_target, old_visual, old_swapchain = entry
        if old_visual.value:
            try:
                _com_call(old_visual, 15, ctypes.c_long, (ctypes.c_void_p,), None)
            except Exception:
                pass
        _com_release(old_swapchain)
        _com_release(old_visual)
        _com_release(old_target)
        if old_hwnd:
            try:
                self._api.user32.DestroyWindow(old_hwnd)
            except Exception:
                pass

    def _drain_retired_visuals(self, *, force: bool = False) -> None:
        retired = getattr(self, "_retired_visuals", None)
        if not retired:
            return
        if force:
            pending = list(retired)
            retired.clear()
            for entry in pending:
                self._destroy_retired_entry(entry)
            return
        now = time.perf_counter()
        keep: list[tuple[float, int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]] = []
        for entry in retired:
            if entry[0] <= now:
                self._destroy_retired_entry(entry)
            else:
                keep.append(entry)
        while len(keep) > _MAX_RETIRED_VISUALS:
            self._destroy_retired_entry(keep.pop(0))
        retired[:] = keep

    def _release_device_resources(self) -> None:
        self._drop_idle()
        self._idle_retry_after = 0.0
        self._idle_device_check = 0.0
        self._clip_retry_after = 0.0
        self._showing_snapshot = False
        if self.d3d_device:
            unregister_video_device(self.d3d_device)
        self._drain_retired_visuals(force=True)
        self._video_active = False
        self._video_support_enabled = False
        self._video_shader_failed = False
        if self._video_shader is not None:
            self._video_shader.close()
            self._video_shader = None
        if self._dcomp_visual.value:
            try:
                _com_call(self._dcomp_visual, 15, ctypes.c_long, (ctypes.c_void_p,), None)
                if self._dcomp_dev.value:
                    self._commit()
            except Exception:
                pass
        _com_release(self._swapchain)
        _com_release(self._dcomp_visual)
        _com_release(self._dcomp_target)
        _com_release(self._dcomp_dev)
        _com_release(self._factory)
        _com_release(self._adapter)
        _com_release(self._dxgi_dev)
        _com_release(self._multithread)
        _com_release(self._ctx)
        _com_release(self._dev)
        self._sc_size = (0, 0)
        self._last_matrix = None
        self._commit_pending = False

    def recover_video_device(self) -> None:
        """Drop all objects from the removed device before accepting new samples."""
        self._release_device_resources()
        try:
            self._create_device_resources()
        except Exception:
            self.close()
            raise

    def _read_exstyle(self) -> int:
        ctypes.set_last_error(0)
        ex = self._api.get_window_long(self._pet_hwnd, _GWL_EXSTYLE)
        if not ex and ctypes.get_last_error():
            raise ctypes.WinError(ctypes.get_last_error())
        return ex

    def _write_exstyle(self, ex: int) -> None:
        # Zero is also a valid previous style.
        ctypes.set_last_error(0)
        if not self._api.set_window_long(self._pet_hwnd, _GWL_EXSTYLE, ex) and ctypes.get_last_error():
            raise ctypes.WinError(ctypes.get_last_error())
        self._style_changed = True

    def _set_hit_region(self, empty: bool) -> None:
        region = self._api.gdi32.CreateRectRgn(0, 0, 0, 0) if empty else None
        if empty and not region:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not self._api.user32.SetWindowRgn(self._pet_hwnd, region, False):
                raise ctypes.WinError(ctypes.get_last_error())
        except Exception:
            if region:
                self._api.gdi32.DeleteObject(region)
            raise
        self._region_changed = True  # The HWND now owns the supplied HRGN.

    def _configure_pet_hit_window(self) -> None:
        """Switch to LWA_ALPHA=1 and retain the pre-DComp state across Qt repairs."""
        ex = self._read_exstyle()
        if getattr(self, "_original_exstyle", None) is None:
            original = None
            get_region = getattr(self._api.user32, "GetWindowRgn", None)
            if get_region is not None:
                original = self._api.gdi32.CreateRectRgn(0, 0, 0, 0)
                if not original:
                    raise ctypes.WinError(ctypes.get_last_error())
                if not get_region(self._pet_hwnd, original):
                    self._api.gdi32.DeleteObject(original)
                    original = None  # No custom region.
            self._original_region = original
            self._original_exstyle = ex
            self._region_changed = self._style_changed = False
        try:
            # Clip before resetting Qt's UpdateLayeredWindow state to avoid a flash.
            self._set_hit_region(True)
            if ex & _WS_EX_LAYERED:
                self._write_exstyle(ex & ~_WS_EX_LAYERED)
            self._write_exstyle(ex | _WS_EX_LAYERED | _WS_EX_TRANSPARENT)
            if not self._api.user32.SetLayeredWindowAttributes(self._pet_hwnd, 0, 1, _LWA_ALPHA):
                raise ctypes.WinError(ctypes.get_last_error())
        except Exception:
            self._restore_pet_hit_window()
            raise
        self._pet_layered_configured = True
        # Start click-through until cursor enters an opaque pet body pixel.
        self._click_through = True

    def ensure_hit_window(self) -> bool:
        """Restore LWA_ALPHA=1 hit-test state if Qt/Win32 reset WS_EX_LAYERED (e.g. setWindowFlag)."""
        if self._closed or not self._pet_hwnd:
            return False
        ex = self._read_exstyle()
        alpha = ctypes.c_ubyte(0)
        flags = wintypes.DWORD(0)
        has_lwa = bool(
            (ex & _WS_EX_LAYERED)
            and self._api.user32.GetLayeredWindowAttributes(
                self._pet_hwnd, None, ctypes.byref(alpha), ctypes.byref(flags),
            )
            and (flags.value & _LWA_ALPHA)
            and alpha.value == 1
        )
        if not has_lwa or not self._pet_layered_configured:
            self._configure_pet_hit_window()
            return True
        if self._click_through is not None and bool(ex & _WS_EX_TRANSPARENT) != self._click_through:
            desired, self._click_through = self._click_through, None
            self.set_click_through(desired)
            return True
        return False

    def _restore_pet_hit_window(self) -> None:
        """Restore pet_hwnd back to standard Qt UpdateLayeredWindow mode on close/fallback."""
        original = getattr(self, "_original_exstyle", None)
        if original is None:
            return
        self._pet_layered_configured = False
        self._click_through = None
        if self._style_changed:
            try:
                ex = self._read_exstyle()
                # Keep unrelated changes (notably Qt's always-on-top toggle).
                bits = _WS_EX_LAYERED | _WS_EX_TRANSPARENT
                restore = (ex & ~bits) | (original & bits)
                if ex & _WS_EX_LAYERED:
                    self._write_exstyle(ex & ~_WS_EX_LAYERED)
                self._write_exstyle(restore)
                self._style_changed = False
            except Exception:
                _LOGGER.debug("Could not restore pet window style", exc_info=True)
        region, self._original_region = self._original_region, None
        try:
            if self._region_changed and self._api.user32.SetWindowRgn(self._pet_hwnd, region, False):
                region = None
                self._region_changed = False
        except Exception:
            _LOGGER.debug("Could not restore pet window region", exc_info=True)
        finally:
            if region:
                self._api.gdi32.DeleteObject(region)
            self._original_exstyle = None

    def set_click_through(self, click_through: bool) -> None:
        """Toggle cross-process mouse click-through on pet_hwnd without clipping visual_hwnd."""
        if self._closed or not self._pet_layered_configured:
            return
        desired = bool(click_through)
        if self._click_through is desired:
            return
        ex = self._read_exstyle()
        self._write_exstyle(ex | _WS_EX_TRANSPARENT if desired else ex & ~_WS_EX_TRANSPARENT)
        try:
            self._set_hit_region(desired)
        except Exception:
            self._write_exstyle(ex)
            raise
        self._click_through = desired

    def set_physical_offset(self, dx: int, dy: int) -> bool:
        """Translate the visual HWND only, retaining the physical client size."""
        offset = int(dx), int(dy)
        if offset == self._physical_offset:
            return False
        self._physical_offset = offset
        self.invalidate_geometry()
        return True

    def _pet_physical_rect(self) -> tuple[int, int, int, int] | None:
        rect = wintypes.RECT()
        if not self._api.user32.GetWindowRect(self._pet_hwnd, ctypes.byref(rect)):
            return None
        dx, dy = self._physical_offset
        return rect.left + dx, rect.top + dy, max(1, rect.right - rect.left), max(1, rect.bottom - rect.top)

    def invalidate_geometry(self) -> None:
        """Qt received a move, resize or DPI event. Resample at the next upload."""
        self._geometry_dirty = True

    def sync_geometry(self, *, visible: bool = True, force_zorder: bool = False) -> tuple[int, int]:
        """Position visual_hwnd immediately below pet_hwnd with the current pixel correction."""
        if self._closed or not self._visual_hwnd:
            return 1, 1
        if not visible:
            if self._visible:
                self._api.user32.ShowWindow(self._visual_hwnd, _SW_HIDE)
                self._visible = False
            return 1, 1
        self._geometry_dirty = True
        rect = self._pet_physical_rect()
        if rect is None:
            return 1, 1
        self._sync_geometry_rect(rect, force_zorder=force_zorder)
        return rect[2:]

    def _sync_geometry_rect(
        self, rect: tuple[int, int, int, int], *, force_zorder: bool = False,
    ) -> bool:
        x, y, w, h = rect
        need_zorder = force_zorder or not self._visible
        if force_zorder:
            # Inserting after a pinned HWND at the topmost-band boundary can
            # leave an unpinned visual immediately adjacent but in the wrong band.
            pet_style = self._read_exstyle()
            visual_style = self._api.get_window_long(self._visual_hwnd, _GWL_EXSTYLE)
            if (pet_style ^ visual_style) & _WS_EX_TOPMOST:
                band = -1 if pet_style & _WS_EX_TOPMOST else -2  # HWND_TOPMOST / HWND_NOTOPMOST
                self._api.user32.SetWindowPos(
                    self._visual_hwnd, band, 0, 0, 0, 0,
                    _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE | _SWP_NOSENDCHANGING,
                )
        if self._visible and self._last_rect == rect and not need_zorder:
            self._geometry_dirty = False
            return True
        flags = _SWP_NOACTIVATE | _SWP_NOSENDCHANGING
        if not self._visible:
            flags |= _SWP_SHOWWINDOW
        elif not need_zorder:
            flags |= _SWP_NOZORDER | _SWP_NOOWNERZORDER
        if self._visible and self._last_rect is not None:
            if (w, h) == (self._last_rect[2], self._last_rect[3]):
                flags |= _SWP_NOSIZE
            if (x, y) == (self._last_rect[0], self._last_rect[1]):
                flags |= _SWP_NOMOVE
        # Placing directly below pet_hwnd preserves the topmost band and keeps popups above both windows.
        if self._api.user32.SetWindowPos(self._visual_hwnd, self._pet_hwnd, x, y, w, h, flags):
            self._last_rect = rect
            self._visible = True
            self._geometry_dirty = False
            return True
        return False

    def repair_zorder(self) -> None:
        """Recover external z-order changes outside the frame upload path without resizing."""
        self._drain_retired_visuals()
        if self._visible and not self._closed and self._visual_hwnd and getattr(self, "_geometry_dirty", False):
            self.sync_geometry(visible=True)
        if (
            self._visible
            and not self._closed
            and self._visual_hwnd
            and self._api.user32.GetWindow(self._pet_hwnd, _GW_HWNDNEXT) != self._visual_hwnd
        ):
            self._api.user32.SetWindowPos(
                self._visual_hwnd,
                self._pet_hwnd,
                0,
                0,
                0,
                0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE | _SWP_NOSENDCHANGING,
            )

    def hide(self, *, keep_loop: bool = False) -> None:
        self._drain_retired_visuals(force=True)
        self._video_active = False
        if not self._closed and self._visual_hwnd and self._visible:
            self._api.user32.ShowWindow(self._visual_hwnd, _SW_HIDE)
            self._visible = False
        atlas = self._idle_atlas
        if (keep_loop and atlas is not None and atlas.active and atlas.complete
                and atlas.clock is not None and not atlas.retired and not atlas.motion
                and atlas.spec.loops is None and not self._showing_snapshot):
            # The swapchain stopped advancing when the loop took over. Keep
            # only its current surface attached so showing the HWND cannot
            # reveal an arbitrarily old swapchain frame.
            self.clear_walk()
            self._discard_pending_decoder(atlas)
            return
        if (atlas is not None or self._saved_idle is not None
                or self._motion_sheets or self._showing_snapshot):
            try:
                self._finish_swapchain(False)
                self._drop_idle()
            except OSError:
                self._release_device_resources()

    def _create_swapchain_for_size(
        self, width: int, height: int, *, buffers: int = _SWAPCHAIN_BUFFER_COUNT,
    ) -> ctypes.c_void_p:
        desc = _DXGI_SWAP_CHAIN_DESC1()
        desc.Width = width
        desc.Height = height
        desc.Format = _DXGI_FORMAT_B8G8R8A8_UNORM
        desc.Stereo = False
        desc.SampleDesc = _DXGI_SAMPLE_DESC(1, 0)
        desc.BufferUsage = _DXGI_USAGE_RENDER_TARGET_OUTPUT
        desc.BufferCount = buffers
        desc.Scaling = _DXGI_SCALING_STRETCH
        desc.SwapEffect = _DXGI_SWAP_EFFECT_FLIP_SEQUENTIAL
        desc.AlphaMode = _DXGI_ALPHA_MODE_PREMULTIPLIED
        desc.Flags = 0
        swapchain = ctypes.c_void_p()
        hr = int(self._dxgi(
            self._factory, 24,
            (
                ctypes.c_void_p,
                ctypes.POINTER(_DXGI_SWAP_CHAIN_DESC1),
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            ),
            self._dev, ctypes.byref(desc), None, ctypes.byref(swapchain),
        ))
        self.creation_hresult = hr & 0xFFFFFFFF
        _check_hr(hr, "IDXGIFactory2::CreateSwapChainForComposition")
        return swapchain

    def _get_backbuffer(self, swapchain: ctypes.c_void_p) -> ctypes.c_void_p:
        backbuf = ctypes.c_void_p()
        _check_hr(
            self._dxgi(
                swapchain, 9,
                (wintypes.UINT, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)),
                0, ctypes.byref(_IID_ID3D11Texture2D), ctypes.byref(backbuf),
            ),
            "IDXGISwapChain::GetBuffer",
        )
        return backbuf

    def mirrored_strip(self, image: QImage) -> QImage:
        """Keep the transform fixed across video and canonical WebP uploads."""
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QImage

        if _mirror_bgra is not None and image.format() == QImage.Format.Format_ARGB32_Premultiplied:
            from shiboken6 import VoidPtr

            buf = self._mirror_buffer
            if buf is None or buf.size() != image.size():
                buf = self._mirror_buffer = QImage(image.size(), image.format())
            if not buf.isNull():
                source, dest = image.constBits(), buf.bits()
                if _mirror_bgra(
                    int(VoidPtr(source)), image.bytesPerLine(), int(VoidPtr(dest)), buf.bytesPerLine(),
                    image.width(), image.height(),
                ) >= 0:
                    return buf
        return image.flipped(Qt.Orientation.Horizontal)

    def upload_bgra(self, texture: ctypes.c_void_p, image: "QImage", box=None) -> None:
        """Upload one immutable premultiplied strip to a backbuffer or an idle cell."""
        bits = image.constBits()
        pybuf = _Py_buffer()
        if self._api.py_get_buffer(bits, ctypes.byref(pybuf), 0) != 0:
            raise RuntimeError("PyObject_GetBuffer failed on QImage.constBits()")
        try:
            _com_call(
                self._ctx, 48, None,
                (ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT, wintypes.UINT),
                texture, 0, box, pybuf.buf, image.bytesPerLine(), 0,
            )
        finally:
            self._api.py_release_buffer(ctypes.byref(pybuf))

    def _upload_to_swapchain(
        self, swapchain: ctypes.c_void_p, image: "QImage", idle_pose: IdlePose | None = None,
    ) -> None:
        backbuf = self._get_backbuffer(swapchain)
        try:
            self.upload_bgra(backbuf, image)
            if idle_pose is not None:
                self._capture_idle(idle_pose, backbuf)
        finally:
            _com_release(backbuf)

    def _ensure_swapchain(self, width: int, height: int) -> bool:
        """Create or resize swapchain to (width, height). Returns True if DComp commit is needed."""
        if self._swapchain.value:
            if self._sc_size == (width, height):
                return False
            if self._video_shader is not None:
                self._video_shader.release_target()
            _check_hr(
                self._dxgi(
                    self._swapchain, 13,
                    (wintypes.UINT, wintypes.UINT, wintypes.UINT, wintypes.UINT, wintypes.UINT),
                    _SWAPCHAIN_BUFFER_COUNT, width, height, _DXGI_FORMAT_B8G8R8A8_UNORM, 0,
                ),
                "IDXGISwapChain::ResizeBuffers",
            )
            self._sc_size = (width, height)
            return True

        swapchain = self._create_swapchain_for_size(width, height)
        try:
            _check_hr(
                _com_call(self._dcomp_visual, 15, ctypes.c_long, (ctypes.c_void_p,), swapchain),
                "IDCompositionVisual::SetContent",
            )
        except Exception:
            _com_release(swapchain)
            raise
        self._swapchain = swapchain
        self._sc_size = (width, height)
        return True

    def _present_atomic_geometry_swap(
        self,
        render: Callable[[ctypes.c_void_p], None],
        source_size: tuple[int, int],
        rect: tuple[int, int, int, int],
        phys_w: int,
        phys_h: int,
        mirrored: bool,
    ) -> int:
        """Swap visual_hwnd + swapchain in a single DComp Commit so canvas resizes never teleport."""
        x, y, w, h = rect
        src_w, src_h = source_size
        new_hwnd = 0
        new_target = ctypes.c_void_p()
        new_visual = ctypes.c_void_p()
        new_swapchain = ctypes.c_void_p()
        swapped = False
        roots_changed = False
        try:
            if self._video_shader is not None:
                self._video_shader.release_target()
            new_hwnd = self._create_visual_hwnd(rect)
            flags = _SWP_NOACTIVATE | _SWP_NOSENDCHANGING | _SWP_SHOWWINDOW
            if not self._api.user32.SetWindowPos(new_hwnd, self._pet_hwnd, x, y, w, h, flags):
                raise ctypes.WinError(ctypes.get_last_error())
            _check_hr(
                _com_call(
                    self._dcomp_dev, 6, ctypes.c_long,
                    (wintypes.HWND, wintypes.BOOL, ctypes.POINTER(ctypes.c_void_p)),
                    new_hwnd, True, ctypes.byref(new_target),
                ),
                "IDCompositionDevice::CreateTargetForHwnd",
            )
            _check_hr(
                _com_call(
                    self._dcomp_dev, 7, ctypes.c_long,
                    (ctypes.POINTER(ctypes.c_void_p),),
                    ctypes.byref(new_visual),
                ),
                "IDCompositionDevice::CreateVisual",
            )
            _check_hr(
                _com_call(new_visual, 11, ctypes.c_long, (wintypes.UINT,), _DCOMP_INTERP_LINEAR),
                "IDCompositionVisual::SetBitmapInterpolationMode",
            )
            _check_hr(
                _com_call(new_visual, 12, ctypes.c_long, (wintypes.UINT,), _DCOMP_BORDER_SOFT),
                "IDCompositionVisual::SetBorderMode",
            )
            new_swapchain = self._create_swapchain_for_size(src_w, src_h)
            render(new_swapchain)
            hr_present = int(
                self._dxgi(new_swapchain, 8, (wintypes.UINT, wintypes.UINT), 0, 0)
            )
            if hr_present < 0:
                return hr_present
            sx = phys_w / float(src_w)
            sy = phys_h / float(src_h)
            matrix_key = (
                (-sx, 0.0, 0.0, sy, float(phys_w), 0.0)
                if mirrored
                else (sx, 0.0, 0.0, sy, 0.0, 0.0)
            )
            mat = _D2D_MATRIX_3X2_F(*matrix_key)
            _check_hr(
                _com_call(
                    new_visual, 8, ctypes.c_long,
                    (ctypes.POINTER(_D2D_MATRIX_3X2_F),),
                    ctypes.byref(mat),
                ),
                "IDCompositionVisual::SetTransform",
            )
            _check_hr(
                _com_call(new_visual, 15, ctypes.c_long, (ctypes.c_void_p,), new_swapchain),
                "IDCompositionVisual::SetContent",
            )
            # Commit both targets on the shared IDCompositionDevice in one DWM VSync frame:
            # old_visual disappears at the exact frame new_visual appears at the new rect.
            _check_hr(
                _com_call(new_target, 3, ctypes.c_long, (ctypes.c_void_p,), new_visual),
                "IDCompositionTarget::SetRoot(new)",
            )
            roots_changed = True
            _check_hr(
                _com_call(self._dcomp_target, 3, ctypes.c_long, (ctypes.c_void_p,), None),
                "IDCompositionTarget::SetRoot(old=None)",
            )
            _check_hr(self._commit(), "IDCompositionDevice::Commit")

            old_hwnd = self._visual_hwnd
            old_target = self._dcomp_target
            old_visual = self._dcomp_visual
            old_swapchain = self._swapchain
            self._visual_hwnd = new_hwnd
            self._dcomp_target = new_target
            self._dcomp_visual = new_visual
            self._swapchain = new_swapchain
            self._sc_size = (src_w, src_h)
            self._last_matrix = matrix_key
            self._showing_snapshot = False
            self._commit_pending = False
            self._last_rect = rect
            self._geometry_dirty = False
            self._visible = True
            swapped = True
            if self._idle_atlas is not None:
                # The old target was detached in the same commit as the new one.
                self._idle_atlas.forget_visual()
                if self._idle_atlas.retired:
                    self._drop_idle()

            # Keep the detached old HWND alive briefly after Commit() so DWM latches
            # the atomic root swap before DestroyWindow removes the old node.
            retired = getattr(self, "_retired_visuals", None)
            entry = (
                time.perf_counter() + _RETIRE_DELAY_S,
                old_hwnd,
                old_target,
                old_visual,
                old_swapchain,
            )
            if retired is not None:
                retired.append(entry)
                self._drain_retired_visuals()
            else:
                self._destroy_retired_entry(entry)
            return 0
        finally:
            if not swapped:
                if roots_changed:
                    # Restore the committed scene before a caller retries on the old chain.
                    try:
                        _com_call(new_target, 3, ctypes.c_long, (ctypes.c_void_p,), None)
                        _com_call(self._dcomp_target, 3, ctypes.c_long, (ctypes.c_void_p,), self._dcomp_visual)
                        self._commit()
                    except Exception:
                        pass
                if self._video_shader is not None:
                    self._video_shader.release_target()
                _com_release(new_swapchain)
                _com_release(new_visual)
                _com_release(new_target)
                if new_hwnd:
                    try:
                        self._api.user32.DestroyWindow(new_hwnd)
                    except Exception:
                        pass

    def prepare_walk(self, pose: IdlePose, aliases, owner) -> None:
        if (self._idle_atlas is None or self._idle_atlas.retired or self._idle_atlas.motion
                or not self._idle_atlas.active or not self._idle_atlas.complete
                or self._idle_atlas.spec.loops is not None or not self._visible or not self.active
                or self._idle_retry_after > time.monotonic() or self._sc_size != pose.size
                or not self._multithread):
            return
        from ._dcomp_idle import IdleAtlas

        if len(self._motion_sheets) >= 4 or self.walk_for(pose.frame.identity[1]) is not None:
            return
        sheet = None
        try:
            sheet = IdleAtlas(pose, self._dcomp_dev, self._adapter, draw_lock=self._draw_lock,
                              paired=any(reverse for _, reverse in aliases.values()))
            if not sheet.surface:
                return
            sheet.motion = aliases
            sheet.prime_pending = False
            sheet.primer = owner.prime_idle(pose, sheet, spare=True)
            if sheet.primer is not None:
                self._motion_sheets.append(sheet)
        except Exception:
            _LOGGER.debug("Movement prefetch unavailable", exc_info=True)
        finally:
            if sheet is not None and sheet not in self._motion_sheets:
                sheet.close()

    @cached_property
    def _motion_sheets(self) -> list[IdleAtlas]:
        return []

    def clear_walk(self) -> None:
        while self._motion_sheets:
            self._motion_sheets.pop().close()

    def walk_pending(self) -> bool:
        for sheet in tuple(self._motion_sheets):
            if sheet.primer is None:
                continue
            if sheet.primer.is_alive():
                return True
            sheet.primer.publish(sheet)
            sheet.primer = None
            if not sheet.complete or sheet.mask is None:
                self._motion_sheets.remove(sheet)
                sheet.close()
        return False

    def walk_for(self, action) -> IdleAtlas | None:
        active = self._idle_atlas
        if active is not None and action in active.motion:
            return active
        for sheet in self._motion_sheets:
            if action in sheet.motion:
                if sheet.primer is not None:
                    self.walk_pending()
                if sheet.mask is not None and sheet.complete:
                    return sheet
                break
        return None

    def prime_preview(self, pose: IdlePose) -> None:
        if (self._idle_atlas is None or self._idle_atlas.retired
                or self._idle_atlas.motion or not self._idle_atlas.active or not self._idle_atlas.complete
                or self._idle_atlas.spec.loops is not None or not self._visible or not self.active
                or self._clip_retry_after > time.monotonic() or self._sc_size != pose.size
                or not self._multithread or pose.prime is None):
            return
        # Reusing a WebP decoder fallback must not disable preparation of
        # the next interaction. Never replace a pending switch or preview.
        if self._saved_idle is not None and not self._saved_idle.alternate_for(self._idle_atlas):
            return
        from ._dcomp_idle import IdleAtlas

        sheet = None
        try:
            sheet = IdleAtlas(pose, self._dcomp_dev, self._adapter, draw_lock=self._draw_lock)
            if not sheet.surface:
                return
            from threading import Event
            sheet.preview = Event()
            sheet.prime_pending = False
            sheet.primer = pose.prime(pose, sheet)
            if sheet.primer is not None:
                # Cancellation restores the decoder alternate without rebuilding it.
                sheet.preview_return, self._saved_idle = self._saved_idle, sheet
        except Exception:
            _LOGGER.debug("Interaction prefetch unavailable", exc_info=True)
        finally:
            if sheet is not None and sheet is not self._saved_idle:
                sheet.close()

    def _commit_preview(self, sheet: IdleAtlas) -> None:
        if (sheet.preview is None or sheet.preview_submitted or sheet.primer is None
                or not sheet.primer.preview_ready):
            return
        # Flush offscreen copies during the double-click delay. This does not
        # attach any visual and cannot show an unconfirmed action.
        sheet.preview_submitted = True
        try:
            _check_hr(self._commit(), "Commit(click preview)")
        except OSError as error:
            self.discard_preview()
            if device_lost(error):
                raise

    def discard_preview(self) -> None:
        sheet = self._saved_idle
        if sheet is not None and sheet.preview is not None:
            self._saved_idle, sheet.preview_return = sheet.preview_return, None
            sheet.close()

    def _clear_saved(self) -> None:
        if self._saved_idle is not None:
            self._saved_idle.close()
            self._saved_idle = None

    def _cache_previous(self, next_atlas: IdleAtlas | None) -> None:
        old, self._idle_atlas = self._idle_atlas, next_atlas
        if old is None:
            return
        if old.retired and old.decoder_until and next_atlas is not None and old.alternate_for(next_atlas):
            # Reuse the return slot. Reopening the reader still revalidates
            # its selection and mask before the next handoff.
            old.retired = False
            old.decoder_until = 0.0
            self._clear_saved()
            self._saved_idle = old
        elif ((old.spec.loops is None or old.motion) and old.video is not None and old.mask is not None
                and old.complete and not old.retired):
            if old.motion:
                # A landing followed by a command may show the base pose for
                # just one tick. Never evict that loop to cache movement.
                self._motion_sheets.append(old)
            else:
                self._clear_saved()
                self._saved_idle = old
        else:
            old.close()

    def _sheet_for(self, pose: IdlePose) -> IdleAtlas | None:
        if self._idle_atlas is not None and self._idle_atlas.matches(pose):
            return self._idle_atlas
        if self._saved_idle is not None and self._saved_idle.matches(pose):
            return self._saved_idle
        return self.walk_for(pose.frame.identity[1])

    def _pause_clip_cache(self) -> None:
        """A failed optional action must not discard the completed base sheet."""
        self._clip_retry_after = time.monotonic() + 5
        atlas = self._idle_atlas
        if atlas is not None:
            if atlas.spec.loops is None or atlas.active:
                return
            atlas.close()
        self._idle_atlas, self._saved_idle = self._saved_idle, None

    def _drop_idle(self) -> None:
        self.clear_walk()
        self._clear_saved()
        if self._idle_atlas is not None:
            self._idle_atlas.close()
            self._idle_atlas = None

    def retime_loop(self, frame, clock: IdleClock, *, visible: bool) -> bool:
        """Change the running visual's time base without touching either reader."""
        from ._dcomp_idle import IdlePose

        atlas = self._idle_atlas
        if (self._visible != visible or not self.active or atlas is None or not atlas.active
                or atlas.clock is None or atlas.motion or atlas.spec.loops is not None or not atlas.complete
                or (atlas.retired and not atlas.decoder_until)):
            return False
        pose = IdlePose(frame, atlas.video, atlas.mask, atlas.first, atlas.spec, atlas.size, clock)
        if pose.key != atlas.key:
            return False
        try:
            atlas.play(self._dcomp_dev, self._dcomp_visual, self._swapchain, pose)
        except OSError as error:
            # A regular visible tick retries the clock or handles device loss.
            _LOGGER.debug("Could not retime the current loop: %s", error)
            return False
        return True

    def continue_until_redraw(self, frame) -> bool:
        """Keep this loop visible while a new decoder catches the running clock."""
        atlas = self._idle_atlas
        if (atlas is None or atlas.retired or atlas.clock is None or not atlas.active
                or atlas.spec.loops is not None or atlas.key[0] != frame.identity[:3]):
            return False
        atlas.retired = True
        atlas.decoder_until = time.monotonic() + 7
        self._decoder_retry_after = 0.0
        self._idle_retry_after = 0.0
        return True

    def cancel_idle_decoder(self) -> bool:
        """A second preference change can return to the still-visible source."""
        atlas = self._idle_atlas
        if atlas is None or not atlas.retired or not atlas.decoder_until or not atlas.active or atlas.clock is None:
            return False
        atlas.decoder_until = 0.0
        atlas.retired = False
        self._discard_pending_decoder(atlas)
        return True

    def _discard_pending_decoder(self, atlas: IdleAtlas) -> None:
        if self._saved_idle is not None and not self._saved_idle.alternate_for(atlas):
            self._clear_saved()

    def _scaled_strip(self, pose: IdlePose) -> bool:
        return pose.video is None and self._last_rect is not None and self._last_rect[2:] != pose.size

    def _fits_view(self, atlas: IdleAtlas, pose: IdlePose) -> bool:
        return atlas.matches(pose) and (not self._scaled_strip(pose) or atlas.uses_scaled_cells)

    def _new_playback_sheet(self, pose: IdlePose) -> IdleAtlas:
        from ._dcomp_idle import IdleAtlas

        if self._scaled_strip(pose):
            return IdleAtlas(pose, self._dcomp_dev, self._adapter, draw_lock=self._draw_lock, scaled_by=self)
        atlas = IdleAtlas(pose, self._dcomp_dev, self._adapter, draw_lock=self._draw_lock)
        while not atlas.surface and self._motion_sheets:
            # Release short transitions before long movement or idle.
            spare = min(self._motion_sheets, key=lambda clip: (clip.spec.loops is None, clip.reserved))
            self._motion_sheets.remove(spare)
            spare.close()
            atlas = IdleAtlas(pose, self._dcomp_dev, self._adapter, draw_lock=self._draw_lock)
        return atlas

    def stage_idle_decoder(self, pose: IdlePose) -> bool:
        """Keep the current loop on screen only while its exact replacement is loading."""
        old = self._idle_atlas
        if (old is None or not old.retired or not old.active or not old.complete
                or old.clock is None or old.decoder_until <= time.monotonic()
                or old.motion or old.spec.loops is not None or old.spec is not pose.spec
                or old.key[:2] != pose.key[:2] or old.size != pose.size
                or old.video is pose.video or pose.prime is None or pose.clock is None
                or old.clock.origin_ms != pose.clock.origin_ms or old.clock.stretch != pose.clock.stretch
                or not self.active or not self._visible or not self._multithread
                or self._sc_size != pose.size or self._showing_snapshot):
            return False
        if self._decoder_retry_after > time.monotonic():
            return True
        try:
            sheet = self._saved_idle
            if sheet is None or not self._fits_view(sheet, pose):
                self._clear_saved()
                sheet = self._new_playback_sheet(pose)
                self._saved_idle = sheet
                if not sheet.surface and not self._decoder_retry_after:
                    # Allow DXGI to reclaim retired surfaces once. Keep playing
                    # the old loop, then use normal streaming if still full.
                    self._clear_saved()
                    self._decoder_retry_after = time.monotonic() + 0.5
                    return True
            if sheet.surface and sheet.prime_pending and not sheet.complete:
                sheet.prime_pending = False
                sheet.primer = pose.prime(pose, sheet)
                if sheet.prime_pending:
                    return True
            if sheet.primer is not None:
                if sheet.primer.is_alive():
                    return True
                sheet.primer.publish(sheet)
                sheet.primer = None
            if sheet.complete:
                # Normal play_idle() will install it and update its hit mask in
                # the same presentation. Never swap a partial or stale sheet.
                sheet.mask = pose.mask
                return False
        except Exception as error:
            _LOGGER.debug("Could not prepare the new idle decoder: %s", error)
        old.decoder_until = 0.0
        self._clear_saved()
        return False

    def retire_idle(self) -> None:
        """Invalidate the old media session without exposing a stale backbuffer."""
        self.clear_walk()
        self._clear_saved()
        self._clip_retry_after = self._idle_retry_after = 0.0
        atlas = self._idle_atlas
        if atlas is None:
            return
        atlas.decoder_until = 0.0
        if not atlas.active:
            self._drop_idle()
        elif not atlas.retired or atlas.clock is not None:
            try:
                atlas.retire(self._dcomp_dev, self._dcomp_visual, self._swapchain)
            except OSError as error:
                # The old visual stays attached only until replacement or teardown.
                _LOGGER.debug("Could not pause the retiring idle loop: %s", error)

    def _capture_idle(self, pose: IdlePose, backbuffer: ctypes.c_void_p) -> None:
        # Keep the live video path available for every incomplete or declined cache.
        finite = pose.spec.loops is not None
        if (self._clip_retry_after if finite else self._idle_retry_after) > time.monotonic():
            return
        try:
            atlas = self._idle_atlas
            if atlas is not None and not self._fits_view(atlas, pose):
                if atlas.active:
                    return
                saved = self._saved_idle
                if saved is not None and self._fits_view(saved, pose):
                    self._saved_idle = None
                    self._cache_previous(saved)
                    atlas = saved
                elif pose.video is not None and pose.size == atlas.size:
                    self._cache_previous(None)
                    atlas = None
                else:
                    self._drop_idle()
                    atlas = None
            if atlas is None:
                atlas = self._new_playback_sheet(pose)
                if not atlas.surface and finite:
                    self._pause_clip_cache()
                    return
                if not atlas.surface and self._saved_idle is not None:
                    self._clear_saved()
                    atlas = self._new_playback_sheet(pose)
                if not atlas.surface:
                    self._idle_retry_after = time.monotonic() + 5
                    return
                self._idle_atlas = atlas
            if atlas.prime_pending and pose.prime is not None and self._multithread:
                atlas.prime_pending = False
                atlas.primer = pose.prime(pose, atlas)
            if atlas.primer is not None:
                if atlas.primer.is_alive():
                    return
                # Only the UI publishes completed copies. An interrupted
                # read-ahead can be filled by subsequent live presentations.
                atlas.primer.publish(atlas)
                atlas.primer = None
            image = pose.frame.image if pose.video is None else None
            if pose.hit_image is not None:
                image = pose.hit_image
            if atlas.uses_scaled_cells:
                atlas.capture_scaled(self, pose.index, image, backbuffer)
            else:
                atlas.capture(self._ctx, backbuffer, pose.index, image)
        except Exception as error:
            if device_lost(error):
                self._drop_idle()
                raise
            if finite:
                self._pause_clip_cache()
            else:
                self._drop_idle()
                self._idle_retry_after = time.monotonic() + 30
            _LOGGER.debug("Playback caching unavailable: %s", error)

    def can_play_idle(self, pose: IdlePose) -> bool:
        atlas = self._sheet_for(pose)
        if (atlas is not None and self._geometry_dirty
                and (atlas.motion or (self._idle_atlas is not None and self._idle_atlas.motion))
                and self.active and self._visible and self._sc_size == pose.size
                and atlas.matches(pose) and atlas.complete):
            # A move-only Qt update does not resize the clip. Follow the hit
            # window before selecting a cached pose instead of uploading again.
            rect = self._pet_physical_rect()
            if rect is not None and rect[2:] == pose.size:
                self._sync_geometry_rect(rect)
        return bool(
            atlas is not None and atlas.matches(pose) and atlas.can_play(pose)
            and self.active and (pose.video is None or self.video_support_enabled)
            and (self._clip_retry_after if pose.spec.loops is not None and not atlas.motion else self._idle_retry_after) <= time.monotonic()
            and self._visible and self._sc_size == pose.size and self._last_rect is not None
            and not self._commit_pending and not self._geometry_dirty
            and (self._last_rect[2:] == pose.size or (pose.video is None and atlas.uses_scaled_cells))
            and self._last_matrix == (
                self._last_rect[2] / pose.size[0], 0., 0., self._last_rect[3] / pose.size[1], 0., 0.,
            )
        )

    def play_idle(self, pose: IdlePose) -> bool:
        if not self.can_play_idle(pose):
            return False
        self._drain_retired_visuals()
        atlas = self._sheet_for(pose)
        try:
            now = time.monotonic()
            if now >= self._idle_device_check:
                valid = wintypes.BOOL()
                _check_hr(_com_call(self._dcomp_dev, 26, ctypes.c_long, (ctypes.POINTER(wintypes.BOOL),),
                                    ctypes.byref(valid)), "IDCompositionDevice::CheckDeviceState")
                if not valid:
                    raise OSError("device lost")
                self._idle_device_check = now + 1
            if atlas is self._idle_atlas:
                atlas.play(self._dcomp_dev, self._dcomp_visual, self._swapchain, pose)
            else:
                atlas.play(self._dcomp_dev, self._dcomp_visual, self._swapchain, pose, self._idle_atlas)
                if atlas.motion:
                    self._motion_sheets.remove(atlas)
                else:
                    self._saved_idle = None
                self._cache_previous(atlas)
        except Exception as error:
            self.video_device_lost = device_lost(error)
            if self.video_device_lost:
                raise
            if atlas.motion and atlas is not self._idle_atlas:
                self._motion_sheets.remove(atlas)
                atlas.close()
            elif pose.spec.loops is not None:
                if atlas is self._saved_idle:
                    # The reader may already have been claimed. A rejected
                    # promotion must still give the decoder alternate back.
                    self.discard_preview()
                self._pause_clip_cache()
            else:
                if atlas is self._saved_idle:
                    self._clear_saved()
                elif not atlas.active:
                    self._drop_idle()
                self._idle_retry_after = time.monotonic() + 30
            _LOGGER.debug("Playback unavailable: %s", error)
            return False
        self._showing_snapshot = False
        self._video_active = pose.video is not None
        if self._saved_idle is not None:
            self._commit_preview(self._saved_idle)
        return True

    def _present_swapchain(self, needs_commit: bool) -> int:
        # Present and a DComp visual-tree change are not synchronized. Reattaching
        # the dormant chain immediately can show its pre-loop frame for a refresh.
        # Commit this exact new pose with RemoveVisual, then use the live chain
        # again on the next successful Present.
        atlas = self._idle_atlas
        snapshot = None
        if atlas is not None and atlas.active and atlas.size == self._sc_size:
            buffer = self._get_backbuffer(self._swapchain)
            try:
                if atlas.uses_scaled_cells:
                    snapshot = atlas.scaled_snapshot(self, buffer)
                else:
                    snapshot = atlas.snapshot(self._dcomp_dev, self._ctx, buffer)
            except OSError as error:
                if device_lost(error):
                    raise
                _LOGGER.debug("First-frame surface unavailable: %s", error)
            finally:
                _com_release(buffer)
        try:
            status = int(self._dxgi(self._swapchain, 8, (wintypes.UINT, wintypes.UINT), 0, 0))
            if status >= 0:
                self._finish_swapchain(needs_commit, snapshot)
            return status
        finally:
            if snapshot:
                _com_release(snapshot)

    def _finish_swapchain(self, needs_commit: bool, snapshot: ctypes.c_void_p | None = None) -> None:
        atlas = self._idle_atlas
        if atlas is not None and atlas.active:
            # Leave the compositor animation up until the successor is drawn.
            atlas.detach(self._dcomp_visual, snapshot or self._swapchain)
            self._showing_snapshot = bool(snapshot)
            self._commit_pending = True
            needs_commit = True
        elif self._showing_snapshot:
            _check_hr(
                _com_call(self._dcomp_visual, 15, ctypes.c_long, (ctypes.c_void_p,), self._swapchain),
                "IDCompositionVisual::SetContent(live)",
            )
            self._showing_snapshot = False
            self._commit_pending = True
            needs_commit = True
        if not needs_commit and (atlas is None or not atlas.pending or (atlas.pending < 4 and not atlas.complete)):
            return
        try:
            _check_hr(self._commit(), "IDCompositionDevice::Commit")
        except OSError as error:
            if needs_commit or device_lost(error):
                raise
            # This was only a flush of the offscreen sheet. The normal swapchain
            # has already presented successfully and requires no composition work.
            self._drop_idle()
            self._idle_retry_after = time.monotonic() + 30
            _LOGGER.debug("Idle cache flush failed: %s", error)
            return
        self._commit_pending = False
        if atlas is not None:
            atlas.pending = 0
            if atlas.retired:
                self._drop_idle()

    def present_video_frame(
        self,
        src_tex: int | ctypes.c_void_p,
        src_subresource: int,
        *,
        content_w: int,
        content_h: int,
        dst_w: int,
        dst_h: int,
        is_p010: bool = False,
        full_range: bool = True,
        mirror: bool = False,
        geometry_rect: tuple[int, int, int, int] | None = None,
        alpha_floor: float = 1.5 / 255.0,
        opacity: float = 1.0,
        idle_pose: IdlePose | None = None,
    ) -> bool:
        """Draw a borrowed NV12/P010 texture slice on the current presenter's device.

        ``content_h`` is the height of one half of the stacked frame. The destination
        dimensions are swapchain pixels. ``geometry_rect`` is an optional physical
        screen (x, y, width, height) for the visual HWND.
        """
        self._video_active = False
        if not self.active or not self._video_support_enabled or self._video_shader_failed:
            return False
        source = src_tex if isinstance(src_tex, ctypes.c_void_p) else ctypes.c_void_p(src_tex)
        if not source.value or min(content_w, content_h, dst_w, dst_h) <= 0:
            return False
        if not (math.isfinite(alpha_floor) and 0 <= alpha_floor < 1 and 0 <= opacity <= 1):
            return False

        self._drain_retired_visuals()
        rect = geometry_rect
        if rect is None:
            rect = self._last_rect if self._visible and not self._geometry_dirty else self._pet_physical_rect()
        if rect is None or min(rect[2:]) <= 0:
            return False
        if rect != self._last_rect:
            self._geometry_dirty = True
        try:
            shader = self._video_shader
            if shader is None:
                try:
                    from ._video_shader import _VideoShader

                    shader = self._video_shader = _VideoShader(self._dev, self._ctx)
                except Exception:
                    self._video_shader_failed = True
                    raise

            def render(chain: ctypes.c_void_p) -> None:
                backbuf = self._get_backbuffer(chain)
                try:
                    shader.render(
                        source, src_subresource, backbuf, (content_w, content_h), (dst_w, dst_h),
                        is_p010=is_p010, full_range=full_range, mirror=mirror,
                        alpha_floor=alpha_floor, opacity=opacity, guard=self._multithread,
                    )
                    if idle_pose is not None and chain is self._swapchain and idle_pose.size == (dst_w, dst_h):
                        self._capture_idle(idle_pose, backbuf)
                finally:
                    _com_release(backbuf)

            if (
                self._visible and self._last_rect is not None and self._swapchain.value
                and (self._last_rect[2:] != rect[2:] or self._sc_size != (dst_w, dst_h))
            ):
                hr = self._present_atomic_geometry_swap(render, (dst_w, dst_h), rect, *rect[2:], False)
                _check_hr(hr, "IDXGISwapChain::Present(video)")
            else:
                needs_commit = self._ensure_swapchain(dst_w, dst_h) or getattr(self, "_commit_pending", False)
                if needs_commit:
                    self._commit_pending = True
                matrix_key = (rect[2] / dst_w, 0.0, 0.0, rect[3] / dst_h, 0.0, 0.0)
                if matrix_key != self._last_matrix:
                    self._last_matrix = None
                    matrix = _D2D_MATRIX_3X2_F(*matrix_key)
                    _check_hr(
                        _com_call(self._dcomp_visual, 8, ctypes.c_long,
                                  (ctypes.POINTER(_D2D_MATRIX_3X2_F),), ctypes.byref(matrix)),
                        "IDCompositionVisual::SetTransform(video)",
                    )
                    self._last_matrix = matrix_key
                    self._commit_pending = True
                    needs_commit = True
                render(self._swapchain)
                if self._geometry_dirty or rect != self._last_rect or not self._visible:
                    if not self._sync_geometry_rect(rect):
                        raise ctypes.WinError(ctypes.get_last_error())
                _check_hr(self._present_swapchain(needs_commit), "IDXGISwapChain::Present(video)")
        except Exception as error:
            self._last_matrix = None
            self.video_device_lost = device_lost(error)
            _LOGGER.warning("DirectComposition video frame failed: %s", error)
            return False
        self._video_active = True
        return True

    def preview_scale(self) -> bool:
        """Rescale already committed content without replacing its HWND or swapchain."""
        if (not self.active or not self._visible or not self._swapchain.value
                or self._last_matrix is None or self._commit_pending or min(self._sc_size) <= 0):
            return False
        rect = self._pet_physical_rect()
        if rect is None:
            return False
        w, h = rect[2:]
        sx, sy = w / self._sc_size[0], h / self._sc_size[1]
        mirrored = self._last_matrix[0] < 0
        key = (-sx if mirrored else sx, 0.0, 0.0, sy, float(w) if mirrored else 0.0, 0.0)
        try:
            self._drain_retired_visuals()
            if key != self._last_matrix:
                matrix = _D2D_MATRIX_3X2_F(*key)
                _check_hr(_com_call(self._dcomp_visual, 8, ctypes.c_long,
                                    (ctypes.POINTER(_D2D_MATRIX_3X2_F),), ctypes.byref(matrix)),
                          "IDCompositionVisual::SetTransform(preview)")
                self._commit_pending = True
            if not self._sync_geometry_rect(rect):
                raise ctypes.WinError(ctypes.get_last_error())
            if self._commit_pending:
                _check_hr(self._commit(), "IDCompositionDevice::Commit")
                self._commit_pending = False
            self._last_matrix = key
            return True
        except OSError:
            self._last_matrix = None
            return False

    def present(
        self,
        image: "QImage",
        *,
        mirrored: bool = False,
        target_size: tuple[int, int] | None = None,
        idle_pose: IdlePose | None = None,
    ) -> bool:
        """Upload *image* and present it via DirectComposition. Returns False on unrecoverable error."""
        if self._closed or image.isNull():
            return False
        from PySide6.QtGui import QImage as _QImage

        if image.format() != _QImage.Format.Format_ARGB32_Premultiplied:
            image = image.convertToFormat(_QImage.Format.Format_ARGB32_Premultiplied)
            if image.isNull():
                return False

        src_w, src_h = image.width(), image.height()
        if src_w <= 0 or src_h <= 0:
            return False
        if idle_pose is not None and (
            idle_pose.video is not None or idle_pose.frame.image is not image
            or mirrored or target_size is not None or idle_pose.size != (src_w, src_h)
        ):
            idle_pose = None

        self._drain_retired_visuals()

        atomic_rect: tuple[int, int, int, int] | None = None
        defer_move_sync = False
        if (
            self._visible
            and self._last_rect is not None
            and self._geometry_dirty
            and self._visual_hwnd
            and self._dcomp_dev.value
            and self._dcomp_target.value
            and self._swapchain.value
        ):
            probed = self._pet_physical_rect()
            if probed is not None:
                if probed[2:] != self._last_rect[2:]:
                    atomic_rect = probed
                    phys_w, phys_h = probed[2:]
                else:
                    phys_w, phys_h = probed[2:]
                    if probed != self._last_rect:
                        defer_move_sync = True
                    else:
                        self._geometry_dirty = False
        if atomic_rect is None and not defer_move_sync:
            if self._visible and self._last_rect is not None and not self._geometry_dirty:
                phys_w, phys_h = self._last_rect[2:]
            else:
                phys_w, phys_h = self.sync_geometry(visible=True)
        if target_size is not None:
            phys_w = max(1, int(target_size[0]))
            phys_h = max(1, int(target_size[1]))

        for attempt in range(2):
            try:
                if atomic_rect is not None and self._dcomp_dev.value and self._dcomp_target.value:
                    hr_present = self._present_atomic_geometry_swap(
                        lambda chain: self._upload_to_swapchain(chain, image),
                        (src_w, src_h), atomic_rect, phys_w, phys_h, mirrored,
                    )
                    hr_u32 = hr_present & 0xFFFFFFFF
                    if hr_present < 0:
                        if hr_u32 in (_DXGI_ERROR_DEVICE_REMOVED, _DXGI_ERROR_DEVICE_RESET) and attempt == 0:
                            _LOGGER.warning("DXGI device lost (%#010x); recreating DirectComposition resources", hr_u32)
                            self._release_device_resources()
                            self._create_device_resources()
                            atomic_rect = None
                            phys_w, phys_h = self.sync_geometry(visible=True)
                            if target_size is not None:
                                phys_w = max(1, int(target_size[0]))
                                phys_h = max(1, int(target_size[1]))
                            continue
                        _check_hr(hr_present, "IDXGISwapChain::Present")
                    self._video_active = False
                    return True

                if idle_pose is not None and not defer_move_sync and self.play_idle(idle_pose):
                    return True
                needs_commit = self._ensure_swapchain(src_w, src_h) or getattr(self, "_commit_pending", False)
                if needs_commit:
                    self._commit_pending = True
                sx = phys_w / float(src_w)
                sy = phys_h / float(src_h)
                matrix_key = (
                    (-sx, 0.0, 0.0, sy, float(phys_w), 0.0)
                    if mirrored
                    else (sx, 0.0, 0.0, sy, 0.0, 0.0)
                )
                if matrix_key != self._last_matrix:
                    mat = _D2D_MATRIX_3X2_F(*matrix_key)
                    _check_hr(
                        _com_call(
                            self._dcomp_visual, 8, ctypes.c_long,
                            (ctypes.POINTER(_D2D_MATRIX_3X2_F),),
                            ctypes.byref(mat),
                        ),
                        "IDCompositionVisual::SetTransform",
                    )
                    self._last_matrix = matrix_key
                    self._commit_pending = True
                    needs_commit = True

                self._upload_to_swapchain(self._swapchain, image, idle_pose)

                if defer_move_sync:
                    self.sync_geometry(visible=True)
                    defer_move_sync = False

                hr_present = self._present_swapchain(needs_commit)
                hr_u32 = hr_present & 0xFFFFFFFF
                if hr_present < 0:
                    if hr_u32 in (_DXGI_ERROR_DEVICE_REMOVED, _DXGI_ERROR_DEVICE_RESET) and attempt == 0:
                        _LOGGER.warning("DXGI device lost (%#010x); recreating DirectComposition resources", hr_u32)
                        self._release_device_resources()
                        self._create_device_resources()
                        continue
                    _check_hr(hr_present, "IDXGISwapChain::Present")
                self._video_active = False
                return True
            except Exception as error:
                if attempt == 0 and self._visual_hwnd:
                    _LOGGER.warning("DirectComposition present failed (%s); retrying once", error)
                    try:
                        self._release_device_resources()
                        self._create_device_resources()
                        atomic_rect = None
                        phys_w, phys_h = self.sync_geometry(visible=True)
                        if target_size is not None:
                            phys_w = max(1, int(target_size[0]))
                            phys_h = max(1, int(target_size[1]))
                        continue
                    except Exception:
                        pass
                _LOGGER.warning("DirectComposition unavailable, falling back to CPU QPainter: %s", error)
                self.close()
                return False
        return False

    def retire(self, images: list[QImage] | None = None) -> Thread | None:
        """Close the visual here, allowing final device release to run off the UI thread."""
        if self._closed:
            return None
        if not getattr(self, "_multithread", None):
            self.close()
            return None
        # Only the two free-threaded devices may outlive close(). The swapchain,
        # HWND, target and immediate context still tear down on the owner thread.
        devices = []
        try:
            for pointer in (self._dcomp_dev, self._dev):
                if pointer:
                    owned = ctypes.c_void_p(pointer.value)
                    _com_call(owned, 1, ctypes.c_ulong, ())
                    devices.append(owned)
            self.close()
            if devices:
                worker = Thread(
                    target=_release_devices, args=(devices,), kwargs={"worker": True, "images": images},
                    name="RetireGraphics", daemon=True,
                )
                try:
                    worker.start()
                except (RuntimeError, OSError):
                    _LOGGER.debug("Releasing graphics devices inline", exc_info=True)
                else:
                    devices = []
                    return worker
        finally:
            _release_devices(devices)
        return None

    def close(self) -> None:
        """Release all D3D11/DXGI/DComp objects, destroy visual_hwnd, and restore pet_hwnd."""
        if self._closed:
            return
        self._closed = True
        self._release_device_resources()
        if self._visual_hwnd:
            try:
                self._api.user32.DestroyWindow(self._visual_hwnd)
            except Exception:
                pass
            self._visual_hwnd = 0
        self._visible = False
        self._restore_pet_hit_window()

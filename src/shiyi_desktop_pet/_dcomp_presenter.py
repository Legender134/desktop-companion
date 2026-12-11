"""Windows DirectComposition + D3D11 GPU transparent presenter (pure ctypes, zero extra deps)."""

from __future__ import annotations

import ctypes
import logging
import sys
import uuid
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PySide6.QtGui import QImage

_LOGGER = logging.getLogger(__name__)

_DXGI_FORMAT_B8G8R8A8_UNORM = 87
_DXGI_USAGE_RENDER_TARGET_OUTPUT = 0x20
_DXGI_SCALING_STRETCH = 0
_DXGI_SWAP_EFFECT_FLIP_SEQUENTIAL = 3
_DXGI_ALPHA_MODE_PREMULTIPLIED = 1
_DXGI_STATUS_OCCLUDED = 0x087A0001
_DXGI_ERROR_DEVICE_REMOVED = 0x887A0005
_DXGI_ERROR_DEVICE_RESET = 0x887A0007

_D3D_DRIVER_TYPE_HARDWARE = 1
_D3D11_CREATE_DEVICE_SINGLETHREADED = 0x1
_D3D11_CREATE_DEVICE_BGRA_SUPPORT = 0x20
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
    _IID_IDCompositionDevice = _GUID.from_str("C37EA93A-E7AA-450D-B16F-9746CB0407F3")

    _VISUAL_CLASS_NAME = "DesktopCompanionDCompVisual"
    _CLASS_REGISTERED = False
    _DEF_WNDPROC_CB: object | None = None

    def _com_call(ptr: ctypes.c_void_p, index: int, restype: object, argtypes: tuple[object, ...], *args: object) -> object:
        vtbl = ctypes.cast(
            ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0],
            ctypes.POINTER(ctypes.c_void_p),
        )
        fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[index])
        return fn(ptr, *args)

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
      scaling and horizontal mirroring with zero shaders and zero extra VRAM copies.
    - Manages per-pixel cross-process click-through on `pet_hwnd` via `WS_EX_TRANSPARENT` +
      empty/hit `SetWindowRgn` so transparent pixels pass clicks through to apps behind while
      opaque pet body pixels receive all Qt mouse/drag events natively.
    """

    def __init__(self, pet_hwnd: int) -> None:
        if sys.platform != "win32":
            raise RuntimeError("DCompPresenter is only supported on Windows")
        self._api = _Win32Api.get()
        self._pet_hwnd = int(pet_hwnd)
        self._visual_hwnd: int = 0
        self._dev = ctypes.c_void_p()
        self._ctx = ctypes.c_void_p()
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
        self._last_rect: tuple[int, int, int, int] | None = None
        self._visible = False
        self._click_through: bool | None = None
        self._pet_layered_configured = False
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

    def _create_visual_window(self) -> None:
        hinst = self._api.ensure_visual_class()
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
        self._visual_hwnd = int(hwnd)

    def _create_device_resources(self) -> None:
        feature_level = wintypes.UINT()
        hr = self._api.d3d11.D3D11CreateDevice(
            None,
            _D3D_DRIVER_TYPE_HARDWARE,
            None,
            _D3D11_CREATE_DEVICE_BGRA_SUPPORT | _D3D11_CREATE_DEVICE_SINGLETHREADED,
            None,
            0,
            _D3D11_SDK_VERSION,
            ctypes.byref(self._dev),
            ctypes.byref(feature_level),
            ctypes.byref(self._ctx),
        )
        _check_hr(hr, "D3D11CreateDevice")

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
        _check_hr(_com_call(self._dcomp_dev, 3, ctypes.c_long, ()), "IDCompositionDevice::Commit")

    def _release_device_resources(self) -> None:
        if self._dcomp_visual.value:
            try:
                _com_call(self._dcomp_visual, 15, ctypes.c_long, (ctypes.c_void_p,), None)
                if self._dcomp_dev.value:
                    _com_call(self._dcomp_dev, 3, ctypes.c_long, ())
            except Exception:
                pass
        _com_release(self._swapchain)
        _com_release(self._dcomp_visual)
        _com_release(self._dcomp_target)
        _com_release(self._dcomp_dev)
        _com_release(self._factory)
        _com_release(self._adapter)
        _com_release(self._dxgi_dev)
        _com_release(self._ctx)
        _com_release(self._dev)
        self._sc_size = (0, 0)
        self._last_matrix = None

    def _configure_pet_hit_window(self) -> None:
        """Switch pet_hwnd from UpdateLayeredWindow mode to LWA_ALPHA=1 hit-test mode."""
        ex = self._api.get_window_long(self._pet_hwnd, _GWL_EXSTYLE)
        # Toggle WS_EX_LAYERED off->on so Win32 resets any prior UpdateLayeredWindow state.
        if ex & _WS_EX_LAYERED:
            self._api.set_window_long(self._pet_hwnd, _GWL_EXSTYLE, ex & ~_WS_EX_LAYERED)
        self._api.set_window_long(self._pet_hwnd, _GWL_EXSTYLE, ex | _WS_EX_LAYERED)
        if not self._api.user32.SetLayeredWindowAttributes(self._pet_hwnd, 0, 1, _LWA_ALPHA):
            raise ctypes.WinError(ctypes.get_last_error())
        self._pet_layered_configured = True
        # Start click-through until cursor enters an opaque pet body pixel.
        self.set_click_through(True)

    def _restore_pet_hit_window(self) -> None:
        """Restore pet_hwnd back to standard Qt UpdateLayeredWindow mode on close/fallback."""
        if not self._pet_layered_configured or not self._pet_hwnd:
            return
        self._pet_layered_configured = False
        try:
            self._api.user32.SetWindowRgn(self._pet_hwnd, None, False)
            ex = self._api.get_window_long(self._pet_hwnd, _GWL_EXSTYLE)
            clean = ex & ~_WS_EX_TRANSPARENT
            # Toggle WS_EX_LAYERED off->on so Qt's QBackingStore UpdateLayeredWindow works again.
            if clean & _WS_EX_LAYERED:
                self._api.set_window_long(self._pet_hwnd, _GWL_EXSTYLE, clean & ~_WS_EX_LAYERED)
            self._api.set_window_long(self._pet_hwnd, _GWL_EXSTYLE, clean | _WS_EX_LAYERED)
        except Exception:
            pass
        self._click_through = None

    def set_click_through(self, click_through: bool) -> None:
        """Toggle cross-process mouse click-through on pet_hwnd without clipping visual_hwnd."""
        if self._closed or not self._pet_layered_configured:
            return
        desired = bool(click_through)
        if self._click_through is desired:
            return
        self._click_through = desired
        ex = self._api.get_window_long(self._pet_hwnd, _GWL_EXSTYLE)
        if desired:
            self._api.set_window_long(self._pet_hwnd, _GWL_EXSTYLE, ex | _WS_EX_TRANSPARENT)
            # Empty region ensures zero pixels are composited for pet_hwnd while click-through.
            empty_rgn = self._api.gdi32.CreateRectRgn(0, 0, 0, 0)
            if empty_rgn:
                if not self._api.user32.SetWindowRgn(self._pet_hwnd, empty_rgn, False):
                    self._api.gdi32.DeleteObject(empty_rgn)
        else:
            self._api.user32.SetWindowRgn(self._pet_hwnd, None, False)
            self._api.set_window_long(self._pet_hwnd, _GWL_EXSTYLE, ex & ~_WS_EX_TRANSPARENT)

    def _pet_physical_rect(self) -> tuple[int, int, int, int] | None:
        rect = wintypes.RECT()
        if not self._api.user32.GetWindowRect(self._pet_hwnd, ctypes.byref(rect)):
            return None
        return rect.left, rect.top, max(1, rect.right - rect.left), max(1, rect.bottom - rect.top)

    def sync_geometry(self, *, visible: bool = True, force_zorder: bool = False) -> tuple[int, int]:
        """Keep visual_hwnd locked pixel-for-pixel immediately below pet_hwnd."""
        if self._closed or not self._visual_hwnd:
            return 1, 1
        if not visible:
            if self._visible:
                self._api.user32.ShowWindow(self._visual_hwnd, _SW_HIDE)
                self._visible = False
            return 1, 1
        rect = self._pet_physical_rect()
        if rect is None:
            return 1, 1
        x, y, w, h = rect
        need_zorder = force_zorder or not self._visible
        if self._visible and self._last_rect == rect and not need_zorder:
            return w, h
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
        return w, h

    def repair_zorder(self) -> None:
        """Recover external z-order changes outside the frame upload path."""
        if (
            self._visible
            and not self._closed
            and self._api.user32.GetWindow(self._pet_hwnd, _GW_HWNDNEXT) != self._visual_hwnd
        ):
            self.sync_geometry(force_zorder=True)

    def hide(self) -> None:
        if not self._closed and self._visual_hwnd and self._visible:
            self._api.user32.ShowWindow(self._visual_hwnd, _SW_HIDE)
            self._visible = False

    def _ensure_swapchain(self, width: int, height: int) -> bool:
        """Create or resize swapchain to (width, height). Returns True if DComp commit is needed."""
        if self._swapchain.value:
            if self._sc_size == (width, height):
                return False
            _check_hr(
                _com_call(
                    self._swapchain, 13, ctypes.c_long,
                    (wintypes.UINT, wintypes.UINT, wintypes.UINT, wintypes.UINT, wintypes.UINT),
                    _SWAPCHAIN_BUFFER_COUNT, width, height, _DXGI_FORMAT_B8G8R8A8_UNORM, 0,
                ),
                "IDXGISwapChain::ResizeBuffers",
            )
            self._sc_size = (width, height)
            return True

        desc = _DXGI_SWAP_CHAIN_DESC1()
        desc.Width = width
        desc.Height = height
        desc.Format = _DXGI_FORMAT_B8G8R8A8_UNORM
        desc.Stereo = False
        desc.SampleDesc = _DXGI_SAMPLE_DESC(1, 0)
        desc.BufferUsage = _DXGI_USAGE_RENDER_TARGET_OUTPUT
        desc.BufferCount = _SWAPCHAIN_BUFFER_COUNT
        desc.Scaling = _DXGI_SCALING_STRETCH
        desc.SwapEffect = _DXGI_SWAP_EFFECT_FLIP_SEQUENTIAL
        desc.AlphaMode = _DXGI_ALPHA_MODE_PREMULTIPLIED
        desc.Flags = 0
        hr = int(_com_call(
            self._factory, 24, ctypes.c_long,
            (
                ctypes.c_void_p,
                ctypes.POINTER(_DXGI_SWAP_CHAIN_DESC1),
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            ),
            self._dev, ctypes.byref(desc), None, ctypes.byref(self._swapchain),
        ))
        self.creation_hresult = hr & 0xFFFFFFFF
        _check_hr(hr, "IDXGIFactory2::CreateSwapChainForComposition")
        _check_hr(
            _com_call(self._dcomp_visual, 15, ctypes.c_long, (ctypes.c_void_p,), self._swapchain),
            "IDCompositionVisual::SetContent",
        )
        self._sc_size = (width, height)
        return True

    def present(
        self,
        image: "QImage",
        *,
        mirrored: bool = False,
        target_size: tuple[int, int] | None = None,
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

        phys_w, phys_h = self.sync_geometry(visible=True)
        if target_size is not None:
            phys_w = max(1, int(target_size[0]))
            phys_h = max(1, int(target_size[1]))

        for attempt in range(2):
            try:
                needs_commit = self._ensure_swapchain(src_w, src_h)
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
                    needs_commit = True

                backbuf = ctypes.c_void_p()
                _check_hr(
                    _com_call(
                        self._swapchain, 9, ctypes.c_long,
                        (wintypes.UINT, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)),
                        0, ctypes.byref(_IID_ID3D11Texture2D), ctypes.byref(backbuf),
                    ),
                    "IDXGISwapChain::GetBuffer",
                )
                try:
                    bits = image.constBits()
                    pybuf = _Py_buffer()
                    if self._api.py_get_buffer(bits, ctypes.byref(pybuf), 0) != 0:
                        raise RuntimeError("PyObject_GetBuffer failed on QImage.constBits()")
                    try:
                        _com_call(
                            self._ctx, 48, None,
                            (
                                ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p,
                                ctypes.c_void_p, wintypes.UINT, wintypes.UINT,
                            ),
                            backbuf, 0, None, pybuf.buf, image.bytesPerLine(), 0,
                        )
                    finally:
                        self._api.py_release_buffer(ctypes.byref(pybuf))
                finally:
                    _com_release(backbuf)

                hr_present = int(
                    _com_call(self._swapchain, 8, ctypes.c_long, (wintypes.UINT, wintypes.UINT), 0, 0)
                )
                hr_u32 = hr_present & 0xFFFFFFFF
                if hr_present < 0:
                    if hr_u32 in (_DXGI_ERROR_DEVICE_REMOVED, _DXGI_ERROR_DEVICE_RESET) and attempt == 0:
                        _LOGGER.warning("DXGI device lost (%#010x); recreating DirectComposition resources", hr_u32)
                        self._release_device_resources()
                        self._create_device_resources()
                        continue
                    _check_hr(hr_present, "IDXGISwapChain::Present")
                if needs_commit:
                    _check_hr(_com_call(self._dcomp_dev, 3, ctypes.c_long, ()), "IDCompositionDevice::Commit")
                return True
            except Exception as error:
                if attempt == 0 and self._visual_hwnd:
                    _LOGGER.warning("DirectComposition present failed (%s); retrying once", error)
                    try:
                        self._release_device_resources()
                        self._create_device_resources()
                        continue
                    except Exception:
                        pass
                _LOGGER.warning("DirectComposition unavailable, falling back to CPU QPainter: %s", error)
                self.close()
                return False
        return False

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

"""Shared ctypes definitions for Windows video probing and decoding."""

from __future__ import annotations

import ctypes as C
from functools import lru_cache
from pathlib import Path
import sys
import uuid

HRESULT = C.c_int32
UINT = C.c_uint32
BOOL = C.c_int32
PTR = C.c_void_p
PPTR = C.POINTER(PTR)
DXGI_FORMAT_NV12 = 103
DXGI_FORMAT_P010 = 104


class GUID(C.Structure):
    _fields_ = [
        ("data1", UINT),
        ("data2", C.c_uint16),
        ("data3", C.c_uint16),
        ("data4", C.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, value: str) -> GUID:
        return cls.from_buffer_copy(uuid.UUID(value).bytes_le)


PGUID = C.POINTER(GUID)


def media_guid(fourcc: str) -> GUID:
    code = int.from_bytes(fourcc.encode("ascii"), "little")
    return GUID.from_str(f"{code:08x}-0000-0010-8000-00aa00389b71")


VIDEO_SUBTYPES = {
    name: media_guid(fourcc)
    for name, fourcc in (("av1", "AV01"), ("hevc", "HEVC"), ("h264", "H264"), ("vp9", "VP90"))
}


def dll_function(library, name, *argtypes, restype=HRESULT):
    function = getattr(library, name)
    function.argtypes = argtypes
    function.restype = restype
    return function


@lru_cache(maxsize=1)
def _d3d11_helpers():
    path = Path(__file__).resolve().parent / "_native_d3d11" / "dc_draw.dll"
    return C.CDLL(str(path)) if path.is_file() else None


def d3d11_function(name, *argtypes, restype=HRESULT):
    """An older or missing optional DLL can fall back per entry point."""
    try:
        library = _d3d11_helpers()
        if library is not None:
            return dll_function(library, name, *argtypes, restype=restype)
    except (OSError, AttributeError):
        pass
    return None


def load_library(name: str):
    if sys.platform != "win32":
        raise OSError("Windows video APIs are unavailable")
    return C.WinDLL(name)


@lru_cache(maxsize=256)
def _com_method(address, restype, argtypes):
    # Unbound code only. Never retain the COM object, vtable or device.
    return C.WINFUNCTYPE(restype, PTR, *argtypes)(address)


def com_call(ptr, index, restype, argtypes, *args):
    address = ptr.value if isinstance(ptr, PTR) else ptr
    if not address:
        raise ValueError("Null COM interface")
    # Read the current slot even if a retired device's address was reused.
    # Viewing the leading pointer also avoids creating ctypes.cast ownership cycles.
    table = PPTR.from_address(address)
    return _com_method(table[index], restype, argtypes)(ptr, *args)


def check_hr(result: int, operation: str) -> None:
    if result < 0:
        error = OSError(f"{operation} failed (HRESULT 0x{result & 0xFFFFFFFF:08X})")
        error.hresult = result & 0xFFFFFFFF
        raise error


def device_lost(error: BaseException) -> bool:
    """Follow MF wrappers back to the original DXGI removal/reset HRESULT."""
    while error is not None:
        if getattr(error, "hresult", None) in (0x887A0005, 0x887A0006, 0x887A0007, 0x887A0020):
            return True
        if str(error).lower() in ("device lost", "device removed", "device reset"):
            return True
        error = error.__cause__
    return False


def query_interface(ptr, iid: GUID, operation: str) -> PTR:
    output = PTR()
    check_hr(com_call(ptr, 0, HRESULT, (PGUID, PPTR), C.byref(iid), C.byref(output)), operation)
    if not output:
        raise OSError(f"{operation} returned a null interface")
    return output


def release(ptr: PTR) -> None:
    if ptr:
        address = ptr.value
        ptr.value = None
        com_call(PTR(address), 2, UINT, ())


def retain_device(device: int | PTR) -> PTR:
    """Take an independent COM reference to a borrowed D3D11 device."""
    ptr = PTR(device.value if isinstance(device, PTR) else device)
    if not ptr or sys.platform != "win32":
        raise ValueError("A live Windows D3D11 device is required")
    com_call(ptr, 1, UINT, ())
    return ptr


class MediaFoundation:
    """Balance MF startup and the current thread's COM initialization."""

    def __init__(self) -> None:
        self.platform = load_library("mfplat")
        self.ole32 = load_library("ole32")
        self._uninitialize = dll_function(self.ole32, "CoUninitialize", restype=None)
        self._shutdown = dll_function(self.platform, "MFShutdown")
        self._started = False
        initialize = dll_function(self.ole32, "CoInitializeEx", PTR, UINT)
        hr = initialize(None, 0)  # COINIT_MULTITHREADED
        if hr != -2147417850:  # RPC_E_CHANGED_MODE: COM already initialized as STA.
            check_hr(hr, "CoInitializeEx")
        self._owns_com = hr >= 0
        try:
            startup = dll_function(self.platform, "MFStartup", UINT, UINT)
            check_hr(startup(0x00020070, 1), "MFStartup")  # MF_VERSION, MFSTARTUP_NOSOCKET
            self._started = True
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        try:
            if self._started:
                self._started = False
                self._shutdown()
        finally:
            if self._owns_com:
                self._owns_com = False
                self._uninitialize()

    def __enter__(self) -> MediaFoundation:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

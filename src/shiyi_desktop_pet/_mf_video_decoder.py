"""Windows Media Foundation GPU frames and compact video-atlas hitmasks."""

from __future__ import annotations

from collections.abc import Iterable
import ctypes as C
from dataclasses import dataclass
from functools import lru_cache
import operator
from pathlib import Path
import struct
from threading import get_ident
import zlib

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
    d3d11_function,
    dll_function,
    load_library,
    media_guid,
    query_interface,
    release,
)

_ID3D10_MULTITHREAD = GUID.from_str("9b7e4e00-342c-4106-a19f-4f2704f689f0")
_ID3D11_TEXTURE2D = GUID.from_str("6f15aaf2-d208-4e89-9ab4-489535d34f9c")
_IMF_DXGI_BUFFER = GUID.from_str("e7174cfa-1c9e-48b1-8866-626226bfc258")
_D3D_MANAGER = GUID.from_str("ec822da2-e1e9-4b29-a0d8-563c719f5269")
_VIDEO_PROCESSING = GUID.from_str("fb394f3d-ccf1-42ee-bbb3-f9b845d5681d")
_ADVANCED_VIDEO_PROCESSING = GUID.from_str("0f81da2c-b537-4672-a8b2-a681b17307a3")
_DISABLE_DXVA = GUID.from_str("aa456cfd-3943-4a1e-a77d-1838c0ea2e35")
_LOW_LATENCY = GUID.from_str("9c27891a-ed7a-40e1-88e8-b22727a024ee")
_MAJOR_TYPE = GUID.from_str("48eba18e-f8c9-4687-bf11-0a74c9f96a8f")
_SUBTYPE = GUID.from_str("f7e34c9a-42e8-4714-b74b-cb29d72c35e5")
_FRAME_SIZE = GUID.from_str("1652c33d-d6b2-4012-b834-72030849a37d")
_VIDEO_TYPE = media_guid("vids")
_OUTPUT_SUBTYPES = {8: media_guid("NV12"), 10: media_guid("P010")}
_INPUT_SUBTYPES = {
    "av1": {bytes(VIDEO_SUBTYPES["av1"])},
    "hevc": {bytes(VIDEO_SUBTYPES["hevc"]), bytes(media_guid("HEVS"))},
    "h264": {bytes(VIDEO_SUBTYPES["h264"]),
             bytes(GUID.from_str("3f40f4f0-5622-4ff8-b6d8-a17a584bee5e"))},
}

_SCRUBBING_SERVICE = GUID.from_str("dd0ac3d8-40e3-4128-ac48-c0add067b714")
_IMF_SEEK_INFO = GUID.from_str("26afea53-d9ed-42b5-ab80-e64f9ee34779")
_MEDIA_SOURCE = 0xFFFFFFFF
_VT_I8 = 20
_ALL_STREAMS = 0xFFFFFFFE
_FIRST_VIDEO_STREAM = 0xFFFFFFFC
_READER_ERROR = 0x01
_END_OF_STREAM = 0x02
_NATIVE_TYPE_CHANGED = 0x10
_CURRENT_TYPE_CHANGED = 0x20


class _PropVariantValue(C.Union):
    _fields_ = [("signed_64", C.c_int64), ("_largest_member", PTR * 2)]


class _PropVariant(C.Structure):
    _fields_ = [("vt", C.c_uint16), ("reserved", C.c_uint16 * 3), ("value", _PropVariantValue)]


@lru_cache(maxsize=1)
def _variant_clear():
    return dll_function(load_library("ole32"), "PropVariantClear", C.POINTER(_PropVariant))


class _TextureDesc(C.Structure):
    _fields_ = [(name, UINT) for name in (
        "width", "height", "mip_levels", "array_size", "format", "sample_count",
        "sample_quality", "usage", "bind_flags", "cpu_access_flags", "misc_flags",
    )]


class HardwareVideoFallbackError(RuntimeError):
    """The GPU video path failed and playback should use the WebP fallback."""


class VideoAssetError(HardwareVideoFallbackError):
    """An individual source failed before or during playback."""


_native_plane = d3d11_function(
    "dc_sample_texture_v1", PTR, PPTR, C.POINTER(UINT), C.POINTER(_TextureDesc), C.POINTER(UINT),
)
_native_release = d3d11_function("dc_release_frame_v1", PTR, PTR, restype=None)
_PLANE_STEPS = (
    "IMFSample::GetBufferByIndex", "QueryInterface(IMFDXGIBuffer)",
    "IMFDXGIBuffer::GetResource", "IMFDXGIBuffer::GetSubresourceIndex",
)


def native_sample_texture_available() -> bool:
    return _native_plane is not None


def _sample_texture(sample: PTR, texture: PTR, subresource: UINT, desc: _TextureDesc) -> None:
    """Borrow the sample and give the caller one owned reference to the texture."""
    if _native_plane is not None:
        stage = UINT()
        hr = _native_plane(sample, C.byref(texture), C.byref(subresource), C.byref(desc), C.byref(stage))
        if hr < 0:
            try:
                check_hr(hr, _PLANE_STEPS[stage.value])
            except OSError as exc:
                if stage.value == 1:
                    raise HardwareVideoFallbackError("Video decoder returned a CPU buffer") from exc
                raise
        return

    buffer = PTR()
    dxgi_buffer = PTR()
    try:
        check_hr(com_call(sample, 40, HRESULT, (UINT, PPTR), 0, C.byref(buffer)), "IMFSample::GetBufferByIndex")
        try:
            dxgi_buffer = query_interface(buffer, _IMF_DXGI_BUFFER, "QueryInterface(IMFDXGIBuffer)")
        except OSError as exc:
            raise HardwareVideoFallbackError("Video decoder returned a CPU buffer") from exc
        check_hr(com_call(dxgi_buffer, 3, HRESULT, (PGUID, PPTR),
                          C.byref(_ID3D11_TEXTURE2D), C.byref(texture)), "IMFDXGIBuffer::GetResource")
        check_hr(com_call(dxgi_buffer, 4, HRESULT, (C.POINTER(UINT),), C.byref(subresource)),
                 "IMFDXGIBuffer::GetSubresourceIndex")
        com_call(texture, 10, None, (C.POINTER(_TextureDesc),), C.byref(desc))
    finally:
        release(dxgi_buffer)
        release(buffer)


class MFSharedDeviceManager:
    """Bind the presenter's shared D3D11 device to Media Foundation."""

    def __init__(self, d3d_device: int | PTR) -> None:
        self._owner_thread = get_ident()
        self._mf: MediaFoundation | None = None
        self.ptr = PTR()
        try:
            self.device = PTR(d3d_device.value if isinstance(d3d_device, PTR) else d3d_device)
            if not self.device:
                raise ValueError("A live D3D11 device is required")
            self._mf = MediaFoundation()
            multithread = query_interface(self.device, _ID3D10_MULTITHREAD, "QueryInterface(ID3D10Multithread)")
            try:
                # SetMultithreadProtected returns the old setting, not an HRESULT.
                com_call(multithread, 5, BOOL, (BOOL,), 1)
            finally:
                release(multithread)
            token = UINT()
            create = dll_function(self._mf.platform, "MFCreateDXGIDeviceManager", C.POINTER(UINT), PPTR)
            check_hr(create(C.byref(token), C.byref(self.ptr)), "MFCreateDXGIDeviceManager")
            check_hr(com_call(self.ptr, 7, HRESULT, (PTR, UINT), self.device, token.value),
                     "IMFDXGIDeviceManager::ResetDevice")
        except Exception as exc:
            self.close()
            raise HardwareVideoFallbackError(str(exc)) from exc

    @property
    def platform(self):
        if self._mf is None:
            raise HardwareVideoFallbackError("Media Foundation device manager is closed")
        return self._mf.platform

    def close(self) -> None:
        if self._mf is None:
            return
        if get_ident() != self._owner_thread:
            raise HardwareVideoFallbackError("Close the device manager on its opening thread")
        try:
            release(self.ptr)
        finally:
            self._mf.close()
            self._mf = None

    def __enter__(self) -> MFSharedDeviceManager:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


@dataclass(slots=True)
class DecodedGpuFrame:
    """Own the surface and sample so the decoder cannot recycle the frame."""

    texture: PTR
    subresource_index: int
    timestamp_100ns: int
    width: int
    height: int
    is_p010: bool
    sample: PTR

    def release(self) -> None:
        if not self.texture and not self.sample:
            return
        if _native_release is not None:
            # Transfer both references before ctypes releases the GIL.
            texture, sample = self.texture.value, self.sample.value
            self.texture.value = self.sample.value = None
            _native_release(texture, sample)
            return
        try:
            release(self.texture)
        finally:
            release(self.sample)

    def __enter__(self) -> DecodedGpuFrame:
        return self

    def __exit__(self, *_exc) -> None:
        self.release()

    def __del__(self) -> None:
        self.release()


class MFVideoAtlasReader:
    """Synchronous video-only source reader. Open, read, seek and close on one thread."""

    def __init__(
        self, path: str | Path, d3d_device: int | PTR, *, bit_depth: int = 8, codec: str | None = None,
        manager: MFSharedDeviceManager | None = None,
    ) -> None:
        self._owner_thread = get_ident()
        self._manager: MFSharedDeviceManager | None = None
        self._owns_manager = manager is None
        self._reader = PTR()
        self._seek_info_unavailable = False
        self._eof = False
        try:
            self.path = Path(path)
            self.codec = codec.lower() if codec is not None else None
            if self.codec is not None and self.codec not in _INPUT_SUBTYPES:
                raise ValueError(f"Unsupported atlas codec: {self.codec}")
            if bit_depth not in _OUTPUT_SUBTYPES:
                raise ValueError(f"Unsupported atlas bit depth: {bit_depth}")
            self.is_p010 = bit_depth == 10
            self._output_subtype = _OUTPUT_SUBTYPES[bit_depth]
            if manager is not None:
                if manager._owner_thread != self._owner_thread:
                    raise HardwareVideoFallbackError("Shared device manager belongs to another thread")
                self._manager = manager
            else:
                self._manager = MFSharedDeviceManager(d3d_device)
            self._open()
        except Exception as exc:
            self.close()
            if isinstance(exc, HardwareVideoFallbackError):
                raise
            raise HardwareVideoFallbackError(f"Could not open video atlas {path}: {exc}") from exc

    def _open(self) -> None:
        manager = self._manager
        if manager is None:
            raise HardwareVideoFallbackError("Media Foundation device manager is missing")
        create_attributes = dll_function(manager.platform, "MFCreateAttributes", PPTR, UINT)
        create_type = dll_function(manager.platform, "MFCreateMediaType", PPTR)
        create_reader = dll_function(
            load_library("mfreadwrite"), "MFCreateSourceReaderFromURL", C.c_wchar_p, PTR, PPTR,
        )
        attributes = PTR()
        media_type = PTR()
        try:
            check_hr(create_attributes(C.byref(attributes), 5), "MFCreateAttributes")
            check_hr(com_call(attributes, 27, HRESULT, (PGUID, PTR), C.byref(_D3D_MANAGER), manager.ptr),
                     "SetUnknown(MF_SOURCE_READER_D3D_MANAGER)")
            for guid, value in ((_VIDEO_PROCESSING, 0), (_ADVANCED_VIDEO_PROCESSING, 0),
                                (_DISABLE_DXVA, 0), (_LOW_LATENCY, 1)):
                check_hr(com_call(attributes, 21, HRESULT, (PGUID, UINT), C.byref(guid), value),
                         "SetUINT32(source reader attribute)")
            try:
                check_hr(create_reader(str(self.path.resolve()), attributes, C.byref(self._reader)),
                         "MFCreateSourceReaderFromURL")
                self._call(4, (UINT, BOOL), _ALL_STREAMS, 0, label="SetStreamSelection(all streams)")
                self._call(4, (UINT, BOOL), _FIRST_VIDEO_STREAM, 1, label="SetStreamSelection(video)")
                self._check_native_codec()
            except OSError as exc:
                raise VideoAssetError(str(exc)) from exc
            check_hr(create_type(C.byref(media_type)), "MFCreateMediaType")
            for key, value in ((_MAJOR_TYPE, _VIDEO_TYPE), (_SUBTYPE, self._output_subtype)):
                check_hr(com_call(media_type, 24, HRESULT, (PGUID, PGUID), C.byref(key), C.byref(value)),
                         "SetGUID(output media type)")
            self._call(7, (UINT, PTR, PTR), _FIRST_VIDEO_STREAM, None, media_type, label="SetCurrentMediaType")
            self._update_output_type()
        finally:
            release(media_type)
            release(attributes)

    def _call(self, slot, args, *values, label: str) -> None:
        check_hr(com_call(self._reader, slot, HRESULT, args, *values), f"IMFSourceReader::{label}")

    @staticmethod
    def _subtype(media_type: PTR) -> GUID:
        subtype = GUID()
        check_hr(com_call(media_type, 10, HRESULT, (PGUID, PGUID), C.byref(_SUBTYPE), C.byref(subtype)),
                 "GetGUID(MF_MT_SUBTYPE)")
        return subtype

    def _check_native_codec(self) -> None:
        media_type = PTR()
        try:
            self._call(5, (UINT, UINT, PPTR), _FIRST_VIDEO_STREAM, 0, C.byref(media_type),
                       label="GetNativeMediaType")
            subtype = bytes(self._subtype(media_type))
            actual_codec = next((name for name, types in _INPUT_SUBTYPES.items() if subtype in types), None)
            if actual_codec is None or (self.codec is not None and actual_codec != self.codec):
                raise VideoAssetError(
                    f"Video stream codec {actual_codec or 'unknown'} does not match {self.codec or 'an atlas codec'}"
                )
            if actual_codec == "h264" and self.is_p010:
                raise HardwareVideoFallbackError("H.264 atlas decoding supports 8-bit output")
            self.codec = actual_codec
        finally:
            release(media_type)

    def _update_output_type(self) -> None:
        media_type = PTR()
        try:
            self._call(6, (UINT, PPTR), _FIRST_VIDEO_STREAM, C.byref(media_type), label="GetCurrentMediaType")
            if bytes(self._subtype(media_type)) != bytes(self._output_subtype):
                raise HardwareVideoFallbackError("Negotiated video subtype does not match the atlas bit depth")
            dimensions = C.c_uint64()
            check_hr(com_call(media_type, 8, HRESULT, (PGUID, C.POINTER(C.c_uint64)),
                              C.byref(_FRAME_SIZE), C.byref(dimensions)), "GetUINT64(MF_MT_FRAME_SIZE)")
            self.width = dimensions.value >> 32
            self.height = dimensions.value & 0xFFFFFFFF
            if self.width == 0 or self.height == 0:
                raise VideoAssetError("Decoded video dimensions are empty")
        finally:
            release(media_type)

    def _require_open(self) -> None:
        if get_ident() != self._owner_thread:
            raise HardwareVideoFallbackError("Use the video atlas reader on its opening thread")
        if not self._reader:
            raise HardwareVideoFallbackError("Video atlas reader is closed")

    def read_next_frame(self) -> DecodedGpuFrame | None:
        self._require_open()
        while not self._eof:
            sample = PTR()
            try:
                flags = UINT()
                timestamp = C.c_int64()
                try:
                    self._call(9, (UINT, UINT, C.POINTER(UINT), C.POINTER(UINT), C.POINTER(C.c_int64), PPTR),
                               _FIRST_VIDEO_STREAM, 0, None, C.byref(flags), C.byref(timestamp), C.byref(sample),
                               label="ReadSample")
                except OSError as exc:
                    raise VideoAssetError(str(exc)) from exc
                if flags.value & _READER_ERROR:
                    raise VideoAssetError("Source reader reported a video stream error")
                if flags.value & _NATIVE_TYPE_CHANGED:
                    self._check_native_codec()
                if flags.value & _CURRENT_TYPE_CHANGED:
                    self._update_output_type()
                self._eof = bool(flags.value & _END_OF_STREAM)
                if sample:
                    check_hr(com_call(self._manager.device, 39, HRESULT, ()),
                             "ID3D11Device::GetDeviceRemovedReason")
                    frame = self._get_gpu_frame(sample, timestamp.value)
                    sample = PTR()  # The returned frame owns the sample.
                    return frame
            except OSError as exc:
                raise HardwareVideoFallbackError(str(exc)) from exc
            finally:
                release(sample)
        return None

    def _get_gpu_frame(self, sample: PTR, timestamp: int) -> DecodedGpuFrame:
        texture = PTR()
        subresource = UINT()
        desc = _TextureDesc()
        try:
            _sample_texture(sample, texture, subresource, desc)
            expected_format = DXGI_FORMAT_P010 if self.is_p010 else DXGI_FORMAT_NV12
            if (desc.format != expected_format or desc.width < self.width or desc.height < self.height
                    or subresource.value >= desc.array_size * desc.mip_levels):
                raise HardwareVideoFallbackError("Decoded GPU texture does not match the negotiated video layout")
            frame = DecodedGpuFrame(
                texture, subresource.value, timestamp, self.width, self.height, self.is_p010, sample,
            )
            texture = PTR()  # The returned frame owns the texture.
            return frame
        finally:
            release(texture)

    def keyframe_times(self, position_100ns: int) -> tuple[int, int] | None:
        """Return the surrounding sync timestamps if this media source supports IMFSeekInfo."""
        self._require_open()
        if self._seek_info_unavailable:
            return None
        info = PTR()
        try:
            self._call(11, (UINT, PGUID, PGUID, PPTR), _MEDIA_SOURCE, C.byref(_SCRUBBING_SERVICE),
                       C.byref(_IMF_SEEK_INFO), C.byref(info), label="GetServiceForStream(IMFSeekInfo)")
            if not info:
                self._seek_info_unavailable = True
                return None
            point = _PropVariant(vt=_VT_I8)
            point.value.signed_64 = position_100ns
            prev, following = _PropVariant(), _PropVariant()
            pointer = C.POINTER(_PropVariant)
            clear = _variant_clear()
            try:
                result = com_call(info, 3, HRESULT, (PGUID, pointer, pointer, pointer),
                                  C.byref(GUID()), C.byref(point), C.byref(prev), C.byref(following))
                if result == 0 and prev.vt == _VT_I8 and 0 <= prev.value.signed_64 <= position_100ns:
                    later = following.value.signed_64 if following.vt == _VT_I8 else -1
                    return prev.value.signed_64, later
                return None
            finally:
                clear(C.byref(prev))
                clear(C.byref(following))
        except (OSError, AttributeError):
            self._seek_info_unavailable = True
            return None
        finally:
            release(info)

    def seek_position(self, position_100ns: int) -> None:
        self._require_open()
        try:
            self._call(10, (UINT,), _FIRST_VIDEO_STREAM, label="Flush")
            position = _PropVariant(vt=_VT_I8)  # VT_I8 in 100 ns units.
            position.value.signed_64 = max(0, int(position_100ns))
            self._call(8, (PGUID, C.POINTER(_PropVariant)), C.byref(GUID()), C.byref(position),
                       label="SetCurrentPosition")
            self._eof = False
        except OSError as exc:
            raise VideoAssetError(str(exc)) from exc

    def seek_start(self) -> None:
        self.seek_position(0)

    def close(self) -> None:
        if self._manager is None:
            return
        if get_ident() != self._owner_thread:
            raise HardwareVideoFallbackError("Close the video atlas reader on its opening thread")
        try:
            release(self._reader)
        finally:
            if self._owns_manager:
                self._manager.close()
            self._manager = None

    def __enter__(self) -> MFVideoAtlasReader:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


_HITMASK_HEADER = struct.Struct("<4sHHHHI")
_HITMASK_MAGIC = b"DCHM"
_HITMASK_VERSION = 1
_HITMASK_MAX_BITMAP_BYTES = 128 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class CompactHitmask:
    """DCHM v1, with one row-major, MSB-first bit per downscaled pixel."""

    width: int
    height: int
    scale_div: int
    frame_count: int
    _bits: bytes

    @property
    def scale(self) -> int:
        return self.scale_div

    @classmethod
    def load(cls, path: str | Path | None) -> CompactHitmask:
        if path is not None:
            try:
                return cls.from_bytes(Path(path).read_bytes())
            except FileNotFoundError:
                pass
        return cls(0, 0, 0, 0, b"")

    @classmethod
    def from_bytes(cls, data: bytes) -> CompactHitmask:
        if len(data) < _HITMASK_HEADER.size:
            raise ValueError("DCHM header is truncated")
        magic, version, width, height, scale_div, count = _HITMASK_HEADER.unpack_from(data)
        if magic != _HITMASK_MAGIC or version != _HITMASK_VERSION:
            raise ValueError("Unsupported DCHM format")
        if not width or not height or not scale_div:
            raise ValueError("Invalid DCHM dimensions or scale")
        expected_size = ((width * height + 7) // 8) * count
        if expected_size > _HITMASK_MAX_BITMAP_BYTES:
            raise ValueError("DCHM bitmap exceeds the size limit")
        # A zlib length/distance pair can expand by at most 1032 times.
        payload = memoryview(data)[_HITMASK_HEADER.size:]
        if expected_size > len(payload) * 1032:
            raise ValueError("DCHM payload is shorter than the declared bitmap")
        inflater = zlib.decompressobj()
        try:
            bits = inflater.decompress(payload, expected_size + 1)
        except zlib.error as exc:
            raise ValueError("Invalid DCHM bitmap") from exc
        if len(bits) != expected_size or not inflater.eof or inflater.unused_data:
            raise ValueError("DCHM bitmap does not match the header")
        return cls(width, height, scale_div, count, bits)

    @classmethod
    def encode_frames(
        cls,
        frames: Iterable[bytes | Iterable[bool]],
        width: int,
        height: int,
        *,
        scale_div: int = 8,
    ) -> bytes:
        """Encode packed frame bytes or flat sequences of downscaled hit pixels."""
        if not (1 <= width <= 65535 and 1 <= height <= 65535 and 1 <= scale_div <= 65535):
            raise ValueError("DCHM dimensions and scale must fit uint16")
        pixels = width * height
        frame_size = (pixels + 7) // 8
        compressor = zlib.compressobj(level=9)
        chunks = []
        count = 0
        for frame in frames:
            count += 1
            if count * frame_size > _HITMASK_MAX_BITMAP_BYTES:
                raise ValueError("DCHM bitmap exceeds the size limit")
            if isinstance(frame, (bytes, bytearray, memoryview)):
                if len(frame) != frame_size:
                    raise ValueError("Packed DCHM frame has the wrong size")
                packed = frame
            else:
                packed = bytearray(frame_size)
                i = 0
                for hit in frame:
                    if i >= pixels:
                        raise ValueError("DCHM frame has too many pixels")
                    if hit:
                        packed[i // 8] |= 0x80 >> (i % 8)
                    i += 1
                if i != pixels:
                    raise ValueError("DCHM frame has too few pixels")
            chunks.append(compressor.compress(packed))
        chunks.append(compressor.flush())
        header = _HITMASK_HEADER.pack(_HITMASK_MAGIC, _HITMASK_VERSION, width, height, scale_div, count)
        return header + b"".join(chunks)

    def hit_test(self, frame_index: int, u: float, v: float, *, mirrored: bool = False) -> bool:
        """Test normalized coordinates in [0, 1) against the scaled hitmask."""
        try:
            index = operator.index(frame_index)
            if not (0 <= index < self.frame_count and 0 <= u < 1 and 0 <= v < 1):
                return False
            x = min(int(u * self.width), self.width - 1)
            y = min(int(v * self.height), self.height - 1)
        except (TypeError, ValueError, OverflowError):
            return False
        if mirrored:
            x = self.width - 1 - x
        pixels = self.width * self.height
        bit = y * self.width + x
        offset = index * ((pixels + 7) // 8) + bit // 8
        return 0 <= offset < len(self._bits) and bool(self._bits[offset] & (0x80 >> (bit % 8)))

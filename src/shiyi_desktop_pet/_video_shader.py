"""D3D11 shader pass for top-color, bottom-alpha NV12 and P010 frames."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from functools import lru_cache
from threading import Lock

from ._dcomp_presenter import _DXGI_SAMPLE_DESC, _check_hr, _com_call, _com_release
from ._video_native import BOOL, d3d11_function

_PTR = ctypes.c_void_p
_OUT_PTR = ctypes.POINTER(_PTR)
_UINT = wintypes.UINT
_FLOAT = ctypes.c_float

_DXGI_FORMAT_NV12 = 103
_DXGI_FORMAT_P010 = 104
_DXGI_FORMAT_R8_UNORM = 61
_DXGI_FORMAT_R8G8_UNORM = 49
_DXGI_FORMAT_R16_UNORM = 56
_DXGI_FORMAT_R16G16_UNORM = 35
_D3D11_BIND_CONSTANT_BUFFER = 0x4
_D3D11_BIND_SHADER_RESOURCE = 0x8
_D3D11_SRV_DIMENSION_TEXTURE2D = 4
_D3D11_FILTER_MIN_MAG_MIP_LINEAR = 0x15
_D3D11_TEXTURE_ADDRESS_CLAMP = 3
_D3D11_COMPARISON_NEVER = 1
_D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST = 4

_VS_SOURCE = b"""
struct Vertex {
    float4 position : SV_Position;
    float2 uv : TEXCOORD0;
};

Vertex main(uint id : SV_VertexID) {
    Vertex vertex;
    vertex.uv = float2((id << 1) & 2, id & 2);
    vertex.position = float4(vertex.uv * float2(2, -2) + float2(-1, 1), 0, 1);
    return vertex;
}
"""

_PS_SOURCE = b"""
Texture2D<float> luma : register(t0);
Texture2D<float2> chroma : register(t1);
SamplerState linear_clamp : register(s0);

cbuffer Params : register(b0) {
    float uv_scale_x;
    float uv_scale_y;
    float alpha_offset_y;
    float mirror;
    float limited_range;
    float alpha_floor;
    float opacity;
    float is_p010;
};

float4 main(float4 position : SV_Position, float2 uv : TEXCOORD0) : SV_Target {
    float u = mirror > 0.5 ? 1 - uv.x : uv.x;
    float2 span = float2(uv_scale_x, uv_scale_y);
    float2 coord = float2(u, uv.y) * span;

    // Keep bilinear taps inside the picture, away from row padding and the alpha plane.
    uint w, h;
    luma.GetDimensions(w, h);
    float2 texel = 1.0 / float2(w, h);
    float2 y_edge = min(0.5 * texel, 0.5 * span);
    float2 c_edge = min(texel, 0.5 * span);
    float2 y_coord = clamp(coord, y_edge, span - y_edge);
    float2 c_coord = clamp(coord, c_edge, span - c_edge);

    float y = luma.Sample(linear_clamp, y_coord);
    float2 c = chroma.Sample(linear_clamp, c_coord);
    float a = luma.Sample(linear_clamp, y_coord + float2(0, alpha_offset_y));

    // P010 stores each 10-bit code in the upper bits of a 16-bit UNORM.
    // Convert both input formats to 8-bit code units before applying the range.
    float to_code = is_p010 > 0.5 ? 65535.0 / 256.0 : 255.0;
    float y_min = limited_range > 0.5 ? 16.0 : 0.0;
    float y_span = limited_range > 0.5 ? 219.0 : (is_p010 > 0.5 ? 255.75 : 255.0);
    float c_span = limited_range > 0.5 ? 224.0 : y_span;
    y = (y * to_code - y_min) / y_span;
    c = (c * to_code - 128.0) / c_span;
    a = saturate((a * to_code - y_min) / y_span);
    if (alpha_floor > 0.0) {
        a *= smoothstep(alpha_floor, min(2.0 * alpha_floor, 1.0), a);
    }

    float3 rgb = saturate(float3(y + 1.5748 * c.y,
                                y - 0.187324 * c.x - 0.468124 * c.y,
                                y + 1.8556 * c.x));
    return float4(min(rgb, a), a) * opacity;
}
"""


class _TextureDesc(ctypes.Structure):
    _fields_ = [
        ("width", _UINT),
        ("height", _UINT),
        ("mip_levels", _UINT),
        ("array_size", _UINT),
        ("format", _UINT),
        ("sample", _DXGI_SAMPLE_DESC),
        ("usage", _UINT),
        ("bind_flags", _UINT),
        ("cpu_access_flags", _UINT),
        ("misc_flags", _UINT),
    ]


class _ShaderResourceViewDesc(ctypes.Structure):
    _fields_ = [
        ("format", _UINT),
        ("dimension", _UINT),
        ("most_detailed_mip", _UINT),
        ("mip_levels", _UINT),
        ("union_padding", _UINT * 2),
    ]


class _BufferDesc(ctypes.Structure):
    _fields_ = [
        ("byte_width", _UINT),
        ("usage", _UINT),
        ("bind_flags", _UINT),
        ("cpu_access_flags", _UINT),
        ("misc_flags", _UINT),
        ("structure_byte_stride", _UINT),
    ]


class _SamplerDesc(ctypes.Structure):
    _fields_ = [
        ("filter", _UINT),
        ("address_u", _UINT),
        ("address_v", _UINT),
        ("address_w", _UINT),
        ("mip_lod_bias", _FLOAT),
        ("max_anisotropy", _UINT),
        ("comparison_func", _UINT),
        ("border_color", _FLOAT * 4),
        ("min_lod", _FLOAT),
        ("max_lod", _FLOAT),
    ]


class _Viewport(ctypes.Structure):
    _fields_ = [
        ("top_left_x", _FLOAT),
        ("top_left_y", _FLOAT),
        ("width", _FLOAT),
        ("height", _FLOAT),
        ("min_depth", _FLOAT),
        ("max_depth", _FLOAT),
    ]


class _ShaderParams(ctypes.Structure):
    _fields_ = [
        ("uv_scale_x", _FLOAT),
        ("uv_scale_y", _FLOAT),
        ("alpha_offset_y", _FLOAT),
        ("mirror", _FLOAT),
        ("limited_range", _FLOAT),
        ("alpha_floor", _FLOAT),
        ("opacity", _FLOAT),
        ("is_p010", _FLOAT),
    ]


_native_draw = d3d11_function(
    "dc_draw_video_v1", _PTR, _PTR, _UINT, _PTR, _PTR, _PTR, ctypes.POINTER(_ShaderParams),
    _PTR, _PTR, _PTR, _PTR, _PTR, _UINT, _UINT, restype=None,
)
_native_guarded_draw = d3d11_function(
    "dc_guarded_draw_video_v1", _PTR, _PTR, _PTR, _UINT, _PTR, _PTR, _PTR, ctypes.POINTER(_ShaderParams),
    _PTR, _PTR, _PTR, _PTR, _PTR, _UINT, _UINT, restype=None,
)
_native_desc = d3d11_function(
    "dc_texture_desc_v1", _PTR, _PTR, ctypes.POINTER(_TextureDesc), restype=BOOL,
)
_compile_lock = Lock()


def native_draw_available() -> bool:
    return _native_draw is not None


@lru_cache(maxsize=8)
def _shader_bytecode(source: bytes, target: bytes, flags: int) -> bytes:
    compile_shader = ctypes.WinDLL("d3dcompiler_47").D3DCompile
    compile_shader.argtypes = [
        ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, _PTR, _PTR,
        ctypes.c_char_p, ctypes.c_char_p, _UINT, _UINT, _OUT_PTR, _OUT_PTR,
    ]
    compile_shader.restype = ctypes.c_long
    blob, errors = _PTR(), _PTR()
    try:
        hr = compile_shader(source, len(source), None, None, None, b"main", target,
                            flags, 0, ctypes.byref(blob), ctypes.byref(errors))
        label = f"D3DCompile({target.decode()})"
        if hr < 0 and errors.value:
            address = _com_call(errors, 3, _PTR, ())
            length = _com_call(errors, 4, ctypes.c_size_t, ())
            diagnostic = ctypes.string_at(address, length).decode(errors="replace").rstrip("\0\r\n")
            label += f": {diagnostic}"
        _check_hr(hr, label)
        return ctypes.string_at(_com_call(blob, 3, _PTR, ()), _com_call(blob, 4, ctypes.c_size_t, ()))
    finally:
        _com_release(errors)
        _com_release(blob)


def video_shader_bytecode() -> tuple[bytes, bytes]:
    """Compile only device-independent code. Device objects stay on the presenter thread."""
    with _compile_lock:
        return (
            _shader_bytecode(_VS_SOURCE, b"vs_5_0", 0),
            _shader_bytecode(_PS_SOURCE, b"ps_5_0", 0),
        )


class _VideoShader:
    def __init__(self, device: _PTR, context: _PTR) -> None:
        self._device = device
        self._context = context
        self._vs = _PTR()
        self._ps = _PTR()
        self._sampler = _PTR()
        self._params = _PTR()
        self._texture = _PTR()
        self._luma = _PTR()
        self._chroma = _PTR()
        self._rtv = _PTR()
        self._backbuffer_address: int | None = None
        self._texture_key: tuple[int, int, int] | None = None
        try:
            self._create_shaders()
            sampler = _SamplerDesc(
                _D3D11_FILTER_MIN_MAG_MIP_LINEAR,
                _D3D11_TEXTURE_ADDRESS_CLAMP,
                _D3D11_TEXTURE_ADDRESS_CLAMP,
                _D3D11_TEXTURE_ADDRESS_CLAMP,
                0.0, 1, _D3D11_COMPARISON_NEVER,
            )
            _check_hr(
                _com_call(device, 23, ctypes.c_long, (ctypes.POINTER(_SamplerDesc), _OUT_PTR),
                          ctypes.byref(sampler), ctypes.byref(self._sampler)),
                "ID3D11Device::CreateSamplerState",
            )
            params = _BufferDesc(ctypes.sizeof(_ShaderParams), 0, _D3D11_BIND_CONSTANT_BUFFER)
            _check_hr(
                _com_call(device, 3, ctypes.c_long, (ctypes.POINTER(_BufferDesc), _PTR, _OUT_PTR),
                          ctypes.byref(params), None, ctypes.byref(self._params)),
                "ID3D11Device::CreateBuffer",
            )
        except Exception:
            self.close()
            raise

    def _create_shaders(self) -> None:
        vertex, pixel = video_shader_bytecode()
        for code, target, slot, shader in (
            (vertex, b"vs_5_0", 12, self._vs),
            (pixel, b"ps_5_0", 15, self._ps),
        ):
            _check_hr(
                _com_call(self._device, slot, ctypes.c_long, (_PTR, ctypes.c_size_t, _PTR, _OUT_PTR),
                          code, len(code), None, ctypes.byref(shader)),
                f"CreateShader({target.decode()})",
            )

    def _ensure_texture(self, width: int, height: int, is_p010: bool) -> None:
        pixel_format = _DXGI_FORMAT_P010 if is_p010 else _DXGI_FORMAT_NV12
        key = width, height, pixel_format
        if self._texture_key == key:
            return
        self._release_texture()
        desc = _TextureDesc(width, height, 1, 1, pixel_format, _DXGI_SAMPLE_DESC(1, 0),
                            0, _D3D11_BIND_SHADER_RESOURCE)
        try:
            _check_hr(
                _com_call(self._device, 5, ctypes.c_long, (ctypes.POINTER(_TextureDesc), _PTR, _OUT_PTR),
                          ctypes.byref(desc), None, ctypes.byref(self._texture)),
                "ID3D11Device::CreateTexture2D(video)",
            )
            plane_formats = (
                (_DXGI_FORMAT_R16_UNORM, _DXGI_FORMAT_R16G16_UNORM)
                if is_p010 else (_DXGI_FORMAT_R8_UNORM, _DXGI_FORMAT_R8G8_UNORM)
            )
            for view, plane_format in zip((self._luma, self._chroma), plane_formats, strict=True):
                view_desc = _ShaderResourceViewDesc(plane_format, _D3D11_SRV_DIMENSION_TEXTURE2D, 0, 1)
                _check_hr(
                    _com_call(self._device, 7, ctypes.c_long,
                              (_PTR, ctypes.POINTER(_ShaderResourceViewDesc), _OUT_PTR),
                              self._texture, ctypes.byref(view_desc), ctypes.byref(view)),
                    "ID3D11Device::CreateShaderResourceView(video plane)",
                )
            self._texture_key = key
        except Exception:
            self._release_texture()
            raise

    def render(
        self,
        source: _PTR,
        subresource: int,
        backbuffer: _PTR,
        content_size: tuple[int, int],
        output_size: tuple[int, int],
        *,
        is_p010: bool,
        full_range: bool,
        mirror: bool,
        alpha_floor: float,
        opacity: float,
        guard: _PTR | None = None,
    ) -> None:
        desc = _TextureDesc()
        if _native_desc is not None:
            matches = _native_desc(source, self._device, ctypes.byref(desc))
        else:
            source_device = _PTR()
            try:
                _com_call(source, 3, None, (_OUT_PTR,), ctypes.byref(source_device))
                matches = source_device.value == self._device.value
            finally:
                _com_release(source_device)
            if matches:
                _com_call(source, 10, None, (ctypes.POINTER(_TextureDesc),), ctypes.byref(desc))
        if not matches:
            raise ValueError("Video texture belongs to a different D3D11 device")
        expected_format = _DXGI_FORMAT_P010 if is_p010 else _DXGI_FORMAT_NV12
        if desc.format != expected_format or desc.sample.Count != 1 or desc.mip_levels != 1:
            raise ValueError("Video texture format does not match the NV12/P010 frame")
        if not 0 <= subresource < desc.array_size:
            raise ValueError("Video texture subresource is out of range")
        content_w, content_h = content_size
        if not (0 < content_w <= desc.width and 0 < 2 * content_h <= desc.height):
            raise ValueError("Stacked video content exceeds the video texture")
        self._ensure_texture(desc.width, desc.height, is_p010)
        params = _ShaderParams(
            content_w / desc.width, content_h / desc.height, content_h / desc.height,
            float(mirror), float(not full_range), alpha_floor, opacity, float(is_p010),
        )
        target = self._render_target(backbuffer)
        # Device resources above are private to this shader. The two video
        # renderers share only the immediate context during the draw below.
        if guard and _native_guarded_draw is not None:
            _native_guarded_draw(
                guard, self._context, source, subresource, target, self._texture, self._params, ctypes.byref(params),
                self._vs, self._ps, self._sampler, self._luma, self._chroma, *output_size,
            )
            return
        if guard:
            _com_call(guard, 3, None, ())  # ID3D10Multithread::Enter
        try:
            self._draw(source, subresource, target, params, output_size)
        finally:
            if guard:
                _com_call(guard, 4, None, ())  # ID3D10Multithread::Leave

    def _render_target(self, backbuffer: _PTR) -> _PTR:
        if self._backbuffer_address != backbuffer.value:
            self.release_target()
            _check_hr(
                _com_call(self._device, 9, ctypes.c_long, (_PTR, _PTR, _OUT_PTR),
                          backbuffer, None, ctypes.byref(self._rtv)),
                "ID3D11Device::CreateRenderTargetView",
            )
            self._backbuffer_address = backbuffer.value
        return self._rtv

    def release_target(self) -> None:
        _com_release(self._rtv)
        self._backbuffer_address = None

    def _draw(
        self, source: _PTR, subresource: int, rtv: _PTR,
        params: _ShaderParams, output_size: tuple[int, int],
    ) -> None:
        ctx = self._context
        if _native_draw is not None:
            # Keep validation, D3D locking, ownership and the shader identical.
            # Only the sequence of void calls below crosses the ABI in one batch.
            _native_draw(
                ctx, source, subresource, rtv, self._texture, self._params, ctypes.byref(params),
                self._vs, self._ps, self._sampler, self._luma, self._chroma, *output_size,
            )
            return
        # Copy just the decoded slice in VRAM into a texture that permits plane SRVs.
        _com_call(ctx, 46, None, (_PTR, _UINT, _UINT, _UINT, _UINT, _PTR, _UINT, _PTR),
                  self._texture, 0, 0, 0, 0, source, subresource, None)
        _com_call(ctx, 48, None, (_PTR, _UINT, _PTR, _PTR, _UINT, _UINT),
                  self._params, 0, None, ctypes.byref(params), 0, 0)
        viewport = _Viewport(0, 0, *output_size, 0, 1)
        _com_call(ctx, 44, None, (_UINT, ctypes.POINTER(_Viewport)), 1, ctypes.byref(viewport))
        _com_call(ctx, 17, None, (_PTR,), None)
        _com_call(ctx, 24, None, (_UINT,), _D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST)

        slots = (_UINT, _UINT, _OUT_PTR)
        shader_args = (_PTR, _PTR, _UINT)
        rtv_args = (_UINT, _OUT_PTR, _PTR)
        try:
            _com_call(ctx, 33, None, rtv_args, 1, ctypes.byref(rtv), None)
            _com_call(ctx, 35, None, (_PTR, _PTR, _UINT), None, None, 0xFFFFFFFF)
            _com_call(ctx, 11, None, shader_args, self._vs, None, 0)
            _com_call(ctx, 9, None, shader_args, self._ps, None, 0)
            _com_call(ctx, 8, None, slots, 0, 2, (_PTR * 2)(self._luma.value, self._chroma.value))
            _com_call(ctx, 10, None, slots, 0, 1, ctypes.byref(self._sampler))
            _com_call(ctx, 16, None, slots, 0, 1, ctypes.byref(self._params))
            _com_call(ctx, 13, None, (_UINT, _UINT), 3, 0)
        finally:
            # Drop pipeline references before a swapchain resize or another slice copy.
            _com_call(ctx, 33, None, rtv_args, 0, None, None)
            _com_call(ctx, 8, None, slots, 0, 2, (_PTR * 2)())
            empty_slot = _PTR()
            _com_call(ctx, 10, None, slots, 0, 1, ctypes.byref(empty_slot))
            _com_call(ctx, 16, None, slots, 0, 1, ctypes.byref(empty_slot))
            _com_call(ctx, 9, None, shader_args, None, None, 0)
            _com_call(ctx, 11, None, shader_args, None, None, 0)

    def _release_texture(self) -> None:
        _com_release(self._chroma)
        _com_release(self._luma)
        _com_release(self._texture)
        self._texture_key = None

    def close(self) -> None:
        self.release_target()
        self._release_texture()
        for resource in (self._params, self._sampler, self._ps, self._vs):
            _com_release(resource)

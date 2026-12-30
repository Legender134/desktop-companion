/* Batch the existing D3D11 draw commands. The caller holds ID3D10Multithread,
 * validates the surface, and retains ownership of every pointer for this call. */
#define WIN32_LEAN_AND_MEAN
#define COBJMACROS
#include <initguid.h>
#include <d3d10.h>
#include <d3d11.h>
#include <dcompanimation.h>
#include <mfobjects.h>
#include <string.h>
#include <math.h>
#if defined(_M_X64) || defined(__SSE2__)
#include <emmintrin.h>
#endif

__declspec(dllexport) void dc_draw_video_v1(
    ID3D11DeviceContext *ctx, ID3D11Texture2D *source, UINT slice,
    ID3D11RenderTargetView *target, ID3D11Texture2D *texture,
    ID3D11Buffer *buffer, const float *params, ID3D11VertexShader *vs,
    ID3D11PixelShader *ps, ID3D11SamplerState *sampler,
    ID3D11ShaderResourceView *y, ID3D11ShaderResourceView *uv,
    UINT width, UINT height)
{
    const D3D11_VIEWPORT viewport = {0, 0, (float)width, (float)height, 0, 1};
    ID3D11ShaderResourceView *views[2] = {y, uv};
    ID3D11DeviceContext_CopySubresourceRegion(ctx, (ID3D11Resource *)texture, 0,
                                             0, 0, 0, (ID3D11Resource *)source, slice, NULL);
    ID3D11DeviceContext_UpdateSubresource(ctx, (ID3D11Resource *)buffer, 0, NULL, params, 0, 0);
    ID3D11DeviceContext_RSSetViewports(ctx, 1, &viewport);
    ID3D11DeviceContext_IASetInputLayout(ctx, NULL);
    ID3D11DeviceContext_IASetPrimitiveTopology(ctx, D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
    ID3D11DeviceContext_OMSetRenderTargets(ctx, 1, &target, NULL);
    ID3D11DeviceContext_OMSetBlendState(ctx, NULL, NULL, 0xffffffffu);
    ID3D11DeviceContext_VSSetShader(ctx, vs, NULL, 0);
    ID3D11DeviceContext_PSSetShader(ctx, ps, NULL, 0);
    ID3D11DeviceContext_PSSetShaderResources(ctx, 0, 2, views);
    ID3D11DeviceContext_PSSetSamplers(ctx, 0, 1, &sampler);
    ID3D11DeviceContext_PSSetConstantBuffers(ctx, 0, 1, &buffer);
    ID3D11DeviceContext_Draw(ctx, 3, 0);

    /* No lingering references to the swap chain or decoded texture. */
    views[0] = views[1] = NULL;
    sampler = NULL;
    buffer = NULL;
    ID3D11DeviceContext_OMSetRenderTargets(ctx, 0, NULL, NULL);
    ID3D11DeviceContext_PSSetShaderResources(ctx, 0, 2, views);
    ID3D11DeviceContext_PSSetSamplers(ctx, 0, 1, &sampler);
    ID3D11DeviceContext_PSSetConstantBuffers(ctx, 0, 1, &buffer);
    ID3D11DeviceContext_PSSetShader(ctx, NULL, NULL, 0);
    ID3D11DeviceContext_VSSetShader(ctx, NULL, NULL, 0);
}

/* Retain no interfaces. The Python caller owns the device guard until return.
 * Keep the immediate context locked only while submitting draw commands, so
 * neither caller has to reacquire Python's GIL while holding this lock. */
__declspec(dllexport) void dc_guarded_draw_video_v1(
    ID3D10Multithread *guard, ID3D11DeviceContext *ctx,
    ID3D11Texture2D *source, UINT slice,
    ID3D11RenderTargetView *target, ID3D11Texture2D *texture,
    ID3D11Buffer *buffer, const float *params, ID3D11VertexShader *vs,
    ID3D11PixelShader *ps, ID3D11SamplerState *sampler,
    ID3D11ShaderResourceView *y, ID3D11ShaderResourceView *uv,
    UINT width, UINT height)
{
    ID3D10Multithread_Enter(guard);
    dc_draw_video_v1(ctx, source, slice, target, texture, buffer, params,
                     vs, ps, sampler, y, uv, width, height);
    ID3D10Multithread_Leave(guard);
}

/* Extract a retained GPU plane from a borrowed Media Foundation sample.
 * The caller checks the returned layout before handing off the texture. */
__declspec(dllexport) HRESULT dc_sample_texture_v1(
    IMFSample *sample, ID3D11Texture2D **out, UINT *slice,
    D3D11_TEXTURE2D_DESC *desc, UINT *stage)
{
    if (!sample || !out || !slice || !desc || !stage)
        return E_POINTER;
    IMFMediaBuffer *buffer = NULL;
    IMFDXGIBuffer *dxgi = NULL;
    ID3D11Texture2D *texture = NULL;
    *out = NULL;
    *stage = 0;
    HRESULT hr = IMFSample_GetBufferByIndex(sample, 0, &buffer);
    if (FAILED(hr) || !buffer) goto finish;
    *stage = 1;
    hr = IMFMediaBuffer_QueryInterface(buffer, &IID_IMFDXGIBuffer, (void **)&dxgi);
    if (FAILED(hr) || !dxgi) goto finish;
    *stage = 2;
    hr = IMFDXGIBuffer_GetResource(dxgi, &IID_ID3D11Texture2D, (void **)&texture);
    if (FAILED(hr) || !texture) goto finish;
    *stage = 3;
    hr = IMFDXGIBuffer_GetSubresourceIndex(dxgi, slice);
    if (FAILED(hr)) goto finish;
    ID3D11Texture2D_GetDesc(texture, desc);
    *out = texture;
    texture = NULL;
finish:
    if (texture) ID3D11Texture2D_Release(texture);
    if (dxgi) IMFDXGIBuffer_Release(dxgi);
    if (buffer) IMFMediaBuffer_Release(buffer);
    return SUCCEEDED(hr) && !*out ? E_POINTER : hr;
}

/* Consume each owned reference once, preserving the order of the COM path. */
__declspec(dllexport) void dc_release_frame_v1(ID3D11Texture2D *texture, IMFSample *sample) {
    if (texture) ID3D11Texture2D_Release(texture);
    if (sample) IMFSample_Release(sample);
}

/* Query a borrowed texture inside the caller's D3D lock. GetDevice owns
 * one temporary reference even when the texture belongs to another device. */
__declspec(dllexport) BOOL dc_texture_desc_v1(
    ID3D11Texture2D *texture, ID3D11Device *device, D3D11_TEXTURE2D_DESC *desc)
{
    if (!texture || !device || !desc) return FALSE;
    ID3D11Device *owner = NULL;
    ID3D11Texture2D_GetDevice(texture, &owner);
    if (!owner) return FALSE;
    BOOL matches = owner == device;
    ID3D11Device_Release(owner);
    if (!matches) return FALSE;
    ID3D11Texture2D_GetDesc(texture, desc);
    return TRUE;
}

/* Submit the constant segments in one call. The animation is still private
 * to the caller, so a partial track can be discarded before any visual changes. */
static HRESULT dc_track(
    IDCompositionAnimation *animation, const LONGLONG *begin, double period,
    UINT count, const double *times, const float *offsets, BOOL loop, double lead, UINT cycles)
{
    if (!animation || !times || !offsets) return E_POINTER;
    const double span = period * cycles;
    const double end = lead + span;
    if (!cycles || cycles > 5u || !count || count > (lead > 0 ? 1024u : 512u)
        || cycles * count > 1024u || !(period > 0) || !(lead >= 0)
        || !isfinite(end) || times[0] != 0) return E_INVALIDARG;
    HRESULT hr;
    if (begin) {
        LARGE_INTEGER start;
        start.QuadPart = *begin;
        hr = IDCompositionAnimation_SetAbsoluteBeginTime(animation, start);
        if (FAILED(hr)) return hr;
    }
    for (UINT pass = 0; pass < cycles; ++pass) {
        for (UINT i = 0; i < count; ++i) {
            if (!(times[i] < lead + period) || (i && !(times[i] > times[i - 1]))) return E_INVALIDARG;
            if (i && offsets[i] == offsets[i - 1]) continue;
            hr = IDCompositionAnimation_AddCubic(animation, pass * period + times[i], -offsets[i], 0, 0, 0);
            if (FAILED(hr)) return hr;
        }
    }
    if (loop) return IDCompositionAnimation_AddRepeat(animation, end, span);
    return IDCompositionAnimation_End(animation, period, -offsets[count - 1]);
}

__declspec(dllexport) HRESULT dc_idle_track_v1(
    IDCompositionAnimation *animation, LONGLONG begin, double period,
    UINT count, const double *times, const float *offsets)
{
    return dc_track(animation, &begin, period, count, times, offsets, TRUE, 0.0, 1);
}

/* Repeat a few authored cycles as a group to limit repeat-period quantization.
 * All cycles address the same atlas. No pixels or per-frame buffers are copied. */
__declspec(dllexport) HRESULT dc_repeat_track_v1(
    IDCompositionAnimation *animation, LONGLONG begin, double period,
    UINT count, const double *times, const float *offsets, UINT cycles)
{
    return dc_track(animation, &begin, period, count, times, offsets, TRUE, 0.0, cycles);
}

/* Play a rate change once, then repeat just the steady authored cycle. */
__declspec(dllexport) HRESULT dc_rate_track_v1(
    IDCompositionAnimation *animation, LONGLONG begin, double period,
    UINT count, const double *times, const float *offsets, double lead)
{
    if (!(lead > 0)) return E_INVALIDARG;
    return dc_track(animation, &begin, period, count, times, offsets, TRUE, lead, 1);
}

__declspec(dllexport) HRESULT dc_clip_track_v1(
    IDCompositionAnimation *animation, LONGLONG begin, double period,
    UINT count, const double *times, const float *offsets)
{
    return dc_track(animation, &begin, period, count, times, offsets, FALSE, 0.0, 1);
}

/* Confirmed clicks start on the next composition pass, with no absolute offset. */
__declspec(dllexport) HRESULT dc_opening_track_v1(
    IDCompositionAnimation *animation, double period,
    UINT count, const double *times, const float *offsets)
{
    return dc_track(animation, NULL, period, count, times, offsets, FALSE, 0.0, 1);
}

#if defined(_M_X64) || defined(__SSE2__)
static unsigned four_transparent(const BYTE *pixels)
{
    __m128i bgra = _mm_loadu_si128((const __m128i *)pixels);
    __m128i alpha = _mm_srli_epi32(bgra, 24);
    return (unsigned)_mm_movemask_ps(_mm_castsi128_ps(_mm_cmpeq_epi32(alpha, _mm_setzero_si128())));
}
#endif

/* The Qt input path treats even alpha=1 as a hit. Pack only that channel
 * into Format_MonoLSB. Neither source nor destination requires alignment. */
__declspec(dllexport) HRESULT dc_idle_alpha_v1(
    const BYTE *source, UINT source_pitch, BYTE *bits, UINT pitch,
    UINT width, UINT height)
{
    if (!source || !bits) return E_POINTER;
    if (!width || !height || width > 16384 || height > 16384 ||
        source_pitch < width * 4 || pitch < (width + 7) / 8) return E_INVALIDARG;
    for (UINT y = 0; y < height; ++y) {
        const BYTE *row = source + (size_t)y * source_pitch;
        BYTE *out = bits + (size_t)y * pitch;
        UINT x = 0;
#if defined(_M_X64) || defined(__SSE2__)
        for (; x + 8 <= width; x += 8) {
            const BYTE *p = row + x * 4;
            out[x / 8] = (BYTE)~(four_transparent(p) | (four_transparent(p + 16) << 4));
        }
#endif
        for (; x < width; x += 8) {
            BYTE value = 0;
            for (UINT i = 0; i < 8 && x + i < width; ++i)
                value |= (BYTE)((row[(x + i) * 4 + 3] != 0) << i);
            out[x / 8] = value;
        }
    }
    return S_OK;
}

/* Copy the BGRA strip in display order. The input can be shared by both
 * directions. Padding is not part of the image on either side. */
__declspec(dllexport) HRESULT dc_mirror_bgra_v1(
    const BYTE *source, UINT source_pitch, BYTE *target, UINT target_pitch,
    UINT width, UINT height) {
    if (!source || !target || source == target || !width || !height ||
        width > source_pitch / 4 || width > target_pitch / 4)
        return E_INVALIDARG;
    for (UINT y = 0; y < height; ++y) {
        const BYTE *row = source + (size_t)y * source_pitch;
        BYTE *out = target + (size_t)y * target_pitch;
        UINT x = 0;
#if defined(_M_X64) || defined(__SSE2__)
        for (; x + 4 <= width; x += 4) {
            __m128i p = _mm_loadu_si128((const __m128i *)(row + (width - x - 4) * 4));
            _mm_storeu_si128((__m128i *)(out + x * 4), _mm_shuffle_epi32(p, 0x1b));
        }
#endif
        for (; x < width; ++x)
            memcpy(out + x * 4, row + (width - x - 1) * 4, 4);
    }
    return S_OK;
}

/* The MinGW C declaration of IDCompositionSurface omits the inherited
 * IUnknown slots. Use the COM vtable prefix up to EndDraw in both SDKs. */
typedef struct DcSurface DcSurface;
typedef struct {
    IUnknownVtbl unknown;
    HRESULT (STDMETHODCALLTYPE *BeginDraw)(DcSurface *, const RECT *, REFIID, void **, POINT *);
    HRESULT (STDMETHODCALLTYPE *EndDraw)(DcSurface *);
} DcSurfaceVtbl;
struct DcSurface { const DcSurfaceVtbl *lpVtbl; };

/* The caller holds the atlas draw lock and owns the source texture. Keep
 * BeginDraw, the tile copy and EndDraw in one call without reacquiring the
 * Python GIL while the compositor is waiting for its tile. */
__declspec(dllexport) HRESULT dc_copy_cell_v1(
    ID3D11DeviceContext *ctx, ID3D11Texture2D *source, DcSurface *target, const RECT *rect)
{
    IDXGISurface *surface = NULL;
    ID3D11Texture2D *texture = NULL;
    POINT offset = {0, 0};
    HRESULT hr, end;
    if (!ctx || !source || !target || !rect) return E_POINTER;
    if (rect->left < 0 || rect->top < 0 || rect->right > 65536 || rect->bottom > 65536 ||
        rect->right <= rect->left || rect->bottom <= rect->top ||
        rect->right - rect->left > 16384 || rect->bottom - rect->top > 16384)
        return E_INVALIDARG;

    hr = target->lpVtbl->BeginDraw(target, rect, &IID_IDXGISurface, (void **)&surface, &offset);
    if (FAILED(hr)) return hr;
    if (!surface) {
        hr = E_POINTER;
    } else if (offset.x < 0 || offset.y < 0 ||
               offset.x > 16384 - (rect->right - rect->left) ||
               offset.y > 16384 - (rect->bottom - rect->top)) {
        hr = E_INVALIDARG;
    } else {
        hr = IDXGISurface_QueryInterface(surface, &IID_ID3D11Texture2D, (void **)&texture);
        if (SUCCEEDED(hr)) {
            if (texture) {
                ID3D11DeviceContext_CopySubresourceRegion(ctx, (ID3D11Resource *)texture, 0,
                    (UINT)offset.x, (UINT)offset.y, 0, (ID3D11Resource *)source, 0, NULL);
                ID3D11Texture2D_Release(texture);
            } else {
                hr = E_POINTER;
            }
        }
    }
    if (surface) IDXGISurface_Release(surface);
    end = target->lpVtbl->EndDraw(target);
    return FAILED(hr) ? hr : end;
}

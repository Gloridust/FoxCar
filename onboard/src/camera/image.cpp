#include "camera/image.hpp"

#include <algorithm>
#include <cstring>

#define STB_IMAGE_WRITE_IMPLEMENTATION
#define STBI_WRITE_NO_STDIO
#if defined(__GNUC__)
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wmissing-field-initializers"
#pragma GCC diagnostic ignored "-Wsign-compare"
#pragma GCC diagnostic ignored "-Wunused-function"
#endif
#include "stb_image_write.h"
#if defined(__GNUC__)
#pragma GCC diagnostic pop
#endif

namespace fc {

namespace {

inline uint8_t clamp8(int v) { return static_cast<uint8_t>(v < 0 ? 0 : (v > 255 ? 255 : v)); }

// JFIF 全范围 BT.601，定点系数 *1024
inline void yuv_to_rgb(int y, int u, int v, uint8_t* out) {
    int d = u - 128, e = v - 128;
    out[0] = clamp8(y + ((1436 * e + 512) >> 10));
    out[1] = clamp8(y - ((352 * d + 731 * e + 512) >> 10));
    out[2] = clamp8(y + ((1815 * d + 512) >> 10));
}

void stb_write_cb(void* ctx, void* data, int size) {
    auto* out = static_cast<std::vector<uint8_t>*>(ctx);
    const uint8_t* p = static_cast<const uint8_t*>(data);
    out->insert(out->end(), p, p + size);
}

}  // namespace

void Nv12Image::alloc(int width, int height) {
    w = width;
    h = height;
    data.assign(static_cast<size_t>(w) * h * 3 / 2, 0);
}

Nv12View Nv12Image::view() const {
    Nv12View v;
    v.y = data.data();
    v.uv = data.data() + static_cast<size_t>(w) * h;
    v.w = w;
    v.h = h;
    v.y_stride = w;
    v.uv_stride = w;
    return v;
}

Nv12View nv12_crop(const Nv12View& in, int x0, int y0, int w, int h) {
    x0 &= ~1;
    y0 &= ~1;
    Nv12View v = in;
    v.y = in.y + static_cast<size_t>(y0) * in.y_stride + x0;
    v.uv = in.uv + static_cast<size_t>(y0 / 2) * in.uv_stride + x0;
    v.w = std::min(w, in.w - x0) & ~1;
    v.h = std::min(h, in.h - y0) & ~1;
    return v;
}

void nv12_to_rgb(const Nv12View& in, uint8_t* rgb) {
    for (int y = 0; y < in.h; y++) {
        const uint8_t* yr = in.y + static_cast<size_t>(y) * in.y_stride;
        const uint8_t* uvr = in.uv + static_cast<size_t>(y / 2) * in.uv_stride;
        uint8_t* o = rgb + static_cast<size_t>(y) * in.w * 3;
        for (int x = 0; x < in.w; x++) {
            int cx = x & ~1;
            yuv_to_rgb(yr[x], uvr[cx], uvr[cx + 1], o + x * 3);
        }
    }
}

void nv12_to_rgb_half(const Nv12View& in, uint8_t* rgb, int out_row_bytes) {
    int ow = in.w / 2, oh = in.h / 2;
    for (int y = 0; y < oh; y++) {
        const uint8_t* y0 = in.y + static_cast<size_t>(2 * y) * in.y_stride;
        const uint8_t* y1 = y0 + in.y_stride;
        const uint8_t* uvr = in.uv + static_cast<size_t>(y) * in.uv_stride;
        uint8_t* o = rgb + static_cast<size_t>(y) * out_row_bytes;
        for (int x = 0; x < ow; x++) {
            int lum = (y0[2 * x] + y0[2 * x + 1] + y1[2 * x] + y1[2 * x + 1] + 2) >> 2;
            yuv_to_rgb(lum, uvr[2 * x], uvr[2 * x + 1], o + x * 3);
        }
    }
}

void rgb_to_nv12(const uint8_t* rgb, int w, int h, Nv12Image* out) {
    out->alloc(w, h);
    uint8_t* yp = out->data.data();
    uint8_t* uvp = yp + static_cast<size_t>(w) * h;
    for (int y = 0; y < h; y++) {
        for (int x = 0; x < w; x++) {
            const uint8_t* p = rgb + (static_cast<size_t>(y) * w + x) * 3;
            yp[static_cast<size_t>(y) * w + x] = clamp8((306 * p[0] + 601 * p[1] + 117 * p[2] + 512) >> 10);
        }
    }
    for (int y = 0; y < h; y += 2) {
        for (int x = 0; x < w; x += 2) {
            int r = 0, g = 0, b = 0;
            for (int dy = 0; dy < 2; dy++)
                for (int dx = 0; dx < 2; dx++) {
                    const uint8_t* p = rgb + (static_cast<size_t>(y + dy) * w + x + dx) * 3;
                    r += p[0];
                    g += p[1];
                    b += p[2];
                }
            r /= 4;
            g /= 4;
            b /= 4;
            uint8_t* uv = uvp + static_cast<size_t>(y / 2) * w + x;
            uv[0] = clamp8(128 + ((-173 * r - 339 * g + 512 * b + 512) >> 10));
            uv[1] = clamp8(128 + ((512 * r - 429 * g - 83 * b + 512) >> 10));
        }
    }
}

bool jpeg_encode_rgb(const uint8_t* rgb, int w, int h, int quality, std::vector<uint8_t>* out) {
    out->clear();
    out->reserve(static_cast<size_t>(w) * h / 4);
    return stbi_write_jpg_to_func(stb_write_cb, out, w, h, 3, rgb, quality) != 0;
}

bool jpeg_encode_nv12(const Nv12View& in, int quality, std::vector<uint8_t>* out) {
    std::vector<uint8_t> rgb(static_cast<size_t>(in.w) * in.h * 3);
    nv12_to_rgb(in, rgb.data());
    return jpeg_encode_rgb(rgb.data(), in.w, in.h, quality, out);
}

}  // namespace fc

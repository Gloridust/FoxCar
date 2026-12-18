// 图像格式与转换。摄像头输出 NV12；YUV↔RGB 统一用 JFIF 全范围 BT.601 公式，
// 与 PC 端用 PIL 解码 JPEG 的结果一致（训练与推理的预处理必须相同）。
#pragma once

#include <cstdint>
#include <vector>

namespace fc {

struct Nv12View {
    const uint8_t* y = nullptr;
    const uint8_t* uv = nullptr;
    int w = 0, h = 0, y_stride = 0, uv_stride = 0;
    bool valid() const { return y && uv && w > 0 && h > 0; }
};

struct Nv12Image {
    int w = 0, h = 0;
    std::vector<uint8_t> data;
    void alloc(int width, int height);
    Nv12View view() const;
};

// 裁剪（x0、y0、w、h 必须是偶数）
Nv12View nv12_crop(const Nv12View& in, int x0, int y0, int w, int h);
// 整图转 RGB（w*h*3）
void nv12_to_rgb(const Nv12View& in, uint8_t* rgb);
// 宽高各缩小一半转 RGB：亮度 2x2 平均，色度直接取（NV12 的色度本来就是半分辨率）
void nv12_to_rgb_half(const Nv12View& in, uint8_t* rgb, int out_row_bytes);
void rgb_to_nv12(const uint8_t* rgb, int w, int h, Nv12Image* out);
// 软件 JPEG 编码（stb_image_write），板端只作为硬件编码器不可用时的后备
bool jpeg_encode_rgb(const uint8_t* rgb, int w, int h, int quality, std::vector<uint8_t>* out);
bool jpeg_encode_nv12(const Nv12View& in, int quality, std::vector<uint8_t>* out);

}  // namespace fc

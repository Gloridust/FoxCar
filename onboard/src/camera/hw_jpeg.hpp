// 板端硬件 JPEG（RKMPI VENC，MJPEG 固定质量）。只有板端构建有实现。
#pragma once

#include <cstdint>
#include <memory>
#include <string>
#include <vector>

#include "camera/image.hpp"

namespace fc {

class HwJpeg {
public:
    virtual ~HwJpeg() = default;
    // 输入尺寸必须等于创建时的尺寸；线程安全
    virtual bool encode(const Nv12View& frame, std::vector<uint8_t>* out) = 0;
};

// 用 RKMPI 前要初始化一次（摄像头启动时会做；单独测编码器时自己调）
bool rkmpi_sys_init(std::string* err);
void rkmpi_sys_exit();
// 失败返回 nullptr 并说明原因；必须在 rkmpi_sys_exit 之前销毁
std::unique_ptr<HwJpeg> make_hw_jpeg(int venc_chn, int width, int height, int quality, std::string* err);

}  // namespace fc

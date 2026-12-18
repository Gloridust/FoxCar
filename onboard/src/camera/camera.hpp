// 摄像头接口。两路输出：
//   on_stream  网页看的 MJPEG 帧（全视场 16:9，默认 640x360、15fps）
//   on_frame   录制和推理用的 NV12 帧（从传感器中心裁成 5:3，默认 320x192、20fps）
// 板端用 RKMPI：VI 通道 0 绑定硬件 JPEG 编码器做视频流，通道 1 取帧做推理和录制。
#pragma once

#include <cstdint>
#include <functional>
#include <memory>
#include <string>
#include <vector>

#include "camera/image.hpp"
#include "nlohmann/json.hpp"

namespace fc {

class Config;
class SimWorld;

using JpegPtr = std::shared_ptr<const std::vector<uint8_t>>;

class Camera {
public:
    struct Sinks {
        std::function<void(const JpegPtr& jpeg, int64_t t_ns)> on_stream;
        std::function<void(const Nv12View& frame, int64_t t_ns, uint64_t seq)> on_frame;
    };
    virtual ~Camera() = default;
    virtual bool start(const Sinks& sinks, std::string* err) = 0;
    virtual void stop() = 0;
    // 把 on_frame 给出的帧编码成 JPEG；只能在 on_frame 回调所在的线程里调用
    virtual bool encode_jpeg(const Nv12View& frame, int quality, std::vector<uint8_t>* out) = 0;
    virtual double frame_fps() const = 0;
    // 写进录制 meta.json 的 camera 字段
    virtual nlohmann::json meta() const = 0;
    virtual std::string describe() const = 0;
};

std::unique_ptr<Camera> make_sim_camera(const Config& cfg, std::shared_ptr<SimWorld> world);
// PC 构建返回 nullptr
std::unique_ptr<Camera> make_rkmpi_camera(const Config& cfg);

// 帧率统计（滑动窗口）
class RateMeter {
public:
    void tick(int64_t now_ns);
    double rate(int64_t now_ns) const;

private:
    int64_t times_[32] = {0};
    int n_ = 0, head_ = 0;
};

}  // namespace fc

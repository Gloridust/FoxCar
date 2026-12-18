// 驾驶模型接口。板端实现用 RKNN（NPU），仿真里用一个按真值轨迹行驶的“示范司机”。
// 模型输入输出约定见 docs/data-format.md。
#pragma once

#include <memory>
#include <string>

#include "camera/image.hpp"
#include "car/types.hpp"
#include "nlohmann/json.hpp"

namespace fc {

class Config;

struct PilotInput {
    Nv12View frame;                    // 录制分辨率的图像（默认 320x192）
    float aux[4] = {0, 0, 0, 0};       // v/v_max, w/w_max, 上一帧 steer, 上一帧 throttle
    int64_t t_ns = 0;
};

class Pilot {
public:
    virtual ~Pilot() = default;
    virtual bool load(const std::string& model_path, std::string* err) = 0;
    virtual bool loaded() const = 0;
    virtual bool run(const PilotInput& in, NnOutput* out) = 0;
    virtual nlohmann::json info() const = 0;
};

// 板端构建返回 RKNN 实现；PC 构建返回一个总是加载失败的占位实现
std::unique_ptr<Pilot> make_rknn_pilot(const Config& cfg);

}  // namespace fc

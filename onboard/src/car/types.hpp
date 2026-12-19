// 全局共用的基础类型。坐标与符号约定见 docs/architecture.md：
// x 向前、y 向左、z 向上；steer 正值左转，throttle 正值前进；角速度逆时针为正。
#pragma once

#include <cmath>
#include <cstdint>
#include <limits>
#include <string>

namespace fc {

enum class Mode { Manual = 0, Auto, AutoSteer, Agent };
enum class Source { None = 0, Gamepad, Web, NN, Agent };

const char* mode_name(Mode m);
bool parse_mode(const std::string& s, Mode* out);
const char* source_name(Source s);

// 手柄或网页的原始轴值，统一成设备习惯：lx/rx 向右为正，ly/ry 向上为正，扳机 0..1。
struct RawAxes {
    float lx = 0, ly = 0, rx = 0, ry = 0, lt = 0, rt = 0;
    bool valid = false;
};

struct Pose2D {
    double x = 0, y = 0, theta = 0;
};

// 驾驶模型某一帧的输出
struct NnOutput {
    bool valid = false;
    float steer = 0, throttle = 0, blocked = 0;  // blocked 是 0..1 的概率
    // 受阻输出是否可用：说明文件 blocked_trained=false（训练时缺「受阻」或「不受阻」标签）时为 false，
    // 技能和受阻禁止前进都不用它。录制和遥测仍然照记原始值
    bool blocked_valid = true;
    float ms = 0;                                // 单次推理耗时
    int64_t t_ns = 0;                            // 对应图像的时间戳
};

// 模型想停车时油门输出不会精确为 0（回归到均值、量化误差，常见 0.04~0.09），经过电机死区补偿会变成
// 缓慢前蹭。绝对值小于 deadband 的当作 0。auto 模式和 follow_model 技能共用。
inline float nn_throttle_deadband(float throttle, double deadband) {
    return std::fabs(throttle) < deadband ? 0.0f : throttle;
}

constexpr double kNaN = std::numeric_limits<double>::quiet_NaN();

inline double wrap_angle(double a) {
    while (a > M_PI) a -= 2 * M_PI;
    while (a < -M_PI) a += 2 * M_PI;
    return a;
}

}  // namespace fc

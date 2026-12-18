// 仿真：一个 6m x 6m 的房间，中间有半径 1.5m 的环形车道（白色边线、深色路面）。
// 车是带一阶惯性的差速模型，编码器、电池、摄像头画面都由它生成，
// 用来在 PC 上联调网页、录制、模式切换、技能和接管逻辑。
#pragma once

#include <cstdint>
#include <memory>
#include <mutex>

#include "car/types.hpp"
#include "hal/hal.hpp"

namespace fc {

class Config;
class Pilot;

class SimWorld {
public:
    explicit SimWorld(const Config& cfg);
    void step(double duty_l, double duty_r, bool enable, double dt);
    Pose2D pose() const;
    void wheel_counts(int64_t* l, int64_t* r) const;
    double battery_v() const;
    void reset_pose(const Pose2D& p);

    // 渲染车载摄像头视角。focal_px 为焦距（像素），主点在图像中心
    void render(uint8_t* rgb, int w, int h, double focal_px, const Pose2D& pose) const;

    static constexpr double kRingRadius = 1.5;
    static constexpr double kLaneHalfWidth = 0.2;
    static constexpr double kWall = 3.0;
    static constexpr double kWallHeight = 0.5;
    static constexpr double kCamHeight = 0.10;
    static constexpr double kCamForward = 0.06;
    static constexpr double kCamPitchDeg = 15.0;

private:
    mutable std::mutex mu_;
    Pose2D pose_;
    double v_l_ = 0, v_r_ = 0;
    double dist_l_ = 0, dist_r_ = 0;  // 轮子累计行程（米）
    double energy_ = 0;
    double wheel_diameter_, track_, noload_, cpr_;
};

std::unique_ptr<VehicleHal> make_sim_hal(std::shared_ptr<SimWorld> world);
// 示范司机：用真值位姿沿环形车道逆时针行驶，用于在仿真里测试 auto 模式
std::unique_ptr<Pilot> make_sim_pilot(std::shared_ptr<SimWorld> world, const Config& cfg);

}  // namespace fc

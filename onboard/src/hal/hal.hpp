// 车辆硬件抽象：电机、编码器、电池。板端实现是 TB6612 + GPIO 编码器 + SARADC，
// 仿真实现是一个带惯性的差速车模型。
#pragma once

#include <cstdint>
#include <memory>
#include <string>

#include "car/types.hpp"

namespace fc {

class Config;

class VehicleHal {
public:
    virtual ~VehicleHal() = default;
    virtual bool init(std::string* err) = 0;
    // 带符号占空比 -1..1；enable=false 时驱动芯片待机（电机断开）
    virtual void set_motors(double duty_l, double duty_r, bool enable) = 0;
    // 编码器累计计数（已按安装方向取正：前进为正）。没有编码器返回 false
    virtual bool read_encoders(int64_t* left, int64_t* right) = 0;
    // 电池电压（伏）。没有检测电路返回 false
    virtual bool read_battery(double* volts) = 0;
    // 仿真用：推进物理模型
    virtual void tick(int64_t now_ns, double dt) {}
    // 致命信号处理函数里调用，只能做 async-signal-safe 的操作（write/ioctl）
    virtual void emergency_stop() = 0;
    virtual std::string describe() const = 0;
    virtual bool has_motors() const = 0;
    virtual bool has_encoders() const = 0;
    virtual bool has_battery() const = 0;
    virtual bool is_sim() const { return false; }
};

std::unique_ptr<VehicleHal> make_board_hal(const Config& cfg);

}  // namespace fc

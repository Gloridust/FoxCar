// 板端硬件部件：TB6612 电机驱动、GPIO 编码器、ADC 电池检测。
#pragma once

#include <atomic>
#include <cstdint>
#include <string>
#include <thread>

#include "hal/linux_io.hpp"

namespace fc {

class Config;

// TB6612FNG：每路电机 PWM + IN1/IN2 方向，STBY 总使能。
// 占空比为 0 时 IN1=IN2=1（短路制动），待机时全部拉低。
class Tb6612 {
public:
    bool init(const Config& cfg, std::string* err);
    void set(double duty_l, double duty_r, bool enable);
    void emergency_stop();  // async-signal-safe
    void shutdown();
    // 守护进程被强杀（kill -9、OOM）后由启动脚本调用（foxcar --safe-stop）：
    // sysfs PWM 的状态在进程死后仍然保留，必须显式清零
    static void force_off(const Config& cfg);
    std::string describe() const { return desc_; }

private:
    void set_side(PwmOut& pwm, GpioOut& in1, GpioOut& in2, double duty);
    PwmOut pwm_l_, pwm_r_;
    GpioOut ain1_, ain2_, bin1_, bin2_, stby_;
    bool inv_l_ = false, inv_r_ = false;
    std::string desc_;
};

// 编码器：A 相双边沿中断计数，在边沿时读 B 相判断方向（每转计数 = 线数 x 2 x 减速比）。
// 用 GPIO 字符设备的事件接口，内核给每个边沿打时间戳并排队，不会像 sysfs poll 那样漏计。
class GpioEncoders {
public:
    ~GpioEncoders() { stop(); }
    bool init(const Config& cfg, std::string* err);
    void stop();
    void read(int64_t* left, int64_t* right) const {
        *left = count_l_.load();
        *right = count_r_.load();
    }
    uint64_t lost_events() const { return errors_.load(); }

private:
    void loop();
    GpioEdge a_l_, a_r_;
    GpioIn b_l_, b_r_;
    bool inv_l_ = false, inv_r_ = false;
    std::atomic<int64_t> count_l_{0}, count_r_{0};
    std::atomic<uint64_t> errors_{0};
    std::atomic<bool> running_{false};
    std::thread thread_;
};

// 电池：分压后接 SARADC，电压 = raw * scale(mV) / 1000 * 分压比。
// ADC 引脚悬空时读数会乱跳，所以要连续 2 秒读数都合理（每节 2.8~4.4V、ADC 没饱和）才认为接了电池，
// 连续 2 秒不合理才撤销；之间的读数照常上报（电池真的快没电时低电保护还要起作用）。
class AdcBattery {
public:
    bool init(const Config& cfg, std::string* err);
    bool read(double* volts);  // 只在控制线程调用，约 10Hz
    bool valid() const { return valid_.load(); }

private:
    std::string raw_path_;
    double scale_mv_ = 1.7578125;
    double divider_ = 1.0;
    double v_min_ = 8.4, v_max_ = 13.2;
    double filtered_ = 0;
    int streak_ = 0;
    bool last_plausible_ = false, warned_ = false;
    std::atomic<bool> valid_{false};
};

}  // namespace fc

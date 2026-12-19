// 控制核心：指令仲裁（急停 > 看门狗 > 人工接管 > 手柄优先于网页 > 安全限制 > 限幅斜坡）、
// 里程计、轮速闭环。规则见 docs/protocol.md「仲裁与安全」。
// 所有公开方法线程安全；update() 由控制线程按固定频率调用。
#pragma once

#include <cstdint>
#include <functional>
#include <mutex>
#include <string>

#include "car/types.hpp"

namespace fc {

class Config;

struct ControlParams {
    double v_max = 0.5, w_max = 3.0, accel_max = 1.5, alpha_max = 12.0;
    double pwm_max = 0.8, pwm_deadband = 0.08;
    double watchdog_s = 0.3, deadzone = 0.15, takeover_release_s = 1.0;
    double nn_deadband = 0.1;                                            // 模型油门死区
    double blocked_stop = 0, blocked_release = 0.5, blocked_timeout_s = 5;  // auto 下的受阻禁止前进
    double speed_kp = 0.6, speed_ki = 2.0;
    bool closed_loop = true;
    double stall_pwm = 0.35, stall_speed = 0.03, stall_time_s = 0.6;
    double battery_low_v = 10.2, battery_cutoff_v = 9.6;
    double wheel_diameter = 0.065, track = 0.163, noload = 2.1, counts_per_rev = 211.2;
    static ControlParams from_config(const Config& cfg);
};

struct Odometry {
    bool measured = false;  // true 来自编码器；false 由指令估算（开环）
    double v_l = 0, v_r = 0, v = 0, w = 0;
    int64_t enc_l = 0, enc_r = 0;
    Pose2D pose;
    double distance = 0;       // 累计行程，后退为负
    double heading_total = 0;  // 累计转角，不回绕
};

struct ControlState {
    int64_t t_ns = 0;
    Mode mode = Mode::Manual;
    bool estop = false;
    Source src = Source::None;
    bool takeover = false;
    float steer = 0, throttle = 0;  // 仲裁结果，也是训练标签
    double cmd_v = 0, cmd_w = 0;    // 斜坡限幅后的目标速度
    double pwm_l = 0, pwm_r = 0;
    bool enabled = false;
    Odometry odom;
    RawAxes raw;  // 当前人工来源的原始轴值
    NnOutput nn;
    double battery_v = kNaN;
    bool battery_low = false, battery_cut = false;
    bool stall = false;
    bool watchdog = false;
    bool gamepad_connected = false;
    bool blocked_gate = false;    // auto 下因模型判断受阻而禁止前进
    double blocked_gate_s = 0;    // 已经持续多久（人工接管期间重新计时）
};

class Controller {
public:
    using EventFn = std::function<void(const std::string& level, const std::string& code, const std::string& msg)>;
    struct Output {
        double pwm_l = 0, pwm_r = 0;
        bool enable = false;
    };

    explicit Controller(const Config& cfg);
    void set_event_handler(EventFn fn);
    void reload_params();

    void set_mode(Mode m);
    void set_estop(bool on);
    void human_input(Source src, float steer, float throttle, const RawAxes& raw, int64_t t_ns);
    void set_gamepad_connected(bool connected);
    void nn_input(const NnOutput& nn, int64_t now_ns);
    void agent_input(bool active, float steer, float throttle, int64_t t_ns);

    Output update(int64_t now_ns, bool enc_ok, int64_t enc_l, int64_t enc_r, bool batt_ok, double battery_v);

    ControlState state() const;
    Mode mode() const;
    Odometry odometry() const;
    ControlParams params() const;

private:
    struct Cmd {
        float steer = 0, throttle = 0;
        RawAxes raw;
        int64_t t = 0;
        bool has = false;
    };
    struct Human {
        Source src = Source::None;
        Cmd cmd;
        bool fresh = false;
    };
    Human pick_human(int64_t now) const;
    void emit(const std::string& level, const std::string& code, const std::string& msg);
    void update_odometry(int64_t now, double dt, bool enc_ok, int64_t enc_l, int64_t enc_r);
    void update_battery(int64_t now, double dt, bool ok, double v);

    mutable std::mutex mu_;
    const Config& cfg_;
    ControlParams p_;
    EventFn on_event_;

    Mode mode_ = Mode::Manual;
    bool estop_ = false;
    Cmd gamepad_, web_, agent_;
    bool agent_active_ = false;
    bool gamepad_connected_ = false;
    NnOutput nn_;
    int64_t nn_recv_t_ = 0;

    bool takeover_ = false;
    int64_t takeover_last_active_ = 0;
    bool gate_ = false;
    int64_t gate_since_ = 0;
    bool gate_untrained_warned_ = false;  // 这次进入 auto 后是否已经提示过「受阻输出没训练过」
    bool watchdog_ = false;
    bool was_moving_ = false;

    double cmd_v_ = 0, cmd_w_ = 0;
    double integ_l_ = 0, integ_r_ = 0;

    Odometry odom_;
    bool odom_init_ = false;
    int64_t prev_enc_l_ = 0, prev_enc_r_ = 0;
    static const int kVelWindow = 6;
    int64_t win_t_[kVelWindow] = {0}, win_l_[kVelWindow] = {0}, win_r_[kVelWindow] = {0};
    int win_n_ = 0, win_head_ = 0;

    double batt_filt_ = kNaN;
    bool batt_low_ = false, batt_cut_ = false;
    double batt_below_s_ = 0;

    double stall_t_l_ = 0, stall_t_r_ = 0;
    bool stall_ = false;
    double stall_quiet_s_ = 0;

    int64_t last_update_ = 0;
    ControlState state_;
};

}  // namespace fc

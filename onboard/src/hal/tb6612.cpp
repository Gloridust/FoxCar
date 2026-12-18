#include <unistd.h>

#include <cmath>

#include "common/config.hpp"
#include "common/log.hpp"
#include "hal/board_parts.hpp"

namespace fc {

bool Tb6612::init(const Config& cfg, std::string* err) {
    int64_t period = cfg.get_int("pwm_period_ns");
    if (period <= 0) period = 50000;
    inv_l_ = cfg.get_bool("invert_left");
    inv_r_ = cfg.get_bool("invert_right");
    // 先把 STBY 拉低，保证初始化过程中电机不会动
    if (!stby_.open(gpio_parse(cfg.get("gpio_stby")), 0, "foxcar-stby", err)) return false;
    if (!ain1_.open(gpio_parse(cfg.get("gpio_ain1")), 0, "foxcar-ain1", err)) return false;
    if (!ain2_.open(gpio_parse(cfg.get("gpio_ain2")), 0, "foxcar-ain2", err)) return false;
    if (!bin1_.open(gpio_parse(cfg.get("gpio_bin1")), 0, "foxcar-bin1", err)) return false;
    if (!bin2_.open(gpio_parse(cfg.get("gpio_bin2")), 0, "foxcar-bin2", err)) return false;
    if (!pwm_l_.open(cfg.get("pwm_left_chip"), cfg.get_int("pwm_left_channel"), period, err)) return false;
    if (!pwm_r_.open(cfg.get("pwm_right_chip"), cfg.get_int("pwm_right_channel"), period, err)) return false;
    desc_ = "tb6612(" + pwm_l_.path() + ", " + pwm_r_.path() + ", " + std::to_string(1e9 / period / 1000.0) + "kHz)";
    return true;
}

void Tb6612::set_side(PwmOut& pwm, GpioOut& in1, GpioOut& in2, double duty) {
    if (std::fabs(duty) < 1e-4) {
        pwm.set_duty(0);
        in1.set(1);
        in2.set(1);
        return;
    }
    // 方向脚与 PWM 分别写入；20kHz 下换向瞬间的一个周期毛刺可以忽略
    bool fwd = duty > 0;
    in1.set(fwd ? 1 : 0);
    in2.set(fwd ? 0 : 1);
    pwm.set_duty(std::fabs(duty));
}

void Tb6612::set(double duty_l, double duty_r, bool enable) {
    if (!enable) {
        pwm_l_.set_duty(0);
        pwm_r_.set_duty(0);
        stby_.set(0);
        return;
    }
    if (inv_l_) duty_l = -duty_l;
    if (inv_r_) duty_r = -duty_r;
    set_side(pwm_l_, ain1_, ain2_, duty_l);
    set_side(pwm_r_, bin1_, bin2_, duty_r);
    stby_.set(1);
}

void Tb6612::emergency_stop() {
    // 只用 write/ioctl，可以在信号处理函数里调用
    if (pwm_l_.duty_fd() >= 0) (void)!pwrite(pwm_l_.duty_fd(), "0", 1, 0);
    if (pwm_r_.duty_fd() >= 0) (void)!pwrite(pwm_r_.duty_fd(), "0", 1, 0);
    stby_.set(0);
}

void Tb6612::force_off(const Config& cfg) {
    std::string e;
    GpioOut stby;
    if (stby.open(gpio_parse(cfg.get("gpio_stby")), 0, "foxcar-safe-stop", &e))
        stby.set(0);
    else
        LOGW("STBY：%s", e.c_str());
    int64_t period = cfg.get_int("pwm_period_ns");
    if (period <= 0) period = 50000;
    for (const char* side : {"left", "right"}) {
        PwmOut pwm;  // open() 先把占空比写 0，close() 关闭并取消导出
        std::string chip = cfg.get(std::string("pwm_") + side + "_chip");
        if (pwm.open(chip, cfg.get_int(std::string("pwm_") + side + "_channel"), period, &e))
            pwm.close();
        else
            LOGW("PWM %s：%s", side, e.c_str());
    }
}

void Tb6612::shutdown() {
    pwm_l_.set_duty(0);
    pwm_r_.set_duty(0);
    stby_.set(0);
    pwm_l_.close();
    pwm_r_.close();
    ain1_.set(0);
    ain2_.set(0);
    bin1_.set(0);
    bin2_.set(0);
}

}  // namespace fc

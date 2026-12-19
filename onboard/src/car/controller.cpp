#include "car/controller.hpp"

#include <algorithm>
#include <cmath>

#include "common/config.hpp"
#include "common/util.hpp"

namespace fc {

const char* mode_name(Mode m) {
    switch (m) {
        case Mode::Manual: return "manual";
        case Mode::Auto: return "auto";
        case Mode::AutoSteer: return "auto_steer";
        case Mode::Agent: return "agent";
    }
    return "manual";
}

bool parse_mode(const std::string& s, Mode* out) {
    if (s == "manual") *out = Mode::Manual;
    else if (s == "auto") *out = Mode::Auto;
    else if (s == "auto_steer") *out = Mode::AutoSteer;
    else if (s == "agent") *out = Mode::Agent;
    else return false;
    return true;
}

const char* source_name(Source s) {
    switch (s) {
        case Source::None: return "none";
        case Source::Gamepad: return "gamepad";
        case Source::Web: return "web";
        case Source::NN: return "nn";
        case Source::Agent: return "agent";
    }
    return "none";
}

ControlParams ControlParams::from_config(const Config& c) {
    ControlParams p;
    p.v_max = c.get_double("v_max");
    p.w_max = c.get_double("w_max");
    p.accel_max = c.get_double("accel_max");
    p.alpha_max = c.get_double("alpha_max");
    p.pwm_max = clamp(c.get_double("pwm_max"), 0.0, 1.0);
    p.pwm_deadband = clamp(c.get_double("pwm_deadband"), 0.0, 0.5);
    p.watchdog_s = c.get_double("watchdog_ms") / 1000.0;
    p.deadzone = c.get_double("deadzone");
    p.takeover_release_s = c.get_double("takeover_release_s");
    p.nn_deadband = clamp(c.get_double("nn_throttle_deadband"), 0.0, 0.5);
    p.blocked_stop = clamp(c.get_double("auto_blocked_stop"), 0.0, 1.0);
    p.blocked_release = clamp(c.get_double("auto_blocked_release"), 0.0, 1.0);
    p.blocked_timeout_s = std::max(0.0, c.get_double("auto_blocked_timeout_s"));
    p.speed_kp = c.get_double("speed_kp");
    p.speed_ki = c.get_double("speed_ki");
    p.closed_loop = c.get_bool("closed_loop");
    p.stall_pwm = c.get_double("stall_pwm");
    p.stall_speed = c.get_double("stall_speed");
    p.stall_time_s = c.get_double("stall_time_s");
    p.battery_low_v = c.get_double("battery_low_v");
    p.battery_cutoff_v = c.get_double("battery_cutoff_v");
    p.wheel_diameter = c.get_double("wheel_diameter_m");
    p.track = c.get_double("track_width_m");
    p.noload = c.get_double("wheel_speed_noload");
    p.counts_per_rev = c.get_double("counts_per_rev");
    if (p.v_max <= 0) p.v_max = 0.5;
    if (p.w_max <= 0) p.w_max = 3.0;
    if (p.noload <= 0) p.noload = 2.1;
    if (p.track <= 0) p.track = 0.163;
    if (p.counts_per_rev <= 0) p.counts_per_rev = 211.2;
    return p;
}

Controller::Controller(const Config& cfg) : cfg_(cfg), p_(ControlParams::from_config(cfg)) {}

void Controller::set_event_handler(EventFn fn) {
    std::lock_guard<std::mutex> lock(mu_);
    on_event_ = std::move(fn);
}

void Controller::reload_params() {
    ControlParams p = ControlParams::from_config(cfg_);
    std::lock_guard<std::mutex> lock(mu_);
    p_ = p;
}

void Controller::emit(const std::string& level, const std::string& code, const std::string& msg) {
    // 在锁内调用：回调只做入队，不能反过来调用 Controller
    if (on_event_) on_event_(level, code, msg);
}

void Controller::set_mode(Mode m) {
    std::lock_guard<std::mutex> lock(mu_);
    if (m == mode_) return;
    mode_ = m;
    takeover_ = false;
    gate_ = false;
    gate_untrained_warned_ = false;
    if (m != Mode::Agent) agent_active_ = false;
}

void Controller::set_estop(bool on) {
    std::lock_guard<std::mutex> lock(mu_);
    estop_ = on;
    if (on) {
        cmd_v_ = cmd_w_ = 0;
        integ_l_ = integ_r_ = 0;
        agent_active_ = false;
    }
}

void Controller::human_input(Source src, float steer, float throttle, const RawAxes& raw, int64_t t_ns) {
    std::lock_guard<std::mutex> lock(mu_);
    Cmd& c = src == Source::Gamepad ? gamepad_ : web_;
    c.steer = clamp(steer, -1.0f, 1.0f);
    c.throttle = clamp(throttle, -1.0f, 1.0f);
    c.raw = raw;
    c.t = t_ns;
    c.has = true;
}

void Controller::set_gamepad_connected(bool connected) {
    std::lock_guard<std::mutex> lock(mu_);
    gamepad_connected_ = connected;
    if (!connected) gamepad_ = Cmd();
}

void Controller::nn_input(const NnOutput& nn, int64_t now_ns) {
    std::lock_guard<std::mutex> lock(mu_);
    nn_ = nn;
    nn_recv_t_ = now_ns;
}

void Controller::agent_input(bool active, float steer, float throttle, int64_t t_ns) {
    std::lock_guard<std::mutex> lock(mu_);
    agent_active_ = active;
    agent_.steer = clamp(steer, -1.0f, 1.0f);
    agent_.throttle = clamp(throttle, -1.0f, 1.0f);
    agent_.t = t_ns;
    agent_.has = active;
}

Controller::Human Controller::pick_human(int64_t now) const {
    const int64_t wd = static_cast<int64_t>(p_.watchdog_s * 1e9);
    auto active = [&](const Cmd& c) {
        return std::fabs(c.steer) > p_.deadzone || std::fabs(c.throttle) > p_.deadzone;
    };
    bool gp = gamepad_connected_ && gamepad_.has;
    bool web = web_.has && now - web_.t <= wd;
    Human h;
    if (gp && (active(gamepad_) || !web)) {
        h.src = Source::Gamepad;
        h.cmd = gamepad_;
        h.fresh = true;
    } else if (web) {
        h.src = Source::Web;
        h.cmd = web_;
        h.fresh = true;
    }
    return h;
}

void Controller::update_odometry(int64_t now, double dt, bool enc_ok, int64_t enc_l, int64_t enc_r) {
    double dl = 0, dr = 0;
    if (enc_ok) {
        if (!odom_init_) {
            prev_enc_l_ = enc_l;
            prev_enc_r_ = enc_r;
            odom_init_ = true;
        }
        const double m_per_count = M_PI * p_.wheel_diameter / p_.counts_per_rev;
        dl = static_cast<double>(enc_l - prev_enc_l_) * m_per_count;
        dr = static_cast<double>(enc_r - prev_enc_r_) * m_per_count;
        prev_enc_l_ = enc_l;
        prev_enc_r_ = enc_r;
        win_t_[win_head_] = now;
        win_l_[win_head_] = enc_l;
        win_r_[win_head_] = enc_r;
        win_head_ = (win_head_ + 1) % kVelWindow;
        if (win_n_ < kVelWindow) win_n_++;
        int newest = (win_head_ + kVelWindow - 1) % kVelWindow;
        int oldest = (win_head_ + kVelWindow - win_n_) % kVelWindow;
        double span = (win_t_[newest] - win_t_[oldest]) / 1e9;
        if (span > 1e-3) {
            odom_.v_l = (win_l_[newest] - win_l_[oldest]) * m_per_count / span;
            odom_.v_r = (win_r_[newest] - win_r_[oldest]) * m_per_count / span;
        }
        odom_.enc_l = enc_l;
        odom_.enc_r = enc_r;
        odom_.measured = true;
    } else {
        // 没有编码器：用目标速度估算（只给技能执行器粗略参考）
        odom_.v_l = cmd_v_ - cmd_w_ * p_.track / 2;
        odom_.v_r = cmd_v_ + cmd_w_ * p_.track / 2;
        dl = odom_.v_l * dt;
        dr = odom_.v_r * dt;
        odom_.measured = false;
    }
    double ds = (dl + dr) / 2, dth = (dr - dl) / p_.track;
    double th = odom_.pose.theta + dth / 2;
    odom_.pose.x += ds * std::cos(th);
    odom_.pose.y += ds * std::sin(th);
    odom_.pose.theta = wrap_angle(odom_.pose.theta + dth);
    odom_.distance += ds;
    odom_.heading_total += dth;
    odom_.v = (odom_.v_l + odom_.v_r) / 2;
    odom_.w = (odom_.v_r - odom_.v_l) / p_.track;
}

void Controller::update_battery(int64_t, double dt, bool ok, double v) {
    if (!ok || !std::isfinite(v)) {
        batt_filt_ = kNaN;
        batt_low_ = batt_cut_ = false;
        return;
    }
    batt_filt_ = std::isnan(batt_filt_) ? v : batt_filt_ + (v - batt_filt_) * std::min(1.0, dt / 1.0);
    if (!batt_low_ && batt_filt_ < p_.battery_low_v) {
        batt_low_ = true;
        char msg[96];
        snprintf(msg, sizeof(msg), "电池电压低（%.2fV），已限速", batt_filt_);
        emit("warn", "battery_low", msg);
    } else if (batt_low_ && batt_filt_ > p_.battery_low_v + 0.2) {
        batt_low_ = false;
    }
    if (batt_filt_ < p_.battery_cutoff_v) {
        batt_below_s_ += dt;
        if (!batt_cut_ && batt_below_s_ > 3.0) {
            batt_cut_ = true;
            char msg[96];
            snprintf(msg, sizeof(msg), "电池电压过低（%.2fV），已停车，请充电", batt_filt_);
            emit("error", "battery_cutoff", msg);
        }
    } else {
        batt_below_s_ = 0;
        if (batt_cut_ && batt_filt_ > p_.battery_cutoff_v + 0.4) batt_cut_ = false;
    }
}

Controller::Output Controller::update(int64_t now, bool enc_ok, int64_t enc_l, int64_t enc_r, bool batt_ok,
                                      double battery_v) {
    std::lock_guard<std::mutex> lock(mu_);
    double dt = last_update_ ? (now - last_update_) / 1e9 : 0.02;
    dt = clamp(dt, 0.001, 0.1);
    last_update_ = now;

    update_odometry(now, dt, enc_ok, enc_l, enc_r);
    update_battery(now, dt, batt_ok, battery_v);

    // ---- 仲裁
    const int64_t wd = static_cast<int64_t>(p_.watchdog_s * 1e9);
    Human human = pick_human(now);
    bool human_active = human.fresh && (std::fabs(human.cmd.steer) > p_.deadzone ||
                                        std::fabs(human.cmd.throttle) > p_.deadzone);
    bool nn_fresh = nn_.valid && now - nn_recv_t_ <= wd;
    Source src = Source::None;
    float steer = 0, thr = 0;
    bool stale = false;
    RawAxes raw = human.fresh ? human.cmd.raw : RawAxes();

    switch (mode_) {
        case Mode::Manual:
            src = human.src;
            if (human.fresh) {
                steer = human.cmd.steer;
                thr = human.cmd.throttle;
            } else {
                stale = web_.has || gamepad_.has;  // 有过人工来源但现在超时/断开
            }
            break;
        case Mode::Auto:
            src = Source::NN;
            if (nn_fresh) {
                steer = nn_.steer;
                thr = nn_throttle_deadband(nn_.throttle, p_.nn_deadband);
                // 受阻禁止前进（默认关闭）：概率超过 blocked_stop 进入，降到 blocked_release 以下解除
                if (p_.blocked_stop <= 0) {
                    gate_ = false;
                } else if (!nn_.blocked_valid) {
                    // 模型的受阻输出没训练过（说明文件 blocked_trained=false）：规则不生效。
                    // 打开了这条规则的人要知道它没起作用，每次进入 auto（或在 auto 里打开规则）提示一次
                    gate_ = false;
                    if (!gate_untrained_warned_) {
                        gate_untrained_warned_ = true;
                        emit("warn", "blocked_untrained", "当前模型的受阻输出没有训练过，受阻禁止前进不生效");
                    }
                } else if (!gate_ && nn_.blocked > p_.blocked_stop) {
                    gate_ = true;
                    gate_since_ = now;
                    emit("warn", "blocked", "模型判断前方受阻，暂停前进");
                } else if (gate_ && nn_.blocked < p_.blocked_release) {
                    gate_ = false;
                    emit("info", "blocked_clear", "前方通畅，继续前进");
                }
                if (gate_) thr = std::min(thr, 0.0f);
            } else {
                stale = true;
            }
            break;
        case Mode::AutoSteer:
            src = Source::NN;
            if (nn_fresh) steer = nn_.steer;
            else stale = true;
            thr = human.fresh ? human.cmd.throttle : 0.0f;
            // auto_steer 下人一直在控油门，只有打方向才算接管
            human_active = human.fresh && std::fabs(human.cmd.steer) > p_.deadzone;
            break;
        case Mode::Agent:
            src = Source::Agent;
            if (agent_active_ && agent_.has && now - agent_.t <= wd) {
                steer = agent_.steer;
                thr = agent_.throttle;
            }
            break;
    }

    // 人工接管
    if (mode_ != Mode::Manual) {
        if (human_active) {
            if (!takeover_) emit("info", "takeover", "人工接管");
            takeover_ = true;
            takeover_last_active_ = now;
        } else if (takeover_ && (now - takeover_last_active_) / 1e9 > p_.takeover_release_s) {
            takeover_ = false;
            emit("info", "takeover_end", "交还自动驾驶");
        }
        if (takeover_) {
            gate_since_ = now;  // 人在开，受阻计时重新开始
            src = human.fresh ? human.src : Source::Web;
            steer = human.fresh ? human.cmd.steer : 0.0f;
            thr = human.fresh ? human.cmd.throttle : 0.0f;
            stale = false;
        }
    } else {
        takeover_ = false;
    }

    // 看门狗
    if (stale) {
        if (!watchdog_ && was_moving_) emit("warn", "watchdog", std::string(source_name(src == Source::None ? Source::Web : src)) + " 指令超时，已停车");
        steer = thr = 0;
    }
    watchdog_ = stale;

    // 堵转锁存：指令回零 0.5 秒后解除
    if (stall_) {
        bool quiet = std::fabs(steer) < 0.05f && std::fabs(thr) < 0.05f;
        stall_quiet_s_ = quiet ? stall_quiet_s_ + dt : 0;
        if (stall_quiet_s_ > 0.5) {
            stall_ = false;
            stall_t_l_ = stall_t_r_ = 0;
            emit("info", "stall_cleared", "堵转已解除");
        }
    }

    bool hard_stop = estop_ || stall_ || batt_cut_ || stale;
    if (hard_stop) steer = thr = 0;

    // ---- 限幅与斜坡
    double v_scale = batt_low_ ? 0.5 : 1.0;
    double v_t = thr * p_.v_max * v_scale, w_t = steer * p_.w_max;
    if (hard_stop) {
        cmd_v_ = cmd_w_ = 0;
        integ_l_ = integ_r_ = 0;
    } else {
        auto ramp = [&](double cur, double target, double rate) {
            bool slowing = std::fabs(target) < std::fabs(cur) || target * cur < 0;
            double step = (slowing ? 2 * rate : rate) * dt;
            return cur + clamp(target - cur, -step, step);
        };
        cmd_v_ = ramp(cmd_v_, v_t, p_.accel_max);
        cmd_w_ = ramp(cmd_w_, w_t, p_.alpha_max);
    }

    // ---- 差速分配与轮速闭环
    double vl_t = cmd_v_ - cmd_w_ * p_.track / 2, vr_t = cmd_v_ + cmd_w_ * p_.track / 2;
    bool closed = p_.closed_loop && odom_.measured;
    auto wheel = [&](double vt, double vm, double& integ) {
        if (std::fabs(vt) < 1e-3) {
            integ = 0;
            return 0.0;
        }
        double duty = vt / p_.noload;
        if (closed) {
            double e = vt - vm;
            integ += e * dt;
            if (p_.speed_ki > 1e-6) {
                double lim = 0.4 / p_.speed_ki;
                integ = clamp(integ, -lim, lim);
            }
            duty += p_.speed_kp * e + p_.speed_ki * integ;
            if (duty * vt < 0) duty = 0;  // 闭环不主动反转，减速交给制动
        }
        double a = std::fabs(duty);
        if (a < 1e-4) return 0.0;
        double out = p_.pwm_deadband + a * (1 - p_.pwm_deadband);
        return duty > 0 ? out : -out;
    };
    double pl = hard_stop ? 0 : wheel(vl_t, odom_.v_l, integ_l_);
    double pr = hard_stop ? 0 : wheel(vr_t, odom_.v_r, integ_r_);
    double peak = std::max(std::fabs(pl), std::fabs(pr));
    if (peak > p_.pwm_max && peak > 0) {
        pl *= p_.pwm_max / peak;
        pr *= p_.pwm_max / peak;
    }

    // 堵转检测
    if (odom_.measured && !stall_ && !hard_stop) {
        auto check = [&](double duty, double vm, double& timer) {
            timer = (std::fabs(duty) > p_.stall_pwm && std::fabs(vm) < p_.stall_speed) ? timer + dt : 0;
            return timer > p_.stall_time_s;
        };
        bool sl = check(pl, odom_.v_l, stall_t_l_);
        bool sr = check(pr, odom_.v_r, stall_t_r_);
        if (sl || sr) {
            stall_ = true;
            stall_quiet_s_ = 0;
            emit("warn", "stall", sl && sr ? "两轮堵转，已停车" : (sl ? "左轮堵转，已停车" : "右轮堵转，已停车"));
            pl = pr = 0;
            cmd_v_ = cmd_w_ = 0;
            integ_l_ = integ_r_ = 0;
        }
    }

    Output out;
    out.pwm_l = pl;
    out.pwm_r = pr;
    out.enable = !estop_ && !batt_cut_;
    was_moving_ = std::fabs(cmd_v_) > 0.01 || std::fabs(cmd_w_) > 0.05;

    ControlState& s = state_;
    s.t_ns = now;
    s.mode = mode_;
    s.estop = estop_;
    s.src = src;
    s.takeover = takeover_;
    s.steer = steer;
    s.throttle = thr;
    s.cmd_v = cmd_v_;
    s.cmd_w = cmd_w_;
    s.pwm_l = pl;
    s.pwm_r = pr;
    s.enabled = out.enable;
    s.odom = odom_;
    s.raw = raw;
    s.nn = nn_fresh ? nn_ : NnOutput();
    s.battery_v = batt_filt_;
    s.battery_low = batt_low_;
    s.battery_cut = batt_cut_;
    s.stall = stall_;
    s.watchdog = watchdog_;
    s.gamepad_connected = gamepad_connected_;
    s.blocked_gate = gate_;
    s.blocked_gate_s = gate_ ? (now - gate_since_) / 1e9 : 0;
    return out;
}

ControlState Controller::state() const {
    std::lock_guard<std::mutex> lock(mu_);
    ControlState s = state_;
    s.mode = mode_;
    s.estop = estop_;
    return s;
}

Mode Controller::mode() const {
    std::lock_guard<std::mutex> lock(mu_);
    return mode_;
}

Odometry Controller::odometry() const {
    std::lock_guard<std::mutex> lock(mu_);
    return odom_;
}

ControlParams Controller::params() const {
    std::lock_guard<std::mutex> lock(mu_);
    return p_;
}

}  // namespace fc

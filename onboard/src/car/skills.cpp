#include "car/skills.hpp"

#include <cmath>
#include <vector>

#include "common/util.hpp"

namespace fc {

namespace {
const double kDeg = M_PI / 180.0;
double num(const nlohmann::json& args, const char* key, double def) {
    if (!args.is_object() || !args.contains(key)) return def;
    const auto& v = args[key];
    return v.is_number() ? v.get<double>() : def;
}
}  // namespace

void SkillRunner::set_result_handler(ResultFn fn) {
    std::lock_guard<std::mutex> lock(mu_);
    on_result_ = std::move(fn);
}

bool SkillRunner::start(const std::string& id, const std::string& name, const nlohmann::json& args,
                        std::string* err) {
    Active a;
    a.on = true;
    a.id = id;
    a.name = name;
    a.args = args;
    if (name == "stop") {
        a.timeout_s = 1;
    } else if (name == "drive_for") {
        a.distance = num(args, "distance_m", 0.3);
        a.speed = std::fabs(num(args, "speed", 0.25));
        if (std::fabs(a.distance) > 5 || a.speed < 0.02) {
            if (err) *err = "distance_m 需在 ±5m 内，speed 需大于 0.02";
            return false;
        }
        a.timeout_s = 2 * std::fabs(a.distance) / a.speed + 3;
    } else if (name == "turn") {
        a.angle = num(args, "angle_deg", 90) * kDeg;
        a.w = std::fabs(num(args, "w", 1.5));
        if (std::fabs(a.angle) > 4 * M_PI || a.w < 0.1) {
            if (err) *err = "angle_deg 需在 ±720 内，w 需大于 0.1";
            return false;
        }
        a.timeout_s = 2 * std::fabs(a.angle) / a.w + 3;
    } else if (name == "arc") {
        a.distance = num(args, "distance_m", 0.5);
        a.angle = num(args, "angle_deg", 45) * kDeg;
        a.speed = std::fabs(num(args, "speed", 0.25));
        if (std::fabs(a.distance) < 0.02 || std::fabs(a.distance) > 5 || a.speed < 0.02) {
            if (err) *err = "distance_m 需在 0.02~5m，speed 需大于 0.02";
            return false;
        }
        a.timeout_s = 2 * std::fabs(a.distance) / a.speed + 3;
    } else if (name == "head_to") {
        a.angle = num(args, "bearing_deg", 0) * kDeg;
        a.distance = num(args, "distance_m", 0.5);
        a.speed = std::fabs(num(args, "speed", 0.25));
        a.w = 1.5;
        if (std::fabs(a.angle) > M_PI + 1e-6 || a.distance < 0 || a.distance > 5 || a.speed < 0.02) {
            if (err) *err = "bearing_deg 需在 ±180 内，distance_m 需在 0~5m";
            return false;
        }
        a.timeout_s = 2 * std::fabs(a.angle) / a.w + 2 * a.distance / a.speed + 4;
    } else if (name == "follow_model") {
        a.seconds = num(args, "seconds", 5);
        a.max_speed = std::fabs(num(args, "max_speed", 0.3));
        if (a.seconds <= 0 || a.seconds > 120) {
            if (err) *err = "seconds 需在 0~120";
            return false;
        }
        a.timeout_s = a.seconds + 2;
    } else {
        if (err) *err = "未知技能 " + name;
        return false;
    }
    std::lock_guard<std::mutex> lock(mu_);
    if (cur_.on) finish_locked("aborted", "replaced", nullptr);
    cur_ = a;
    return true;
}

void SkillRunner::cancel(const std::string& id, const std::string& reason) {
    std::lock_guard<std::mutex> lock(mu_);
    if (cur_.on && (id.empty() || id == cur_.id)) finish_locked("aborted", reason, nullptr);
}

void SkillRunner::abort(const std::string& reason) {
    std::lock_guard<std::mutex> lock(mu_);
    if (cur_.on) finish_locked("aborted", reason, nullptr);
}

void SkillRunner::finish_locked(const std::string& state, const std::string& reason, const Ctx* ctx) {
    SkillResult r;
    r.id = cur_.id;
    r.name = cur_.name;
    r.state = state;
    r.detail = nlohmann::json::object();
    if (!reason.empty()) r.detail["reason"] = reason;
    if (ctx && cur_.started) {
        r.detail["traveled_m"] = std::round((ctx->odom.distance - cur_.dist0) * 1000) / 1000;
        r.detail["turned_deg"] = std::round((ctx->odom.heading_total - cur_.head0) / kDeg * 10) / 10;
        r.detail["elapsed_s"] = std::round((ctx->now - cur_.t0) / 1e7) / 100;
        r.detail["odometry"] = ctx->odom.measured ? "encoder" : "estimated";
    }
    cur_ = Active();
    if (on_result_) on_result_(r);
}

SkillRunner::Cmd SkillRunner::step(const Ctx& c) {
    std::lock_guard<std::mutex> lock(mu_);
    Cmd cmd;
    if (!cur_.on) return cmd;
    Active& a = cur_;
    if (!a.started) {
        a.started = true;
        a.t0 = c.now;
        a.dist0 = c.odom.distance;
        a.head0 = c.odom.heading_total;
        a.theta0 = c.odom.pose.theta;
    }
    if (c.mode != Mode::Agent) return finish_locked("aborted", "mode_changed", &c), cmd;
    if (c.estop) return finish_locked("aborted", "estop", &c), cmd;
    if (c.stall) return finish_locked("failed", "stall", &c), cmd;
    if (c.takeover) return finish_locked("aborted", "takeover", &c), cmd;
    double elapsed = (c.now - a.t0) / 1e9;
    if (elapsed > a.timeout_s) return finish_locked("failed", "timeout", &c), cmd;

    double traveled = c.odom.distance - a.dist0;
    double turned = c.odom.heading_total - a.head0;
    double v = 0, w = 0;
    const double decel = 0.8;
    bool done = false;

    auto straight = [&](double target_dist, double speed, double heading_ref) {
        double dir = target_dist >= 0 ? 1 : -1;
        double remaining = std::fabs(target_dist) - dir * traveled;
        if (remaining <= 0.005) return true;
        double sp = std::min(speed, std::max(0.06, std::sqrt(2 * decel * remaining)));
        v = dir * sp;
        w = -3.0 * wrap_angle(c.odom.pose.theta - heading_ref);
        a.progress = clamp(dir * traveled / std::fabs(target_dist), 0.0, 1.0);
        return false;
    };
    auto rotate = [&](double target_angle, double wmax) {
        double remaining = target_angle - turned;
        if (std::fabs(remaining) < 2 * kDeg) return true;
        double mag = std::min(wmax, std::max(0.5, 2.5 * std::fabs(remaining)));
        w = remaining > 0 ? mag : -mag;
        a.progress = std::fabs(target_angle) > 1e-6 ? clamp(turned / target_angle, 0.0, 1.0) : 1.0;
        return false;
    };
    // 前方受阻（模型给出 blocked 概率）时停止向前的技能；模型的受阻输出没训练过时不用
    bool blocked = c.nn.valid && c.nn.blocked_valid && c.nn.blocked > 0.8f;

    if (a.name == "stop") {
        done = true;
    } else if (a.name == "drive_for") {
        if (blocked && a.distance > 0) return finish_locked("failed", "blocked", &c), cmd;
        done = straight(a.distance, a.speed, a.theta0);
    } else if (a.name == "turn") {
        done = rotate(a.angle, std::min(a.w, c.w_max));
    } else if (a.name == "arc") {
        if (blocked && a.distance > 0) return finish_locked("failed", "blocked", &c), cmd;
        double dir = a.distance >= 0 ? 1 : -1;
        double remaining = std::fabs(a.distance) - dir * traveled;
        if (remaining <= 0.005) {
            done = true;
        } else {
            double sp = std::min(a.speed, std::max(0.06, std::sqrt(2 * decel * remaining)));
            v = dir * sp;
            w = v * a.angle / a.distance;
            // 修正航向误差：期望航向随行程线性变化
            double expect = a.angle * clamp(dir * traveled / std::fabs(a.distance), 0.0, 1.0);
            w += 2.0 * (expect - turned);
            a.progress = clamp(dir * traveled / std::fabs(a.distance), 0.0, 1.0);
        }
    } else if (a.name == "head_to") {
        if (a.phase == 0) {
            if (rotate(a.angle, std::min(a.w, c.w_max))) {
                a.phase = 1;
                a.dist0 = c.odom.distance;
                a.theta0 = c.odom.pose.theta;
                traveled = 0;
            }
            a.progress *= 0.3;
        }
        if (a.phase == 1) {
            if (blocked && a.distance > 0) return finish_locked("failed", "blocked", &c), cmd;
            done = a.distance < 0.005 || straight(a.distance, a.speed, a.theta0);
            a.progress = 0.3 + 0.7 * a.progress;
        }
    } else if (a.name == "follow_model") {
        if (!c.nn.valid) return finish_locked("failed", "no_model", &c), cmd;
        if (blocked) return finish_locked("failed", "blocked", &c), cmd;
        if (elapsed >= a.seconds) {
            done = true;
        } else {
            double lim = std::min(1.0, a.max_speed / c.v_max);
            cmd.active = true;
            cmd.steer = c.nn.steer;
            float thr = nn_throttle_deadband(c.nn.throttle, c.nn_deadband);
            cmd.throttle = static_cast<float>(clamp(static_cast<double>(thr), -lim, lim));
            a.progress = elapsed / a.seconds;
            return cmd;
        }
    }

    if (done) {
        finish_locked("succeeded", "", &c);
        cmd.active = true;  // 这一拍输出零
        return cmd;
    }
    cmd.active = true;
    cmd.throttle = static_cast<float>(clamp(v / c.v_max, -1.0, 1.0));
    cmd.steer = static_cast<float>(clamp(w / c.w_max, -1.0, 1.0));
    return cmd;
}

nlohmann::json SkillRunner::status() const {
    std::lock_guard<std::mutex> lock(mu_);
    if (!cur_.on) return nullptr;
    return {{"id", cur_.id},
            {"name", cur_.name},
            {"state", "running"},
            {"progress", std::round(cur_.progress * 100) / 100}};
}

bool SkillRunner::busy() const {
    std::lock_guard<std::mutex> lock(mu_);
    return cur_.on;
}

}  // namespace fc

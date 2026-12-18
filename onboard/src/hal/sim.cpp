#include "hal/sim.hpp"

#include <cmath>

#include "common/config.hpp"
#include "common/util.hpp"
#include "nn/pilot.hpp"

namespace fc {

SimWorld::SimWorld(const Config& cfg) {
    wheel_diameter_ = cfg.get_double("wheel_diameter_m");
    track_ = cfg.get_double("track_width_m");
    noload_ = cfg.get_double("wheel_speed_noload");
    cpr_ = cfg.get_double("counts_per_rev");
    // 起点：车道上 (1.5, 0)，车头朝 +y，逆时针行驶
    pose_.x = kRingRadius;
    pose_.y = 0;
    pose_.theta = M_PI / 2;
}

void SimWorld::reset_pose(const Pose2D& p) {
    std::lock_guard<std::mutex> lock(mu_);
    pose_ = p;
    v_l_ = v_r_ = 0;
}

void SimWorld::step(double duty_l, double duty_r, bool enable, double dt) {
    std::lock_guard<std::mutex> lock(mu_);
    if (dt <= 0) return;
    auto target = [&](double duty) {
        if (!enable) return 0.0;
        const double static_friction = 0.06;  // 占空比低于此值轮子不转
        double a = std::fabs(duty);
        if (a < static_friction) return 0.0;
        double v = (a - static_friction) / (1 - static_friction) * noload_;
        return duty > 0 ? v : -v;
    };
    double k = 1 - std::exp(-dt / 0.1);  // 电机+车体时间常数 0.1s
    double tl = target(duty_l), tr = target(duty_r);
    v_l_ += (tl - v_l_) * k;
    v_r_ += (tr - v_r_) * k;
    double v = (v_l_ + v_r_) / 2, w = (v_r_ - v_l_) / track_;
    double th = pose_.theta + w * dt / 2;
    double nx = pose_.x + v * std::cos(th) * dt;
    double ny = pose_.y + v * std::sin(th) * dt;
    const double lim = kWall - 0.12;
    if (std::fabs(nx) > lim || std::fabs(ny) > lim) {
        // 撞墙：车被挡住，轮子也转不动（用来测试堵转检测）
        v_l_ = v_r_ = 0;
        return;
    }
    pose_.x = nx;
    pose_.y = ny;
    pose_.theta = wrap_angle(pose_.theta + w * dt);
    dist_l_ += v_l_ * dt;
    dist_r_ += v_r_ * dt;
    energy_ += (std::fabs(duty_l) + std::fabs(duty_r)) * dt;
}

Pose2D SimWorld::pose() const {
    std::lock_guard<std::mutex> lock(mu_);
    return pose_;
}

void SimWorld::wheel_counts(int64_t* l, int64_t* r) const {
    std::lock_guard<std::mutex> lock(mu_);
    double per_m = cpr_ / (M_PI * wheel_diameter_);
    *l = static_cast<int64_t>(std::floor(dist_l_ * per_m));
    *r = static_cast<int64_t>(std::floor(dist_r_ * per_m));
}

double SimWorld::battery_v() const {
    std::lock_guard<std::mutex> lock(mu_);
    double load = (std::fabs(v_l_) + std::fabs(v_r_)) / (2 * noload_);
    return 12.3 - 0.0004 * energy_ - 0.5 * load;
}

void SimWorld::render(uint8_t* rgb, int w, int h, double f, const Pose2D& pose) const {
    const double pitch = kCamPitchDeg * M_PI / 180;
    const double cp = std::cos(pitch), sp = std::sin(pitch);
    const double ct = std::cos(pose.theta), st = std::sin(pose.theta);
    const double cx = pose.x + kCamForward * ct, cy = pose.y + kCamForward * st, cz = kCamHeight;
    for (int v = 0; v < h; v++) {
        double yc = (v - h / 2.0 + 0.5) / f;  // 图像向下为正
        double fwd0 = cp - sp * yc;
        double up = -sp - cp * yc;
        for (int u = 0; u < w; u++) {
            double xc = (u - w / 2.0 + 0.5) / f;
            double left = -xc;
            double dx = fwd0 * ct - left * st;
            double dy = fwd0 * st + left * ct;
            double dz = up;
            double t_ground = dz < -1e-9 ? cz / -dz : 1e9;
            double t_wall = 1e9;
            bool wall_x = false;
            if (dx > 1e-9) t_wall = std::min(t_wall, (kWall - cx) / dx), wall_x = true;
            if (dx < -1e-9) t_wall = std::min(t_wall, (-kWall - cx) / dx), wall_x = true;
            double ty = 1e9;
            if (dy > 1e-9) ty = (kWall - cy) / dy;
            if (dy < -1e-9) ty = (-kWall - cy) / dy;
            if (ty < t_wall) {
                t_wall = ty;
                wall_x = false;
            }
            uint8_t* o = rgb + (static_cast<size_t>(v) * w + u) * 3;
            int r, g, b;
            if (t_ground < t_wall) {
                double gx = cx + dx * t_ground, gy = cy + dy * t_ground;
                double rr = std::hypot(gx, gy);
                double inner = kRingRadius - kLaneHalfWidth, outer = kRingRadius + kLaneHalfWidth;
                if (std::fabs(rr - inner) < 0.02 || std::fabs(rr - outer) < 0.02) {
                    r = g = b = 235;
                } else if (rr > inner && rr < outer) {
                    // 车道中心的黄色虚线
                    double ang = std::atan2(gy, gx);
                    bool dash = std::fabs(rr - kRingRadius) < 0.012 && std::fmod(ang + 4 * M_PI, 0.4) < 0.2;
                    if (dash) {
                        r = 220, g = 190, b = 40;
                    } else {
                        r = 72, g = 72, b = 78;
                    }
                } else {
                    int tile = (static_cast<int>(std::floor(gx / 0.5)) + static_cast<int>(std::floor(gy / 0.5))) & 1;
                    r = 150 + tile * 14, g = 116 + tile * 12, b = 82 + tile * 8;
                }
                // 远处稍微变暗，模拟光照衰减
                double fade = clamp(1.0 - (t_ground - 1.0) * 0.05, 0.75, 1.0);
                r = static_cast<int>(r * fade), g = static_cast<int>(g * fade), b = static_cast<int>(b * fade);
            } else {
                double z = cz + dz * t_wall;
                if (z < kWallHeight && t_wall < 1e8) {
                    double s = wall_x ? cy + dy * t_wall : cx + dx * t_wall;
                    int stripe = static_cast<int>(std::floor(s / 0.25)) & 1;
                    if (z < 0.05) {
                        r = 60, g = 60, b = 66;
                    } else {
                        r = 170 + stripe * 25, g = 180 + stripe * 20, b = 195 + stripe * 15;
                    }
                } else {
                    double t = clamp(-up, -1.0, 1.0);
                    r = static_cast<int>(225 + 20 * t), g = static_cast<int>(230 + 15 * t), b = 240;
                }
            }
            o[0] = static_cast<uint8_t>(clamp(r, 0, 255));
            o[1] = static_cast<uint8_t>(clamp(g, 0, 255));
            o[2] = static_cast<uint8_t>(clamp(b, 0, 255));
        }
    }
}

namespace {

class SimHal : public VehicleHal {
public:
    explicit SimHal(std::shared_ptr<SimWorld> w) : world_(std::move(w)) {}
    bool init(std::string*) override { return true; }
    void set_motors(double l, double r, bool enable) override {
        duty_l_ = l;
        duty_r_ = r;
        enable_ = enable;
    }
    bool read_encoders(int64_t* l, int64_t* r) override {
        world_->wheel_counts(l, r);
        return true;
    }
    bool read_battery(double* v) override {
        *v = world_->battery_v();
        return true;
    }
    void tick(int64_t, double dt) override { world_->step(duty_l_, duty_r_, enable_, dt); }
    void emergency_stop() override { enable_ = false; }
    std::string describe() const override { return "仿真车（环形车道）"; }
    bool has_motors() const override { return true; }
    bool has_encoders() const override { return true; }
    bool has_battery() const override { return true; }
    bool is_sim() const override { return true; }

private:
    std::shared_ptr<SimWorld> world_;
    double duty_l_ = 0, duty_r_ = 0;
    bool enable_ = false;
};

class SimPilot : public Pilot {
public:
    SimPilot(std::shared_ptr<SimWorld> w, const Config& cfg)
        : world_(std::move(w)), v_max_(cfg.get_double("v_max")), w_max_(cfg.get_double("w_max")) {}
    bool load(const std::string&, std::string*) override { return true; }
    bool loaded() const override { return true; }
    bool run(const PilotInput& in, NnOutput* out) override {
        int64_t t0 = mono_ns();
        Pose2D p = world_->pose();
        double r = std::hypot(p.x, p.y);
        double phi = std::atan2(p.y, p.x);
        double tangent = phi + M_PI / 2;  // 逆时针
        double err = r - SimWorld::kRingRadius;
        double desired = tangent + clamp(1.8 * err, -0.7, 0.7);
        double heading_err = wrap_angle(desired - p.theta);
        double v = 0.5 * v_max_;
        double w = v / SimWorld::kRingRadius + 3.0 * heading_err;
        // 前方离墙的距离，用来模拟“受阻”输出
        double d = 1e9;
        double ct = std::cos(p.theta), st = std::sin(p.theta);
        if (ct > 1e-6) d = std::min(d, (SimWorld::kWall - p.x) / ct);
        if (ct < -1e-6) d = std::min(d, (-SimWorld::kWall - p.x) / ct);
        if (st > 1e-6) d = std::min(d, (SimWorld::kWall - p.y) / st);
        if (st < -1e-6) d = std::min(d, (-SimWorld::kWall - p.y) / st);
        out->valid = true;
        out->steer = static_cast<float>(clamp(w / w_max_, -1.0, 1.0));
        out->throttle = static_cast<float>(d < 0.45 ? 0.0 : v / v_max_);
        out->blocked = d < 0.45 ? 0.95f : 0.02f;
        out->t_ns = in.t_ns;
        out->ms = static_cast<float>((mono_ns() - t0) / 1e6);
        return true;
    }
    nlohmann::json info() const override {
        return {{"loaded", true}, {"backend", "sim-oracle"}, {"name", "仿真示范司机"}};
    }

private:
    std::shared_ptr<SimWorld> world_;
    double v_max_, w_max_;
};

}  // namespace

std::unique_ptr<VehicleHal> make_sim_hal(std::shared_ptr<SimWorld> world) {
    return std::make_unique<SimHal>(std::move(world));
}

std::unique_ptr<Pilot> make_sim_pilot(std::shared_ptr<SimWorld> world, const Config& cfg) {
    return std::make_unique<SimPilot>(std::move(world), cfg);
}

}  // namespace fc

#include <unistd.h>

#include <atomic>
#include <cmath>
#include <thread>

#include "camera/camera.hpp"
#include "common/config.hpp"
#include "common/log.hpp"
#include "common/util.hpp"
#include "hal/sim.hpp"

namespace fc {

void RateMeter::tick(int64_t now_ns) {
    times_[head_] = now_ns;
    head_ = (head_ + 1) % 32;
    if (n_ < 32) n_++;
}

double RateMeter::rate(int64_t now_ns) const {
    if (n_ < 2) return 0;
    int newest = (head_ + 31) % 32;
    int oldest = (head_ + 32 - n_) % 32;
    if (now_ns - times_[newest] > 2000000000LL) return 0;  // 2 秒没有新帧
    double span = (times_[newest] - times_[oldest]) / 1e9;
    return span > 0 ? (n_ - 1) / span : 0;
}

namespace {

class SimCamera : public Camera {
public:
    SimCamera(const Config& cfg, std::shared_ptr<SimWorld> world) : world_(std::move(world)) {
        sw_ = cfg.get_int("stream_width");
        sh_ = cfg.get_int("stream_height");
        rw_ = cfg.get_int("record_width");
        rh_ = cfg.get_int("record_height");
        stream_fps_ = std::max(1, cfg.get_int("stream_fps"));
        frame_fps_ = std::max(1, cfg.get_int("record_fps"));
        quality_ = cfg.get_int("stream_quality");
        // 虚拟传感器 2304x1296（16:9），视频流是全视场；录制帧从中心裁 5:3，与板端一致
        double hfov = 90.0 * M_PI / 180;
        stream_focal_ = (sw_ / 2.0) / std::tan(hfov / 2);
        record_focal_ = stream_focal_ * rh_ / static_cast<double>(sh_);
        double crop_w = 1296.0 * rw_ / rh_;
        crop_[0] = static_cast<int>(std::lround((2304 - crop_w) / 2));
        crop_[1] = 0;
        crop_[2] = static_cast<int>(std::lround((2304 + crop_w) / 2));
        crop_[3] = 1296;
    }
    ~SimCamera() override { stop(); }

    bool start(const Sinks& sinks, std::string*) override {
        sinks_ = sinks;
        running_ = true;
        thread_ = std::thread([this] { loop(); });
        return true;
    }

    void stop() override {
        if (running_.exchange(false) && thread_.joinable()) thread_.join();
    }

    bool encode_jpeg(const Nv12View& frame, int quality, std::vector<uint8_t>* out) override {
        return jpeg_encode_nv12(frame, quality, out);
    }

    double frame_fps() const override { return meter_.rate(mono_ns()); }

    nlohmann::json meta() const override {
        double hfov = 2 * std::atan((rw_ / 2.0) / record_focal_) * 180 / M_PI;
        return {{"sensor", "sim"},
                {"width", rw_},
                {"height", rh_},
                {"fps", frame_fps_},
                {"crop", {crop_[0], crop_[1], crop_[2], crop_[3]}},
                {"hfov_deg", std::round(hfov * 10) / 10}};
    }

    std::string describe() const override { return "仿真摄像头"; }

private:
    void loop() {
        std::vector<uint8_t> rgb(static_cast<size_t>(rw_) * rh_ * 3), srgb(static_cast<size_t>(sw_) * sh_ * 3);
        Nv12Image nv12;
        int64_t period = 1000000000LL / frame_fps_;
        int64_t stream_period = 1000000000LL / stream_fps_;
        int64_t next = mono_ns(), next_stream = next;
        uint64_t seq = 0;
        while (running_) {
            int64_t now = mono_ns();
            if (now < next) {
                usleep(static_cast<useconds_t>(std::min<int64_t>((next - now) / 1000, 20000)));
                continue;
            }
            next += period;
            if (now - next > 5 * period) next = now + period;  // 落后太多就重新对齐
            Pose2D pose = world_->pose();
            world_->render(rgb.data(), rw_, rh_, record_focal_, pose);
            rgb_to_nv12(rgb.data(), rw_, rh_, &nv12);
            meter_.tick(now);
            if (sinks_.on_frame) sinks_.on_frame(nv12.view(), now, seq++);
            if (now >= next_stream && sinks_.on_stream) {
                next_stream = now + stream_period;
                world_->render(srgb.data(), sw_, sh_, stream_focal_, pose);
                auto jpeg = std::make_shared<std::vector<uint8_t>>();
                if (jpeg_encode_rgb(srgb.data(), sw_, sh_, quality_, jpeg.get())) sinks_.on_stream(jpeg, now);
            }
        }
    }

    std::shared_ptr<SimWorld> world_;
    Sinks sinks_;
    int sw_, sh_, rw_, rh_, stream_fps_, frame_fps_, quality_;
    double stream_focal_, record_focal_;
    int crop_[4];
    RateMeter meter_;
    std::atomic<bool> running_{false};
    std::thread thread_;
};

}  // namespace

std::unique_ptr<Camera> make_sim_camera(const Config& cfg, std::shared_ptr<SimWorld> world) {
    return std::make_unique<SimCamera>(cfg, std::move(world));
}

#ifndef FOXCAR_TARGET
std::unique_ptr<Camera> make_rkmpi_camera(const Config&) { return nullptr; }
#endif

}  // namespace fc

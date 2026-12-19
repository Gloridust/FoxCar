// 守护进程主体：把硬件、控制、摄像头、模型、录制、手柄和 HTTP/WebSocket 接口组装起来。
#pragma once

#include <atomic>
#include <condition_variable>
#include <deque>
#include <memory>
#include <mutex>
#include <string>
#include <thread>

#include "app/system.hpp"
#include "camera/camera.hpp"
#include "car/controller.hpp"
#include "car/skills.hpp"
#include "common/config.hpp"
#include "input/gamepad.hpp"
#include "net/http.hpp"
#include "nn/pilot.hpp"
#include "record/recorder.hpp"

namespace fc {

class SimWorld;
class VehicleHal;

class App {
public:
    App(Config& cfg, bool sim);
    ~App();
    bool start(std::string* err);
    void stop();
    // 致命信号处理函数里调用
    void emergency_stop();

    int http_port() const { return http_.bound_port(0); }
    Controller& controller() { return ctrl_; }
    Recorder& recorder() { return recorder_; }
    // 处理一条客户端消息（WebSocket 与 POST /api/cmd 共用），返回给该客户端的回复（可为空）
    nlohmann::json handle_message(const nlohmann::json& msg, const std::string& client);

private:
    void setup_routes();
    void control_loop();
    void telemetry_loop();
    void on_stream_frame(const JpegPtr& jpeg, int64_t t_ns);
    void on_camera_frame(const Nv12View& frame, int64_t t_ns, uint64_t seq);
    void emit_event(const std::string& level, const std::string& code, const std::string& msg);
    void push_out(const std::string& text);
    bool set_mode(Mode m, std::string* err);
    bool accept_web_drive(const std::string& client, bool active, int64_t now);
    bool start_recording(std::string* err);
    void stop_recording();
    void load_model();
    nlohmann::ordered_json telemetry_json();
    nlohmann::ordered_json log_row(int64_t t_ns, const ControlState& s, const NnOutput& nn);
    nlohmann::json config_json() const;
    bool apply_config(const nlohmann::json& changes, std::string* err);
    nlohmann::json script(const std::string& which, const std::vector<std::string>& args, int timeout_ms);
    nlohmann::json fake_script(const std::string& which, const std::vector<std::string>& args);
    void serve_mjpeg(const HttpRequest& req, HttpConn& conn);
    void serve_tar(const std::string& id, const std::string& storage, HttpConn& conn);
    nlohmann::json usb_json() const;
    void sync_clock(const nlohmann::json& msg, const std::string& client);
    void load_utc_offset();
    std::string utc_offset_path() const;

    Config& cfg_;
    bool sim_;
    std::shared_ptr<SimWorld> world_;
    std::unique_ptr<VehicleHal> hal_;
    std::unique_ptr<Camera> camera_;
    std::unique_ptr<Pilot> pilot_;
    std::mutex pilot_mu_;
    std::string model_error_;
    Controller ctrl_;
    SkillRunner skills_;
    std::unique_ptr<Gamepad> gamepad_;
    Recorder recorder_;
    HttpServer http_;
    SysStats stats_;
    std::mutex stats_mu_;

    std::mutex frame_mu_;
    std::condition_variable frame_cv_;
    JpegPtr stream_jpeg_;
    uint64_t stream_seq_ = 0;
    int64_t stream_t_ = 0;
    RateMeter nn_meter_;
    std::atomic<float> nn_ms_{0};

    std::mutex out_mu_;
    std::deque<std::string> out_queue_;

    std::atomic<bool> running_{false};
    std::atomic<bool> gamepad_connected_{false};
    // 网页驾驶权（见 accept_web_drive）
    std::mutex web_mu_;
    std::string web_owner_;
    int64_t web_owner_active_ns_ = 0;
    std::thread control_thread_, telemetry_thread_;
    int64_t start_ns_ = 0;
};

}  // namespace fc

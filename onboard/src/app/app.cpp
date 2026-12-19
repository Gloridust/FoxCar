#include "app/app.hpp"

#include <pthread.h>
#include <sched.h>
#include <time.h>
#include <unistd.h>

#include <cmath>

#include "common/log.hpp"
#include "common/util.hpp"
#include "hal/hal.hpp"
#include "hal/sim.hpp"
#include "net/tar.hpp"

#ifndef FOXCAR_VERSION
#define FOXCAR_VERSION "dev"
#endif
#ifndef FOXCAR_GIT
#define FOXCAR_GIT "unknown"
#endif

namespace fc {

namespace {

// 给人看的模式名（协议里用 mode_name 的英文标识）
const char* mode_label(Mode m) {
    switch (m) {
        case Mode::Manual: return "手动";
        case Mode::Auto: return "自动";
        case Mode::AutoSteer: return "自动转向";
        case Mode::Agent: return "智能体";
    }
    return "未知";
}

}  // namespace

using ojson = nlohmann::ordered_json;
using json = nlohmann::json;

namespace {

// 数值保留 n 位小数；NaN 写成 null
json num(double v, int digits = 3) {
    if (!std::isfinite(v)) return nullptr;
    double k = std::pow(10.0, digits);
    return std::round(v * k) / k;
}

const char* kFallbackPage =
    "<!DOCTYPE html><html lang=\"zh\"><head><meta charset=\"utf-8\">"
    "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><title>FoxCar</title></head>"
    "<body style=\"font-family:sans-serif;max-width:640px;margin:2em auto;padding:0 1em\">"
    "<h1>FoxCar</h1><p>没有找到遥控网页文件（web_root 配置的目录不存在）。"
    "把仓库里 <code>web/</code> 目录的内容复制到板子上的 web_root 目录即可。</p>"
    "<p><img src=\"/stream.mjpg\" style=\"width:100%;background:#222\" alt=\"视频\"></p>"
    "<ul><li><a href=\"/api/status\">/api/status</a></li><li><a href=\"/api/info\">/api/info</a></li>"
    "<li><a href=\"/api/sessions\">/api/sessions</a></li></ul></body></html>";

RawAxes parse_raw(const json& j) {
    RawAxes r;
    if (!j.is_object()) return r;
    auto f = [&](const char* k) { return j.contains(k) && j[k].is_number() ? j[k].get<float>() : 0.0f; };
    r.lx = f("lx");
    r.ly = f("ly");
    r.rx = f("rx");
    r.ry = f("ry");
    r.lt = f("lt");
    r.rt = f("rt");
    r.valid = true;
    return r;
}

json raw_json(const RawAxes& r) {
    if (!r.valid) return nullptr;
    return {{"lx", num(r.lx)}, {"ly", num(r.ly)}, {"rx", num(r.rx)},
            {"ry", num(r.ry)}, {"lt", num(r.lt)}, {"rt", num(r.rt)}};
}

void set_realtime(int prio, const char* what) {
    sched_param sp{};
    sp.sched_priority = prio;
    if (pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp) != 0)
        LOGD("%s 线程无法设置实时优先级（非 root 运行）", what);
}

}  // namespace

App::App(Config& cfg, bool sim) : cfg_(cfg), sim_(sim), ctrl_(cfg), recorder_(cfg.get("data_dir"), cfg.get("record_usb_dir"), cfg.get_int("record_min_free_mb")) {}

App::~App() { stop(); }

void App::push_out(const std::string& text) {
    std::lock_guard<std::mutex> lock(out_mu_);
    if (out_queue_.size() > 200) out_queue_.pop_front();
    out_queue_.push_back(text);
}

void App::emit_event(const std::string& level, const std::string& code, const std::string& msg) {
    if (level == "error") LOGE("[%s] %s", code.c_str(), msg.c_str());
    else if (level == "warn") LOGW("[%s] %s", code.c_str(), msg.c_str());
    else LOGI("[%s] %s", code.c_str(), msg.c_str());
    ojson j;
    j["type"] = "event";
    j["level"] = level;
    j["code"] = code;
    j["msg"] = msg;
    j["t_ns"] = mono_ns();
    push_out(j.dump());
    recorder_.mark_event(code);
}

bool App::start(std::string* err) {
    start_ns_ = mono_ns();
    // 守护进程优先保住：内存紧张时让内核先杀别的进程
    if (!sim_) write_file("/proc/self/oom_score_adj", "-900");

    std::string rt_conf = cfg_.get("runtime_conf");
    if (!rt_conf.empty() && file_exists(rt_conf)) {
        Config tmp;
        std::string e;
        if (tmp.load(rt_conf, &e)) {
            for (const auto& item : config_items())
                if (item.runtime) cfg_.set(item.key, tmp.get(item.key));
            LOGI("已加载在线调整过的参数：%s", rt_conf.c_str());
        }
    }
    ctrl_.reload_params();
    load_utc_offset();
    mkdirs(cfg_.get("data_dir"));

    // 硬件
    if (sim_) {
        world_ = std::make_shared<SimWorld>(cfg_);
        hal_ = make_sim_hal(world_);
    } else {
        hal_ = make_board_hal(cfg_);
    }
    if (!hal_->init(err)) return false;
    LOGI("硬件：%s", hal_->describe().c_str());

    ctrl_.set_event_handler([this](const std::string& l, const std::string& c, const std::string& m) {
        emit_event(l, c, m);
    });
    skills_.set_result_handler([this](const SkillResult& r) {
        ojson j;
        j["type"] = "skill_result";
        j["id"] = r.id;
        j["name"] = r.name;
        j["state"] = r.state;
        j["detail"] = r.detail;
        push_out(j.dump());
        LOGI("技能 %s(%s) 结束：%s %s", r.name.c_str(), r.id.c_str(), r.state.c_str(), r.detail.dump().c_str());
    });
    recorder_.set_fat_max_frames(cfg_.get_int("record_usb_split_frames"));
    recorder_.set_event_handler([this](const std::string& l, const std::string& c, const std::string& m) {
        emit_event(l, c, m);
    });

    load_model();

    // HTTP
    setup_routes();
    std::string web_root = cfg_.get("web_root");
    http_.set_static_root(is_dir(web_root) ? web_root : "");
    http_.set_fallback_page(kFallbackPage);
    if (!is_dir(web_root)) LOGW("网页目录不存在：%s（只提供接口和简易页面）", web_root.c_str());
    if (!http_.listen(cfg_.get_int("http_port"), err)) return false;
    int portal = cfg_.get_int("portal_port");
    if (portal > 0) {
        std::string e;
        if (http_.listen(portal, &e)) {
            http_.set_captive_portal(true);
        } else {
            LOGW("强制门户端口不可用：%s", e.c_str());
        }
    }
    running_ = true;
    http_.start();
    LOGI("HTTP 服务：端口 %d%s", http_.bound_port(0),
         http_.bound_port(1) > 0 ? ("，门户端口 " + std::to_string(http_.bound_port(1))).c_str() : "");

    // 摄像头
    std::string cam = cfg_.get("camera");
    if (cam == "sim" || (cam == "auto" && sim_)) {
        if (!world_) world_ = std::make_shared<SimWorld>(cfg_);
        camera_ = make_sim_camera(cfg_, world_);
    } else if (cam == "rkmpi" || cam == "auto") {
        camera_ = make_rkmpi_camera(cfg_);
    }
    if (camera_) {
        Camera::Sinks sinks;
        sinks.on_stream = [this](const JpegPtr& j, int64_t t) { on_stream_frame(j, t); };
        sinks.on_frame = [this](const Nv12View& f, int64_t t, uint64_t s) { on_camera_frame(f, t, s); };
        std::string e;
        if (!camera_->start(sinks, &e)) {
            emit_event("error", "camera", "摄像头启动失败：" + e);
            camera_.reset();
        } else {
            LOGI("摄像头：%s", camera_->describe().c_str());
        }
    } else {
        LOGW("没有摄像头（camera=%s）", cam.c_str());
    }

    // 手柄
    gamepad_ = std::make_unique<Gamepad>(sim_ && cfg_.get("gamepad") == "auto" ? "auto" : cfg_.get("gamepad"));
    Gamepad::Handlers gh;
    gh.on_axes = [this](float steer, float throttle, const RawAxes& raw) {
        ctrl_.human_input(Source::Gamepad, steer, throttle, raw, mono_ns());
    };
    gh.on_button = [this](Gamepad::Button b) {
        std::string e;
        switch (b) {
            case Gamepad::Button::RecordToggle:
                if (recorder_.active()) stop_recording();
                else if (!start_recording(&e)) emit_event("warn", "record", "无法开始录制：" + e);
                break;
            case Gamepad::Button::Estop:
                ctrl_.set_estop(true);
                skills_.abort("estop");
                emit_event("warn", "estop", "手柄急停");
                break;
            case Gamepad::Button::EstopClear:
                ctrl_.set_estop(false);
                emit_event("info", "estop_clear", "急停已解除");
                break;
            case Gamepad::Button::ToggleAuto:
                if (!set_mode(ctrl_.mode() == Mode::Auto ? Mode::Manual : Mode::Auto, &e))
                    emit_event("warn", "mode", e);
                break;
            case Gamepad::Button::ToggleAutoSteer:
                if (!set_mode(ctrl_.mode() == Mode::AutoSteer ? Mode::Manual : Mode::AutoSteer, &e))
                    emit_event("warn", "mode", e);
                break;
        }
    };
    gh.on_connection = [this](bool connected, const std::string& name) {
        ctrl_.set_gamepad_connected(connected);
        gamepad_connected_ = connected;
        emit_event(connected ? "info" : "warn", connected ? "gamepad" : "gamepad_lost",
                   connected ? "手柄已连接：" + name : "手柄已断开");
    };
    gamepad_->start(gh);

    control_thread_ = std::thread([this] { control_loop(); });
    telemetry_thread_ = std::thread([this] { telemetry_loop(); });
    LOGI("FoxCar %s 已启动（%s）", FOXCAR_VERSION, sim_ ? "仿真" : "实车");
    return true;
}

void App::stop() {
    if (!running_.exchange(false)) return;
    LOGI("正在停止…");
    if (control_thread_.joinable()) control_thread_.join();
    if (hal_) hal_->set_motors(0, 0, false);
    if (telemetry_thread_.joinable()) telemetry_thread_.join();
    if (gamepad_) gamepad_->stop();
    recorder_.stop();
    if (camera_) camera_->stop();
    http_.stop();
    frame_cv_.notify_all();
    if (hal_) hal_->set_motors(0, 0, false);
}

void App::emergency_stop() {
    if (hal_) hal_->emergency_stop();
}

void App::load_model() {
    std::lock_guard<std::mutex> lock(pilot_mu_);
    model_error_.clear();
    if (sim_) {
        pilot_ = make_sim_pilot(world_, cfg_);
        return;
    }
    pilot_ = make_rknn_pilot(cfg_);
    std::string path = cfg_.get("model_path");
    if (!file_exists(path)) {
        model_error_ = "模型文件不存在：" + path;
        LOGW("%s（auto 模式不可用）", model_error_.c_str());
        return;
    }
    std::string e;
    if (!pilot_->load(path, &e)) {
        model_error_ = e;
        emit_event("error", "model", "模型加载失败：" + e);
    } else {
        LOGI("模型已加载：%s", pilot_->info().dump().c_str());
    }
}

bool App::set_mode(Mode m, std::string* err) {
    if (m == Mode::Auto || m == Mode::AutoSteer) {
        std::lock_guard<std::mutex> lock(pilot_mu_);
        if (!pilot_ || !pilot_->loaded()) {
            if (err) *err = std::string("没有可用的驾驶模型，不能进入") + mode_label(m) + "模式";
            return false;
        }
        if (!camera_) {
            if (err) *err = "没有摄像头，不能进入自动驾驶模式";
            return false;
        }
    }
    Mode old = ctrl_.mode();
    if (old == m) return true;
    if (old == Mode::Agent) skills_.abort("mode_changed");
    ctrl_.set_mode(m);
    emit_event("info", "mode", std::string("模式：") + mode_label(m));
    return true;
}

bool App::start_recording(std::string* err) {
    if (!camera_) {
        if (err) *err = "没有摄像头";
        return false;
    }
    ControlParams p = ctrl_.params();
    ojson meta;
    meta["car_id"] = cfg_.get("car_id");
    meta["sim"] = sim_;
    meta["software"] = {{"foxcar", FOXCAR_VERSION}, {"git", FOXCAR_GIT}};
    meta["camera"] = camera_->meta();
    meta["vehicle"] = {{"wheel_diameter_m", p.wheel_diameter}, {"track_width_m", p.track},
                       {"v_max", p.v_max},                     {"w_max", p.w_max},
                       {"counts_per_rev", p.counts_per_rev},   {"encoders", hal_->has_encoders()}};
    meta["notes"] = "";
    Recorder::StartInfo si;
    if (!recorder_.start(meta, &si, err)) return false;
    if (!si.note.empty()) emit_event("warn", "record_storage", si.note + "，这次录到车上存储");
    emit_event("info", "record_start",
               "开始录制 " + si.session + (si.storage == "usb" ? "（U 盘）" : "（车上存储）"));
    return true;
}

void App::stop_recording() {
    // 不等写盘：录制结束事件 record_stop 由写盘线程在落盘后发出
    if (recorder_.active()) recorder_.request_stop();
}

// ------------------------------------------------------------------ 线程

void App::control_loop() {
    set_realtime(20, "控制");
    int hz = clamp(cfg_.get_int("control_hz"), 10, 200);
    int64_t period = 1000000000LL / hz;
    int64_t next = mono_ns();
    int64_t last = next;
    double batt_v = kNaN;
    bool batt_ok = false;
    int tick = 0;
    double sup_timeout_s = 0;
    int64_t unsupervised_since = 0;
    while (running_) {
        next += period;
        int64_t now = mono_ns();
        if (next > now) {
            timespec ts{static_cast<time_t>(next / 1000000000LL), static_cast<long>(next % 1000000000LL)};
            clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &ts, nullptr);
        } else if (now - next > 5 * period) {
            next = now;  // 严重落后（例如被调试器暂停）就重新对齐
        }
        now = mono_ns();
        double dt = (now - last) / 1e9;
        last = now;
        hal_->tick(now, dt);
        int64_t el = 0, er = 0;
        bool enc = hal_->read_encoders(&el, &er);
        if (tick++ % 5 == 0) {
            double v = 0;
            batt_ok = hal_->read_battery(&v);
            batt_v = batt_ok ? v : kNaN;
        }
        // 自动/agent 模式下网页（WebSocket）和手柄全部断开：超时后退出自动模式，车停下
        if (tick % 50 == 1) sup_timeout_s = cfg_.get_double("supervisor_timeout_s");
        if (ctrl_.mode() != Mode::Manual && sup_timeout_s > 0) {
            if (http_.ws_count() > 0 || gamepad_connected_) {
                unsupervised_since = 0;
            } else if (unsupervised_since == 0) {
                unsupervised_since = now;
            } else if (now - unsupervised_since > static_cast<int64_t>(sup_timeout_s * 1e9)) {
                std::string e;
                set_mode(Mode::Manual, &e);
                emit_event("warn", "supervisor_lost", "网页和手柄都断开了，已退出自动模式并停车");
                unsupervised_since = 0;
            }
        } else {
            unsupervised_since = 0;
        }
        if (skills_.busy() || ctrl_.mode() == Mode::Agent) {
            ControlState s = ctrl_.state();
            ControlParams p = ctrl_.params();
            SkillRunner::Ctx c;
            c.now = now;
            c.dt = dt;
            c.odom = s.odom;
            c.nn = s.nn;
            c.v_max = p.v_max;
            c.w_max = p.w_max;
            c.nn_deadband = p.nn_deadband;
            c.mode = s.mode;
            c.estop = s.estop;
            c.stall = s.stall;
            c.takeover = s.takeover;
            SkillRunner::Cmd cmd = skills_.step(c);
            ctrl_.agent_input(cmd.active, cmd.steer, cmd.throttle, now);
        }
        Controller::Output out = ctrl_.update(now, enc, el, er, batt_ok, batt_v);
        hal_->set_motors(out.pwm_l, out.pwm_r, out.enable);
        // auto 下因受阻禁止前进太久：退出自动模式。误报时不会一直停着，真有障碍时也不会在人走近后突然起步
        {
            ControlState s = ctrl_.state();
            double limit = ctrl_.params().blocked_timeout_s;
            if (s.mode == Mode::Auto && s.blocked_gate && limit > 0 && s.blocked_gate_s > limit) {
                std::string e;
                set_mode(Mode::Manual, &e);
                char msg[96];
                snprintf(msg, sizeof msg, "前方受阻超过 %.0f 秒，已退出自动模式并停车", limit);
                emit_event("warn", "blocked_timeout", msg);
            }
        }
    }
    hal_->set_motors(0, 0, false);
}

void App::telemetry_loop() {
    int64_t next = mono_ns();
    int n = 0;
    while (running_) {
        next += 100000000LL;  // 10Hz
        int64_t now = mono_ns();
        if (next > now) usleep(static_cast<useconds_t>((next - now) / 1000));
        if (n++ % 10 == 0) {
            std::lock_guard<std::mutex> lock(stats_mu_);
            stats_.update();
        }
        std::deque<std::string> out;
        {
            std::lock_guard<std::mutex> lock(out_mu_);
            out.swap(out_queue_);
        }
        for (const auto& m : out) http_.broadcast(m);
        if (http_.ws_count() > 0) http_.broadcast(telemetry_json().dump());
    }
}

// ------------------------------------------------------------------ 摄像头回调

void App::on_stream_frame(const JpegPtr& jpeg, int64_t t_ns) {
    {
        std::lock_guard<std::mutex> lock(frame_mu_);
        stream_jpeg_ = jpeg;
        stream_t_ = t_ns;
        stream_seq_++;
    }
    frame_cv_.notify_all();
}

void App::on_camera_frame(const Nv12View& frame, int64_t t_ns, uint64_t) {
    NnOutput nn;
    {
        std::lock_guard<std::mutex> lock(pilot_mu_);
        if (pilot_ && pilot_->loaded()) {
            ControlState s = ctrl_.state();
            ControlParams p = ctrl_.params();
            PilotInput in;
            in.frame = frame;
            in.t_ns = t_ns;
            // 与 train/foxdata.py 一致：没接编码器时用指令速度，裁剪到 ±1
            double v = s.odom.measured ? s.odom.v : s.cmd_v, w = s.odom.measured ? s.odom.w : s.cmd_w;
            in.aux[0] = static_cast<float>(clamp(v / p.v_max, -1.0, 1.0));
            in.aux[1] = static_cast<float>(clamp(w / p.w_max, -1.0, 1.0));
            in.aux[2] = s.steer;
            in.aux[3] = s.throttle;
            if (pilot_->run(in, &nn)) {
                int64_t now = mono_ns();
                ctrl_.nn_input(nn, now);
                nn_meter_.tick(now);
                nn_ms_ = nn.ms;
            }
        }
    }
    if (recorder_.active() && camera_) {
        auto jpeg = std::make_shared<std::vector<uint8_t>>();
        if (camera_->encode_jpeg(frame, cfg_.get_int("record_quality"), jpeg.get())) {
            recorder_.add(jpeg, log_row(t_ns, ctrl_.state(), nn));
        }
    }
}

// ------------------------------------------------------------------ JSON

ojson App::log_row(int64_t t_ns, const ControlState& s, const NnOutput& nn) {
    ojson r;
    bool m = s.odom.measured;
    r["i"] = nullptr;
    r["t_ns"] = t_ns;
    r["frame"] = nullptr;
    r["mode"] = mode_name(s.mode);
    r["src"] = source_name(s.src);
    r["takeover"] = s.takeover;
    r["steer"] = num(s.steer, 4);
    r["throttle"] = num(s.throttle, 4);
    r["cmd_v"] = num(s.cmd_v, 4);
    r["cmd_w"] = num(s.cmd_w, 4);
    r["v_l"] = m ? num(s.odom.v_l, 4) : json(nullptr);
    r["v_r"] = m ? num(s.odom.v_r, 4) : json(nullptr);
    r["v"] = m ? num(s.odom.v, 4) : json(nullptr);
    r["w"] = m ? num(s.odom.w, 4) : json(nullptr);
    r["enc_l"] = m ? json(s.odom.enc_l) : json(nullptr);
    r["enc_r"] = m ? json(s.odom.enc_r) : json(nullptr);
    r["pwm_l"] = num(s.pwm_l, 4);
    r["pwm_r"] = num(s.pwm_r, 4);
    r["raw"] = raw_json(s.raw);
    r["nn_steer"] = nn.valid ? num(nn.steer, 4) : json(nullptr);
    r["nn_throttle"] = nn.valid ? num(nn.throttle, 4) : json(nullptr);
    r["nn_blocked"] = nn.valid ? num(nn.blocked, 4) : json(nullptr);
    r["battery_v"] = num(s.battery_v, 3);
    r["tof_mm"] = nullptr;
    r["stall"] = s.stall;
    r["event"] = nullptr;
    return r;
}

ojson App::telemetry_json() {
    ControlState s = ctrl_.state();
    int64_t now = mono_ns();
    bool m = s.odom.measured;
    ojson t;
    t["type"] = "telemetry";
    t["t_ns"] = now;
    t["mode"] = mode_name(s.mode);
    t["estop"] = s.estop;
    t["recording"] = recorder_.active();
    t["rec_session"] = recorder_.active() ? json(recorder_.session()) : json(nullptr);
    t["rec_frames"] = recorder_.frames();
    t["rec_dropped"] = recorder_.dropped();
    t["rec_storage"] = recorder_.active() ? json(recorder_.storage()) : json(nullptr);
    t["steer"] = num(s.steer);
    t["throttle"] = num(s.throttle);
    t["src"] = source_name(s.src);
    t["takeover"] = s.takeover;
    t["v"] = m ? num(s.odom.v) : json(nullptr);
    t["w"] = m ? num(s.odom.w) : json(nullptr);
    t["v_l"] = m ? num(s.odom.v_l) : json(nullptr);
    t["v_r"] = m ? num(s.odom.v_r) : json(nullptr);
    t["cmd_v"] = num(s.cmd_v);
    t["cmd_w"] = num(s.cmd_w);
    t["pwm_l"] = num(s.pwm_l);
    t["pwm_r"] = num(s.pwm_r);
    t["enc_l"] = m ? json(s.odom.enc_l) : json(nullptr);
    t["enc_r"] = m ? json(s.odom.enc_r) : json(nullptr);
    t["battery_v"] = num(s.battery_v, 2);
    t["battery_low"] = s.battery_low;
    t["tof_mm"] = nullptr;
    t["stall"] = s.stall;
    t["watchdog"] = s.watchdog;
    t["blocked_gate"] = s.blocked_gate;
    t["cam_fps"] = camera_ ? num(camera_->frame_fps(), 1) : json(nullptr);
    {
        std::lock_guard<std::mutex> lock(frame_mu_);
        t["stream_age_ms"] = stream_jpeg_ ? json((now - stream_t_) / 1000000) : json(nullptr);
    }
    bool has_nn = s.nn.valid;
    t["nn_fps"] = num(nn_meter_.rate(now), 1);
    t["nn_ms"] = has_nn ? num(nn_ms_.load(), 2) : json(nullptr);
    {
        std::lock_guard<std::mutex> lock(stats_mu_);
        t["cpu"] = num(stats_.cpu(), 2);
        t["mem_free_mb"] = num(stats_.mem_free_mb(), 0);
        t["temp_c"] = num(stats_.temp_c(), 1);
    }
    t["gamepad"] = {{"connected", s.gamepad_connected}, {"name", gamepad_ ? gamepad_->name() : ""}};
    if (has_nn)
        t["nn"] = {{"steer", num(s.nn.steer)}, {"throttle", num(s.nn.throttle)}, {"blocked", num(s.nn.blocked)}};
    else
        t["nn"] = nullptr;
    t["skill"] = skills_.status();
    t["pose"] = {{"x", num(s.odom.pose.x)}, {"y", num(s.odom.pose.y)}, {"theta", num(s.odom.pose.theta)}};
    t["odom"] = m ? "encoder" : "estimated";
    t["sim"] = sim_;
    t["clients"] = http_.ws_count();
    return t;
}

json App::config_json() const {
    json c = json::object();
    for (const auto& item : config_items()) {
        if (!item.runtime) continue;
        std::string v = cfg_.get(item.key);
        if (v == "true" || v == "false") {
            c[item.key] = v == "true";
        } else {
            char* end = nullptr;
            double d = strtod(v.c_str(), &end);
            if (end && *end == '\0' && !v.empty()) c[item.key] = d;
            else c[item.key] = v;
        }
    }
    return c;
}

bool App::apply_config(const json& changes, std::string* err) {
    if (!changes.is_object()) {
        if (err) *err = "请求体必须是 JSON 对象";
        return false;
    }
    std::vector<std::pair<std::string, std::string>> updates;
    for (auto it = changes.begin(); it != changes.end(); ++it) {
        const std::string& k = it.key();
        if (!cfg_.has(k) || !cfg_.is_runtime(k)) {
            if (err) *err = k + " 不能在线修改";
            return false;
        }
        const json& v = it.value();
        std::string s;
        if (v.is_boolean()) {
            s = v.get<bool>() ? "true" : "false";
        } else if (v.is_number()) {
            double d = v.get<double>();
            if (!std::isfinite(d) || d < 0) {
                if (err) *err = k + " 的值必须是非负数";
                return false;
            }
            char buf[32];
            snprintf(buf, sizeof(buf), "%g", d);
            s = buf;
        } else {
            if (err) *err = k + " 的值必须是数字或布尔值";
            return false;
        }
        updates.push_back({k, s});
    }
    for (const auto& u : updates) cfg_.set(u.first, u.second);
    ctrl_.reload_params();
    std::string path = cfg_.get("runtime_conf");
    if (!path.empty()) {
        std::string text = "# 通过 /api/config 在线修改的参数，启动时覆盖 foxcar.conf\n";
        for (const auto& item : config_items())
            if (item.runtime) text += std::string(item.key) + " = " + cfg_.get(item.key) + "\n";
        auto slash = path.rfind('/');
        if (slash != std::string::npos) mkdirs(path.substr(0, slash));
        if (!write_file_atomic(path, text)) LOGW("无法保存 %s", path.c_str());
    }
    return true;
}

// ------------------------------------------------------------------ 消息

// 多个页面同时打开时（例如手机和电脑），正在操作（输入非零）的那个有控制权，
// 其他页面每秒 20 次的零值不覆盖它；控制者松手 0.5 秒后任何页面都能接手。
bool App::accept_web_drive(const std::string& client, bool active, int64_t now) {
    std::lock_guard<std::mutex> lock(web_mu_);
    if (!web_owner_.empty() && web_owner_ != client && now - web_owner_active_ns_ < 500000000LL) return false;
    if (web_owner_ != client) {
        web_owner_ = client;
        web_owner_active_ns_ = 0;
    }
    if (active) web_owner_active_ns_ = now;
    return true;
}

json App::handle_message(const json& msg, const std::string& client) {
    if (!msg.is_object() || !msg.contains("type") || !msg["type"].is_string()) return nullptr;
    std::string type = msg["type"];
    int64_t now = mono_ns();
    auto f = [&](const char* k, float def = 0) {
        return msg.contains(k) && msg[k].is_number() ? msg[k].get<float>() : def;
    };
    if (type == "drive") {
        float steer = f("steer"), throttle = f("throttle");
        if (accept_web_drive(client, std::fabs(steer) > 0.02f || std::fabs(throttle) > 0.02f, now))
            ctrl_.human_input(Source::Web, steer, throttle, parse_raw(msg.value("raw", json())), now);
        return nullptr;
    }
    if (type == "ping") {
        json r = {{"type", "pong"}};
        if (msg.contains("t")) r["t"] = msg["t"];
        return r;
    }
    if (type == "hello") {
        sync_clock(msg, client);
        ControlParams p = ctrl_.params();
        bool model_loaded;
        {
            std::lock_guard<std::mutex> lock(pilot_mu_);
            model_loaded = pilot_ && pilot_->loaded();
        }
        return {{"type", "hello"},
                {"car", "foxcar"},
                {"proto", 1},
                {"sim", sim_},
                {"version", FOXCAR_VERSION},
                {"car_id", cfg_.get("car_id")},
                {"caps",
                 {{"camera", camera_ != nullptr},
                  {"motors", hal_->has_motors()},
                  {"encoders", hal_->has_encoders()},
                  {"battery", hal_->has_battery()},
                  {"model", model_loaded},
                  {"v_max", p.v_max},
                  {"w_max", p.w_max}}}};
    }
    if (type == "mode") {
        Mode m;
        std::string e;
        if (!msg.contains("mode") || !msg["mode"].is_string() || !parse_mode(msg["mode"], &m)) {
            e = "未知模式";
        } else if (set_mode(m, &e)) {
            return {{"type", "ack"}, {"of", "mode"}, {"ok", true}};
        }
        emit_event("warn", "mode", e);
        return {{"type", "ack"}, {"of", "mode"}, {"ok", false}, {"error", e}};
    }
    if (type == "estop") {
        ctrl_.set_estop(true);
        skills_.abort("estop");
        emit_event("warn", "estop", "急停（" + client + "）");
        return nullptr;
    }
    if (type == "estop_clear") {
        ctrl_.set_estop(false);
        emit_event("info", "estop_clear", "急停已解除");
        return nullptr;
    }
    if (type == "record") {
        bool on = msg.value("on", !recorder_.active());
        std::string e;
        if (on && !recorder_.active() && !start_recording(&e)) {
            emit_event("warn", "record", "无法开始录制：" + e);
            return {{"type", "ack"}, {"of", "record"}, {"ok", false}, {"error", e}};
        }
        if (!on) stop_recording();
        return {{"type", "ack"}, {"of", "record"}, {"ok", true}, {"session", recorder_.session()},
                {"storage", recorder_.storage()}};
    }
    if (type == "skill") {
        std::string id = msg.value("id", std::string("s-") + std::to_string(now % 100000));
        std::string name = msg.value("name", std::string());
        json args = msg.value("args", json::object());
        std::string e;
        if (ctrl_.mode() != Mode::Agent) {
            e = "not_agent_mode";
        } else if (ctrl_.state().estop) {
            e = "estop";
        } else if (!skills_.start(id, name, args, &e)) {
            // e 已填写
        } else {
            return nullptr;
        }
        return {{"type", "skill_result"}, {"id", id}, {"name", name}, {"state", "failed"}, {"detail", {{"reason", e}}}};
    }
    if (type == "skill_cancel") {
        skills_.cancel(msg.value("id", std::string()), "cancelled");
        return nullptr;
    }
    return {{"type", "error"}, {"error", "未知消息类型 " + type}};
}

// ------------------------------------------------------------------ 脚本

json App::fake_script(const std::string& which, const std::vector<std::string>& args) {
    std::string cmd = args.empty() ? "" : args[0];
    if (which == "wifi") {
        if (cmd == "status") return {{"ok", true}, {"mode", "sta"}, {"ssid", "SimNet"}, {"ip", "127.0.0.1"}, {"rssi", -48}};
        if (cmd == "scan")
            return {{"ok", true},
                    {"networks", {{{"ssid", "SimNet"}, {"rssi", -48}, {"secure", true}},
                                  {{"ssid", "Cafe"}, {"rssi", -71}, {"secure", false}}}}};
        if (cmd == "ap") return {{"ok", true}, {"ssid", "FoxCar-SIM"}, {"ip", "192.168.4.1"}};
        return {{"ok", true}};
    }
    if (cmd == "devices" || cmd == "scan")
        return {{"ok", true},
                {"devices",
                 {{{"mac", "AA:BB:CC:DD:EE:01"}, {"name", "Xbox Wireless Controller"}, {"paired", cmd == "devices"},
                   {"connected", false}}}}};
    return {{"ok", true}};
}

json App::script(const std::string& which, const std::vector<std::string>& args, int timeout_ms) {
    if (sim_) return fake_script(which, args);
    return run_script_json(cfg_.get(which == "wifi" ? "wifi_script" : "bt_script"), args, timeout_ms);
}

// ------------------------------------------------------------------ HTTP

void App::serve_mjpeg(const HttpRequest& req, HttpConn& conn) {
    if (!camera_) {
        conn.send_error(503, "没有摄像头");
        return;
    }
    int fps = cfg_.get_int("stream_fps");
    std::string q = req.param("fps");
    if (!q.empty()) fps = clamp(atoi(q.c_str()), 1, fps > 0 ? fps : 30);
    int64_t min_gap = 1000000000LL / std::max(1, fps);
    conn.took_over = true;
    conn.set_send_timeout_ms(3000);
    if (!conn.send_head(200, "multipart/x-mixed-replace; boundary=frame", -1,
                        {{"Cache-Control", "no-cache, no-store, must-revalidate"}, {"Pragma", "no-cache"}}))
        return;
    uint64_t last_seq = 0;
    int64_t last_sent = 0;
    while (running_) {
        JpegPtr jpeg;
        {
            std::unique_lock<std::mutex> lock(frame_mu_);
            frame_cv_.wait_for(lock, std::chrono::seconds(2),
                               [&] { return !running_ || stream_seq_ != last_seq; });
            if (!running_) break;
            if (stream_seq_ == last_seq && mono_ns() - last_sent < 2000000000LL) continue;
            last_seq = stream_seq_;
            jpeg = stream_jpeg_;
        }
        if (!jpeg) continue;
        int64_t now = mono_ns();
        if (now - last_sent < min_gap) continue;
        last_sent = now;
        std::string head = "--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + std::to_string(jpeg->size()) +
                           "\r\n\r\n";
        if (!conn.send_str(head) || !conn.send_all(jpeg->data(), jpeg->size()) || !conn.send_str("\r\n")) break;
    }
}

// 板子掉电后时钟回到 2021 年，系统时区是 UTC。手机网页连上时（hello）用手机的时间和时区校准：
// 会话名里的日期、meta.json 里的时间都靠它
std::string App::utc_offset_path() const {
    std::string rt = cfg_.get("runtime_conf");
    auto slash = rt.rfind('/');
    return slash == std::string::npos ? std::string() : rt.substr(0, slash) + "/utc_offset_min";
}

void App::load_utc_offset() {
    std::string path = utc_offset_path(), text;
    if (path.empty() || !read_file(path, text)) return;
    char* end = nullptr;
    long m = strtol(text.c_str(), &end, 10);
    if (end != text.c_str() && m >= -14 * 60 && m <= 14 * 60) set_utc_offset_min(static_cast<int>(m));
}

void App::sync_clock(const json& msg, const std::string& client) {
    if (msg.contains("tz_offset_min") && msg["tz_offset_min"].is_number_integer()) {
        int64_t m = msg["tz_offset_min"].get<int64_t>();
        if (m >= -14 * 60 && m <= 14 * 60 && m != utc_offset_min()) {
            set_utc_offset_min(static_cast<int>(m));
            std::string path = utc_offset_path();
            if (!path.empty() && !write_file_atomic(path, std::to_string(m) + "\n")) LOGW("无法保存 %s", path.c_str());
            LOGI("时区按 %s 设为 UTC%+lld 分钟", client.c_str(), static_cast<long long>(m));
        }
    }
    // 仿真模式在 PC 上跑，不动 PC 的时钟
    if (sim_ || !msg.contains("time_ms") || !msg["time_ms"].is_number()) return;
    double ms = msg["time_ms"].get<double>();
    if (!clock_should_set(time(nullptr), ms)) return;
    bool rtc_ok = false;
    std::string e;
    if (!set_system_clock(ms, &rtc_ok, &e)) {
        emit_event("warn", "clock", "校准车上时钟失败：" + e);
        return;
    }
    std::string who = client.substr(0, client.find('@'));  // client 是「名字@地址」
    emit_event("info", "clock",
               "已按 " + who + " 的时间校准车上时钟：" + wall_iso8601().substr(0, 16).replace(10, 1, " ") +
                   (rtc_ok ? "" : "（硬件时钟没写进去，重启后要再校准）"));
}

json App::usb_json() const {
    Recorder::UsbStatus u = recorder_.usb_status();
    json j = {{"dir", u.dir}, {"mounted", u.mounted}};
    if (u.mounted) {
        j["writable"] = u.writable;
        j["fs"] = u.fstype;
        j["free_mb"] = u.free_bytes >= 0 ? json(u.free_bytes >> 20) : json(nullptr);
    }
    return j;
}

void App::serve_tar(const std::string& id, const std::string& storage, HttpConn& conn) {
    std::string dir = recorder_.find_session(id, storage);
    if (dir.empty()) {
        conn.send_error(404, "没有这个会话");
        return;
    }
    auto entries = tar_collect(dir, id);
    int64_t size = tar_stream_size(entries);
    conn.took_over = true;
    conn.set_send_timeout_ms(30000);
    if (!conn.send_head(200, "application/x-tar", size,
                        {{"Content-Disposition", "attachment; filename=\"" + id + ".tar\""}}))
        return;
    tar_write(entries, [&](const char* p, size_t n) { return conn.send_all(p, n); });
}

void App::setup_routes() {
    auto ok_json = [](HttpConn& c, json j) {
        if (!j.contains("ok")) j["ok"] = true;
        c.send_json(200, j.dump());
    };
    auto body_json = [](const HttpRequest& r) {
        if (r.body.empty()) return json::object();
        return json::parse(r.body, nullptr, false);
    };

    http_.route("GET", "/stream.mjpg", [this](const HttpRequest& r, HttpConn& c) { serve_mjpeg(r, c); });
    http_.route("GET", "/snapshot.jpg", [this](const HttpRequest&, HttpConn& c) {
        JpegPtr j;
        {
            std::lock_guard<std::mutex> lock(frame_mu_);
            j = stream_jpeg_;
        }
        if (!j) {
            c.send_error(503, "还没有图像");
            return;
        }
        c.send_response(200, "image/jpeg", std::string(j->begin(), j->end()), {{"Cache-Control", "no-store"}});
    });
    http_.route("GET", "/api/status", [this](const HttpRequest&, HttpConn& c) {
        ojson j;
        j["ok"] = true;
        ojson t = telemetry_json();
        for (auto& kv : t.items()) j[kv.key()] = kv.value();
        c.send_json(200, j.dump());
    });
    http_.route("GET", "/api/info", [this, ok_json](const HttpRequest&, HttpConn& c) {
        ok_json(c, {{"version", FOXCAR_VERSION},
                    {"git", FOXCAR_GIT},
                    {"sim", sim_},
                    {"car_id", cfg_.get("car_id")},
                    {"uptime_s", (mono_ns() - start_ns_) / 1000000000LL},
                    {"hal", hal_->describe()},
                    {"camera", camera_ ? camera_->describe() : "无"},
                    {"rss_mb", num(process_rss_mb(), 1)},
                    {"data_dir", cfg_.get("data_dir")},
                    {"free_mb", recorder_.free_bytes() >> 20},
                    {"usb", usb_json()},
                    {"record_to", recorder_.choose_target().storage},
                    {"wall", wall_iso8601()},
                    {"utc_offset_min", utc_offset_min() == kNoUtcOffset ? json(nullptr) : json(utc_offset_min())}});
    });
    http_.route("GET", "/api/config", [this, ok_json](const HttpRequest&, HttpConn& c) {
        ok_json(c, {{"config", config_json()}});
    });
    http_.route("POST", "/api/config", [this, ok_json, body_json](const HttpRequest& r, HttpConn& c) {
        std::string e;
        if (!apply_config(body_json(r), &e)) {
            c.send_error(400, e);
            return;
        }
        ok_json(c, {{"config", config_json()}});
    });
    http_.route("POST", "/api/cmd", [this, ok_json, body_json](const HttpRequest& r, HttpConn& c) {
        json msg = body_json(r);
        if (!msg.is_object()) {
            c.send_error(400, "请求体必须是 JSON 对象");
            return;
        }
        json reply = handle_message(msg, "http " + r.remote);
        ok_json(c, {{"reply", reply}});
    });
    http_.route("GET", "/api/sessions", [this, ok_json](const HttpRequest&, HttpConn& c) {
        json list = json::array();
        for (const auto& s : recorder_.list())
            list.push_back({{"id", s.id},
                            {"storage", s.storage},
                            {"frames", s.frames},
                            {"bytes", s.bytes},
                            {"created", s.created},
                            {"duration_s", s.duration_s},
                            {"active", s.active}});
        Recorder::Target t = recorder_.choose_target();
        json j = {{"sessions", list}, {"free_mb", recorder_.free_bytes() >> 20}, {"usb", usb_json()},
                  {"record_to", t.storage}};
        if (!t.note.empty()) j["record_note"] = t.note;
        ok_json(c, j);
    });
    http_.route_prefix("GET", "/api/sessions/", [this](const HttpRequest& r, HttpConn& c) {
        std::string rest = r.path.substr(std::string("/api/sessions/").size());
        if (!ends_with(rest, ".tar")) {
            c.send_error(404, "用 /api/sessions/<id>.tar 下载");
            return;
        }
        serve_tar(rest.substr(0, rest.size() - 4), r.param("storage"), c);
    });
    http_.route_prefix("DELETE", "/api/sessions/", [this, ok_json](const HttpRequest& r, HttpConn& c) {
        std::string id = r.path.substr(std::string("/api/sessions/").size());
        std::string e;
        if (!recorder_.remove(id, r.param("storage"), &e)) {
            c.send_error(e == "没有这个会话" ? 404 : 409, e);
            return;
        }
        ok_json(c, {{"deleted", id}});
    });
    http_.route("GET", "/api/model", [this, ok_json](const HttpRequest&, HttpConn& c) {
        std::lock_guard<std::mutex> lock(pilot_mu_);
        json j = {{"loaded", pilot_ && pilot_->loaded()}, {"path", cfg_.get("model_path")}};
        if (pilot_) j["info"] = pilot_->info();
        if (!model_error_.empty()) j["error"] = model_error_;
        ok_json(c, j);
    });
    http_.route("POST", "/api/model/reload", [this, ok_json](const HttpRequest&, HttpConn& c) {
        if (ctrl_.mode() == Mode::Auto || ctrl_.mode() == Mode::AutoSteer) set_mode(Mode::Manual, nullptr);
        load_model();
        std::lock_guard<std::mutex> lock(pilot_mu_);
        bool loaded = pilot_ && pilot_->loaded();
        json j = {{"ok", loaded}, {"loaded", loaded}};
        if (pilot_) j["info"] = pilot_->info();
        if (!model_error_.empty()) j["error"] = model_error_;
        c.send_json(loaded ? 200 : 500, j.dump());
    });

    auto script_route = [this](const std::string& which, const std::string& cmd, int timeout_ms,
                               std::function<std::vector<std::string>(const json&, std::string*)> args_fn) {
        return [this, which, cmd, timeout_ms, args_fn](const HttpRequest& r, HttpConn& c) {
            json body = r.body.empty() ? json::object() : json::parse(r.body, nullptr, false);
            std::vector<std::string> args{cmd};
            std::string e;
            if (args_fn) {
                auto extra = args_fn(body, &e);
                if (!e.empty()) {
                    c.send_error(400, e);
                    return;
                }
                args.insert(args.end(), extra.begin(), extra.end());
            }
            json res = script(which, args, timeout_ms);
            bool ok = res.value("ok", false);
            c.send_json(ok ? 200 : 500, res.dump());
        };
    };
    auto str_field = [](const json& b, const char* k, std::string* e) -> std::string {
        if (!b.is_object() || !b.contains(k) || !b[k].is_string() || b[k].get<std::string>().empty()) {
            *e = std::string("缺少字段 ") + k;
            return "";
        }
        return b[k].get<std::string>();
    };
    http_.route("GET", "/api/wifi/status", script_route("wifi", "status", 8000, nullptr));
    http_.route("GET", "/api/wifi/scan", script_route("wifi", "scan", 25000, nullptr));
    http_.route("POST", "/api/wifi/connect",
                script_route("wifi", "connect", 60000, [str_field](const json& b, std::string* e) {
                    std::string ssid = str_field(b, "ssid", e);
                    std::string psk = b.is_object() && b.contains("psk") && b["psk"].is_string() ? b["psk"].get<std::string>() : "";
                    return std::vector<std::string>{ssid, psk};
                }));
    http_.route("POST", "/api/wifi/ap", script_route("wifi", "ap", 30000, [](const json& b, std::string*) {
                    bool on = !b.is_object() || b.value("on", true);
                    return std::vector<std::string>{on ? "on" : "off"};
                }));
    http_.route("GET", "/api/bt/devices", script_route("bt", "devices", 8000, nullptr));
    http_.route("POST", "/api/bt/scan", script_route("bt", "scan", 40000, [](const json& b, std::string*) {
                    int s = b.is_object() && b.contains("seconds") && b["seconds"].is_number() ? b["seconds"].get<int>() : 8;
                    return std::vector<std::string>{std::to_string(clamp(s, 1, 30))};
                }));
    http_.route("POST", "/api/bt/pair", script_route("bt", "pair", 45000, [str_field](const json& b, std::string* e) {
                    return std::vector<std::string>{str_field(b, "mac", e)};
                }));
    http_.route("POST", "/api/bt/remove", script_route("bt", "remove", 15000, [str_field](const json& b, std::string* e) {
                    return std::vector<std::string>{str_field(b, "mac", e)};
                }));

    HttpServer::WsHandlers ws;
    ws.on_open = [this](const std::shared_ptr<WsConn>& c) {
        LOGI("WebSocket 客户端连接：%s", c->remote().c_str());
        json hello = handle_message({{"type", "hello"}}, c->remote());
        c->send_text(hello.dump());
    };
    ws.on_message = [this](const std::shared_ptr<WsConn>& c, const std::string& text) {
        json msg = json::parse(text, nullptr, false);
        if (msg.is_discarded()) {
            c->send_text(R"({"type":"error","error":"不是合法的 JSON"})");
            return;
        }
        if (msg.is_object() && msg.value("type", "") == "hello" && msg.contains("client") && msg["client"].is_string())
            c->client = msg["client"].get<std::string>();
        json reply = handle_message(msg, c->client + "@" + c->remote());
        if (!reply.is_null()) c->send_text(reply.dump());
    };
    ws.on_close = [](const std::shared_ptr<WsConn>& c) { LOGI("WebSocket 客户端断开：%s", c->remote().c_str()); };
    http_.websocket("/ws", ws);
}

}  // namespace fc

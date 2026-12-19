// 单元测试：make test
// 网络、录制、技能的端到端行为由 tests/e2e_sim.py 覆盖。
#include <linux/input.h>
#include <unistd.h>

#include <cmath>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

#include "camera/image.hpp"
#include "car/controller.hpp"
#include "car/skills.hpp"
#include "common/config.hpp"
#include "common/util.hpp"
#include "hal/linux_io.hpp"
#include "input/gamepad.hpp"
#include "net/crypto.hpp"
#include "net/tar.hpp"
#include "record/recorder.hpp"

using namespace fc;

static int g_checks = 0, g_failed = 0;
#define CHECK(cond)                                                          \
    do {                                                                     \
        g_checks++;                                                          \
        if (!(cond)) {                                                       \
            g_failed++;                                                      \
            fprintf(stderr, "失败 %s:%d  %s\n", __FILE__, __LINE__, #cond); \
        }                                                                    \
    } while (0)
#define CHECK_NEAR(a, b, tol) CHECK(std::fabs((a) - (b)) <= (tol))

static void test_crypto() {
    CHECK(sha1_hex("abc") == "a9993e364706816aba3e25717850c26c9cd0d89d");
    CHECK(sha1_hex("") == "da39a3ee5e6b4b0d3255bfef95601890afd80709");
    CHECK(base64_encode("") == "");
    CHECK(base64_encode("f") == "Zg==");
    CHECK(base64_encode("fo") == "Zm8=");
    CHECK(base64_encode("foo") == "Zm9v");
    CHECK(base64_encode("foobar") == "Zm9vYmFy");
    // RFC 6455 第 1.3 节的例子
    CHECK(websocket_accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=");
}

static void test_config() {
    Config c;
    CHECK(c.get_double("v_max") > 0);
    CHECK(c.parse("# 注释\nv_max = 0.42\n\nclosed_loop=false\n"));
    CHECK_NEAR(c.get_double("v_max"), 0.42, 1e-9);
    CHECK(!c.get_bool("closed_loop"));
    CHECK(!c.parse("没有等号的行\n"));
    CHECK(c.is_runtime("v_max"));
    CHECK(!c.is_runtime("http_port"));
    std::string ex = Config::example_text();
    for (const auto& item : config_items()) CHECK(ex.find(std::string(item.key) + " = ") != std::string::npos);
}

static void test_gpio_parse() {
    CHECK(gpio_parse("GPIO1_C4") == 52);
    CHECK(gpio_parse("gpio1_c0") == 48);
    CHECK(gpio_parse("GPIO4_C0") == 144);
    CHECK(gpio_parse("GPIO1_D3") == 59);
    CHECK(gpio_parse("56") == 56);
    CHECK(gpio_parse("GPIO5_A0") == -1);
    CHECK(gpio_parse("GPIO1_E0") == -1);
    CHECK(gpio_parse("abc") == -1);
}

static void test_tar() {
    char dir[] = "/tmp/foxcar-test-XXXXXX";
    CHECK(mkdtemp(dir) != nullptr);
    std::string d = dir;
    mkdirs(d + "/s/frames");
    write_file(d + "/s/meta.json", "{}");
    write_file(d + "/s/frames/000000000.jpg", std::string(700, 'x'));
    auto entries = tar_collect(d + "/s", "2026-12-20_001");
    CHECK(entries.size() == 4);  // 两个目录 + 两个文件
    CHECK(tar_stream_size(entries) == 512 * 4 + 512 + 1024 + 1024);
    for (const auto& e : entries) {
        char h[512];
        CHECK(tar_header(e, h));
        unsigned sum = 0;
        for (int i = 0; i < 512; i++) sum += (i >= 148 && i < 156) ? ' ' : static_cast<unsigned char>(h[i]);
        CHECK(strtoul(h + 148, nullptr, 8) == sum);
        CHECK(memcmp(h + 257, "ustar", 5) == 0);
    }
    int64_t total = 0;
    CHECK(tar_write(entries, [&](const char*, size_t n) {
        total += static_cast<int64_t>(n);
        return true;
    }));
    CHECK(total == tar_stream_size(entries));
    TarEntry longname;
    longname.name = std::string(120, 'a') + "/" + std::string(50, 'b');
    char h[512];
    CHECK(tar_header(longname, h));
    remove_tree(d);
}

static void test_image() {
    const int w = 64, h = 32;
    std::vector<uint8_t> rgb(w * h * 3);
    for (int y = 0; y < h; y++)
        for (int x = 0; x < w; x++) {
            uint8_t* p = &rgb[(y * w + x) * 3];
            p[0] = static_cast<uint8_t>(x * 4);
            p[1] = static_cast<uint8_t>(y * 8);
            p[2] = static_cast<uint8_t>(128);
        }
    Nv12Image nv;
    rgb_to_nv12(rgb.data(), w, h, &nv);
    std::vector<uint8_t> back(w * h * 3);
    nv12_to_rgb(nv.view(), back.data());
    double err = 0;
    for (size_t i = 0; i < rgb.size(); i++) err += std::fabs(static_cast<double>(rgb[i]) - back[i]);
    err /= rgb.size();
    CHECK(err < 4.0);
    // 纯色图：半分辨率转换与全分辨率一致
    std::vector<uint8_t> flat(w * h * 3);
    for (size_t i = 0; i < flat.size(); i += 3) flat[i] = 200, flat[i + 1] = 60, flat[i + 2] = 30;
    rgb_to_nv12(flat.data(), w, h, &nv);
    std::vector<uint8_t> half((w / 2) * (h / 2) * 3), full(w * h * 3);
    nv12_to_rgb_half(nv.view(), half.data(), (w / 2) * 3);
    nv12_to_rgb(nv.view(), full.data());
    CHECK(memcmp(half.data(), full.data(), 3) == 0);
    CHECK(std::abs(half[0] - 200) <= 3 && std::abs(half[1] - 60) <= 3 && std::abs(half[2] - 30) <= 3);
    // 裁剪
    Nv12View c = nv12_crop(nv.view(), 4, 2, 32, 16);
    CHECK(c.w == 32 && c.h == 16 && c.y == nv.view().y + 2 * w + 4);
    std::vector<uint8_t> jpg;
    CHECK(jpeg_encode_nv12(nv.view(), 80, &jpg) && jpg.size() > 100 && jpg[0] == 0xFF && jpg[1] == 0xD8);
}

namespace {
struct Rig {
    Config cfg;
    std::vector<std::pair<std::string, std::string>> events;
    Controller ctrl{cfg};
    int64_t t = 1000000000LL;
    Rig() {
        cfg.set("closed_loop", "false");
        ctrl.reload_params();
        ctrl.set_event_handler([this](const std::string&, const std::string& code, const std::string& msg) {
            events.push_back({code, msg});
        });
    }
    Controller::Output step(int n = 1, double batt = 12.0) {
        Controller::Output o;
        for (int i = 0; i < n; i++) {
            t += 20000000LL;
            o = ctrl.update(t, false, 0, 0, true, batt);
        }
        return o;
    }
    bool has_event(const std::string& code) const {
        for (const auto& e : events)
            if (e.first == code) return true;
        return false;
    }
};
}  // namespace

static void test_controller() {
    {
        Rig r;
        RawAxes raw;
        r.ctrl.human_input(Source::Web, 0, 1.0f, raw, r.t);
        auto o = r.step();
        CHECK(o.enable && o.pwm_l > 0 && o.pwm_r > 0);
        ControlState s = r.ctrl.state();
        CHECK(s.src == Source::Web && s.throttle == 1.0f);
        CHECK(s.cmd_v < 0.5 && s.cmd_v > 0);  // 斜坡：一拍只能加速 accel_max*dt
        for (int i = 0; i < 10; i++) {
            r.ctrl.human_input(Source::Web, 0, 1.0f, raw, r.t);
            o = r.step();
        }
        s = r.ctrl.state();
        CHECK_NEAR(s.cmd_v, 0.33, 0.02);  // 1.5 m/s^2 * 0.22 s
        CHECK(o.pwm_l <= 0.8 + 1e-9);
        // 看门狗：0.3 秒没有新指令
        r.step(20);
        s = r.ctrl.state();
        CHECK(s.watchdog && s.cmd_v == 0 && s.throttle == 0);
        CHECK(r.has_event("watchdog"));
    }
    {
        Rig r;
        RawAxes raw;
        r.ctrl.human_input(Source::Web, 1.0f, 0, raw, r.t);  // 原地左转
        auto o = r.step(5);
        CHECK(o.pwm_r > 0 && o.pwm_l < 0);
        r.ctrl.set_estop(true);
        r.ctrl.human_input(Source::Web, 1.0f, 1.0f, raw, r.t);
        o = r.step();
        CHECK(!o.enable && o.pwm_l == 0 && o.pwm_r == 0);
        CHECK(r.ctrl.state().steer == 0);
    }
    {
        // 手柄优先于网页
        Rig r;
        RawAxes raw;
        r.ctrl.set_gamepad_connected(true);
        r.ctrl.human_input(Source::Gamepad, 0, 0.5f, raw, r.t);
        r.ctrl.human_input(Source::Web, 0, -0.5f, raw, r.t);
        r.step();
        CHECK(r.ctrl.state().src == Source::Gamepad && r.ctrl.state().throttle == 0.5f);
        // 手柄松开时网页生效
        r.ctrl.human_input(Source::Gamepad, 0, 0, raw, r.t);
        r.ctrl.human_input(Source::Web, 0, -0.5f, raw, r.t);
        r.step();
        CHECK(r.ctrl.state().src == Source::Web && r.ctrl.state().throttle == -0.5f);
        // 手柄断开不算超时（手柄状态是持续的），但断开后清零
        r.ctrl.set_gamepad_connected(false);
        r.step(20);
        CHECK(r.ctrl.state().throttle == 0);
    }
    {
        // auto_steer：方向来自模型，油门来自人；只有打方向才算接管
        Rig r;
        RawAxes raw;
        r.ctrl.set_mode(Mode::AutoSteer);
        NnOutput nn;
        nn.valid = true;
        nn.steer = 0.3f;
        nn.throttle = 0.9f;
        r.ctrl.nn_input(nn, r.t);
        r.ctrl.human_input(Source::Web, 0, 0.6f, raw, r.t);
        r.step();
        ControlState s = r.ctrl.state();
        CHECK(s.steer == 0.3f && s.throttle == 0.6f && !s.takeover);
        r.ctrl.nn_input(nn, r.t);
        r.ctrl.human_input(Source::Web, -0.5f, 0.6f, raw, r.t);
        r.step();
        s = r.ctrl.state();
        CHECK(s.takeover && s.steer == -0.5f);
        // 松手 1 秒后交还
        for (int i = 0; i < 60; i++) {
            r.ctrl.nn_input(nn, r.t);
            r.ctrl.human_input(Source::Web, 0, 0.6f, raw, r.t);
            r.step();
        }
        s = r.ctrl.state();
        CHECK(!s.takeover && s.steer == 0.3f);
        // 模型超时 → 停车
        r.step(20);
        CHECK(r.ctrl.state().watchdog);
    }
    {
        // auto：模型想停车时油门输出不会精确为 0（受阻概率接近 1 时常见 0.04–0.09）。
        // 不处理的话，电机死区补偿会把它放大成缓慢前蹭
        Rig r;
        r.ctrl.set_mode(Mode::Auto);
        NnOutput nn;
        nn.valid = true;
        nn.steer = 0.0f;
        nn.throttle = 0.06f;
        nn.blocked = 1.0f;
        Controller::Output o;
        for (int i = 0; i < 50; i++) {
            r.ctrl.nn_input(nn, r.t);
            o = r.step();
        }
        CHECK(o.pwm_l == 0 && o.pwm_r == 0);
        CHECK(r.ctrl.state().throttle == 0 && r.ctrl.state().cmd_v == 0);
        CHECK(r.ctrl.state().nn.throttle == 0.06f);  // 记录的模型原始输出不变
        // 正常的油门不受影响
        nn.throttle = 0.5f;
        for (int i = 0; i < 20; i++) {
            r.ctrl.nn_input(nn, r.t);
            o = r.step();
        }
        CHECK(o.pwm_l > 0 && r.ctrl.state().throttle == 0.5f);
        CHECK(!r.ctrl.state().blocked_gate);  // 受阻停车默认关闭
    }
    {
        // 人的小油门是有意的，不受模型油门死区影响
        Rig r;
        RawAxes raw;
        Controller::Output o;
        for (int i = 0; i < 20; i++) {
            r.ctrl.human_input(Source::Web, 0, 0.06f, raw, r.t);
            o = r.step();
        }
        CHECK(o.pwm_l > 0 && r.ctrl.state().throttle == 0.06f);
    }
    {
        // auto 受阻禁止前进：迟滞、只拦前进、接管时重新计时
        Rig r;
        r.cfg.set("auto_blocked_stop", "0.8");
        r.cfg.set("auto_blocked_release", "0.5");
        r.ctrl.reload_params();
        r.ctrl.set_mode(Mode::Auto);
        NnOutput nn;
        nn.valid = true;
        nn.steer = 0.2f;
        nn.throttle = 0.5f;
        nn.blocked = 0.9f;
        Controller::Output o;
        for (int i = 0; i < 60; i++) {
            r.ctrl.nn_input(nn, r.t);
            o = r.step();
        }
        ControlState s = r.ctrl.state();
        CHECK(s.blocked_gate && s.throttle == 0 && s.cmd_v == 0 && s.steer == 0.2f);
        CHECK(r.has_event("blocked"));
        CHECK_NEAR(s.blocked_gate_s, 1.18, 0.03);  // 第一拍进入，之后 59 拍
        nn.blocked = 0.6f;  // 迟滞：在 0.5~0.8 之间保持
        r.ctrl.nn_input(nn, r.t);
        r.step();
        CHECK(r.ctrl.state().blocked_gate);
        nn.throttle = -0.4f;  // 允许后退
        r.ctrl.nn_input(nn, r.t);
        r.step();
        CHECK(r.ctrl.state().throttle == -0.4f);
        // 接管：人在开，计时重新开始
        RawAxes raw;
        r.ctrl.human_input(Source::Web, 0.5f, 0, raw, r.t);
        r.ctrl.nn_input(nn, r.t);
        r.step();
        CHECK(r.ctrl.state().takeover && r.ctrl.state().blocked_gate_s < 0.03);
        nn.blocked = 0.4f;
        nn.throttle = 0.5f;
        r.ctrl.nn_input(nn, r.t);
        r.step();
        CHECK(!r.ctrl.state().blocked_gate && r.has_event("blocked_clear"));
        // 切换模式时复位
        nn.blocked = 0.9f;
        r.ctrl.nn_input(nn, r.t);
        r.step();
        r.ctrl.set_mode(Mode::Manual);
        r.step();
        CHECK(!r.ctrl.state().blocked_gate);
        // 受阻输出没训练过的模型（blocked_valid=false）：不门控
        r.step(20);  // 等前面网页接管的指令过期，免得又算接管
        r.ctrl.set_mode(Mode::Auto);
        nn.blocked_valid = false;
        nn.throttle = 0.5f;
        for (int i = 0; i < 10; i++) {
            r.ctrl.nn_input(nn, r.t);
            r.step();
        }
        CHECK(!r.ctrl.state().blocked_gate && r.ctrl.state().throttle == 0.5f);
        // 规则打开了却不生效：提示一次，不刷屏
        int untrained = 0;
        for (const auto& e : r.events) untrained += e.first == "blocked_untrained";
        CHECK(untrained == 1);
    }
    {
        // 电池：持续低于截止电压 3 秒后断电
        Rig r;
        RawAxes raw;
        Controller::Output o;
        for (int i = 0; i < 300; i++) {
            r.ctrl.human_input(Source::Web, 0, 0.5f, raw, r.t);
            o = r.step(1, 9.0);
        }
        CHECK(!o.enable && r.ctrl.state().battery_cut && r.has_event("battery_cutoff"));
        CHECK(r.has_event("battery_low"));
    }
}

static void test_skills() {
    SkillRunner sk;
    std::string err;
    CHECK(!sk.start("a", "fly", {}, &err));
    CHECK(!sk.start("a", "drive_for", {{"distance_m", 9}}, &err));
    CHECK(sk.start("a", "drive_for", {{"distance_m", 0.2}, {"speed", 0.2}}, &err));
    std::vector<SkillResult> results;
    sk.set_result_handler([&](const SkillResult& r) { results.push_back(r); });
    // 用理想运动学模拟：指令即速度
    SkillRunner::Ctx c;
    c.mode = Mode::Agent;
    c.v_max = 0.5;
    c.w_max = 3.0;
    c.odom.measured = true;
    for (int i = 0; i < 500 && sk.busy(); i++) {
        c.now += 20000000LL;
        SkillRunner::Cmd cmd = sk.step(c);
        double v = cmd.throttle * c.v_max, w = cmd.steer * c.w_max;
        c.odom.distance += v * 0.02;
        c.odom.heading_total += w * 0.02;
        c.odom.pose.theta = wrap_angle(c.odom.pose.theta + w * 0.02);
    }
    CHECK(results.size() == 1 && results[0].state == "succeeded");
    CHECK_NEAR(c.odom.distance, 0.2, 0.01);
    // 急停中止
    CHECK(sk.start("b", "turn", {{"angle_deg", 180}}, &err));
    c.now += 20000000LL;
    sk.step(c);
    c.estop = true;
    sk.step(c);
    CHECK(results.size() == 2 && results[1].state == "aborted" && results[1].detail["reason"] == "estop");
    // follow_model：模型油门死区与 auto 模式一致
    c.estop = false;
    c.nn.valid = true;
    c.nn.steer = 0.1f;
    c.nn.throttle = 0.06f;
    c.nn.blocked = 0.0f;
    c.nn_deadband = 0.1;
    CHECK(sk.start("c", "follow_model", {{"seconds", 1}, {"max_speed", 0.3}}, &err));
    c.now += 20000000LL;
    SkillRunner::Cmd fc = sk.step(c);
    CHECK(fc.active && fc.throttle == 0 && fc.steer == 0.1f);
    c.nn.throttle = 0.9f;  // 正常油门按 max_speed 限幅：0.3 / 0.5 = 0.6
    c.now += 20000000LL;
    fc = sk.step(c);
    CHECK(fc.active && std::fabs(fc.throttle - 0.6f) < 1e-6f);
    // 受阻输出没训练过时，技能不因 blocked 失败
    c.nn.blocked = 0.95f;
    c.nn.blocked_valid = false;
    c.now += 20000000LL;
    fc = sk.step(c);
    CHECK(fc.active && results.size() == 2);
    c.nn.blocked_valid = true;  // 训练过的受阻输出照常让技能失败
    c.now += 20000000LL;
    sk.step(c);
    CHECK(results.size() == 3 && results[2].state == "failed" && results[2].detail["reason"] == "blocked");
}

namespace {
// 造一个假手柄：给定有哪些轴和范围
GamepadMapper make_pad(const std::vector<std::pair<int, GamepadMapper::AxisRange>>& axes) {
    GamepadMapper m;
    m.configure([&](int code, GamepadMapper::AxisRange* r) {
        for (const auto& a : axes)
            if (a.first == code) {
                *r = a.second;
                return true;
            }
        return false;
    });
    return m;
}
}  // namespace

static void test_gamepad() {
    float steer = 9, throttle = 9;
    std::vector<GamepadButton> pressed;
    auto on_button = [&](GamepadButton b) { pressed.push_back(b); };
    {
        // USB/xpad 式：摇杆 ±32767，扳机 Z/RZ 0..1023
        GamepadMapper::AxisRange stick{-32768, 32767, 128}, trig{0, 1023, 0};
        GamepadMapper m = make_pad({{ABS_X, stick}, {ABS_Y, stick}, {ABS_RX, stick}, {ABS_RY, stick},
                                    {ABS_Z, trig}, {ABS_RZ, trig}});
        CHECK(m.feed(EV_ABS, ABS_X, 32767, on_button));  // 左摇杆推到最右
        m.output(&steer, &throttle);
        CHECK_NEAR(steer, -1.0, 1e-3);  // 向右是负转向
        CHECK_NEAR(m.raw().lx, 1.0, 1e-3);
        m.feed(EV_ABS, ABS_X, 0, on_button);
        m.output(&steer, &throttle);
        CHECK(steer == 0);  // 在死区内
        m.feed(EV_ABS, ABS_Y, -32768, on_button);  // 左摇杆向上
        CHECK_NEAR(m.raw().ly, 1.0, 1e-3);
        m.feed(EV_ABS, ABS_RZ, 512, on_button);  // 右扳机半程：前进一半
        m.output(&steer, &throttle);
        CHECK_NEAR(throttle, 0.5, 0.01);
        CHECK_NEAR(m.raw().rt, 0.5, 0.01);
        m.feed(EV_ABS, ABS_RZ, 0, on_button);
        m.feed(EV_ABS, ABS_Z, 1023, on_button);  // 左扳机按到底：全速后退
        m.output(&steer, &throttle);
        CHECK_NEAR(throttle, -1.0, 1e-3);
        m.feed(EV_ABS, ABS_Z, 0, on_button);
        m.feed(EV_ABS, ABS_RY, -32768, on_button);  // 扳机都松开时右摇杆向上也能前进
        m.output(&steer, &throttle);
        CHECK_NEAR(throttle, 1.0, 1e-3);
        m.feed(EV_ABS, ABS_RY, 0, on_button);
        m.output(&steer, &throttle);
        CHECK(throttle == 0);
        // 十字键
        m.feed(EV_ABS, ABS_HAT0X, -1, on_button);
        m.output(&steer, &throttle);
        CHECK(steer == 1.0f);
        // 按键：只认按下，不认松开
        m.feed(EV_KEY, BTN_EAST, 1, on_button);
        m.feed(EV_KEY, BTN_EAST, 0, on_button);
        m.feed(EV_KEY, BTN_SOUTH, 1, on_button);
        m.feed(EV_KEY, BTN_START, 1, on_button);
        CHECK(pressed.size() == 3 && pressed[0] == GamepadButton::Estop &&
              pressed[1] == GamepadButton::RecordToggle && pressed[2] == GamepadButton::EstopClear);
        std::vector<int> codes = m.axis_codes();
        CHECK(codes.size() == 6);
    }
    {
        // 蓝牙 hid-generic 式：摇杆 0..65535，右摇杆在 Z/RZ，扳机 GAS/BRAKE 0..1023
        GamepadMapper::AxisRange stick{0, 65535, 0}, trig{0, 1023, 0};
        GamepadMapper m = make_pad({{ABS_X, stick}, {ABS_Y, stick}, {ABS_Z, stick}, {ABS_RZ, stick},
                                    {ABS_GAS, trig}, {ABS_BRAKE, trig}});
        CHECK(m.describe().find("GAS/BRAKE") != std::string::npos);
        m.feed(EV_ABS, ABS_X, 32768, on_button);
        m.feed(EV_ABS, ABS_Y, 32768, on_button);
        m.feed(EV_ABS, ABS_Z, 32768, on_button);
        m.feed(EV_ABS, ABS_RZ, 32768, on_button);
        m.output(&steer, &throttle);
        CHECK(std::fabs(steer) < 0.001f && std::fabs(throttle) < 0.001f);
        m.feed(EV_ABS, ABS_GAS, 300, on_button);  // 右扳机（GAS）一部分
        m.output(&steer, &throttle);
        CHECK_NEAR(throttle, 300.0 / 1023, 0.01);
        m.feed(EV_ABS, ABS_Z, 65535, on_button);  // 右摇杆 X 不影响油门和转向
        m.output(&steer, &throttle);
        CHECK_NEAR(throttle, 300.0 / 1023, 0.01);
        CHECK(std::fabs(steer) < 0.001f && m.raw().rx > 0.99f);
        m.feed(EV_ABS, ABS_GAS, 0, on_button);
        m.feed(EV_ABS, ABS_BRAKE, 700, on_button);
        m.output(&steer, &throttle);
        CHECK_NEAR(throttle, -700.0 / 1023, 0.01);
        m.feed(EV_ABS, ABS_BRAKE, 0, on_button);
        m.feed(EV_ABS, ABS_RZ, 0, on_button);  // 右摇杆（RZ）向上
        m.output(&steer, &throttle);
        CHECK_NEAR(throttle, 1.0, 1e-3);
    }
    {
        // 只有数字扳机（读数只有 0 和满）的手柄：右摇杆 Y 为主
        GamepadMapper::AxisRange stick{-32768, 32767, 0}, trig{0, 255, 0};
        GamepadMapper m = make_pad({{ABS_X, stick}, {ABS_Y, stick}, {ABS_RX, stick}, {ABS_RY, stick},
                                    {ABS_Z, trig}, {ABS_RZ, trig}});
        m.feed(EV_ABS, ABS_RZ, 255, on_button);
        m.feed(EV_ABS, ABS_RY, 16384, on_button);  // 右摇杆向下一半：后退
        m.output(&steer, &throttle);
        CHECK(throttle < -0.45f && throttle > -0.55f);
        m.feed(EV_ABS, ABS_RY, 0, on_button);
        m.output(&steer, &throttle);
        CHECK_NEAR(throttle, 1.0, 1e-3);  // 摇杆回中，扳机还按着
    }
    {
        // 没有右摇杆和扳机的简易手柄不崩溃
        GamepadMapper::AxisRange stick{-128, 127, 0};
        GamepadMapper m = make_pad({{ABS_X, stick}, {ABS_Y, stick}});
        CHECK(!m.feed(EV_ABS, ABS_RZ, 100, on_button));
        m.output(&steer, &throttle);
        CHECK(throttle == 0);
    }
}

static void test_clock() {
    const int64_t t2021 = 1609502400;            // 2021-01-01 12:00 UTC，板子掉电后的时间
    const double phone = 1797636600000.0;        // 2026-12-19
    CHECK(clock_should_set(t2021, phone));
    CHECK(!clock_should_set(1797636000, phone));          // 系统时间已经是 2026 年（联网对过时）：不动
    CHECK(!clock_should_set(t2021, 1500000000000.0));     // 手机时间不像话（2017 年）
    CHECK(!clock_should_set(t2021, 5e12));                // 2128 年
    CHECK(!clock_should_set(t2021, NAN));
    CHECK(!clock_should_set(1735689500, 1735689550000.0));  // 只差几十秒：不值得跳
    CHECK(!clock_should_set(1735600000, 1735500000000.0));  // 手机比车早：只往后调，不往回拨

    int saved = utc_offset_min();
    set_utc_offset_min(480);
    std::string w = wall_iso8601();
    CHECK(w.size() == 25 && w.substr(19) == "+08:00" && w.substr(0, 10) == local_date());
    auto utc8_date = [] {
        time_t t = time(nullptr) + 8 * 3600;
        struct tm g {};
        gmtime_r(&t, &g);
        char d[16];
        strftime(d, sizeof(d), "%Y-%m-%d", &g);
        return std::string(d);
    };
    std::string before = utc8_date(), ld = local_date(), after = utc8_date();  // 前后各取一次，防止正好跨天
    CHECK(ld == before || ld == after);
    set_utc_offset_min(-330);
    CHECK(wall_iso8601().substr(19) == "-05:30");
    set_utc_offset_min(saved);
}

static void test_mounts() {
    std::string t =
        "/dev/root / ext4 rw,relatime 0 0\n"
        "/dev/sda1 /mnt/udisk vfat rw,noatime,fmask=0022 0 0\n"
        "/dev/sdb1 /mnt/my\\040disk exfat ro,noatime 0 0\n";
    MountEntry m;
    CHECK(find_mount(t, "/mnt/udisk", &m) && m.source == "/dev/sda1" && m.fstype == "vfat" && m.rw);
    CHECK(find_mount(t, "/mnt/udisk/", &m) && m.target == "/mnt/udisk");
    CHECK(!find_mount(t, "/mnt", &m));                // 父目录不是挂载点
    CHECK(!find_mount(t, "/mnt/udisk/foxcar", &m));   // 子目录也不是
    CHECK(find_mount(t, "/mnt/my disk", &m) && !m.rw && m.fstype == "exfat");
    CHECK(find_mount(t + "tmpfs /mnt/udisk tmpfs ro 0 0\n", "/mnt/udisk", &m) && m.fstype == "tmpfs" && !m.rw);
    CHECK(!find_mount("", "/mnt/udisk", &m));
    CHECK(!find_mount("坏行\n/dev/sda1 /mnt/udisk\n", "/mnt/udisk", &m));
}

static void test_recorder_storage() {
    char tmpl[] = "/tmp/foxcar-rec-XXXXXX";
    std::string base = mkdtemp(tmpl);
    std::string internal = base + "/data", usb = base + "/udisk";
    mkdirs(internal);
    mkdirs(usb);
    std::string mounts = "/dev/root / ext4 rw 0 0\n";  // 先没插 U 盘：/mnt/udisk 只是个空目录
    Recorder r(internal, usb, 16);
    r.set_mounts_reader([&] { return mounts; });
    std::vector<std::string> events;
    r.set_event_handler([&](const std::string&, const std::string& code, const std::string&) { events.push_back(code); });
    auto jpeg = std::make_shared<const std::vector<uint8_t>>(std::vector<uint8_t>{0xff, 0xd8, 0xff, 0xd9});
    auto record = [&](int frames, Recorder::StartInfo* si, std::string* err) {
        bool ok = r.start(nlohmann::ordered_json::object(), si, err);
        for (int i = 0; ok && i < frames; i++) {
            while (!r.add(jpeg, nlohmann::ordered_json{{"t_ns", i}})) usleep(1000);  // 队列满了等一下
        }
        r.stop();
        return ok;
    };
    std::string date = local_date(), err;
    Recorder::StartInfo a, b, c, d;

    CHECK(!r.usb_status().mounted);
    CHECK(r.choose_target().storage == "internal" && r.choose_target().note.empty());
    CHECK(record(3, &a, &err));
    CHECK(a.storage == "internal" && a.session == date + "_001" && a.path == internal + "/" + a.session);
    CHECK(!is_dir(usb + "/foxcar"));  // 没挂载就绝不往挂载点里写

    mounts += "/dev/sda1 " + usb + " vfat rw,noatime 0 0\n";
    Recorder::UsbStatus u = r.usb_status();
    CHECK(u.mounted && u.writable && u.fstype == "vfat" && u.root == usb + "/foxcar" && u.free_bytes > 0);
    CHECK(record(5, &b, &err));
    CHECK(b.storage == "usb" && b.session == date + "_002" && b.path == usb + "/foxcar/" + b.session && b.note.empty());
    CHECK(file_exists(b.path + "/frames/000000004.jpg") && file_exists(b.path + "/log.jsonl"));
    std::string text;
    CHECK(read_file(b.path + "/meta.json", text) && nlohmann::json::parse(text)["frames"] == 5);

    // 列表跨两个存储，按会话名排序；同一个名字两边都有时各列一条
    mkdirs(internal + "/" + b.session + "/frames");
    auto list = r.list();
    CHECK(list.size() == 3 && list[0].id == a.session && list[0].storage == "internal");
    CHECK(list[1].id == b.session && list[2].id == b.session && list[1].storage != list[2].storage);
    CHECK(r.find_session(b.session) == b.path);  // 不指定时先找 U 盘
    CHECK(r.find_session(b.session, "internal") == internal + "/" + b.session);
    CHECK(r.find_session(a.session, "usb").empty());
    CHECK(r.remove(b.session, "internal", &err) && is_dir(b.path));
    CHECK(!r.remove(b.session, "nas", &err));
    CHECK(!r.remove(a.session, "usb", &err) && err == "没有这个会话");

    // U 盘上的会话搬走后再录，编号接着往后排，不会和搬到 PC 上的重名
    CHECK(r.remove(b.session, "usb", &err) && !is_dir(b.path));
    CHECK(record(1, &c, &err) && c.storage == "usb" && c.session == date + "_003");

    // 只读挂载：录到车上，并说明原因
    mounts = "/dev/root / ext4 rw 0 0\n/dev/sda1 " + usb + " vfat ro 0 0\n";
    CHECK(record(1, &d, &err) && d.storage == "internal" && d.session == date + "_004");
    CHECK(d.note.find("只读") != std::string::npos);
    CHECK(r.list().size() == 3);  // 只读的 U 盘照样列出（_003）

    // 拔掉：U 盘上的会话不再列出
    mounts = "/dev/root / ext4 rw 0 0\n";
    list = r.list();
    CHECK(list.size() == 2 && list[0].storage == "internal" && list[1].storage == "internal");

    // FAT 文件系统上满一段自动接着录下一个会话（exFAT 也分段，ext4 不分）
    mounts = "/dev/root / ext4 rw 0 0\n/dev/sda1 " + usb + " exfat rw 0 0\n";
    r.set_fat_max_frames(4);
    events.clear();
    Recorder::StartInfo e;
    CHECK(record(10, &e, &err) && e.storage == "usb" && e.session == date + "_005");
    std::string s6 = usb + "/foxcar/" + date + "_006", s7 = usb + "/foxcar/" + date + "_007";
    CHECK(file_exists(e.path + "/frames/000000003.jpg") && !file_exists(e.path + "/frames/000000004.jpg"));
    CHECK(file_exists(s6 + "/frames/000000003.jpg") && file_exists(s7 + "/frames/000000001.jpg"));
    CHECK(read_file(s6 + "/meta.json", text));
    nlohmann::json m6 = nlohmann::json::parse(text, nullptr, false);
    CHECK(m6.is_object() && m6["frames"] == 4 && m6["continued_from"] == date + "_005" && m6["session"] == date + "_006");
    CHECK(read_file(s7 + "/meta.json", text) && nlohmann::json::parse(text)["frames"] == 2);
    CHECK(std::count(events.begin(), events.end(), "record_split") == 2 && r.session() == date + "_007");
    mounts = "/dev/root / ext4 rw 0 0\n/dev/sda1 " + usb + " ext4 rw 0 0\n";
    Recorder::StartInfo f;
    CHECK(record(10, &f, &err) && f.storage == "usb" && r.session() == f.session && r.frames() == 10);

    // .last_session 每个日期记一行：板子时间在两个日期之间来回跳，编号也不会从 1 重来
    remove_tree(usb + "/foxcar");
    remove_tree(internal);
    mkdirs(internal);
    write_file(internal + "/.last_session", "2021-01-01_007\n" + date + "_010\n");
    Recorder::StartInfo g;
    CHECK(record(1, &g, &err) && g.session == date + "_011");
    CHECK(read_file(internal + "/.last_session", text) && text.find("2021-01-01_007\n") != std::string::npos &&
          text.find(date + "_011\n") != std::string::npos && text.find(date + "_010") == std::string::npos);

    // 停止不等写盘：request_stop 立即返回，写完后 active() 变成 false 并发 record_stop
    events.clear();
    Recorder::StartInfo h;
    CHECK(r.start(nlohmann::ordered_json::object(), &h, &err));
    for (int i = 0; i < 5; i++) r.add(jpeg, nlohmann::ordered_json{{"t_ns", i}});
    r.request_stop();
    CHECK(!r.add(jpeg, nlohmann::ordered_json{{"t_ns", 9}}));  // 请求停止后不再收帧
    for (int k = 0; k < 200 && r.active(); k++) usleep(5000);
    CHECK(!r.active() && r.frames() == 5 && std::count(events.begin(), events.end(), "record_stop") == 1);
    CHECK(read_file(h.path + "/meta.json", text) && nlohmann::json::parse(text)["frames"] == 5);
    r.stop();
    remove_tree(base);
}

int main() {
    test_crypto();
    test_config();
    test_gpio_parse();
    test_tar();
    test_image();
    test_controller();
    test_skills();
    test_gamepad();
    test_clock();
    test_mounts();
    test_recorder_storage();
    printf("%d 项检查，%d 项失败\n", g_checks, g_failed);
    return g_failed ? 1 : 0;
}

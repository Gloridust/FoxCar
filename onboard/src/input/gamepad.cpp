#include "input/gamepad.hpp"

#include <fcntl.h>
#include <linux/input.h>
#include <poll.h>
#include <sys/ioctl.h>
#include <unistd.h>

#include <cerrno>
#include <cmath>
#include <cstring>

#include "common/log.hpp"
#include "common/util.hpp"

namespace fc {

namespace {

bool test_bit(const unsigned long* bits, int bit) {
    const int per = static_cast<int>(sizeof(unsigned long) * 8);
    return (bits[bit / per] >> (bit % per)) & 1UL;
}

struct Caps {
    unsigned long ev[(EV_MAX + 1) / (sizeof(unsigned long) * 8) + 1] = {0};
    unsigned long key[(KEY_MAX + 1) / (sizeof(unsigned long) * 8) + 1] = {0};
    unsigned long abs[(ABS_MAX + 1) / (sizeof(unsigned long) * 8) + 1] = {0};
};

bool read_caps(int fd, Caps* c) {
    if (ioctl(fd, EVIOCGBIT(0, sizeof(c->ev)), c->ev) < 0) return false;
    ioctl(fd, EVIOCGBIT(EV_KEY, sizeof(c->key)), c->key);
    ioctl(fd, EVIOCGBIT(EV_ABS, sizeof(c->abs)), c->abs);
    return true;
}

// 像手柄：有左摇杆 X/Y，且有手柄按键（BTN_SOUTH 或 BTN_GAMEPAD 段的任一键）
bool looks_like_gamepad(int fd) {
    Caps c;
    if (!read_caps(fd, &c)) return false;
    if (!test_bit(c.ev, EV_ABS) || !test_bit(c.ev, EV_KEY)) return false;
    if (!test_bit(c.abs, ABS_X) || !test_bit(c.abs, ABS_Y)) return false;
    for (int k = BTN_GAMEPAD; k <= BTN_THUMBR; k++)
        if (test_bit(c.key, k)) return true;
    return test_bit(c.key, BTN_JOYSTICK);
}

float norm_stick(int v, int min, int max, int flat) {
    double mid = (min + max) / 2.0, half = (max - min) / 2.0;
    if (half <= 0) return 0;
    double x = (v - mid) / half;
    double f = flat / half;
    if (std::fabs(x) <= f) return 0;
    x = (std::fabs(x) - f) / (1 - f) * (x > 0 ? 1 : -1);
    return static_cast<float>(clamp(x, -1.0, 1.0));
}

float norm_trigger(int v, int min, int max) {
    if (max <= min) return 0;
    return static_cast<float>(clamp((v - min) / static_cast<double>(max - min), 0.0, 1.0));
}

}  // namespace

std::string Gamepad::name() const {
    std::lock_guard<std::mutex> lock(mu_);
    return name_;
}

void Gamepad::start(const Handlers& h) {
    if (setting_ == "none") return;
    h_ = h;
    running_ = true;
    thread_ = std::thread([this] { loop(); });
}

void Gamepad::stop() {
    if (running_.exchange(false) && thread_.joinable()) thread_.join();
    if (fd_ >= 0) ::close(fd_);
    fd_ = -1;
}

std::string Gamepad::find_device() const {
    if (starts_with(setting_, "/dev/")) return file_exists(setting_) ? setting_ : "";
    for (const auto& name : list_dir("/dev/input")) {
        if (!starts_with(name, "event")) continue;
        std::string path = "/dev/input/" + name;
        int fd = ::open(path.c_str(), O_RDONLY | O_NONBLOCK | O_CLOEXEC);
        if (fd < 0) continue;
        bool ok = looks_like_gamepad(fd);
        ::close(fd);
        if (ok) return path;
    }
    return "";
}

bool Gamepad::open_device(const std::string& path) {
    int fd = ::open(path.c_str(), O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) return false;
    Caps c;
    if (!read_caps(fd, &c)) {
        ::close(fd);
        return false;
    }
    char name[128] = "gamepad";
    ioctl(fd, EVIOCGNAME(sizeof(name) - 1), name);
    auto setup = [&](Axis& a, int code) {
        a = Axis();
        if (code < 0 || !test_bit(c.abs, code)) return;
        input_absinfo info{};
        if (ioctl(fd, EVIOCGABS(code), &info) < 0) return;
        a.code = code;
        a.min = info.minimum;
        a.max = info.maximum;
        a.flat = info.flat;
        a.present = true;
    };
    // 轴编码适配：
    //   xpad（USB）：右摇杆 RX/RY，扳机 Z/RZ
    //   hid-generic（蓝牙 Xbox）：右摇杆 Z/RZ，扳机 GAS/BRAKE
    bool gas = test_bit(c.abs, ABS_GAS) || test_bit(c.abs, ABS_BRAKE);
    bool rxy = test_bit(c.abs, ABS_RX) && test_bit(c.abs, ABS_RY);
    setup(lx_, ABS_X);
    setup(ly_, ABS_Y);
    if (gas) {
        setup(rt_, ABS_GAS);
        setup(lt_, ABS_BRAKE);
        setup(rx_, rxy ? ABS_RX : ABS_Z);
        setup(ry_, rxy ? ABS_RY : ABS_RZ);
    } else {
        setup(rt_, ABS_RZ);
        setup(lt_, ABS_Z);
        setup(rx_, ABS_RX);
        setup(ry_, ABS_RY);
    }
    // 静止时扳机读数在最小值附近；有的驱动扳机范围是 -32768..32767
    {
        std::lock_guard<std::mutex> lock(mu_);
        fd_ = fd;
        name_ = name;
        path_ = path;
    }
    raw_ = RawAxes();
    raw_.valid = true;
    analog_trigger_seen_ = false;
    LOGI("手柄已连接：%s（%s）右摇杆=%s 扳机=%s", name, path.c_str(), rx_.present ? "有" : "无",
         rt_.present ? (gas ? "GAS/BRAKE" : "Z/RZ") : "无");
    return true;
}

void Gamepad::loop() {
    while (running_) {
        if (fd_ < 0) {
            std::string path = find_device();
            if (path.empty() || !open_device(path)) {
                for (int i = 0; i < 20 && running_; i++) usleep(100 * 1000);  // 2 秒后再找
                continue;
            }
            connected_ = true;
            if (h_.on_connection) h_.on_connection(true, name());
        }
        handle_events();
        if (fd_ < 0) {
            connected_ = false;
            if (h_.on_connection) h_.on_connection(false, "");
        }
    }
}

void Gamepad::handle_events() {
    pollfd pfd{fd_, POLLIN, 0};
    int r = poll(&pfd, 1, 200);
    if (r < 0 && errno != EINTR) return;
    if (r > 0 && (pfd.revents & (POLLERR | POLLHUP | POLLNVAL))) {
        LOGW("手柄断开：%s", path_.c_str());
        ::close(fd_);
        std::lock_guard<std::mutex> lock(mu_);
        fd_ = -1;
        return;
    }
    if (r <= 0) return;
    input_event evs[64];
    bool axes_changed = false;
    for (;;) {
        ssize_t n = ::read(fd_, evs, sizeof(evs));
        if (n < 0) {
            if (errno == EAGAIN || errno == EINTR) break;
            LOGW("手柄读取失败（%s），视为断开", strerror(errno));
            ::close(fd_);
            std::lock_guard<std::mutex> lock(mu_);
            fd_ = -1;
            return;
        }
        int count = static_cast<int>(n / sizeof(input_event));
        for (int i = 0; i < count; i++) {
            const input_event& e = evs[i];
            if (e.type == EV_ABS) {
                auto stick = [&](const Axis& a, float* out, bool invert) {
                    if (a.present && e.code == a.code) {
                        float v = norm_stick(e.value, a.min, a.max, a.flat);
                        *out = invert ? -v : v;
                        axes_changed = true;
                    }
                };
                stick(lx_, &raw_.lx, false);
                stick(ly_, &raw_.ly, true);  // evdev 向上为负，统一成向上为正
                stick(rx_, &raw_.rx, false);
                stick(ry_, &raw_.ry, true);
                auto trig = [&](const Axis& a, float* out) {
                    if (a.present && e.code == a.code) {
                        *out = norm_trigger(e.value, a.min, a.max);
                        if (*out > 0.1f && *out < 0.9f) analog_trigger_seen_ = true;
                        axes_changed = true;
                    }
                };
                trig(lt_, &raw_.lt);
                trig(rt_, &raw_.rt);
                // 十字键当作数字方向，方便没有摇杆的手柄
                if (e.code == ABS_HAT0X) {
                    raw_.lx = static_cast<float>(e.value);
                    axes_changed = true;
                }
            } else if (e.type == EV_KEY && e.value == 1) {
                if (!h_.on_button) continue;
                switch (e.code) {
                    case BTN_SOUTH: h_.on_button(Button::RecordToggle); break;
                    case BTN_EAST: h_.on_button(Button::Estop); break;
                    case BTN_NORTH: h_.on_button(Button::ToggleAuto); break;
                    case BTN_WEST: h_.on_button(Button::ToggleAutoSteer); break;
                    case BTN_START: h_.on_button(Button::EstopClear); break;
                    default: break;
                }
            } else if (e.type == EV_SYN && e.code == SYN_DROPPED) {
                axes_changed = true;
            }
        }
    }
    if (axes_changed && h_.on_axes) {
        float trig = raw_.rt - raw_.lt;
        float throttle;
        if (analog_trigger_seen_) {
            // 模拟扳机为主；两个扳机都松开时右摇杆 Y 也能当油门
            throttle = std::fabs(trig) > 0.02f ? trig : raw_.ry;
        } else {
            // 还没见过扳机的中间值（数字扳机或没有扳机）：右摇杆 Y 为主
            throttle = std::fabs(raw_.ry) > 0.02f ? raw_.ry : trig;
        }
        float steer = -raw_.lx;  // 摇杆向右为正，steer 左转为正
        h_.on_axes(steer, clamp(throttle, -1.0f, 1.0f), raw_);
    }
}

}  // namespace fc

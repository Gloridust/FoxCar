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

// ------------------------------------------------------------------ 映射

void GamepadMapper::configure(const AxisQuery& query) {
    auto setup = [&](Axis& a, int code) {
        a = Axis();
        AxisRange r;
        if (code < 0 || !query(code, &r)) return;
        a.code = code;
        a.min = r.min;
        a.max = r.max;
        a.flat = r.flat;
        a.present = true;
    };
    AxisRange probe;
    // 轴编码适配：
    //   xpad（USB）、hid-microsoft：右摇杆 RX/RY，扳机 Z/RZ
    //   hid-generic（蓝牙 Xbox）：右摇杆 Z/RZ，扳机 GAS/BRAKE
    gas_brake_ = query(ABS_GAS, &probe) || query(ABS_BRAKE, &probe);
    bool rxy = query(ABS_RX, &probe) && query(ABS_RY, &probe);
    setup(lx_, ABS_X);
    setup(ly_, ABS_Y);
    if (gas_brake_) {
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
    raw_ = RawAxes();
    raw_.valid = true;
    analog_trigger_seen_ = false;
}

bool GamepadMapper::feed(int type, int code, int value, const ButtonFn& on_button) {
    if (type == EV_ABS) {
        bool changed = false;
        auto stick = [&](const Axis& a, float* out, bool invert) {
            if (a.present && code == a.code) {
                float v = norm_stick(value, a.min, a.max, a.flat);
                *out = invert ? -v : v;
                changed = true;
            }
        };
        stick(lx_, &raw_.lx, false);
        stick(ly_, &raw_.ly, true);  // evdev 向上为负，统一成向上为正
        stick(rx_, &raw_.rx, false);
        stick(ry_, &raw_.ry, true);
        auto trig = [&](const Axis& a, float* out) {
            if (a.present && code == a.code) {
                *out = norm_trigger(value, a.min, a.max);
                if (*out > 0.1f && *out < 0.9f) analog_trigger_seen_ = true;
                changed = true;
            }
        };
        trig(lt_, &raw_.lt);
        trig(rt_, &raw_.rt);
        // 十字键当作数字方向，方便没有摇杆的手柄
        if (code == ABS_HAT0X) {
            raw_.lx = static_cast<float>(clamp(value, -1, 1));
            changed = true;
        }
        return changed;
    }
    if (type == EV_KEY && value == 1 && on_button) {
        switch (code) {
            case BTN_SOUTH: on_button(GamepadButton::RecordToggle); break;
            case BTN_EAST: on_button(GamepadButton::Estop); break;
            case BTN_NORTH: on_button(GamepadButton::ToggleAuto); break;
            case BTN_WEST: on_button(GamepadButton::ToggleAutoSteer); break;
            case BTN_START: on_button(GamepadButton::EstopClear); break;
            default: break;
        }
    }
    return false;
}

void GamepadMapper::output(float* steer, float* throttle) const {
    float trig = raw_.rt - raw_.lt;
    float t;
    if (analog_trigger_seen_) {
        // 模拟扳机为主；两个扳机都松开时右摇杆 Y 也能当油门
        t = std::fabs(trig) > 0.02f ? trig : raw_.ry;
    } else {
        // 还没见过扳机的中间值（数字扳机或没有扳机）：右摇杆 Y 为主
        t = std::fabs(raw_.ry) > 0.02f ? raw_.ry : trig;
    }
    *steer = -raw_.lx;  // 摇杆向右为正，steer 左转为正
    *throttle = clamp(t, -1.0f, 1.0f);
}

std::vector<int> GamepadMapper::axis_codes() const {
    std::vector<int> codes;
    for (const Axis* a : {&lx_, &ly_, &rx_, &ry_, &lt_, &rt_})
        if (a->present) codes.push_back(a->code);
    return codes;
}

std::string GamepadMapper::describe() const {
    return std::string("右摇杆=") + (rx_.present ? "有" : "无") + " 扳机=" +
           (rt_.present ? (gas_brake_ ? "GAS/BRAKE" : "Z/RZ") : "无");
}

// ------------------------------------------------------------------ 设备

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
    mapper_.configure([&](int code, GamepadMapper::AxisRange* r) {
        if (!test_bit(c.abs, code)) return false;
        input_absinfo info{};
        if (ioctl(fd, EVIOCGABS(code), &info) < 0) return false;
        r->min = info.minimum;
        r->max = info.maximum;
        r->flat = info.flat;
        return true;
    });
    {
        std::lock_guard<std::mutex> lock(mu_);
        fd_ = fd;
        name_ = name;
        path_ = path;
    }
    dropping_ = false;
    resync();  // 打开时扳机或摇杆可能已经不在中位
    LOGI("手柄已连接：%s（%s）%s", name, path.c_str(), mapper_.describe().c_str());
    return true;
}

// 读一遍所有轴的当前值（打开设备时、内核事件缓冲溢出后）
void Gamepad::resync() {
    for (int code : mapper_.axis_codes()) {
        input_absinfo info{};
        if (ioctl(fd_, EVIOCGABS(code), &info) == 0) mapper_.feed(EV_ABS, code, info.value, nullptr);
    }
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
            if (h_.on_axes) {
                float steer, throttle;
                mapper_.output(&steer, &throttle);
                h_.on_axes(steer, throttle, mapper_.raw());
            }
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
            if (e.type == EV_SYN && e.code == SYN_DROPPED) {
                // 内核缓冲溢出，中间的事件丢了（可能正好是松开扳机）：丢弃到下一个 SYN_REPORT，再读当前值
                dropping_ = true;
                continue;
            }
            if (dropping_) {
                if (e.type == EV_SYN && e.code == SYN_REPORT) {
                    dropping_ = false;
                    resync();
                    axes_changed = true;
                }
                continue;
            }
            if (mapper_.feed(e.type, e.code, e.value, h_.on_button)) axes_changed = true;
        }
    }
    if (axes_changed && h_.on_axes) {
        float steer, throttle;
        mapper_.output(&steer, &throttle);
        h_.on_axes(steer, throttle, mapper_.raw());
    }
}

}  // namespace fc

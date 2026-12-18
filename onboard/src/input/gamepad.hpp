// 手柄输入：读 /dev/input/event*（蓝牙或 USB 手柄都一样），自动发现、断线重连。
// 映射见 docs/protocol.md「手柄映射」。不同驱动下 Xbox 手柄的轴编码不同，按设备能力自动适配。
#pragma once

#include <atomic>
#include <functional>
#include <mutex>
#include <string>
#include <thread>

#include "car/types.hpp"

namespace fc {

class Gamepad {
public:
    enum class Button { RecordToggle, Estop, ToggleAuto, ToggleAutoSteer, EstopClear };
    struct Handlers {
        std::function<void(float steer, float throttle, const RawAxes& raw)> on_axes;
        std::function<void(Button b)> on_button;
        std::function<void(bool connected, const std::string& name)> on_connection;
    };

    explicit Gamepad(std::string device_setting) : setting_(std::move(device_setting)) {}
    ~Gamepad() { stop(); }
    void start(const Handlers& h);
    void stop();
    bool connected() const { return connected_.load(); }
    std::string name() const;

private:
    void loop();
    bool open_device(const std::string& path);
    std::string find_device() const;
    void handle_events();

    std::string setting_;
    Handlers h_;
    std::atomic<bool> running_{false};
    std::atomic<bool> connected_{false};
    std::thread thread_;
    mutable std::mutex mu_;
    std::string name_, path_;
    int fd_ = -1;

    struct Axis {
        int code = -1;
        int min = 0, max = 0, flat = 0;
        bool present = false;
    };
    Axis lx_, ly_, rx_, ry_, lt_, rt_;
    RawAxes raw_;
    bool analog_trigger_seen_ = false;
};

}  // namespace fc

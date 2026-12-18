// 手柄输入：读 /dev/input/event*（蓝牙或 USB 手柄都一样），自动发现、断线重连。
// 映射见 docs/protocol.md「手柄映射」。不同驱动下 Xbox 手柄的轴编码不同，按设备能力自动适配。
#pragma once

#include <atomic>
#include <functional>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "car/types.hpp"

namespace fc {

enum class GamepadButton { RecordToggle, Estop, ToggleAuto, ToggleAutoSteer, EstopClear };

// 把 evdev 事件映射成驾驶指令。纯逻辑，不碰设备，单元测试直接喂事件。
class GamepadMapper {
public:
    struct AxisRange {
        int min = 0, max = 0, flat = 0;
    };
    // query(code, &range)：设备有这个 ABS 轴就填好范围并返回 true
    using AxisQuery = std::function<bool(int code, AxisRange* range)>;
    using ButtonFn = std::function<void(GamepadButton)>;

    void configure(const AxisQuery& query);
    // 处理一个 evdev 事件（type、code、value 同 struct input_event）。返回轴的状态是否变了
    bool feed(int type, int code, int value, const ButtonFn& on_button);
    // 当前的转向和油门（转向左为正，油门前进为正）
    void output(float* steer, float* throttle) const;
    const RawAxes& raw() const { return raw_; }
    // 用到的 ABS 轴，丢事件后据此重新读一遍当前值
    std::vector<int> axis_codes() const;
    std::string describe() const;

private:
    struct Axis {
        int code = -1;
        int min = 0, max = 0, flat = 0;
        bool present = false;
    };
    Axis lx_, ly_, rx_, ry_, lt_, rt_;
    RawAxes raw_;
    bool analog_trigger_seen_ = false;
    bool gas_brake_ = false;
};

class Gamepad {
public:
    using Button = GamepadButton;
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
    void resync();

    std::string setting_;
    Handlers h_;
    std::atomic<bool> running_{false};
    std::atomic<bool> connected_{false};
    std::thread thread_;
    mutable std::mutex mu_;
    std::string name_, path_;
    int fd_ = -1;
    GamepadMapper mapper_;
    bool dropping_ = false;  // 收到 SYN_DROPPED 后丢弃事件，直到下一个 SYN_REPORT
};

}  // namespace fc

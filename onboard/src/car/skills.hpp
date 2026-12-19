// 技能执行器（agent 模式）：意图层下发 drive_for / turn / arc / head_to / follow_model / stop，
// 这里用里程计闭环执行，结束时回报 succeeded / failed / aborted。见 docs/protocol.md「技能」。
#pragma once

#include <cstdint>
#include <functional>
#include <mutex>
#include <string>

#include "car/controller.hpp"
#include "car/types.hpp"
#include "nlohmann/json.hpp"

namespace fc {

struct SkillResult {
    std::string id, name, state;  // state: succeeded / failed / aborted
    nlohmann::json detail;
};

class SkillRunner {
public:
    using ResultFn = std::function<void(const SkillResult&)>;
    struct Ctx {
        int64_t now = 0;
        double dt = 0.02;
        Odometry odom;
        NnOutput nn;  // 无效表示没有模型输出
        double v_max = 0.5, w_max = 3.0;
        double nn_deadband = 0.1;  // 模型油门死区（nn_throttle_deadband）
        Mode mode = Mode::Manual;
        bool estop = false, stall = false, takeover = false;
    };
    struct Cmd {
        bool active = false;
        float steer = 0, throttle = 0;
    };

    void set_result_handler(ResultFn fn);
    // 从网络线程调用。参数不合法返回 false 并给出原因
    bool start(const std::string& id, const std::string& name, const nlohmann::json& args, std::string* err);
    void cancel(const std::string& id, const std::string& reason);
    void abort(const std::string& reason);
    // 控制线程每拍调用
    Cmd step(const Ctx& ctx);
    // {"id","name","state":"running","progress"}；没有技能时为 null
    nlohmann::json status() const;
    bool busy() const;

private:
    struct Active {
        bool on = false;
        std::string id, name;
        nlohmann::json args;
        bool started = false;
        int64_t t0 = 0;
        double timeout_s = 10;
        double dist0 = 0, head0 = 0, theta0 = 0;
        int phase = 0;  // head_to：0 转向，1 直行
        double progress = 0;
        // 解析后的参数
        double distance = 0, speed = 0, angle = 0, w = 0, seconds = 0, max_speed = 0;
    };
    void finish_locked(const std::string& state, const std::string& reason, const Ctx* ctx);

    mutable std::mutex mu_;
    ResultFn on_result_;
    Active cur_;
    std::vector<SkillResult> pending_;
};

}  // namespace fc

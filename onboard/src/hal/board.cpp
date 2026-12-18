// 板端 HAL：把 TB6612、编码器、电池组合起来。各部件独立可选，缺了哪个就降级运行。
#include "common/config.hpp"
#include "common/log.hpp"
#include "hal/board_parts.hpp"
#include "hal/hal.hpp"

namespace fc {

namespace {

class BoardHal : public VehicleHal {
public:
    explicit BoardHal(const Config& cfg) : cfg_(cfg) {}
    ~BoardHal() override {
        encoders_.stop();
        if (motors_ok_) motors_.shutdown();
    }

    bool init(std::string* err) override {
        std::string e;
        if (cfg_.get("motor_driver") == "tb6612") {
            motors_ok_ = motors_.init(cfg_, &e);
            if (!motors_ok_) LOGE("电机驱动初始化失败：%s", e.c_str());
        } else {
            LOGW("motor_driver=%s，不输出电机信号", cfg_.get("motor_driver").c_str());
        }
        if (cfg_.get_bool("encoders")) {
            e.clear();
            enc_ok_ = encoders_.init(cfg_, &e);
            if (!enc_ok_) LOGW("编码器不可用：%s（改为开环控制）", e.c_str());
        }
        e.clear();
        batt_ok_ = battery_.init(cfg_, &e);
        if (!batt_ok_) LOGW("电池检测不可用：%s", e.c_str());
        (void)err;
        return true;  // 部件缺失不算致命错误，状态里能看到
    }

    void set_motors(double l, double r, bool enable) override {
        if (motors_ok_) motors_.set(l, r, enable);
    }

    bool read_encoders(int64_t* l, int64_t* r) override {
        if (!enc_ok_) return false;
        encoders_.read(l, r);
        return true;
    }

    bool read_battery(double* v) override { return batt_ok_ && battery_.read(v); }

    void emergency_stop() override {
        if (motors_ok_) motors_.emergency_stop();
    }

    std::string describe() const override {
        return std::string("电机:") + (motors_ok_ ? motors_.describe() : "无") + " 编码器:" + (enc_ok_ ? "有" : "无") +
               " 电池检测:" + (!batt_ok_ ? "无" : battery_.valid() ? "有" : "有（读数异常）");
    }

    bool has_motors() const override { return motors_ok_; }
    bool has_encoders() const override { return enc_ok_; }
    bool has_battery() const override { return batt_ok_ && battery_.valid(); }

private:
    const Config& cfg_;
    Tb6612 motors_;
    GpioEncoders encoders_;
    AdcBattery battery_;
    bool motors_ok_ = false, enc_ok_ = false, batt_ok_ = false;
};

}  // namespace

std::unique_ptr<VehicleHal> make_board_hal(const Config& cfg) { return std::make_unique<BoardHal>(cfg); }

}  // namespace fc

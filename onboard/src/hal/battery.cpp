#include "common/config.hpp"
#include "common/log.hpp"
#include "hal/board_parts.hpp"

namespace fc {

bool AdcBattery::init(const Config& cfg, std::string* err) {
    raw_path_ = cfg.get("battery_adc");
    if (raw_path_.empty()) {
        if (err) *err = "未配置电池 ADC";
        return false;
    }
    double raw = 0;
    if (!read_sysfs_double(raw_path_, &raw)) {
        if (err) *err = "无法读取 " + raw_path_;
        return false;
    }
    double scale = 0;
    std::string scale_path = cfg.get("battery_adc_scale");
    if (!scale_path.empty() && read_sysfs_double(scale_path, &scale) && scale > 0) scale_mv_ = scale;
    divider_ = cfg.get_double("battery_divider");
    if (divider_ <= 0) divider_ = 1;
    int cells = cfg.get_int("battery_cells");
    if (cells < 1) cells = 3;
    v_min_ = 2.8 * cells;
    v_max_ = 4.4 * cells;
    double v;
    read(&v);
    return true;
}

bool AdcBattery::read(double* volts) {
    const int kConfirm = 20;  // 10Hz 下 2 秒
    double raw = 0;
    bool ok = read_sysfs_double(raw_path_, &raw);
    double mv = raw * scale_mv_;
    double v = mv / 1000.0 * divider_;
    bool saturated = mv >= 1790;  // SARADC 满量程 1.8V
    bool plausible = ok && !saturated && v >= v_min_ && v <= v_max_;
    streak_ = plausible == last_plausible_ ? streak_ + 1 : 1;
    last_plausible_ = plausible;
    bool was = valid_;
    if (!was && plausible && streak_ >= kConfirm) {
        valid_ = true;
        filtered_ = v;
        warned_ = false;
        LOGI("电池电压 %.2fV", v);
    } else if (was && !plausible && streak_ >= kConfirm) {
        valid_ = false;
        warned_ = true;
        LOGW("电池电压读数连续 2 秒不合理（%.2fV），按没有电池检测处理", v);
    }
    if (!valid_ && !plausible && !warned_) {
        warned_ = true;
        LOGW("电池电压读数 %.2fV 不合理（%s），按没有电池检测处理", v,
             saturated ? "ADC 满量程：没接分压电阻，或这个通道板上有上拉" : "没接电池、ADC 悬空或分压比不对");
    }
    if (!valid_) return false;
    if (ok) filtered_ += 0.3 * (v - filtered_);
    *volts = filtered_;
    return true;
}

}  // namespace fc

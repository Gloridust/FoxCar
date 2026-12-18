#include "common/config.hpp"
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
    return true;
}

bool AdcBattery::read(double* volts) {
    double raw = 0;
    if (!read_sysfs_double(raw_path_, &raw)) return false;
    *volts = raw * scale_mv_ / 1000.0 * divider_;
    return true;
}

}  // namespace fc

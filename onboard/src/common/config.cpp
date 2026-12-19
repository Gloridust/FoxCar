#include "common/config.hpp"

#include <cstdlib>

#include "common/log.hpp"
#include "common/util.hpp"

namespace fc {

// 所有配置项。引脚默认值对应 docs/hardware.md 的引脚分配草案，上板验证后再改。
// GPIO 编号 = 组号*32 + 段号*8 + 位号；PWM 写成 pwmchip 编号。
const std::vector<ConfigItem>& config_items() {
    static const std::vector<ConfigItem> items = {
        // 服务
        {"http_port", "8080", false, "HTTP/WebSocket 端口"},
        {"portal_port", "80", false, "强制门户端口：热点模式下手机连上后自动弹出遥控页，0 表示不监听"},
        {"web_root", "/usr/share/foxcar/web", false, "遥控网页目录"},
        {"data_dir", "/opt/foxcar/data", false, "录制数据目录。放在 6GB 的系统分区；/userdata 只有 256MB，只够录几分钟"},
        {"record_usb_dir", "/mnt/udisk", false,
         "U 盘挂载点。这里挂着可写的 U 盘时，录制优先存到 U 盘的 foxcar 目录，否则存 data_dir；留空表示不用 U 盘"},
        {"record_usb_split_frames", "1800", false,
         "U 盘是 FAT32 或 exFAT 时每个会话最多多少帧（1800 帧约 90 秒），满了自动接着录下一个会话；0 表示不分段。"
         "这两种文件系统一个目录里文件越多，新建文件越慢"},
        {"record_min_free_mb", "300", false, "系统分区剩余空间低于这个值就停止录制（给系统留余量）；U 盘上固定留 64MB"},
        {"model_path", "/userdata/foxcar/models/pilot.rknn", false, "驾驶模型，旁边需有同名 .json 说明文件"},
        {"car_id", "foxcar-1", false, "车辆名称，写入录制数据"},
        {"runtime_conf", "/userdata/foxcar/runtime.conf", false, "在线修改的参数保存在这里，启动时覆盖本文件"},
        {"wifi_script", "/usr/bin/foxcar-wifi", false, "WiFi 管理脚本"},
        {"bt_script", "/usr/bin/foxcar-bt", false, "蓝牙管理脚本"},
        // 车辆参数
        {"wheel_diameter_m", "0.065", false, "轮径"},
        {"track_width_m", "0.163", false, "轮距（两轮中心距）"},
        {"wheel_speed_noload", "2.1", false, "PWM 满占空比时的空载轮速 m/s，用作前馈"},
        {"v_max", "0.5", true, "油门满量程对应的线速度 m/s"},
        {"w_max", "3.0", true, "转向满量程对应的角速度 rad/s"},
        {"accel_max", "1.5", true, "线加速度上限 m/s^2"},
        {"alpha_max", "12.0", true, "角加速度上限 rad/s^2"},
        {"pwm_max", "0.8", true, "最大占空比 0..1"},
        {"pwm_deadband", "0.08", true, "电机起转所需的最小占空比"},
        // 控制
        {"control_hz", "50", false, "控制循环频率"},
        {"watchdog_ms", "300", true, "指令超时停车"},
        {"deadzone", "0.15", true, "人工接管判定阈值"},
        {"takeover_release_s", "1.0", true, "人松手多久后交还自动驾驶"},
        {"nn_throttle_deadband", "0.1", true,
         "模型油门绝对值小于此值时当作 0（auto 模式和 follow_model 技能）。模型想停车时油门输出常在 0.04~0.09，"
         "不处理会被电机死区补偿放大成缓慢前蹭"},
        {"auto_blocked_stop", "0", true,
         "auto 模式下模型的受阻概率超过此值就禁止前进（只能转向、后退）；0 表示关闭。技能里固定用 0.8"},
        {"auto_blocked_release", "0.5", true, "受阻概率降到此值以下才解除禁止前进"},
        {"auto_blocked_timeout_s", "5", true,
         "禁止前进持续超过此时长就退出 auto 模式并停车（免得误报时一直停着，或者有人走近后突然起步）；0 表示不退出"},
        {"supervisor_timeout_s", "1.5", true, "自动/agent 模式下网页和手柄全部断开多久后退出自动模式并停车，0 表示不检查"},
        {"speed_kp", "0.6", true, "轮速闭环比例系数（占空比 / (m/s)）"},
        {"speed_ki", "2.0", true, "轮速闭环积分系数"},
        {"closed_loop", "true", true, "有编码器时启用轮速闭环"},
        {"stall_pwm", "0.35", true, "堵转判定：占空比超过此值"},
        {"stall_speed", "0.03", true, "堵转判定：实测速度低于此值 m/s"},
        {"stall_time_s", "0.6", true, "堵转判定持续时间"},
        {"battery_low_v", "10.2", true, "低电压阈值，低于则限速"},
        {"battery_cutoff_v", "9.6", true, "截止电压，低于则停车"},
        // 电机驱动 TB6612
        {"motor_driver", "tb6612", false, "tb6612 或 none"},
        {"pwm_period_ns", "50000", false, "PWM 周期，50000ns = 20kHz"},
        {"pwm_left_chip", "ff490000", false, "左电机 PWM 控制器：寄存器地址（PWM8_M1，GPIO1_C4）或 pwmchip 编号"},
        {"pwm_left_channel", "0", false, ""},
        {"pwm_right_chip", "ff490010", false, "右电机 PWM 控制器：寄存器地址（PWM9_M1，GPIO1_C5）或 pwmchip 编号"},
        {"pwm_right_channel", "0", false, ""},
        {"gpio_ain1", "48", false, "左电机方向 AIN1（GPIO1_C0）"},
        {"gpio_ain2", "49", false, "左电机方向 AIN2（GPIO1_C1）"},
        {"gpio_bin1", "50", false, "右电机方向 BIN1（GPIO1_C2）"},
        {"gpio_bin2", "51", false, "右电机方向 BIN2（GPIO1_C3）"},
        {"gpio_stby", "54", false, "驱动使能 STBY（GPIO1_C6）"},
        {"invert_left", "false", false, "左电机反向"},
        {"invert_right", "true", false, "右电机反向（两侧电机镜像安装，通常一侧要反）"},
        // 编码器
        {"encoders", "true", false, "是否接了编码器"},
        {"gpio_enc_left_a", "56", false, "左编码器 A（GPIO1_D0）"},
        {"gpio_enc_left_b", "57", false, "左编码器 B（GPIO1_D1）"},
        {"gpio_enc_right_a", "58", false, "右编码器 A（GPIO1_D2）"},
        {"gpio_enc_right_b", "59", false, "右编码器 B（GPIO1_D3）"},
        {"counts_per_rev", "211.2", false, "轮子每转计数（A 相双边沿：11 线 x 2 x 减速比 9.6），需标定"},
        {"invert_enc_left", "false", false, ""},
        {"invert_enc_right", "true", false, ""},
        // 电池
        {"battery_adc", "/sys/bus/iio/devices/iio:device0/in_voltage1_raw", false,
         "电池分压后接的 ADC（默认通道 1 = GPIO4_C1；通道 0 板上有上拉，空载读满量程，不要用），留空表示没有"},
        {"battery_cells", "3", false, "电池串数；读数超出 2.0~4.5V/节 视为没接电池检测"},
        {"battery_adc_scale", "/sys/bus/iio/devices/iio:device0/in_voltage_scale", false, ""},
        {"battery_divider", "9.333", false, "分压比，例如 100k/12k 为 (100+12)/12"},
        // 摄像头与模型
        {"camera", "auto", false, "auto、rkmpi、sim 或 none"},
        {"stream_width", "512", false, "网页视频宽度（全视场 16:9，宽高都取 16 的倍数）"},
        {"stream_height", "288", false, "网页视频高度"},
        {"stream_fps", "15", false, "网页视频帧率上限"},
        {"stream_quality", "60", false, "网页视频 JPEG 质量"},
        {"record_width", "320", false, "录制与推理图像宽度（从传感器中心裁 5:3）"},
        {"record_height", "192", false, "录制图像高度"},
        {"record_fps", "20", false, "录制与推理帧率"},
        {"record_quality", "85", false, "录制 JPEG 质量"},
        {"camera_hfov_deg", "0", false, "水平视场角，未标定填 0"},
        {"camera_vi1_width", "352", false, "板端 VI 通道 1 输出宽度（16:9 全视场缩小，再居中裁出录制尺寸）"},
        {"camera_vi1_height", "198", false, "板端 VI 通道 1 输出高度"},
        // 手柄
        {"gamepad", "auto", false, "auto 或 none，也可以写成 /dev/input/eventN 指定设备"},
    };
    return items;
}

Config::Config() {
    for (const auto& item : config_items()) values_[item.key] = item.def;
}

bool Config::load(const std::string& path, std::string* err) {
    std::string text;
    if (!read_file(path, text)) {
        if (err) *err = "无法读取配置文件 " + path;
        return false;
    }
    return parse(text, err);
}

bool Config::parse(const std::string& text, std::string* err) {
    int lineno = 0;
    for (const auto& raw : split(text, '\n')) {
        lineno++;
        std::string line = trim(raw);
        if (line.empty() || line[0] == '#') continue;
        auto eq = line.find('=');
        if (eq == std::string::npos) {
            if (err) *err = "第 " + std::to_string(lineno) + " 行缺少 '='";
            return false;
        }
        std::string key = trim(line.substr(0, eq));
        std::string value = trim(line.substr(eq + 1));
        if (!has(key)) LOGW("配置文件第 %d 行：未知配置项 %s", lineno, key.c_str());
        set(key, value);
    }
    return true;
}

std::string Config::get(const std::string& key) const {
    std::lock_guard<std::mutex> lock(mu_);
    auto it = values_.find(key);
    return it == values_.end() ? std::string() : it->second;
}

double Config::get_double(const std::string& key) const { return atof(get(key).c_str()); }
int Config::get_int(const std::string& key) const { return atoi(get(key).c_str()); }
bool Config::get_bool(const std::string& key) const {
    std::string v = to_lower(get(key));
    return v == "1" || v == "true" || v == "yes" || v == "on";
}

void Config::set(const std::string& key, const std::string& value) {
    std::lock_guard<std::mutex> lock(mu_);
    values_[key] = value;
}

bool Config::has(const std::string& key) const {
    std::lock_guard<std::mutex> lock(mu_);
    return values_.count(key) > 0;
}

bool Config::is_runtime(const std::string& key) const {
    for (const auto& item : config_items())
        if (key == item.key) return item.runtime;
    return false;
}

std::map<std::string, std::string> Config::all() const {
    std::lock_guard<std::mutex> lock(mu_);
    return values_;
}

std::string Config::example_text() {
    std::string out =
        "# FoxCar 板端配置。复制到 /etc/foxcar.conf 后按需修改。\n"
        "# 格式：key = value；# 开头为注释。未写的项使用默认值。\n\n";
    for (const auto& item : config_items()) {
        if (item.help && item.help[0]) out += std::string("# ") + item.help + (item.runtime ? "（可在线修改）" : "") + "\n";
        out += std::string(item.key) + " = " + item.def + "\n";
    }
    return out;
}

}  // namespace fc

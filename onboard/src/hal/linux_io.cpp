#include "hal/linux_io.hpp"

#include <fcntl.h>
#include <linux/gpio.h>
#include <sys/ioctl.h>
#include <unistd.h>

#include <cerrno>
#include <cstdio>
#include <cstdlib>
#include <cstring>

#include "common/util.hpp"

namespace fc {

int gpio_parse(const std::string& raw) {
    std::string s = trim(raw);
    if (s.empty()) return -1;
    bool numeric = true;
    for (char c : s)
        if (c < '0' || c > '9') numeric = false;
    if (numeric) return atoi(s.c_str());
    // GPIO1_C4 / gpio1_c4 / GPIO1C4
    std::string u = to_lower(s);
    if (!starts_with(u, "gpio")) return -1;
    u = u.substr(4);
    if (u.size() < 3 || u[0] < '0' || u[0] > '4') return -1;
    int bank = u[0] - '0';
    size_t i = 1;
    if (u[i] == '_') i++;
    if (i + 1 >= u.size() + 1) return -1;
    char group = u[i];
    if (group < 'a' || group > 'd') return -1;
    int pin = atoi(u.c_str() + i + 1);
    if (pin < 0 || pin > 7) return -1;
    return bank * 32 + (group - 'a') * 8 + pin;
}

bool gpio_locate(int gpio, std::string* chip_path, int* offset, std::string* err) {
    if (gpio < 0) {
        if (err) *err = "GPIO 编号无效";
        return false;
    }
    int bank = gpio / 32;
    *offset = gpio % 32;
    std::string want = "gpio" + std::to_string(bank);
    // 按 label 匹配（瑞芯微的 gpiochip label 是 gpio0..gpio4），找不到就假定编号与组号一致
    for (const auto& name : list_dir("/dev")) {
        if (!starts_with(name, "gpiochip")) continue;
        std::string path = "/dev/" + name;
        int fd = ::open(path.c_str(), O_RDONLY | O_CLOEXEC);
        if (fd < 0) continue;
        gpiochip_info info{};
        bool ok = ioctl(fd, GPIO_GET_CHIPINFO_IOCTL, &info) == 0;
        ::close(fd);
        if (ok && (want == info.label || want == info.name)) {
            *chip_path = path;
            return true;
        }
    }
    *chip_path = "/dev/gpiochip" + std::to_string(bank);
    if (!file_exists(*chip_path)) {
        if (err) *err = "找不到 GPIO 控制器 " + want;
        return false;
    }
    return true;
}

namespace {
int request_line(int gpio, uint32_t flags, int initial, const char* label, std::string* err) {
    std::string chip;
    int offset = 0;
    if (!gpio_locate(gpio, &chip, &offset, err)) return -1;
    int cfd = ::open(chip.c_str(), O_RDONLY | O_CLOEXEC);
    if (cfd < 0) {
        if (err) *err = chip + ": " + strerror(errno);
        return -1;
    }
    gpiohandle_request req{};
    req.lineoffsets[0] = static_cast<uint32_t>(offset);
    req.lines = 1;
    req.flags = flags;
    req.default_values[0] = static_cast<uint8_t>(initial ? 1 : 0);
    snprintf(req.consumer_label, sizeof(req.consumer_label), "%s", label ? label : "foxcar");
    int rc = ioctl(cfd, GPIO_GET_LINEHANDLE_IOCTL, &req);
    int e = errno;
    ::close(cfd);
    if (rc != 0) {
        if (err) *err = "GPIO " + std::to_string(gpio) + " 申请失败: " + strerror(e) + "（引脚可能被其他功能占用）";
        return -1;
    }
    return req.fd;
}
}  // namespace

bool GpioOut::open(int gpio, int initial, const char* label, std::string* err) {
    close();
    fd_ = request_line(gpio, GPIOHANDLE_REQUEST_OUTPUT, initial, label, err);
    gpio_ = gpio;
    last_ = initial ? 1 : 0;
    return fd_ >= 0;
}

bool GpioOut::set(int value) {
    if (fd_ < 0) return false;
    value = value ? 1 : 0;
    if (value == last_) return true;
    gpiohandle_data data{};
    data.values[0] = static_cast<uint8_t>(value);
    if (ioctl(fd_, GPIOHANDLE_SET_LINE_VALUES_IOCTL, &data) != 0) return false;
    last_ = value;
    return true;
}

void GpioOut::close() {
    if (fd_ >= 0) ::close(fd_);
    fd_ = -1;
}

bool GpioIn::open(int gpio, const char* label, std::string* err) {
    close();
    fd_ = request_line(gpio, GPIOHANDLE_REQUEST_INPUT, 0, label, err);
    return fd_ >= 0;
}

int GpioIn::get() {
    if (fd_ < 0) return -1;
    gpiohandle_data data{};
    if (ioctl(fd_, GPIOHANDLE_GET_LINE_VALUES_IOCTL, &data) != 0) return -1;
    return data.values[0] ? 1 : 0;
}

void GpioIn::close() {
    if (fd_ >= 0) ::close(fd_);
    fd_ = -1;
}

bool GpioEdge::open(int gpio, const char* label, std::string* err) {
    close();
    std::string chip;
    int offset = 0;
    if (!gpio_locate(gpio, &chip, &offset, err)) return false;
    int cfd = ::open(chip.c_str(), O_RDONLY | O_CLOEXEC);
    if (cfd < 0) {
        if (err) *err = chip + ": " + strerror(errno);
        return false;
    }
    gpioevent_request req{};
    req.lineoffset = static_cast<uint32_t>(offset);
    req.handleflags = GPIOHANDLE_REQUEST_INPUT;
    req.eventflags = GPIOEVENT_REQUEST_BOTH_EDGES;
    snprintf(req.consumer_label, sizeof(req.consumer_label), "%s", label ? label : "foxcar-enc");
    int rc = ioctl(cfd, GPIO_GET_LINEEVENT_IOCTL, &req);
    int e = errno;
    ::close(cfd);
    if (rc != 0) {
        if (err) *err = "GPIO " + std::to_string(gpio) + " 边沿事件申请失败: " + strerror(e);
        return false;
    }
    fd_ = req.fd;
    int fl = fcntl(fd_, F_GETFL);
    fcntl(fd_, F_SETFL, fl | O_NONBLOCK);
    return true;
}

int GpioEdge::read_event(bool* rising, uint64_t* timestamp_ns) {
    gpioevent_data ev{};
    ssize_t n = ::read(fd_, &ev, sizeof(ev));
    if (n < 0) return (errno == EAGAIN || errno == EINTR) ? 0 : -1;
    if (n != sizeof(ev)) return -1;
    *rising = ev.id == GPIOEVENT_EVENT_RISING_EDGE;
    *timestamp_ns = ev.timestamp;
    return 1;
}

void GpioEdge::close() {
    if (fd_ >= 0) ::close(fd_);
    fd_ = -1;
}

bool write_sysfs(const std::string& path, const std::string& value) {
    int fd = ::open(path.c_str(), O_WRONLY | O_CLOEXEC);
    if (fd < 0) return false;
    ssize_t n = ::write(fd, value.data(), value.size());
    ::close(fd);
    return n == static_cast<ssize_t>(value.size());
}

bool read_sysfs_double(const std::string& path, double* out) {
    std::string s;
    if (!read_file(path, s)) return false;
    s = trim(s);
    if (s.empty()) return false;
    char* end = nullptr;
    double v = strtod(s.c_str(), &end);
    if (end == s.c_str()) return false;
    *out = v;
    return true;
}

bool PwmOut::open(const std::string& chip, int channel, int64_t period_ns, std::string* err) {
    close();
    std::string base = "/sys/class/pwm";
    chip_dir_.clear();
    bool numeric = !chip.empty() && chip.find_first_not_of("0123456789") == std::string::npos;
    if (numeric) {
        chip_dir_ = base + "/pwmchip" + chip;
    } else {
        // 按控制器地址查找，例如 ff490000 → device 链接指向 .../ff490000.pwm
        for (const auto& name : list_dir(base)) {
            char link[512] = {0};
            std::string dev = base + "/" + name + "/device";
            ssize_t n = readlink(dev.c_str(), link, sizeof(link) - 1);
            if (n > 0 && std::string(link).find(chip) != std::string::npos) chip_dir_ = base + "/" + name;
        }
    }
    if (chip_dir_.empty() || !is_dir(chip_dir_)) {
        if (err)
            *err = "找不到 PWM 控制器 " + chip + "（出厂设备树里没启用：先用 luckfox-config 关闭 RGB 屏并重启，再按 firmware/ 的说明打开 PWM8/9）";
        return false;
    }
    channel_ = channel;
    dir_ = chip_dir_ + "/pwm" + std::to_string(channel);
    if (!is_dir(dir_)) {
        write_sysfs(chip_dir_ + "/export", std::to_string(channel));
        for (int i = 0; i < 50 && !is_dir(dir_); i++) usleep(10000);
    }
    if (!is_dir(dir_)) {
        if (err) *err = "无法导出 " + dir_;
        return false;
    }
    // 周期必须先于占空比设置；先把占空比清零，避免新周期比旧占空比还小时报错
    write_sysfs(dir_ + "/duty_cycle", "0");
    if (!write_sysfs(dir_ + "/period", std::to_string(period_ns))) {
        // 有的驱动要求先关闭再改周期
        write_sysfs(dir_ + "/enable", "0");
        if (!write_sysfs(dir_ + "/period", std::to_string(period_ns))) {
            if (err) *err = "设置 PWM 周期失败: " + dir_;
            return false;
        }
    }
    write_sysfs(dir_ + "/polarity", "normal");
    period_ = period_ns;
    duty_fd_ = ::open((dir_ + "/duty_cycle").c_str(), O_WRONLY | O_CLOEXEC);
    if (duty_fd_ < 0) {
        if (err) *err = "无法打开 " + dir_ + "/duty_cycle";
        return false;
    }
    last_duty_ = -1;
    set_duty(0);
    if (!write_sysfs(dir_ + "/enable", "1")) {
        if (err) *err = "无法启用 " + dir_;
        return false;
    }
    return true;
}

bool PwmOut::set_duty(double fraction) {
    if (duty_fd_ < 0) return false;
    fraction = clamp(fraction, 0.0, 1.0);
    int64_t duty = static_cast<int64_t>(fraction * static_cast<double>(period_) + 0.5);
    if (duty == last_duty_) return true;
    char buf[32];
    int n = snprintf(buf, sizeof(buf), "%lld", static_cast<long long>(duty));
    if (pwrite(duty_fd_, buf, static_cast<size_t>(n), 0) != n) return false;
    last_duty_ = duty;
    return true;
}

void PwmOut::close() {
    if (duty_fd_ >= 0) {
        (void)!pwrite(duty_fd_, "0", 1, 0);
        ::close(duty_fd_);
        duty_fd_ = -1;
        write_sysfs(dir_ + "/enable", "0");
        write_sysfs(chip_dir_ + "/unexport", std::to_string(channel_));
    }
}

}  // namespace fc

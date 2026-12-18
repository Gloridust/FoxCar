// Linux 外设接口：GPIO 字符设备（v1 接口，内核 4.8+）、sysfs PWM、sysfs 数值文件。
// GPIO 用全局编号：组号*32 + 段号*8 + 位号，例如 GPIO1_C4 = 1*32 + 2*8 + 4 = 52。
#pragma once

#include <cstdint>
#include <string>

namespace fc {

// 全局 GPIO 号 → /dev/gpiochipN 路径与行偏移
bool gpio_locate(int gpio, std::string* chip_path, int* offset, std::string* err);
// "GPIO1_C4" → 52；纯数字字符串直接转换；失败返回 -1
int gpio_parse(const std::string& s);

class GpioOut {
public:
    ~GpioOut() { close(); }
    bool open(int gpio, int initial, const char* label, std::string* err);
    bool set(int value);
    int fd() const { return fd_; }
    int gpio() const { return gpio_; }
    void close();

private:
    int fd_ = -1;
    int gpio_ = -1;
    int last_ = -1;
};

class GpioIn {
public:
    ~GpioIn() { close(); }
    bool open(int gpio, const char* label, std::string* err);
    int get();  // 0/1，出错 -1
    void close();

private:
    int fd_ = -1;
};

// 双边沿事件输入（编码器 A 相）
class GpioEdge {
public:
    ~GpioEdge() { close(); }
    bool open(int gpio, const char* label, std::string* err);
    int fd() const { return fd_; }
    // 读一个事件：返回 1 读到，0 暂无，-1 出错
    int read_event(bool* rising, uint64_t* timestamp_ns);
    void close();

private:
    int fd_ = -1;
};

// sysfs PWM：/sys/class/pwm/pwmchipN/pwmM
class PwmOut {
public:
    ~PwmOut() { close(); }
    // chip 可以是编号（"8"）或控制器地址（"ff490000"）
    bool open(const std::string& chip, int channel, int64_t period_ns, std::string* err);
    bool set_duty(double fraction);  // 0..1
    int duty_fd() const { return duty_fd_; }
    std::string path() const { return dir_; }
    void close();

private:
    std::string chip_dir_, dir_;
    int channel_ = 0;
    int duty_fd_ = -1;
    int64_t period_ = 0;
    int64_t last_duty_ = -1;
};

bool read_sysfs_double(const std::string& path, double* out);
bool write_sysfs(const std::string& path, const std::string& value);

}  // namespace fc

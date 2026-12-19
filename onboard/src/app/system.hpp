// 系统相关：调用板端脚本（WiFi/蓝牙）、读取 CPU/内存/温度。
#pragma once

#include <cstdint>
#include <string>
#include <vector>

#include "nlohmann/json.hpp"

namespace fc {

// 直接 fork/exec 运行脚本（参数不经过 shell），取标准输出最后一行非空内容解析为 JSON。
// 超时会杀掉子进程。失败时返回 {"ok":false,"error":...}
nlohmann::json run_script_json(const std::string& path, const std::vector<std::string>& args, int timeout_ms);

class SysStats {
public:
    void update();  // 每秒调用一次
    double cpu() const { return cpu_; }  // 0..1
    double mem_free_mb() const { return mem_free_mb_; }
    double temp_c() const { return temp_c_; }
    double load1() const { return load1_; }

private:
    uint64_t prev_total_ = 0, prev_idle_ = 0;
    double cpu_ = 0, mem_free_mb_ = 0, temp_c_ = 0, load1_ = 0;
};

// 进程自身占用的内存（MB，VmRSS）
double process_rss_mb();

// 把系统时钟设成 unix_ms，并写进硬件时钟 /dev/rtc0（按 UTC，内核开机时按 UTC 读回）。
// 设系统时钟失败返回 false；只是 RTC 写不进去时 rtc_ok 为 false
bool set_system_clock(double unix_ms, bool* rtc_ok, std::string* err);

}  // namespace fc

// 通用小工具：时间、字符串、文件、线程。
#pragma once

#include <cstdint>
#include <functional>
#include <string>
#include <vector>

namespace fc {

// 单调时钟纳秒（CLOCK_MONOTONIC），全系统统一的时间基准。
int64_t mono_ns();
inline double ns_to_s(int64_t ns) { return static_cast<double>(ns) * 1e-9; }
// 墙上时间，ISO 8601，带本地时区偏移，例如 2026-12-20T10:31:05+08:00。
std::string wall_iso8601();
// 本地日期，例如 2026-12-20。
std::string local_date();

std::string trim(const std::string& s);
std::vector<std::string> split(const std::string& s, char sep);
std::string to_lower(std::string s);
bool starts_with(const std::string& s, const std::string& prefix);
bool ends_with(const std::string& s, const std::string& suffix);

bool read_file(const std::string& path, std::string& out);
bool write_file(const std::string& path, const std::string& data);
// 先写临时文件再 rename，避免掉电留下半个文件。
bool write_file_atomic(const std::string& path, const std::string& data);
bool file_exists(const std::string& path);
bool is_dir(const std::string& path);
bool mkdirs(const std::string& path);
std::vector<std::string> list_dir(const std::string& path);  // 不含 . 和 ..，按名称排序
bool remove_tree(const std::string& path);
int64_t file_size(const std::string& path);

template <typename T>
inline T clamp(T v, T lo, T hi) { return v < lo ? lo : (v > hi ? hi : v); }

// 以指定栈大小启动分离线程。板子内存只有一百多 MB，默认 8MB 栈太浪费。
bool spawn_thread(std::function<void()> fn, size_t stack_bytes = 256 * 1024, const char* name = nullptr);

}  // namespace fc

// 简单的分级日志，输出到 stderr，带单调时钟时间戳。
#pragma once

namespace fc {

enum class LogLevel { Debug = 0, Info = 1, Warn = 2, Error = 3 };

void log_set_level(LogLevel level);
LogLevel log_level_from_string(const char* s);
void log_write(LogLevel level, const char* fmt, ...) __attribute__((format(printf, 2, 3)));

}  // namespace fc

#define LOGD(...) ::fc::log_write(::fc::LogLevel::Debug, __VA_ARGS__)
#define LOGI(...) ::fc::log_write(::fc::LogLevel::Info, __VA_ARGS__)
#define LOGW(...) ::fc::log_write(::fc::LogLevel::Warn, __VA_ARGS__)
#define LOGE(...) ::fc::log_write(::fc::LogLevel::Error, __VA_ARGS__)

#include "common/log.hpp"

#include <cstdarg>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <mutex>

namespace fc {

static LogLevel g_level = LogLevel::Info;
static std::mutex g_mutex;

void log_set_level(LogLevel level) { g_level = level; }

LogLevel log_level_from_string(const char* s) {
    if (!s) return LogLevel::Info;
    if (!strcmp(s, "debug")) return LogLevel::Debug;
    if (!strcmp(s, "warn")) return LogLevel::Warn;
    if (!strcmp(s, "error")) return LogLevel::Error;
    return LogLevel::Info;
}

void log_write(LogLevel level, const char* fmt, ...) {
    if (level < g_level) return;
    static const char* names[] = {"D", "I", "W", "E"};
    timespec ts{};
    clock_gettime(CLOCK_MONOTONIC, &ts);
    char msg[1024];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(msg, sizeof(msg), fmt, ap);
    va_end(ap);
    std::lock_guard<std::mutex> lock(g_mutex);
    fprintf(stderr, "[%6ld.%03ld %s] %s\n", (long)ts.tv_sec, ts.tv_nsec / 1000000L,
            names[static_cast<int>(level)], msg);
}

}  // namespace fc

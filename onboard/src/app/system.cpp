#include "app/system.hpp"

#include <linux/rtc.h>
#include <sys/ioctl.h>
#include <sys/time.h>

#include <ctime>

#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <sys/wait.h>
#include <unistd.h>

#include <cerrno>
#include <cstdio>
#include <cstring>

#include "common/util.hpp"

namespace fc {

nlohmann::json run_script_json(const std::string& path, const std::vector<std::string>& args, int timeout_ms) {
    auto fail = [](const std::string& msg) { return nlohmann::json{{"ok", false}, {"error", msg}}; };
    if (access(path.c_str(), X_OK) != 0) return fail("找不到脚本 " + path + "（固件里还没安装）");
    int pipefd[2];
    if (pipe2(pipefd, O_CLOEXEC) != 0) return fail("pipe 失败");
    pid_t pid = fork();
    if (pid < 0) {
        close(pipefd[0]);
        close(pipefd[1]);
        return fail("fork 失败");
    }
    if (pid == 0) {
        dup2(pipefd[1], 1);
        int devnull = open("/dev/null", O_RDWR);
        if (devnull >= 0) {
            dup2(devnull, 0);
            dup2(devnull, 2);
        }
        std::vector<char*> argv;
        argv.push_back(const_cast<char*>(path.c_str()));
        for (const auto& a : args) argv.push_back(const_cast<char*>(a.c_str()));
        argv.push_back(nullptr);
        execv(path.c_str(), argv.data());
        _exit(127);
    }
    close(pipefd[1]);
    std::string out;
    int64_t deadline = mono_ns() + static_cast<int64_t>(timeout_ms) * 1000000LL;
    bool timed_out = false;
    for (;;) {
        int64_t left = (deadline - mono_ns()) / 1000000LL;
        if (left <= 0) {
            timed_out = true;
            break;
        }
        pollfd pfd{pipefd[0], POLLIN, 0};
        int r = poll(&pfd, 1, static_cast<int>(left));
        if (r < 0 && errno == EINTR) continue;
        if (r <= 0) continue;
        char buf[4096];
        ssize_t n = read(pipefd[0], buf, sizeof(buf));
        if (n <= 0) break;
        out.append(buf, static_cast<size_t>(n));
        if (out.size() > 1 << 20) break;
    }
    close(pipefd[0]);
    if (timed_out) kill(pid, SIGKILL);
    int status = 0;
    waitpid(pid, &status, 0);
    if (timed_out) return fail("脚本超时：" + path);
    std::string last;
    for (const auto& line : split(out, '\n'))
        if (!trim(line).empty()) last = trim(line);
    if (last.empty()) return fail("脚本没有输出（退出码 " + std::to_string(WEXITSTATUS(status)) + "）");
    auto j = nlohmann::json::parse(last, nullptr, false);
    if (j.is_discarded() || !j.is_object()) return fail("脚本输出不是 JSON：" + last.substr(0, 200));
    if (!j.contains("ok")) j["ok"] = WIFEXITED(status) && WEXITSTATUS(status) == 0;
    return j;
}

void SysStats::update() {
    std::string text;
    if (read_file("/proc/stat", text)) {
        unsigned long long user, nice, sys, idle, iowait = 0, irq = 0, softirq = 0, steal = 0;
        if (sscanf(text.c_str(), "cpu %llu %llu %llu %llu %llu %llu %llu %llu", &user, &nice, &sys, &idle, &iowait,
                   &irq, &softirq, &steal) >= 4) {
            uint64_t idle_all = idle + iowait;
            uint64_t total = user + nice + sys + idle + iowait + irq + softirq + steal;
            if (prev_total_ && total > prev_total_)
                cpu_ = 1.0 - static_cast<double>(idle_all - prev_idle_) / static_cast<double>(total - prev_total_);
            prev_total_ = total;
            prev_idle_ = idle_all;
        }
    }
    if (read_file("/proc/meminfo", text)) {
        for (const auto& line : split(text, '\n')) {
            unsigned long kb = 0;
            if (sscanf(line.c_str(), "MemAvailable: %lu kB", &kb) == 1) mem_free_mb_ = kb / 1024.0;
        }
    }
    double t = 0;
    if (read_file("/sys/class/thermal/thermal_zone0/temp", text) && sscanf(text.c_str(), "%lf", &t) == 1)
        temp_c_ = t / 1000.0;
    if (read_file("/proc/loadavg", text)) sscanf(text.c_str(), "%lf", &load1_);
}

double process_rss_mb() {
    std::string text;
    if (!read_file("/proc/self/status", text)) return 0;
    for (const auto& line : split(text, '\n')) {
        unsigned long kb = 0;
        if (sscanf(line.c_str(), "VmRSS: %lu kB", &kb) == 1) return kb / 1024.0;
    }
    return 0;
}

bool set_system_clock(double unix_ms, bool* rtc_ok, std::string* err) {
    if (rtc_ok) *rtc_ok = false;
    timeval tv{};
    tv.tv_sec = static_cast<time_t>(unix_ms / 1000);
    tv.tv_usec = static_cast<suseconds_t>((unix_ms - static_cast<double>(tv.tv_sec) * 1000) * 1000);
    if (settimeofday(&tv, nullptr) != 0) {
        if (err) *err = std::string("settimeofday：") + strerror(errno);
        return false;
    }
    int fd = open("/dev/rtc0", O_RDONLY | O_CLOEXEC);
    if (fd < 0) return true;
    struct tm t {};
    time_t sec = tv.tv_sec;
    gmtime_r(&sec, &t);
    rtc_time rt{};
    rt.tm_sec = t.tm_sec;
    rt.tm_min = t.tm_min;
    rt.tm_hour = t.tm_hour;
    rt.tm_mday = t.tm_mday;
    rt.tm_mon = t.tm_mon;
    rt.tm_year = t.tm_year;
    rt.tm_wday = t.tm_wday;
    rt.tm_yday = t.tm_yday;
    rt.tm_isdst = 0;
    if (rtc_ok) *rtc_ok = ioctl(fd, RTC_SET_TIME, &rt) == 0;
    close(fd);
    return true;
}

}  // namespace fc

#include "common/util.hpp"

#include <dirent.h>
#include <pthread.h>
#include <sys/stat.h>
#include <unistd.h>

#include <algorithm>
#include <atomic>
#include <cctype>
#include <cmath>
#include <cerrno>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <fstream>
#include <sstream>

namespace fc {

int64_t mono_ns() {
    timespec ts{};
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return static_cast<int64_t>(ts.tv_sec) * 1000000000LL + ts.tv_nsec;
}

namespace {
std::atomic<int> g_utc_offset_min{kNoUtcOffset};

// 按设定的 UTC 偏移（没有就按系统时区）把当前时间拆成年月日时分秒，返回偏移秒数
long local_now(struct tm* lt) {
    time_t now = time(nullptr);
    int off = g_utc_offset_min.load();
    if (off != kNoUtcOffset) {
        time_t t = now + static_cast<time_t>(off) * 60;
        gmtime_r(&t, lt);
        return off * 60L;
    }
    localtime_r(&now, lt);
    return lt->tm_gmtoff;
}
}  // namespace

void set_utc_offset_min(int minutes) { g_utc_offset_min = minutes; }
int utc_offset_min() { return g_utc_offset_min.load(); }

bool clock_should_set(int64_t now_s, double client_ms) {
    const double k2025 = 1735689600, k2100 = 4102444800;
    if (!std::isfinite(client_ms)) return false;
    double c = client_ms / 1000;
    return now_s < k2025 && c >= k2025 && c < k2100 && c > now_s + 60;
}

std::string wall_iso8601() {
    struct tm lt {};
    long off = local_now(&lt);
    char buf[64];
    strftime(buf, sizeof(buf), "%Y-%m-%dT%H:%M:%S", &lt);
    char sign = off < 0 ? '-' : '+';
    if (off < 0) off = -off;
    char tz[32];
    snprintf(tz, sizeof(tz), "%c%02ld:%02ld", sign, off / 3600, (off % 3600) / 60);
    return std::string(buf) + tz;
}

std::string local_date() {
    struct tm lt {};
    local_now(&lt);
    char buf[32];
    strftime(buf, sizeof(buf), "%Y-%m-%d", &lt);
    return buf;
}

std::string trim(const std::string& s) {
    size_t b = 0, e = s.size();
    while (b < e && isspace(static_cast<unsigned char>(s[b]))) b++;
    while (e > b && isspace(static_cast<unsigned char>(s[e - 1]))) e--;
    return s.substr(b, e - b);
}

std::vector<std::string> split(const std::string& s, char sep) {
    std::vector<std::string> out;
    std::string cur;
    for (char c : s) {
        if (c == sep) {
            out.push_back(cur);
            cur.clear();
        } else {
            cur.push_back(c);
        }
    }
    out.push_back(cur);
    return out;
}

std::string to_lower(std::string s) {
    for (auto& c : s) c = static_cast<char>(tolower(static_cast<unsigned char>(c)));
    return s;
}

bool starts_with(const std::string& s, const std::string& p) { return s.compare(0, p.size(), p) == 0; }
bool ends_with(const std::string& s, const std::string& x) {
    return s.size() >= x.size() && s.compare(s.size() - x.size(), x.size(), x) == 0;
}

bool read_file(const std::string& path, std::string& out) {
    FILE* f = fopen(path.c_str(), "rb");
    if (!f) return false;
    out.clear();
    char buf[8192];
    size_t n;
    while ((n = fread(buf, 1, sizeof(buf), f)) > 0) out.append(buf, n);
    fclose(f);
    return true;
}

bool write_file(const std::string& path, const std::string& data) {
    FILE* f = fopen(path.c_str(), "wb");
    if (!f) return false;
    bool ok = fwrite(data.data(), 1, data.size(), f) == data.size();
    ok = (fclose(f) == 0) && ok;
    return ok;
}

bool write_file_atomic(const std::string& path, const std::string& data) {
    std::string tmp = path + ".tmp";
    if (!write_file(tmp, data)) return false;
    return rename(tmp.c_str(), path.c_str()) == 0;
}

bool file_exists(const std::string& path) {
    struct stat st {};
    return stat(path.c_str(), &st) == 0;
}

bool is_dir(const std::string& path) {
    struct stat st {};
    return stat(path.c_str(), &st) == 0 && S_ISDIR(st.st_mode);
}

bool mkdirs(const std::string& path) {
    if (path.empty()) return false;
    std::string cur;
    for (size_t i = 0; i < path.size(); i++) {
        cur.push_back(path[i]);
        if (path[i] == '/' || i + 1 == path.size()) {
            if (cur == "/") continue;
            if (mkdir(cur.c_str(), 0755) != 0 && errno != EEXIST) return false;
        }
    }
    return is_dir(path);
}

std::vector<std::string> list_dir(const std::string& path) {
    std::vector<std::string> out;
    DIR* d = opendir(path.c_str());
    if (!d) return out;
    while (dirent* e = readdir(d)) {
        if (!strcmp(e->d_name, ".") || !strcmp(e->d_name, "..")) continue;
        out.emplace_back(e->d_name);
    }
    closedir(d);
    std::sort(out.begin(), out.end());
    return out;
}

bool remove_tree(const std::string& path) {
    struct stat st {};
    if (lstat(path.c_str(), &st) != 0) return false;
    if (S_ISDIR(st.st_mode)) {
        for (const auto& name : list_dir(path)) remove_tree(path + "/" + name);
        return rmdir(path.c_str()) == 0;
    }
    return unlink(path.c_str()) == 0;
}

int64_t file_size(const std::string& path) {
    struct stat st {};
    if (stat(path.c_str(), &st) != 0) return -1;
    return static_cast<int64_t>(st.st_size);
}

namespace {
struct ThreadStart {
    std::function<void()> fn;
};
void* thread_entry(void* arg) {
    auto* start = static_cast<ThreadStart*>(arg);
    start->fn();
    delete start;
    return nullptr;
}
}  // namespace

bool spawn_thread(std::function<void()> fn, size_t stack_bytes, const char* name) {
    pthread_attr_t attr;
    pthread_attr_init(&attr);
    pthread_attr_setstacksize(&attr, stack_bytes);
    pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED);
    auto* start = new ThreadStart{std::move(fn)};
    pthread_t tid;
    int rc = pthread_create(&tid, &attr, thread_entry, start);
    pthread_attr_destroy(&attr);
    if (rc != 0) {
        delete start;
        return false;
    }
#if defined(__GLIBC__) || defined(__UCLIBC__)
    if (name) pthread_setname_np(tid, name);
#else
    (void)name;
#endif
    return true;
}

}  // namespace fc

#include "record/recorder.hpp"

#include <fcntl.h>
#include <sys/statvfs.h>
#include <unistd.h>

#include <algorithm>
#include <cmath>
#include <cstdio>

#include "common/log.hpp"
#include "common/util.hpp"

namespace fc {

namespace {
const size_t kQueueInternal = 40;           // 约 2 秒的帧
const size_t kQueueUsb = 100;               // 约 5 秒：U 盘偶尔会卡一下（尤其是定期落盘时）
const int64_t kUsbSyncNs = 5000000000LL;    // U 盘上每 5 秒落盘一次，断电最多丢几秒

// /proc/mounts 用八进制转义空格、制表符、换行和反斜杠
std::string unescape_mount(const std::string& s) {
    std::string out;
    for (size_t i = 0; i < s.size(); i++) {
        if (s[i] == '\\' && i + 3 < s.size()) {
            const char* p = s.c_str() + i + 1;
            if (p[0] >= '0' && p[0] <= '3' && p[1] >= '0' && p[1] <= '7' && p[2] >= '0' && p[2] <= '7') {
                out += static_cast<char>((p[0] - '0') * 64 + (p[1] - '0') * 8 + (p[2] - '0'));
                i += 3;
                continue;
            }
        }
        out += s[i];
    }
    return out;
}

std::string strip_slash(std::string s) {
    while (s.size() > 1 && s.back() == '/') s.pop_back();
    return s;
}

std::string read_proc_mounts() {
    std::string text;
    read_file("/proc/self/mounts", text);
    return text;
}

void sync_dir(const std::string& path) {
    int fd = open(path.c_str(), O_RDONLY | O_DIRECTORY);
    if (fd < 0) return;
    syncfs(fd);
    close(fd);
}

std::string storage_label(const std::string& storage) { return storage == "usb" ? "U 盘" : "车上存储"; }
}  // namespace

bool find_mount(const std::string& mounts_text, const std::string& dir, MountEntry* out) {
    std::string want = strip_slash(dir);
    bool found = false;
    size_t pos = 0;
    while (pos < mounts_text.size()) {
        size_t end = mounts_text.find('\n', pos);
        if (end == std::string::npos) end = mounts_text.size();
        std::string line = mounts_text.substr(pos, end - pos);
        pos = end + 1;
        // source target fstype options dump pass
        std::vector<std::string> f;
        size_t i = 0;
        while (i < line.size() && f.size() < 4) {
            while (i < line.size() && line[i] == ' ') i++;
            size_t j = line.find(' ', i);
            if (j == std::string::npos) j = line.size();
            if (j > i) f.push_back(line.substr(i, j - i));
            i = j;
        }
        if (f.size() < 4) continue;
        if (strip_slash(unescape_mount(f[1])) != want) continue;
        MountEntry m;
        m.source = unescape_mount(f[0]);
        m.target = want;
        m.fstype = f[2];
        m.rw = f[3] == "rw" || starts_with(f[3], "rw,");
        if (out) *out = m;
        found = true;  // 继续往后找：后挂上的盖住先挂的
    }
    return found;
}

Recorder::Recorder(std::string data_dir, std::string usb_dir, int64_t min_free_mb)
    : dir_(std::move(data_dir)),
      usb_dir_(usb_dir.empty() ? std::string() : strip_slash(usb_dir)),
      min_free_bytes_(std::max<int64_t>(min_free_mb, 16) << 20),
      read_mounts_(read_proc_mounts) {}

Recorder::~Recorder() { stop(); }

std::string Recorder::session() const {
    std::lock_guard<std::mutex> lock(mu_);
    return session_;
}

std::string Recorder::storage() const {
    std::lock_guard<std::mutex> lock(mu_);
    return storage_;
}

bool Recorder::valid_id(const std::string& id) const {
    // YYYY-MM-DD_NNN
    if (id.size() < 14 || id.size() > 20) return false;
    for (size_t i = 0; i < id.size(); i++) {
        char c = id[i];
        bool ok = (i == 4 || i == 7) ? c == '-' : (i == 10 ? c == '_' : (c >= '0' && c <= '9'));
        if (!ok) return false;
    }
    return true;
}

int64_t Recorder::free_bytes_of(const std::string& path) {
    struct statvfs st {};
    if (statvfs(path.c_str(), &st) != 0) return -1;
    return static_cast<int64_t>(st.f_bavail) * static_cast<int64_t>(st.f_frsize);
}

Recorder::UsbStatus Recorder::usb_status() const {
    UsbStatus u;
    if (usb_dir_.empty()) return u;
    u.configured = true;
    u.dir = usb_dir_;
    u.root = usb_dir_ + "/foxcar";
    MountEntry m;
    // 只认挂载点：U 盘拔掉后 /mnt/udisk 还是个空目录，往里写会写进系统分区
    if (!find_mount(read_mounts_ ? read_mounts_() : std::string(), usb_dir_, &m)) return u;
    u.mounted = true;
    u.writable = m.rw;
    u.fstype = m.fstype;
    u.source = m.source;
    u.free_bytes = free_bytes_of(usb_dir_);
    return u;
}

Recorder::Target Recorder::choose_target() const {
    Target internal{"internal", dir_, ""};
    UsbStatus u = usb_status();
    if (!u.mounted) return internal;
    if (!u.writable) {
        internal.note = "U 盘是只读挂载的";
        return internal;
    }
    if (u.free_bytes >= 0 && u.free_bytes < kUsbMinFreeBytes * 2) {
        internal.note = "U 盘空间不足（剩余 " + std::to_string(u.free_bytes >> 20) + "MB）";
        return internal;
    }
    return {"usb", u.root, ""};
}

std::vector<Recorder::Root> Recorder::roots() const {
    std::vector<Root> out;
    UsbStatus u = usb_status();
    if (u.mounted) out.push_back({"usb", u.root});
    out.push_back({"internal", dir_});
    return out;
}

std::string Recorder::next_session_id() const {
    // 编号在两个存储里连续，并记住用过的最大编号：U 盘上的会话搬到 PC 后再录，不会和 PC 上已有的同名
    std::string date = local_date();
    int max_n = 0;
    auto scan = [&](const std::string& name) {
        if (starts_with(name, date + "_")) max_n = std::max(max_n, atoi(name.c_str() + date.size() + 1));
    };
    for (const auto& r : roots())
        for (const auto& name : list_dir(r.root)) scan(name);
    std::string last;
    if (read_file(dir_ + "/.last_session", last))
        for (const auto& line : split(last, '\n')) scan(trim(line));
    char buf[32];
    snprintf(buf, sizeof(buf), "%s_%03d", date.c_str(), max_n + 1);
    return buf;
}

bool Recorder::open_session(const Target& t, const nlohmann::ordered_json& meta, StartInfo* info, std::string* err) {
    std::string where = storage_label(t.storage);
    std::string fstype;
    if (t.storage == "usb") {
        // 再确认一次 U 盘还挂着：拔掉后 /mnt/udisk 只是系统分区上的空目录
        UsbStatus u = usb_status();
        if (!u.mounted || !u.writable) {
            if (err) *err = "U 盘已拔出或变成只读";
            return false;
        }
        fstype = u.fstype;
    }
    if (!mkdirs(t.root)) {
        if (err) *err = "无法创建数据目录 " + t.root;
        return false;
    }
    int64_t free_b = free_bytes_of(t.root);
    if (free_b >= 0 && free_b < min_free_for(t.storage) * 2) {
        if (err) *err = where + "空间不足（剩余 " + std::to_string(free_b >> 20) + "MB）";
        return false;
    }
    std::string id = next_session_id();
    std::string path = t.root + "/" + id;
    if (!mkdirs(path + "/frames")) {
        if (err) *err = "无法创建会话目录 " + path;
        return false;
    }
    int64_t start_mono = mono_ns();
    nlohmann::ordered_json m;
    m["schema"] = 1;
    m["session"] = id;
    for (auto it = meta.begin(); it != meta.end(); ++it)
        if (it.key() != "schema" && it.key() != "session") m[it.key()] = it.value();
    m["created_wall"] = wall_iso8601();
    m["created_mono_ns"] = start_mono;
    if (!m.contains("notes")) m["notes"] = "";
    if (!write_file_atomic(path + "/meta.json", m.dump(2) + "\n")) {
        if (err) *err = "无法写入 meta.json";
        return false;
    }
    FILE* log = fopen((path + "/log.jsonl").c_str(), "w");
    if (!log) {
        if (err) *err = "无法创建 log.jsonl";
        return false;
    }
    remember_session(id);
    {
        std::lock_guard<std::mutex> lock(mu_);
        session_ = id;
        session_path_ = path;
        storage_ = t.storage;
        fstype_ = fstype;
        max_queue_ = t.storage == "usb" ? kQueueUsb : kQueueInternal;
        max_frames_ = (fstype == "vfat" || fstype == "exfat") ? fat_max_frames_ : 0;
        meta_ = m;
        log_ = log;
        start_mono_ = start_mono;
    }
    if (info) {
        info->session = id;
        info->storage = t.storage;
        info->path = path;
    }
    return true;
}

void Recorder::remember_session(const std::string& id) const {
    // .last_session 每个日期一行，记着这个日期用过的最大编号。只记一行的话，板子时间在联网对时的日期和
    // 开机默认日期之间来回跳时，编号会从 1 重来
    std::string text, out;
    read_file(dir_ + "/.last_session", text);
    std::vector<std::string> keep;
    for (const auto& line : split(text, '\n')) {
        std::string l = trim(line);
        if (valid_id(l) && l.compare(0, 11, id, 0, 11) != 0) keep.push_back(l);
    }
    keep.push_back(id);
    if (keep.size() > 64) keep.erase(keep.begin(), keep.end() - 64);
    for (const auto& l : keep) out += l + "\n";
    mkdirs(dir_);
    write_file_atomic(dir_ + "/.last_session", out);
}

bool Recorder::start(nlohmann::ordered_json meta, StartInfo* info, std::string* err) {
    if (active_) {
        std::lock_guard<std::mutex> lock(mu_);
        if (err) *err = stopping_ ? "上一段录制还在保存，稍等再开始" : "已经在录制";
        return false;
    }
    if (thread_.joinable()) thread_.join();
    Target t = choose_target();
    std::string note = t.note;
    StartInfo si;
    std::string e;
    bool ok = open_session(t, meta, &si, &e);
    if (!ok && t.storage == "usb") {
        note = "U 盘写不进去（" + e + "）";
        ok = open_session({"internal", dir_, ""}, meta, &si, &e);
    }
    if (!ok) {
        if (err) *err = e;
        return false;
    }
    si.note = note;
    {
        std::lock_guard<std::mutex> lock(mu_);
        queue_.clear();
        stopping_ = false;
        pending_event_.clear();
    }
    written_ = 0;
    dropped_ = 0;
    bytes_ = 0;
    active_ = true;
    thread_ = std::thread([this] { writer_loop(); });
    if (info) *info = si;
    LOGI("开始录制：%s（%s）", si.path.c_str(), storage_label(si.storage).c_str());
    return true;
}

void Recorder::request_stop() {
    {
        std::lock_guard<std::mutex> lock(mu_);
        if (!active_) return;
        stopping_ = true;
    }
    cv_.notify_all();
}

void Recorder::stop() {
    request_stop();
    if (thread_.joinable()) thread_.join();
}

bool Recorder::add(const JpegPtr& jpeg, nlohmann::ordered_json row) {
    if (!active_) return false;
    std::lock_guard<std::mutex> lock(mu_);
    if (stopping_) return false;
    if (queue_.size() >= max_queue_) {
        dropped_++;
        return false;
    }
    if (!pending_event_.empty()) {
        row["event"] = pending_event_;
        pending_event_.clear();
    }
    queue_.push_back({jpeg, std::move(row)});
    cv_.notify_one();
    return true;
}

void Recorder::mark_event(const std::string& code) {
    std::lock_guard<std::mutex> lock(mu_);
    if (!active_) return;
    pending_event_ = pending_event_.empty() ? code : pending_event_ + "," + code;
}

void Recorder::writer_loop() {
    int64_t last_flush = mono_ns(), last_space_check = 0, last_sync = mono_ns();
    std::string reason;
    // 结束一个会话：补写 meta.json 里的统计并落盘。写盘不持锁：U 盘慢的时候这里要几百毫秒，
    // 持锁会卡住 add()（摄像头线程）、mark_event()（控制线程发事件时）和遥测
    auto finish_session = [this]() {
        FILE* log = nullptr;
        nlohmann::ordered_json meta;
        std::string path, id;
        {
            std::lock_guard<std::mutex> lock(mu_);
            log = log_;
            log_ = nullptr;
            meta_["frames"] = written_.load();
            meta_["dropped"] = dropped_.load();
            meta_["duration_s"] = std::round((mono_ns() - start_mono_) / 1e7) / 100;
            meta_["ended_wall"] = wall_iso8601();
            meta = meta_;
            path = session_path_;
            id = session_;
        }
        if (log) {
            fflush(log);
            fsync(fileno(log));
            fclose(log);
        }
        write_file_atomic(path + "/meta.json", meta.dump(2) + "\n");
        sync_dir(path);
        LOGI("录制结束：%s，%lld 帧，丢弃 %lld 帧", id.c_str(), static_cast<long long>(meta["frames"].get<int64_t>()),
             static_cast<long long>(meta["dropped"].get<int64_t>()));
    };
    for (;;) {
        Item item;
        {
            std::unique_lock<std::mutex> lock(mu_);
            cv_.wait_for(lock, std::chrono::milliseconds(500), [this] { return stopping_ || !queue_.empty(); });
            if (queue_.empty()) {
                if (stopping_) break;
                if (log_ && mono_ns() - last_flush > 1000000000LL) {
                    fflush(log_);
                    last_flush = mono_ns();
                }
                continue;
            }
            item = std::move(queue_.front());
            queue_.pop_front();
        }
        if (max_frames_ > 0 && written_.load() >= max_frames_) {
            std::string old_id = session_, storage = storage_;
            nlohmann::ordered_json meta = meta_;
            meta.erase("frames");
            meta.erase("dropped");
            meta.erase("duration_s");
            meta.erase("ended_wall");
            meta.erase("created_wall");
            meta.erase("created_mono_ns");
            meta["continued_from"] = old_id;
            finish_session();
            std::string e;
            if (!open_session({storage, session_path_.substr(0, session_path_.rfind('/')), ""}, meta, nullptr, &e)) {
                reason = "分段时新建会话失败（" + e + "），已停止录制";
                std::lock_guard<std::mutex> lock(mu_);
                session_path_.clear();
                break;
            }
            written_ = 0;
            dropped_ = 0;
            bytes_ = 0;
            last_flush = last_sync = mono_ns();
            if (on_event_)
                on_event_("info", "record_split", old_id + " 满 " + std::to_string(max_frames_) + " 帧，接着录到 " + session());
        }
        int64_t i = written_.load();
        char name[32];
        snprintf(name, sizeof(name), "frames/%09lld.jpg", static_cast<long long>(i));
        std::string data(item.jpeg->begin(), item.jpeg->end());
        if (!write_file(session_path_ + "/" + name, data)) {
            reason = storage_ == "usb" ? "写入 U 盘失败（U 盘被拔出、写满或出错），已停止录制"
                                       : "写入图像失败（存储满了或出错），已停止录制";
            break;
        }
        item.row["i"] = i;
        item.row["frame"] = name;
        std::string line = item.row.dump(-1, ' ', false, nlohmann::ordered_json::error_handler_t::replace);
        fputs(line.c_str(), log_);
        fputc('\n', log_);
        written_++;
        bytes_ += static_cast<int64_t>(data.size() + line.size() + 1);
        int64_t now = mono_ns();
        if (now - last_flush > 1000000000LL) {
            fflush(log_);
            last_flush = now;
        }
        if (storage_ == "usb" && now - last_sync > kUsbSyncNs) {
            // FAT 没有日志，车是直接断电关机的：定期落盘，断电时只丢最后几秒
            fflush(log_);
            syncfs(fileno(log_));
            last_sync = mono_ns();
        }
        if (now - last_space_check > 5000000000LL) {
            last_space_check = now;
            int64_t free_b = free_bytes_of(session_path_);
            if (free_b >= 0 && free_b < min_free_for(storage_)) {
                reason = storage_label(storage_) + "空间不足，已停止录制";
                break;
            }
        }
    }
    // 收尾：补写 meta.json 里的统计
    std::string last_id = session();
    int64_t frames = written_.load();
    bool usb = storage_ == "usb";
    if (!session_path_.empty()) finish_session();
    {
        std::lock_guard<std::mutex> lock(mu_);
        queue_.clear();
        active_ = false;
        stopping_ = false;
    }
    // 回调放在锁外，回调里可以再调用 Recorder
    if (!on_event_) return;
    if (!reason.empty())
        on_event_("error", "record_stopped", reason);
    else
        on_event_("info", "record_stop",
                  "录制结束 " + last_id + "，共 " + std::to_string(frames) + " 帧" + (usb ? "（U 盘）" : ""));
}

std::vector<Recorder::SessionInfo> Recorder::list() const {
    std::vector<SessionInfo> out;
    std::string active_path;
    if (active_) {
        std::lock_guard<std::mutex> lock(mu_);
        active_path = session_path_;
    }
    for (const auto& r : roots()) {
        for (const auto& name : list_dir(r.root)) {
            if (!valid_id(name)) continue;
            std::string path = r.root + "/" + name;
            if (!is_dir(path)) continue;
            SessionInfo s;
            s.id = name;
            s.storage = r.storage;
            s.active = path == active_path;
            std::string text;
            nlohmann::json meta;
            if (read_file(path + "/meta.json", text)) meta = nlohmann::json::parse(text, nullptr, false);
            if (meta.is_object()) {
                if (meta.contains("created_wall") && meta["created_wall"].is_string()) s.created = meta["created_wall"];
                if (meta.contains("duration_s") && meta["duration_s"].is_number()) s.duration_s = meta["duration_s"];
            }
            if (s.active) {
                s.frames = written_.load();
                s.bytes = bytes_.load();
                s.duration_s = std::round((mono_ns() - start_mono_) / 1e7) / 100;
            } else if (meta.is_object() && meta.contains("frames") && meta["frames"].is_number()) {
                s.frames = meta["frames"];
            } else {
                s.frames = static_cast<int64_t>(list_dir(path + "/frames").size());
            }
            if (!s.active) {
                int64_t total = 0;
                for (const auto& f : {std::string("/meta.json"), std::string("/log.jsonl")}) {
                    int64_t sz = file_size(path + f);
                    if (sz > 0) total += sz;
                }
                // 图像大小按平均值估算，避免逐个 stat 上万个文件
                auto frames = list_dir(path + "/frames");
                if (!frames.empty()) {
                    int64_t sample = 0;
                    int n = 0;
                    for (size_t k = 0; k < frames.size() && n < 20; k += std::max<size_t>(1, frames.size() / 20), n++) {
                        int64_t sz = file_size(path + "/frames/" + frames[k]);
                        if (sz > 0) sample += sz;
                    }
                    if (n > 0) total += sample / n * static_cast<int64_t>(frames.size());
                }
                s.bytes = total;
            }
            out.push_back(s);
        }
    }
    std::stable_sort(out.begin(), out.end(), [](const SessionInfo& a, const SessionInfo& b) { return a.id < b.id; });
    return out;
}

std::string Recorder::find_session(const std::string& id, const std::string& storage) const {
    if (!valid_id(id)) return "";
    for (const auto& r : roots()) {
        if (!storage.empty() && r.storage != storage) continue;
        std::string path = r.root + "/" + id;
        if (is_dir(path)) return path;
    }
    return "";
}

bool Recorder::remove(const std::string& id, const std::string& storage, std::string* err) {
    if (!valid_id(id)) {
        if (err) *err = "会话名不合法";
        return false;
    }
    if (!storage.empty() && storage != "usb" && storage != "internal") {
        if (err) *err = "storage 只能是 usb 或 internal";
        return false;
    }
    std::string path = find_session(id, storage);
    if (path.empty()) {
        if (err) *err = "没有这个会话";
        return false;
    }
    if (active_) {
        std::lock_guard<std::mutex> lock(mu_);
        if (session_path_ == path) {
            if (err) *err = "正在录制这个会话，先停止录制";
            return false;
        }
    }
    if (!remove_tree(path)) {
        if (err) *err = "删除失败";
        return false;
    }
    return true;
}

}  // namespace fc

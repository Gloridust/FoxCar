#include "record/recorder.hpp"

#include <sys/statvfs.h>
#include <unistd.h>

#include <algorithm>
#include <cmath>
#include <cstdio>

#include "common/log.hpp"
#include "common/util.hpp"

namespace fc {

namespace {
const size_t kMaxQueue = 40;               // 约 2 秒的帧
}  // namespace

Recorder::Recorder(std::string data_dir, int64_t min_free_mb)
    : dir_(std::move(data_dir)), min_free_bytes_(std::max<int64_t>(min_free_mb, 16) << 20) {}

Recorder::~Recorder() { stop(); }

std::string Recorder::session() const {
    std::lock_guard<std::mutex> lock(mu_);
    return session_;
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

std::string Recorder::next_session_id() const {
    std::string date = local_date();
    int max_n = 0;
    for (const auto& name : list_dir(dir_)) {
        if (!starts_with(name, date + "_")) continue;
        max_n = std::max(max_n, atoi(name.c_str() + date.size() + 1));
    }
    char buf[32];
    snprintf(buf, sizeof(buf), "%s_%03d", date.c_str(), max_n + 1);
    return buf;
}

int64_t Recorder::free_bytes() const {
    struct statvfs st {};
    if (statvfs(dir_.c_str(), &st) != 0) return -1;
    return static_cast<int64_t>(st.f_bavail) * static_cast<int64_t>(st.f_frsize);
}

bool Recorder::start(nlohmann::ordered_json meta, std::string* session_id, std::string* err) {
    if (active_) {
        if (err) *err = "已经在录制";
        return false;
    }
    if (thread_.joinable()) thread_.join();
    if (!mkdirs(dir_)) {
        if (err) *err = "无法创建数据目录 " + dir_;
        return false;
    }
    int64_t free_b = free_bytes();
    if (free_b >= 0 && free_b < min_free_bytes_ * 2) {
        if (err) *err = "存储空间不足（剩余 " + std::to_string(free_b >> 20) + "MB）";
        return false;
    }
    std::string id = next_session_id();
    std::string path = dir_ + "/" + id;
    if (!mkdirs(path + "/frames")) {
        if (err) *err = "无法创建会话目录 " + path;
        return false;
    }
    start_mono_ = mono_ns();
    nlohmann::ordered_json m;
    m["schema"] = 1;
    m["session"] = id;
    for (auto it = meta.begin(); it != meta.end(); ++it)
        if (it.key() != "schema" && it.key() != "session") m[it.key()] = it.value();
    m["created_wall"] = wall_iso8601();
    m["created_mono_ns"] = start_mono_;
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
    {
        std::lock_guard<std::mutex> lock(mu_);
        session_ = id;
        session_path_ = path;
        meta_ = m;
        log_ = log;
        queue_.clear();
        stopping_ = false;
        pending_event_.clear();
    }
    written_ = 0;
    dropped_ = 0;
    bytes_ = 0;
    active_ = true;
    thread_ = std::thread([this] { writer_loop(); });
    if (session_id) *session_id = id;
    LOGI("开始录制：%s", path.c_str());
    return true;
}

void Recorder::stop() {
    {
        std::lock_guard<std::mutex> lock(mu_);
        if (!active_ && !thread_.joinable()) return;
        stopping_ = true;
    }
    cv_.notify_all();
    if (thread_.joinable()) thread_.join();
}

bool Recorder::add(const JpegPtr& jpeg, nlohmann::ordered_json row) {
    if (!active_) return false;
    std::lock_guard<std::mutex> lock(mu_);
    if (stopping_) return false;
    if (queue_.size() >= kMaxQueue) {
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
    int64_t last_flush = mono_ns(), last_space_check = 0;
    std::string reason;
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
        int64_t i = written_.load();
        char name[32];
        snprintf(name, sizeof(name), "frames/%09lld.jpg", static_cast<long long>(i));
        std::string data(item.jpeg->begin(), item.jpeg->end());
        if (!write_file(session_path_ + "/" + name, data)) {
            reason = "写入图像失败（存储满了或出错）";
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
        if (now - last_space_check > 5000000000LL) {
            last_space_check = now;
            int64_t free_b = free_bytes();
            if (free_b >= 0 && free_b < min_free_bytes_) {
                reason = "存储空间不足，已停止录制";
                break;
            }
        }
    }
    // 收尾：补写 meta.json 里的统计
    {
        std::lock_guard<std::mutex> lock(mu_);
        if (log_) {
            fflush(log_);
            fsync(fileno(log_));
            fclose(log_);
            log_ = nullptr;
        }
        meta_["frames"] = written_.load();
        meta_["dropped"] = dropped_.load();
        meta_["duration_s"] = std::round((mono_ns() - start_mono_) / 1e7) / 100;
        meta_["ended_wall"] = wall_iso8601();
        write_file_atomic(session_path_ + "/meta.json", meta_.dump(2) + "\n");
        sync();
        LOGI("录制结束：%s，%lld 帧，丢弃 %lld 帧", session_.c_str(), static_cast<long long>(written_.load()),
             static_cast<long long>(dropped_.load()));
        queue_.clear();
        active_ = false;
        stopping_ = false;
    }
    // 回调放在锁外，回调里可以再调用 Recorder
    if (!reason.empty() && on_event_) on_event_("error", "record_stopped", reason);
}

std::vector<Recorder::SessionInfo> Recorder::list() const {
    std::vector<SessionInfo> out;
    std::string active_id = active_ ? session() : "";
    for (const auto& name : list_dir(dir_)) {
        if (!valid_id(name)) continue;
        std::string path = dir_ + "/" + name;
        SessionInfo s;
        s.id = name;
        s.active = name == active_id;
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
    return out;
}

bool Recorder::remove(const std::string& id, std::string* err) {
    if (!valid_id(id)) {
        if (err) *err = "会话名不合法";
        return false;
    }
    if (active_ && session() == id) {
        if (err) *err = "正在录制这个会话，先停止录制";
        return false;
    }
    std::string path = dir_ + "/" + id;
    if (!is_dir(path)) {
        if (err) *err = "没有这个会话";
        return false;
    }
    if (!remove_tree(path)) {
        if (err) *err = "删除失败";
        return false;
    }
    return true;
}

}  // namespace fc

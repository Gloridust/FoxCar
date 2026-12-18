// 录制：每个会话一个目录（meta.json、log.jsonl、frames/*.jpg），格式见 docs/data-format.md。
// 写盘在独立线程里做，队列满了就丢帧（并计数），保证控制和推理不被 eMMC 卡住。
#pragma once

#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <deque>
#include <functional>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "camera/camera.hpp"
#include "nlohmann/json.hpp"

namespace fc {

class Recorder {
public:
    using EventFn = std::function<void(const std::string& level, const std::string& code, const std::string& msg)>;
    struct SessionInfo {
        std::string id;
        int64_t frames = 0;
        int64_t bytes = 0;
        std::string created;
        double duration_s = 0;
        bool active = false;
    };

    // min_free_mb：剩余空间低于这个值就停止录制（录制目录在系统分区上时要留足余量）
    Recorder(std::string data_dir, int64_t min_free_mb);
    ~Recorder();
    void set_event_handler(EventFn fn) { on_event_ = std::move(fn); }

    // meta 里由调用方填好 car_id、sim、software、camera、vehicle；session 与时间由这里补上
    bool start(nlohmann::ordered_json meta, std::string* session_id, std::string* err);
    void stop();
    bool active() const { return active_.load(); }
    std::string session() const;
    int64_t frames() const { return written_.load(); }
    int64_t dropped() const { return dropped_.load(); }
    // row 是 log.jsonl 的一行（"i" 和 "frame" 由这里填写）
    bool add(const JpegPtr& jpeg, nlohmann::ordered_json row);
    // 标记一个事件，写进下一帧的 event 字段
    void mark_event(const std::string& code);

    std::vector<SessionInfo> list() const;
    bool remove(const std::string& id, std::string* err);
    bool valid_id(const std::string& id) const;
    std::string session_dir(const std::string& id) const { return dir_ + "/" + id; }
    int64_t free_bytes() const;
    const std::string& data_dir() const { return dir_; }

private:
    struct Item {
        JpegPtr jpeg;
        nlohmann::ordered_json row;
    };
    void writer_loop();
    std::string next_session_id() const;

    std::string dir_;
    int64_t min_free_bytes_;
    EventFn on_event_;
    mutable std::mutex mu_;
    std::condition_variable cv_;
    std::deque<Item> queue_;
    std::thread thread_;
    std::atomic<bool> active_{false};
    bool stopping_ = false;
    std::string session_, session_path_;
    nlohmann::ordered_json meta_;
    int64_t start_mono_ = 0;
    std::atomic<int64_t> written_{0}, dropped_{0}, bytes_{0};
    std::string pending_event_;
    FILE* log_ = nullptr;
};

}  // namespace fc

// 录制：每个会话一个目录（meta.json、log.jsonl、frames/*.jpg），格式见 docs/data-format.md。
// 写盘在独立线程里做，队列满了就丢帧（并计数），保证控制和推理不被 eMMC 卡住。
//
// 两个存储位置：插着 U 盘（record_usb_dir 是一个可写的挂载点）就写到 U 盘的 foxcar/ 目录，
// 否则写到 data_dir（车上的系统分区）。每次开始录制时重新判断，不在开机时定死。
#pragma once

#include <algorithm>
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

// /proc/mounts 里的一条记录
struct MountEntry {
    std::string source, target, fstype;
    bool rw = false;
};
// 在 /proc/mounts 格式的文本里找挂载点正好是 dir 的记录；同一挂载点叠了几层时取最后一条（最上层）
bool find_mount(const std::string& mounts_text, const std::string& dir, MountEntry* out);

class Recorder {
public:
    using EventFn = std::function<void(const std::string& level, const std::string& code, const std::string& msg)>;
    struct SessionInfo {
        std::string id;
        std::string storage;  // "usb" 或 "internal"
        int64_t frames = 0;
        int64_t bytes = 0;
        std::string created;
        double duration_s = 0;
        bool active = false;
    };
    struct UsbStatus {
        bool configured = false;  // record_usb_dir 不为空
        bool mounted = false;     // 那里挂着一个文件系统
        bool writable = false;    // 以读写方式挂载
        std::string dir, root, fstype, source;  // root = dir + "/foxcar"
        int64_t free_bytes = -1;
    };
    struct Target {
        std::string storage;  // "usb" 或 "internal"
        std::string root;     // 会话目录所在的目录
        std::string note;     // 插着 U 盘却没有用上时的原因
    };
    struct StartInfo {
        std::string session, storage, path, note;
    };

    // min_free_mb：系统分区剩余空间低于这个值就停止录制（要给系统留余量）；U 盘上的下限固定 64MB
    Recorder(std::string data_dir, std::string usb_dir, int64_t min_free_mb);
    ~Recorder();
    void set_event_handler(EventFn fn) { on_event_ = std::move(fn); }
    // 单元测试用：替换读取 /proc/self/mounts 的函数
    void set_mounts_reader(std::function<std::string()> fn) { read_mounts_ = std::move(fn); }

    UsbStatus usb_status() const;
    // 下一次录制会写到哪里（不创建目录）
    Target choose_target() const;

    // meta 里由调用方填好 car_id、sim、software、camera、vehicle；session 与时间由这里补上
    bool start(nlohmann::ordered_json meta, StartInfo* info, std::string* err);
    // 请求停止后立即返回：剩下的帧写完、落盘后，写盘线程发 record_stop 事件，active() 才变成 false。
    // U 盘慢的时候收尾要好几秒，不能卡住调用它的手柄线程和网络线程（急停、驾驶指令也从那里来）
    void request_stop();
    void stop();  // 停止并等写盘线程结束（退出程序时用）
    bool active() const { return active_.load(); }
    std::string session() const;
    std::string storage() const;  // 正在录制（或上一次录制）的存储
    int64_t frames() const { return written_.load(); }
    int64_t dropped() const { return dropped_.load(); }
    // row 是 log.jsonl 的一行（"i" 和 "frame" 由这里填写）
    bool add(const JpegPtr& jpeg, nlohmann::ordered_json row);
    // 标记一个事件，写进下一帧的 event 字段
    void mark_event(const std::string& code);

    // 两个存储里的会话，按会话名排序；同名会话两边都有时各列一条
    std::vector<SessionInfo> list() const;
    // storage 为空时先找 U 盘再找车上
    std::string find_session(const std::string& id, const std::string& storage = "") const;
    bool remove(const std::string& id, const std::string& storage, std::string* err);
    bool valid_id(const std::string& id) const;
    int64_t free_bytes() const { return free_bytes_of(dir_); }  // 车上存储的剩余空间
    static int64_t free_bytes_of(const std::string& path);
    const std::string& data_dir() const { return dir_; }

    static constexpr int64_t kUsbMinFreeBytes = 64LL << 20;
    // U 盘是 FAT32 或 exFAT 时一个会话最多录多少帧，满了自动结束并接着录下一个会话；0 表示不分段。
    // 这两种文件系统在一个目录里新建文件要从头扫一遍目录，文件越多越慢（板上实测每多 1000 个文件，
    // FAT32 每建一个文件多 6ms，exFAT 多 4ms；ext4 一直是 0.2–0.4ms）。FAT32 一个目录还最多 65536 项。
    void set_fat_max_frames(int64_t n) { fat_max_frames_ = std::max<int64_t>(n, 0); }

private:
    struct Item {
        JpegPtr jpeg;
        nlohmann::ordered_json row;
    };
    struct Root {
        std::string storage, root;
    };
    std::vector<Root> roots() const;  // 能列出会话的存储（U 盘只读挂载时也列出）
    void writer_loop();
    std::string next_session_id() const;
    void remember_session(const std::string& id) const;
    bool open_session(const Target& t, const nlohmann::ordered_json& meta, StartInfo* info, std::string* err);
    int64_t min_free_for(const std::string& storage) const {
        return storage == "usb" ? kUsbMinFreeBytes : min_free_bytes_;
    }

    std::string dir_, usb_dir_;
    int64_t min_free_bytes_;
    EventFn on_event_;
    std::function<std::string()> read_mounts_;
    mutable std::mutex mu_;
    std::condition_variable cv_;
    std::deque<Item> queue_;
    std::thread thread_;
    std::atomic<bool> active_{false};
    bool stopping_ = false;
    std::string session_, session_path_, storage_, fstype_;
    size_t max_queue_ = 40;
    int64_t max_frames_ = 0;  // 这个会话的分段帧数，0 表示不分段
    int64_t fat_max_frames_ = 1800;
    nlohmann::ordered_json meta_;
    int64_t start_mono_ = 0;
    std::atomic<int64_t> written_{0}, dropped_{0}, bytes_{0};
    std::string pending_event_;
    FILE* log_ = nullptr;
};

}  // namespace fc

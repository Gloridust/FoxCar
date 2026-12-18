#include <poll.h>
#include <pthread.h>
#include <sched.h>

#include "common/config.hpp"
#include "common/log.hpp"
#include "hal/board_parts.hpp"

namespace fc {

bool GpioEncoders::init(const Config& cfg, std::string* err) {
    stop();
    inv_l_ = cfg.get_bool("invert_enc_left");
    inv_r_ = cfg.get_bool("invert_enc_right");
    if (!a_l_.open(gpio_parse(cfg.get("gpio_enc_left_a")), "foxcar-enc-la", err)) return false;
    if (!b_l_.open(gpio_parse(cfg.get("gpio_enc_left_b")), "foxcar-enc-lb", err)) return false;
    if (!a_r_.open(gpio_parse(cfg.get("gpio_enc_right_a")), "foxcar-enc-ra", err)) return false;
    if (!b_r_.open(gpio_parse(cfg.get("gpio_enc_right_b")), "foxcar-enc-rb", err)) return false;
    running_ = true;
    thread_ = std::thread([this] { loop(); });
    return true;
}

void GpioEncoders::stop() {
    if (running_.exchange(false) && thread_.joinable()) thread_.join();
    a_l_.close();
    a_r_.close();
    b_l_.close();
    b_r_.close();
}

void GpioEncoders::loop() {
    // 计数线程优先级高于控制循环，减少事件队列溢出（内核每条线只缓存 16 个事件）
    sched_param sp{};
    sp.sched_priority = 30;
    if (pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp) != 0)
        LOGW("编码器线程无法设置实时优先级（需要 root），高速时可能丢计数");
    pollfd fds[2] = {{a_l_.fd(), POLLIN | POLLPRI, 0}, {a_r_.fd(), POLLIN | POLLPRI, 0}};
    while (running_) {
        int r = poll(fds, 2, 100);
        if (r <= 0) continue;
        for (int side = 0; side < 2; side++) {
            if (!(fds[side].revents & (POLLIN | POLLPRI))) continue;
            GpioEdge& a = side == 0 ? a_l_ : a_r_;
            GpioIn& b = side == 0 ? b_l_ : b_r_;
            bool rising = false;
            uint64_t ts = 0;
            int got;
            while ((got = a.read_event(&rising, &ts)) == 1) {
                int bl = b.get();
                if (bl < 0) {
                    errors_++;
                    continue;
                }
                // A 相跳变时 A 与 B 电平不同 → 正转，相同 → 反转
                int a_level = rising ? 1 : 0;
                int delta = (a_level != bl) ? 1 : -1;
                if (side == 0) {
                    count_l_ += inv_l_ ? -delta : delta;
                } else {
                    count_r_ += inv_r_ ? -delta : delta;
                }
            }
            if (got < 0) errors_++;
        }
    }
}

}  // namespace fc

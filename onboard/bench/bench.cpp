// foxcar-bench：在板子上测算力，结果以 JSON 输出。
//   foxcar-bench cpu                      CPU 侧各环节耗时（预处理、软件 JPEG、JSON、控制循环、内存带宽）
//   foxcar-bench rknn <模型.rknn> [次数]   任意 RKNN 模型的初始化时间、推理延迟、内存
//   foxcar-bench pilot <模型.rknn> [次数]  按驾驶模型约定走完整推理路径（NV12 帧 → 预处理 → NPU → 输出）
//   foxcar-bench venc [次数] [输出目录]    硬件 JPEG 编码速度与色彩（不需要摄像头），输出测试图供 PC 比对
//   foxcar-bench gpioinfo                 只读列出 GPIO 占用情况，检查配置里的引脚是否被别的驱动占着
#include <fcntl.h>
#include <linux/gpio.h>
#include <sys/ioctl.h>
#include <unistd.h>

#include <algorithm>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <map>
#include <string>
#include <vector>

#include "app/system.hpp"
#include "camera/hw_jpeg.hpp"
#include "camera/image.hpp"
#include "car/controller.hpp"
#include "common/config.hpp"
#include "common/util.hpp"
#include "hal/linux_io.hpp"
#include "nlohmann/json.hpp"
#include "nn/pilot.hpp"
#include "nn/rknn_bench.hpp"

using namespace fc;
using json = nlohmann::json;

namespace {

template <typename F>
double time_us(int iters, F&& fn) {
    fn();  // 预热
    int64_t t0 = mono_ns();
    for (int i = 0; i < iters; i++) fn();
    return (mono_ns() - t0) / 1e3 / iters;
}

Nv12Image test_frame(int w, int h) {
    std::vector<uint8_t> rgb(static_cast<size_t>(w) * h * 3);
    for (int y = 0; y < h; y++)
        for (int x = 0; x < w; x++) {
            uint8_t* p = &rgb[(static_cast<size_t>(y) * w + x) * 3];
            p[0] = static_cast<uint8_t>((x * 7 + y * 3) & 255);
            p[1] = static_cast<uint8_t>((x ^ y) & 255);
            p[2] = static_cast<uint8_t>(((x / 8 + y / 8) & 1) * 200);
        }
    Nv12Image img;
    rgb_to_nv12(rgb.data(), w, h, &img);
    return img;
}

json sysinfo() {
    json j;
    std::string text;
    if (read_file("/proc/cpuinfo", text)) {
        for (const auto& line : split(text, '\n')) {
            if (starts_with(line, "model name") || starts_with(line, "Hardware")) {
                auto c = line.find(':');
                if (c != std::string::npos) j[trim(line.substr(0, c))] = trim(line.substr(c + 1));
            }
        }
    }
    SysStats st;
    st.update();
    j["mem_available_mb"] = std::round(st.mem_free_mb());
    j["temp_c"] = st.temp_c();
    return j;
}

json bench_cpu() {
    json r;
    Nv12Image frame = test_frame(320, 192);
    std::vector<uint8_t> rgb(160 * 96 * 3);
    r["nv12_to_rgb_half_320x192_us"] = std::round(time_us(300, [&] {
        nv12_to_rgb_half(frame.view(), rgb.data(), 160 * 3);
    }));
    std::vector<uint8_t> jpg;
    r["sw_jpeg_320x192_q85_ms"] = std::round(time_us(20, [&] { jpeg_encode_nv12(frame.view(), 85, &jpg); }) / 10) / 100;
    r["sw_jpeg_320x192_bytes"] = jpg.size();
    Nv12Image big = test_frame(512, 288);
    r["sw_jpeg_512x288_q60_ms"] = std::round(time_us(10, [&] { jpeg_encode_nv12(big.view(), 60, &jpg); }) / 10) / 100;
    nlohmann::ordered_json t;
    for (int i = 0; i < 30; i++) t["field_" + std::to_string(i)] = 0.123456 * i;
    t["nested"] = {{"a", 1}, {"b", "text"}};
    size_t len = 0;
    r["json_dump_telemetry_us"] = std::round(time_us(500, [&] { len = t.dump().size(); }));
    r["json_bytes"] = len;
    Config cfg;
    cfg.set("closed_loop", "true");
    Controller ctrl(cfg);
    RawAxes raw;
    int64_t now = 1000000000LL;
    int64_t enc = 0;
    r["control_update_us"] = std::round(time_us(5000, [&] {
        now += 20000000LL;
        enc += 3;
        ctrl.human_input(Source::Web, 0.1f, 0.5f, raw, now);
        ctrl.update(now, true, enc, enc, true, 12.0);
    }) * 10) / 10;
    std::vector<uint8_t> a(1 << 20), b(1 << 20, 1);
    double us = time_us(100, [&] { memcpy(a.data(), b.data(), a.size()); });
    r["memcpy_mb_per_s"] = std::round(1.0 / (us / 1e6));
    volatile float acc = 0;
    std::vector<float> va(4096, 1.0001f), vb(4096, 0.9999f);
    us = time_us(200, [&] {
        float s = 0;
        for (size_t i = 0; i < va.size(); i++) s += va[i] * vb[i];
        acc = acc + s;
    });
    r["fp32_dot_mflops"] = std::round(2.0 * 4096 / us);
    return r;
}

json bench_pilot(const std::string& path, int iters) {
    json r;
    Config cfg;
    auto pilot = make_rknn_pilot(cfg);
    std::string err;
    int64_t t0 = mono_ns();
    if (!pilot->load(path, &err)) return {{"error", err}};
    r["load_ms"] = (mono_ns() - t0) / 1e6;
    r["info"] = pilot->info();
    Nv12Image frame = test_frame(cfg.get_int("record_width"), cfg.get_int("record_height"));
    PilotInput in;
    in.frame = frame.view();
    NnOutput out;
    std::vector<double> ms;
    for (int i = 0; i < iters + 3; i++) {
        int64_t s = mono_ns();
        if (!pilot->run(in, &out)) return {{"error", "推理失败"}, {"info", pilot->info()}};
        if (i >= 3) ms.push_back((mono_ns() - s) / 1e6);
    }
    std::sort(ms.begin(), ms.end());
    double sum = 0;
    for (double v : ms) sum += v;
    r["iters"] = ms.size();
    r["mean_ms"] = sum / ms.size();
    r["p50_ms"] = ms[ms.size() / 2];
    r["p95_ms"] = ms[std::min(ms.size() - 1, ms.size() * 95 / 100)];
    r["max_ms"] = ms.back();
    r["output"] = {{"steer", out.steer}, {"throttle", out.throttle}, {"blocked", out.blocked}};
    r["rss_mb"] = process_rss_mb();
    return r;
}

bool load_nv12(const std::string& path, int w, int h, Nv12Image* img) {
    std::string data;
    if (!read_file(path, data) || data.size() != static_cast<size_t>(w) * h * 3 / 2) return false;
    img->w = w;
    img->h = h;
    img->data.assign(data.begin(), data.end());
    return true;
}

// 板端与 PC 数值对比用：原始 NV12 文件 → 驾驶模型输出，每个文件一行 JSON
int pilot_files(const std::string& model, int argc, char** argv) {
    Config cfg;
    auto pilot = make_rknn_pilot(cfg);
    std::string err;
    if (!pilot->load(model, &err)) {
        fprintf(stderr, "%s\n", err.c_str());
        return 1;
    }
    float aux[4] = {0, 0, 0, 0};  // --aux a,b,c,d 作用于它后面的文件
    for (int i = 0; i < argc; i++) {
        if (std::string(argv[i]) == "--aux") {
            if (i + 1 >= argc || sscanf(argv[i + 1], "%f,%f,%f,%f", &aux[0], &aux[1], &aux[2], &aux[3]) != 4) {
                fprintf(stderr, "--aux 后面要跟 4 个逗号分隔的数\n");
                return 1;
            }
            i++;
            continue;
        }
        Nv12Image img;
        if (!load_nv12(argv[i], cfg.get_int("record_width"), cfg.get_int("record_height"), &img)) {
            fprintf(stderr, "读不了 %s（必须是 %dx%d 的 NV12）\n", argv[i], cfg.get_int("record_width"),
                    cfg.get_int("record_height"));
            return 1;
        }
        PilotInput in;
        in.frame = img.view();
        std::copy(aux, aux + 4, in.aux);
        NnOutput out;
        if (!pilot->run(in, &out)) return 1;
        json j = {{"file", argv[i]}, {"steer", out.steer}, {"throttle", out.throttle}, {"blocked", out.blocked},
                  {"blocked_valid", out.blocked_valid}, {"aux", {aux[0], aux[1], aux[2], aux[3]}}};
        printf("%s\n", j.dump().c_str());
    }
    return 0;
}

// 和板端完全相同的预处理：NV12 320x192 → RGB 160x96（HWC uint8）
int preprocess(const std::string& in, const std::string& out) {
    Config cfg;
    int w = cfg.get_int("record_width"), h = cfg.get_int("record_height");
    Nv12Image img;
    if (!load_nv12(in, w, h, &img)) {
        fprintf(stderr, "读不了 %s\n", in.c_str());
        return 1;
    }
    std::vector<uint8_t> rgb(static_cast<size_t>(w / 2) * (h / 2) * 3);
    nv12_to_rgb_half(img.view(), rgb.data(), (w / 2) * 3);
    return write_file(out, std::string(rgb.begin(), rgb.end())) ? 0 : 1;
}

// 彩条 + 灰阶 + 色相渐变，用来检查硬件编码器的色彩（U/V 顺序、全范围还是有限范围）
std::vector<uint8_t> color_pattern(int w, int h) {
    static const uint8_t bars[8][3] = {{255, 255, 255}, {255, 255, 0}, {0, 255, 255}, {0, 255, 0},
                                       {255, 0, 255},   {255, 0, 0},   {0, 0, 255},   {0, 0, 0}};
    std::vector<uint8_t> rgb(static_cast<size_t>(w) * h * 3);
    for (int y = 0; y < h; y++)
        for (int x = 0; x < w; x++) {
            uint8_t* p = &rgb[(static_cast<size_t>(y) * w + x) * 3];
            if (y < h / 2) {
                memcpy(p, bars[x * 8 / w], 3);
            } else if (y < h * 3 / 4) {
                p[0] = p[1] = p[2] = static_cast<uint8_t>(x * 255 / (w - 1));
            } else {
                double hue = 6.0 * x / w;
                int k = static_cast<int>(hue);
                double f = hue - k;
                uint8_t up = static_cast<uint8_t>(255 * f), dn = static_cast<uint8_t>(255 * (1 - f));
                const uint8_t c[6][3] = {{255, up, 0}, {dn, 255, 0}, {0, 255, up}, {0, dn, 255}, {up, 0, 255}, {255, 0, dn}};
                memcpy(p, c[k % 6], 3);
            }
        }
    return rgb;
}

int bench_venc(int iters, const std::string& dir) {
    Config cfg;
    int w = cfg.get_int("record_width"), h = cfg.get_int("record_height"), q = cfg.get_int("record_quality");
    std::vector<uint8_t> rgb = color_pattern(w, h);
    Nv12Image nv;
    rgb_to_nv12(rgb.data(), w, h, &nv);
    json r = {{"width", w}, {"height", h}, {"quality", q}};
    std::vector<uint8_t> sw;
    int64_t t0 = mono_ns();
    jpeg_encode_nv12(nv.view(), q, &sw);
    r["sw_ms"] = (mono_ns() - t0) / 1e6;
    r["sw_bytes"] = sw.size();
    mkdirs(dir);
    write_file(dir + "/venc_src.rgb", std::string(rgb.begin(), rgb.end()));
    write_file(dir + "/venc_sw.jpg", std::string(sw.begin(), sw.end()));
#ifdef FOXCAR_TARGET
    std::string err;
    if (!rkmpi_sys_init(&err)) {
        r["error"] = err;
    } else {
        {
            t0 = mono_ns();
            auto enc = make_hw_jpeg(1, w, h, q, &err);
            r["hw_init_ms"] = (mono_ns() - t0) / 1e6;
            if (!enc) {
                r["error"] = err;
            } else {
                std::vector<uint8_t> hw;
                std::vector<double> ms;
                for (int i = 0; i < iters + 2; i++) {
                    int64_t s = mono_ns();
                    if (!enc->encode(nv.view(), &hw)) {
                        r["error"] = "第 " + std::to_string(i) + " 次编码失败";
                        break;
                    }
                    if (i >= 2) ms.push_back((mono_ns() - s) / 1e6);
                }
                if (!ms.empty()) {
                    std::sort(ms.begin(), ms.end());
                    double sum = 0;
                    for (double v : ms) sum += v;
                    r["hw_iters"] = ms.size();
                    r["hw_mean_ms"] = sum / ms.size();
                    r["hw_p95_ms"] = ms[std::min(ms.size() - 1, ms.size() * 95 / 100)];
                    r["hw_max_ms"] = ms.back();
                    r["hw_bytes"] = hw.size();
                    write_file(dir + "/venc_hw.jpg", std::string(hw.begin(), hw.end()));
                }
            }
        }
        rkmpi_sys_exit();
    }
#else
    (void)iters;
    r["error"] = "PC 构建没有硬件编码器";
#endif
    r["rss_mb"] = process_rss_mb();
    printf("%s\n", r.dump(2).c_str());
    return r.contains("error") ? 1 : 0;
}

// 只读：GPIO_GET_LINEINFO_IOCTL 不会申请引脚
int gpioinfo() {
    Config cfg;
    std::map<int, std::string> wanted;  // 全局编号 → 配置项
    for (const auto& item : config_items()) {
        std::string key = item.key;
        if (!starts_with(key, "gpio_")) continue;
        int n = gpio_parse(cfg.get(key));
        if (n >= 0) wanted[n] = key;
    }
    json out = json::array();
    for (int c = 0; c < 8; c++) {
        std::string dev = "/dev/gpiochip" + std::to_string(c);
        int fd = open(dev.c_str(), O_RDONLY | O_CLOEXEC);
        if (fd < 0) continue;
        gpiochip_info ci{};
        if (ioctl(fd, GPIO_GET_CHIPINFO_IOCTL, &ci) == 0) {
            int bank = -1;
            if (starts_with(ci.label, "gpio")) bank = atoi(ci.label + 4);
            for (unsigned l = 0; l < ci.lines; l++) {
                gpioline_info li{};
                li.line_offset = l;
                if (ioctl(fd, GPIO_GET_LINEINFO_IOCTL, &li) != 0) continue;
                int global = bank >= 0 ? bank * 32 + static_cast<int>(l) : -1;
                bool used = li.flags & GPIOLINE_FLAG_KERNEL;
                auto it = wanted.find(global);
                if (!used && it == wanted.end()) continue;
                char pin[16];
                snprintf(pin, sizeof(pin), "GPIO%d_%c%d", bank, 'A' + static_cast<int>(l / 8), static_cast<int>(l % 8));
                json j = {{"chip", dev}, {"pin", pin}, {"global", global}, {"used", used},
                          {"consumer", li.consumer}, {"output", static_cast<bool>(li.flags & GPIOLINE_FLAG_IS_OUT)}};
                if (it != wanted.end()) j["config"] = it->second;
                out.push_back(j);
            }
        }
        close(fd);
    }
    printf("%s\n", out.dump(1).c_str());
    return 0;
}

}  // namespace

int main(int argc, char** argv) {
    std::string mode = argc > 1 ? argv[1] : "";
    if (mode == "pilot-files" && argc > 3) return pilot_files(argv[2], argc - 3, argv + 3);
    if (mode == "preprocess" && argc == 4) return preprocess(argv[2], argv[3]);
    if (mode == "venc") return bench_venc(argc > 2 ? atoi(argv[2]) : 50, argc > 3 ? argv[3] : "/tmp/foxcar-venc");
    if (mode == "gpioinfo") return gpioinfo();
    std::string cmd = argc > 1 ? argv[1] : "cpu";
    json out;
    out["system"] = sysinfo();
    out["rss_mb_start"] = process_rss_mb();
    if (cmd == "cpu") {
        out["cpu"] = bench_cpu();
    } else if ((cmd == "rknn" || cmd == "pilot") && argc > 2) {
        int iters = argc > 3 ? atoi(argv[3]) : 100;
        if (cmd == "rknn") {
            json r;
            std::string err;
            if (!rknn_bench(argv[2], iters, &r, &err)) r["error"] = err;
            r["rss_mb_after"] = process_rss_mb();
            out["rknn"] = r;
        } else {
            out["pilot"] = bench_pilot(argv[2], iters);
        }
    } else {
        fprintf(stderr,
                "用法：foxcar-bench cpu | rknn <模型.rknn> [次数] | pilot <模型.rknn> [次数] | venc [次数] [目录] | gpioinfo\n"
                "       foxcar-bench pilot-files <模型.rknn> [--aux a,b,c,d] <a.nv12>... | preprocess <in.nv12> <out.rgb>\n");
        return 2;
    }
    printf("%s\n", out.dump(2).c_str());
    return 0;
}

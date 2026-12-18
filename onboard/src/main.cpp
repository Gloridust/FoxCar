// foxcar 板端守护进程入口。
//   foxcar --sim                      在 PC 上用仿真车运行（网页联调）
//   foxcar --config /etc/foxcar.conf  在板子上运行
//   foxcar --print-config             打印带注释的默认配置
#include <signal.h>
#include <unistd.h>

#include <atomic>
#include <cstdio>
#include <cstring>
#include <string>

#include "app/app.hpp"
#include "common/config.hpp"
#include "common/log.hpp"
#include "common/util.hpp"
#include "hal/board_parts.hpp"

#ifndef FOXCAR_VERSION
#define FOXCAR_VERSION "dev"
#endif
#ifndef FOXCAR_GIT
#define FOXCAR_GIT "unknown"
#endif

namespace {

std::atomic<bool> g_stop{false};
fc::App* g_app = nullptr;

void on_term(int) { g_stop = true; }

void on_fatal(int sig) {
    // 程序崩溃时先让电机停下来，再按默认方式退出（产生 core）
    if (g_app) g_app->emergency_stop();
    signal(sig, SIG_DFL);
    raise(sig);
}

void usage() {
    printf(
        "用法：foxcar [选项]\n"
        "  --config PATH       配置文件（默认 /etc/foxcar.conf，存在时加载）\n"
        "  --sim               仿真模式：虚拟车、虚拟摄像头，不碰硬件\n"
        "  --port N            HTTP 端口（覆盖配置）\n"
        "  --web-root DIR      网页目录（覆盖配置）\n"
        "  --data-dir DIR      录制数据目录（覆盖配置）\n"
        "  --set key=value     覆盖任意配置项，可重复\n"
        "  --log-level LEVEL   debug/info/warn/error\n"
        "  --print-config      打印带注释的默认配置后退出\n"
        "  --safe-stop         把电机 PWM 清零、STBY 拉低后退出（启动脚本在守护进程退出后调用）\n"
        "  --version           打印版本\n");
}

}  // namespace

int main(int argc, char** argv) {
    fc::Config cfg;
    std::string config_path;
    bool sim = false, explicit_config = false, safe_stop = false;
    std::vector<std::pair<std::string, std::string>> overrides;

    for (int i = 1; i < argc; i++) {
        std::string a = argv[i];
        auto next = [&](const char* name) -> std::string {
            if (i + 1 >= argc) {
                fprintf(stderr, "%s 需要参数\n", name);
                exit(2);
            }
            return argv[++i];
        };
        if (a == "--config") {
            config_path = next("--config");
            explicit_config = true;
        } else if (a == "--sim") {
            sim = true;
        } else if (a == "--safe-stop") {
            safe_stop = true;
        } else if (a == "--port") {
            overrides.push_back({"http_port", next("--port")});
        } else if (a == "--web-root") {
            overrides.push_back({"web_root", next("--web-root")});
        } else if (a == "--data-dir") {
            overrides.push_back({"data_dir", next("--data-dir")});
        } else if (a == "--set") {
            std::string kv = next("--set");
            auto eq = kv.find('=');
            if (eq == std::string::npos) {
                fprintf(stderr, "--set 需要 key=value\n");
                return 2;
            }
            overrides.push_back({fc::trim(kv.substr(0, eq)), fc::trim(kv.substr(eq + 1))});
        } else if (a == "--log-level") {
            fc::log_set_level(fc::log_level_from_string(next("--log-level").c_str()));
        } else if (a == "--print-config") {
            fputs(fc::Config::example_text().c_str(), stdout);
            return 0;
        } else if (a == "--version") {
            printf("foxcar %s (%s)\n", FOXCAR_VERSION, FOXCAR_GIT);
            return 0;
        } else if (a == "-h" || a == "--help") {
            usage();
            return 0;
        } else {
            fprintf(stderr, "未知参数：%s\n", a.c_str());
            usage();
            return 2;
        }
    }

    if (!explicit_config) config_path = "/etc/foxcar.conf";
    if (fc::file_exists(config_path)) {
        std::string err;
        if (!cfg.load(config_path, &err)) {
            LOGE("配置文件错误：%s", err.c_str());
            return 1;
        }
        LOGI("配置文件：%s", config_path.c_str());
    } else if (explicit_config) {
        LOGE("配置文件不存在：%s", config_path.c_str());
        return 1;
    }
    if (sim) {
        // 仿真默认把数据和网页放在当前目录附近，方便在仓库里直接运行
        if (!fc::file_exists(config_path)) {
            cfg.set("data_dir", "./sim-data");
            cfg.set("web_root", "../web");
            cfg.set("runtime_conf", "./sim-data/runtime.conf");
            cfg.set("portal_port", "0");
        }
    }
    for (const auto& kv : overrides) {
        if (!cfg.has(kv.first)) LOGW("未知配置项：%s", kv.first.c_str());
        cfg.set(kv.first, kv.second);
    }

    if (safe_stop) {
        if (sim || cfg.get("motor_driver") != "tb6612") return 0;
        fc::Tb6612::force_off(cfg);
        LOGI("电机输出已关闭");
        return 0;
    }

    signal(SIGPIPE, SIG_IGN);
    signal(SIGINT, on_term);
    signal(SIGTERM, on_term);
    for (int sig : {SIGSEGV, SIGBUS, SIGILL, SIGFPE, SIGABRT}) signal(sig, on_fatal);

    fc::App app(cfg, sim);
    g_app = &app;
    std::string err;
    if (!app.start(&err)) {
        LOGE("启动失败：%s", err.c_str());
        g_app = nullptr;
        return 1;
    }
    while (!g_stop) usleep(100 * 1000);
    app.stop();
    g_app = nullptr;
    LOGI("已退出");
    return 0;
}

// PC 构建没有 NPU：加载模型总是失败。仿真模式下 App 改用 sim.cpp 里的示范司机。
#include "nn/pilot.hpp"
#include "nn/rknn_bench.hpp"

namespace fc {

namespace {
class NoPilot : public Pilot {
public:
    bool load(const std::string& path, std::string* err) override {
        if (err) *err = "这个构建不支持 RKNN（PC 版本），模型文件 " + path + " 未加载";
        return false;
    }
    bool loaded() const override { return false; }
    bool run(const PilotInput&, NnOutput* out) override {
        out->valid = false;
        return false;
    }
    nlohmann::json info() const override { return {{"loaded", false}, {"backend", "none"}}; }
};
}  // namespace

std::unique_ptr<Pilot> make_rknn_pilot(const Config&) { return std::make_unique<NoPilot>(); }

bool rknn_bench(const std::string&, int, nlohmann::json*, std::string* err) {
    if (err) *err = "PC 构建不支持 RKNN，请在板子上运行";
    return false;
}

}  // namespace fc

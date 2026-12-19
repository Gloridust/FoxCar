// RKNN 推理（RV1106，librknnmrt 只支持零拷贝接口）。
// 输入：图像 [1,96,160,3] uint8 NHWC（归一化在模型里），可选 aux [4]；输出 [steer, throttle, blocked]。
// 输入输出都按“原生”格式读写：图像按 w_stride 填行（uint8，由 NPU 做归一化和量化），
// aux 按原生类型自行量化并直通（pass_through），输出按 INT8/FP16/FP32 自行反量化。
#include <algorithm>
#include <cmath>
#include <cstring>

#include "common/config.hpp"
#include "common/log.hpp"
#include "common/util.hpp"
#include "nn/pilot.hpp"
#include "nn/rknn_bench.hpp"
#include "rknn_api.h"

namespace fc {

namespace {

float half_to_float(uint16_t h) {
    uint32_t sign = (h & 0x8000u) << 16, exp = (h >> 10) & 0x1f, mant = h & 0x3ff;
    uint32_t bits;
    if (exp == 0) {
        if (mant == 0) {
            bits = sign;
        } else {  // 非规格化数
            exp = 1;
            while (!(mant & 0x400)) {
                mant <<= 1;
                exp--;
            }
            mant &= 0x3ff;
            bits = sign | ((exp + 112) << 23) | (mant << 13);
        }
    } else if (exp == 31) {
        bits = sign | 0x7f800000u | (mant << 13);
    } else {
        bits = sign | ((exp + 112) << 23) | (mant << 13);
    }
    float f;
    memcpy(&f, &bits, 4);
    return f;
}

uint16_t float_to_half(float f) {
    uint32_t x;
    memcpy(&x, &f, 4);
    uint32_t sign = (x >> 16) & 0x8000u;
    int32_t exp = static_cast<int32_t>((x >> 23) & 0xff) - 127 + 15;
    uint32_t mant = x & 0x7fffff;
    if (exp <= 0) return static_cast<uint16_t>(sign);
    if (exp >= 31) return static_cast<uint16_t>(sign | 0x7c00);
    return static_cast<uint16_t>(sign | (exp << 10) | ((mant + 0x1000) >> 13));
}

// 把一个浮点值按张量的原生类型写进内存
void put_value(const rknn_tensor_attr& a, void* base, int i, float v) {
    switch (a.type) {
        case RKNN_TENSOR_FLOAT32:
            static_cast<float*>(base)[i] = v;
            break;
        case RKNN_TENSOR_FLOAT16:
            static_cast<uint16_t*>(base)[i] = float_to_half(v);
            break;
        case RKNN_TENSOR_INT8: {
            float q = a.qnt_type == RKNN_TENSOR_QNT_DFP ? v * std::ldexp(1.0f, a.fl)
                      : a.qnt_type == RKNN_TENSOR_QNT_AFFINE_ASYMMETRIC ? v / a.scale + a.zp
                                                                         : v;
            static_cast<int8_t*>(base)[i] = static_cast<int8_t>(clamp(std::lround(q), -128L, 127L));
            break;
        }
        case RKNN_TENSOR_UINT8: {
            float q = a.qnt_type == RKNN_TENSOR_QNT_AFFINE_ASYMMETRIC ? v / a.scale + a.zp : v;
            static_cast<uint8_t*>(base)[i] = static_cast<uint8_t>(clamp(std::lround(q), 0L, 255L));
            break;
        }
        case RKNN_TENSOR_INT16: {
            float q = a.qnt_type == RKNN_TENSOR_QNT_DFP ? v * std::ldexp(1.0f, a.fl)
                      : a.qnt_type == RKNN_TENSOR_QNT_AFFINE_ASYMMETRIC ? v / a.scale + a.zp
                                                                         : v;
            static_cast<int16_t*>(base)[i] = static_cast<int16_t>(clamp(std::lround(q), -32768L, 32767L));
            break;
        }
        default:
            break;
    }
}

float get_value(const rknn_tensor_attr& a, const void* base, int i) {
    float raw;
    switch (a.type) {
        case RKNN_TENSOR_FLOAT32: return static_cast<const float*>(base)[i];
        case RKNN_TENSOR_FLOAT16: return half_to_float(static_cast<const uint16_t*>(base)[i]);
        case RKNN_TENSOR_INT8: raw = static_cast<const int8_t*>(base)[i]; break;
        case RKNN_TENSOR_UINT8: raw = static_cast<const uint8_t*>(base)[i]; break;
        case RKNN_TENSOR_INT16: raw = static_cast<const int16_t*>(base)[i]; break;
        default: return 0;
    }
    if (a.qnt_type == RKNN_TENSOR_QNT_AFFINE_ASYMMETRIC) return (raw - a.zp) * a.scale;
    if (a.qnt_type == RKNN_TENSOR_QNT_DFP) return raw * std::ldexp(1.0f, -a.fl);
    return raw;
}

nlohmann::json attr_json(const rknn_tensor_attr& a) {
    nlohmann::json dims = nlohmann::json::array();
    for (uint32_t i = 0; i < a.n_dims; i++) dims.push_back(a.dims[i]);
    return {{"index", a.index},       {"name", a.name},
            {"dims", dims},           {"n_elems", a.n_elems},
            {"size", a.size},         {"size_with_stride", a.size_with_stride},
            {"w_stride", a.w_stride}, {"fmt", get_format_string(a.fmt)},
            {"type", get_type_string(a.type)}, {"qnt", get_qnt_type_string(a.qnt_type)},
            {"zp", a.zp},             {"scale", a.scale}};
}

bool read_model(const std::string& path, std::string* data, std::string* err) {
    if (!read_file(path, *data) || data->empty()) {
        if (err) *err = "无法读取模型 " + path;
        return false;
    }
    return true;
}

class RknnPilot : public Pilot {
public:
    explicit RknnPilot(const Config& cfg) : v_max_(cfg.get_double("v_max")) {}
    ~RknnPilot() override { release(); }

    bool load(const std::string& path, std::string* err) override {
        release();
        // 说明文件
        std::string side_path = path;
        if (ends_with(side_path, ".rknn")) side_path = side_path.substr(0, side_path.size() - 5);
        side_path += ".json";
        std::string text;
        if (!read_file(side_path, text)) {
            if (err) *err = "缺少说明文件 " + side_path;
            return false;
        }
        sidecar_ = nlohmann::json::parse(text, nullptr, false);
        if (!sidecar_.is_object() || sidecar_.value("schema", 0) != 1) {
            if (err) *err = "说明文件格式不对（schema 必须为 1）";
            return false;
        }
        width_ = sidecar_.value("/input/width"_json_pointer, 160);
        height_ = sidecar_.value("/input/height"_json_pointer, 96);
        aux_enabled_ = sidecar_.value("aux_enabled", false);
        tanh01_ = sidecar_.value("blocked_activation", std::string("tanh01")) == "tanh01";
        blocked_trained_ = sidecar_.value("blocked_trained", true);  // 旧说明文件没有这一项：照旧使用
        double model_vmax = sidecar_.value("v_max", v_max_);
        if (std::fabs(model_vmax - v_max_) > 1e-6) {
            if (err) *err = "模型的 v_max=" + std::to_string(model_vmax) + " 与当前配置 " + std::to_string(v_max_) + " 不一致";
            return false;
        }
        std::string data;
        if (!read_model(path, &data, err)) return false;
        int64_t t0 = mono_ns();
        int ret = rknn_init(&ctx_, const_cast<char*>(data.data()), static_cast<uint32_t>(data.size()), 0, nullptr);
        if (ret != RKNN_SUCC) {
            ctx_ = 0;
            if (err) *err = "rknn_init 失败（" + std::to_string(ret) + "），模型可能与板上 librknnmrt 版本不匹配";
            return false;
        }
        init_ms_ = (mono_ns() - t0) / 1e6;
        rknn_input_output_num io{};
        if (rknn_query(ctx_, RKNN_QUERY_IN_OUT_NUM, &io, sizeof(io)) != RKNN_SUCC || io.n_input < 1 ||
            io.n_input > 2 || io.n_output != 1) {
            if (err) *err = "模型输入输出个数不符合约定（需要 1~2 个输入、1 个输出）";
            release();
            return false;
        }
        n_inputs_ = static_cast<int>(io.n_input);
        for (int i = 0; i < n_inputs_; i++) {
            rknn_tensor_attr a{};
            a.index = static_cast<uint32_t>(i);
            if (rknn_query(ctx_, RKNN_QUERY_NATIVE_INPUT_ATTR, &a, sizeof(a)) != RKNN_SUCC) {
                if (err) *err = "查询输入属性失败";
                release();
                return false;
            }
            if (a.n_elems == 4) {
                // aux 由我们按原生类型和量化参数自己量化（put_value），必须直通。不直通时 RV1106 的运行时
                // 并不做转换，NPU 读的是一块从没写过的内部缓冲区：板上实测输出与写入的 aux 完全无关。
                aux_idx_ = i;
                a.pass_through = 1;
            } else {
                img_idx_ = i;
                a.type = RKNN_TENSOR_UINT8;
                a.fmt = RKNN_TENSOR_NHWC;  // RV1106 零拷贝只支持 NHWC 图像输入
            }
            in_attr_[i] = a;
            in_mem_[i] = rknn_create_mem(ctx_, a.size_with_stride);
            if (!in_mem_[i] || rknn_set_io_mem(ctx_, in_mem_[i], &in_attr_[i]) != RKNN_SUCC) {
                if (err) *err = "设置输入内存失败";
                release();
                return false;
            }
        }
        if (img_idx_ < 0) {
            if (err) *err = "模型没有图像输入";
            release();
            return false;
        }
        const rknn_tensor_attr& ia = in_attr_[img_idx_];
        bool nchw = ia.n_dims == 4 && ia.dims[1] == 3;
        int mh = static_cast<int>(nchw ? ia.dims[2] : ia.dims[1]);
        int mw = static_cast<int>(nchw ? ia.dims[3] : ia.dims[2]);
        if (mh != height_ || mw != width_) {
            if (err)
                *err = "模型图像输入 " + std::to_string(mw) + "x" + std::to_string(mh) + " 与说明文件 " +
                       std::to_string(width_) + "x" + std::to_string(height_) + " 不一致";
            release();
            return false;
        }
        out_attr_.index = 0;
        if (rknn_query(ctx_, RKNN_QUERY_NATIVE_NHWC_OUTPUT_ATTR, &out_attr_, sizeof(out_attr_)) != RKNN_SUCC &&
            rknn_query(ctx_, RKNN_QUERY_NATIVE_OUTPUT_ATTR, &out_attr_, sizeof(out_attr_)) != RKNN_SUCC) {
            if (err) *err = "查询输出属性失败";
            release();
            return false;
        }
        if (out_attr_.n_elems < 3) {
            if (err) *err = "输出元素少于 3 个";
            release();
            return false;
        }
        out_mem_ = rknn_create_mem(ctx_, out_attr_.size_with_stride);
        if (!out_mem_ || rknn_set_io_mem(ctx_, out_mem_, &out_attr_) != RKNN_SUCC) {
            if (err) *err = "设置输出内存失败";
            release();
            return false;
        }
        rknn_sdk_version ver{};
        if (rknn_query(ctx_, RKNN_QUERY_SDK_VERSION, &ver, sizeof(ver)) == RKNN_SUCC) {
            api_version_ = ver.api_version;
            drv_version_ = ver.drv_version;
        }
        rknn_mem_size mem{};
        if (rknn_query(ctx_, RKNN_QUERY_MEM_SIZE, &mem, sizeof(mem)) == RKNN_SUCC) {
            weight_bytes_ = mem.total_weight_size;
            internal_bytes_ = mem.total_internal_size;
        }
        path_ = path;
        loaded_ = true;
        if (aux_enabled_ && aux_idx_ < 0) LOGW("说明文件 aux_enabled=true，但模型只有图像输入，忽略 aux");
        if (!blocked_trained_)
            LOGW("模型的受阻输出没有训练过（说明文件 blocked_trained=false，训练数据缺受阻或不受阻标签），"
                 "技能和受阻禁止前进不会用它");
        return true;
    }

    bool loaded() const override { return loaded_; }

    bool run(const PilotInput& in, NnOutput* out) override {
        out->valid = false;
        if (!loaded_) return false;
        if (in.frame.w != width_ * 2 || in.frame.h != height_ * 2) {
            if (!warned_size_) LOGE("输入帧 %dx%d 不是模型输入的两倍（%dx%d）", in.frame.w, in.frame.h, width_, height_);
            warned_size_ = true;
            return false;
        }
        int64_t t0 = mono_ns();
        const rknn_tensor_attr& ia = in_attr_[img_idx_];
        int stride = static_cast<int>(ia.w_stride ? ia.w_stride : static_cast<uint32_t>(width_)) * 3;
        nv12_to_rgb_half(in.frame, static_cast<uint8_t*>(in_mem_[img_idx_]->virt_addr), stride);
        rknn_mem_sync(ctx_, in_mem_[img_idx_], RKNN_MEMORY_SYNC_TO_DEVICE);
        if (aux_idx_ >= 0) {
            for (int i = 0; i < 4; i++)
                put_value(in_attr_[aux_idx_], in_mem_[aux_idx_]->virt_addr, i, aux_enabled_ ? in.aux[i] : 0.0f);
            rknn_mem_sync(ctx_, in_mem_[aux_idx_], RKNN_MEMORY_SYNC_TO_DEVICE);
        }
        int ret = rknn_run(ctx_, nullptr);
        if (ret != RKNN_SUCC) {
            if (!warned_run_) LOGE("rknn_run 失败：%d", ret);
            warned_run_ = true;
            return false;
        }
        rknn_mem_sync(ctx_, out_mem_, RKNN_MEMORY_SYNC_FROM_DEVICE);
        float y0 = get_value(out_attr_, out_mem_->virt_addr, 0);
        float y1 = get_value(out_attr_, out_mem_->virt_addr, 1);
        float y2 = get_value(out_attr_, out_mem_->virt_addr, 2);
        out->steer = clamp(y0, -1.0f, 1.0f);
        out->throttle = clamp(y1, -1.0f, 1.0f);
        out->blocked = tanh01_ ? clamp((y2 + 1) / 2, 0.0f, 1.0f) : 1.0f / (1.0f + std::exp(-y2));
        out->blocked_valid = blocked_trained_;
        out->t_ns = in.t_ns;
        out->ms = static_cast<float>((mono_ns() - t0) / 1e6);
        out->valid = true;
        return true;
    }

    nlohmann::json info() const override {
        nlohmann::json j = {{"loaded", loaded_}, {"backend", "rknn"}, {"path", path_}};
        if (!loaded_) return j;
        j["name"] = sidecar_.value("name", "");
        j["input"] = {{"width", width_}, {"height", height_}};
        j["aux"] = aux_idx_ >= 0 && aux_enabled_;
        j["blocked_trained"] = blocked_trained_;
        j["init_ms"] = std::round(init_ms_ * 10) / 10;
        j["weight_kb"] = weight_bytes_ / 1024;
        j["internal_kb"] = internal_bytes_ / 1024;
        j["api_version"] = api_version_;
        j["driver_version"] = drv_version_;
        nlohmann::json ins = nlohmann::json::array();
        for (int i = 0; i < n_inputs_; i++) ins.push_back(attr_json(in_attr_[i]));
        j["inputs"] = ins;
        j["output"] = attr_json(out_attr_);
        if (sidecar_.contains("train")) j["train"] = sidecar_["train"];
        return j;
    }

private:
    void release() {
        if (ctx_) {
            for (auto& m : in_mem_)
                if (m) rknn_destroy_mem(ctx_, m), m = nullptr;
            if (out_mem_) rknn_destroy_mem(ctx_, out_mem_), out_mem_ = nullptr;
            rknn_destroy(ctx_);
        }
        ctx_ = 0;
        loaded_ = false;
        img_idx_ = aux_idx_ = -1;
        n_inputs_ = 0;
    }

    double v_max_;
    rknn_context ctx_ = 0;
    rknn_tensor_attr in_attr_[2]{}, out_attr_{};
    rknn_tensor_mem* in_mem_[2] = {nullptr, nullptr};
    rknn_tensor_mem* out_mem_ = nullptr;
    int n_inputs_ = 0, img_idx_ = -1, aux_idx_ = -1;
    int width_ = 160, height_ = 96;
    bool aux_enabled_ = false, tanh01_ = true, loaded_ = false, blocked_trained_ = true;
    bool warned_size_ = false, warned_run_ = false;
    nlohmann::json sidecar_;
    std::string path_, api_version_, drv_version_;
    double init_ms_ = 0;
    uint32_t weight_bytes_ = 0, internal_bytes_ = 0;
};

}  // namespace

std::unique_ptr<Pilot> make_rknn_pilot(const Config& cfg) { return std::make_unique<RknnPilot>(cfg); }

// 通用基准：任意 .rknn 模型，输入填随机数，统计延迟与内存
bool rknn_bench(const std::string& path, int iters, nlohmann::json* out, std::string* err) {
    std::string data;
    if (!read_model(path, &data, err)) return false;
    nlohmann::json& r = *out;
    r["model"] = path;
    r["model_kb"] = data.size() / 1024;
    int64_t t0 = mono_ns();
    rknn_context ctx = 0;
    int ret = rknn_init(&ctx, const_cast<char*>(data.data()), static_cast<uint32_t>(data.size()), 0, nullptr);
    if (ret != RKNN_SUCC) {
        if (err) *err = "rknn_init 失败：" + std::to_string(ret);
        return false;
    }
    r["init_ms"] = (mono_ns() - t0) / 1e6;
    rknn_sdk_version ver{};
    if (rknn_query(ctx, RKNN_QUERY_SDK_VERSION, &ver, sizeof(ver)) == RKNN_SUCC) {
        r["api_version"] = ver.api_version;
        r["driver_version"] = ver.drv_version;
    }
    rknn_mem_size mem{};
    if (rknn_query(ctx, RKNN_QUERY_MEM_SIZE, &mem, sizeof(mem)) == RKNN_SUCC) {
        r["weight_kb"] = mem.total_weight_size / 1024;
        r["internal_kb"] = mem.total_internal_size / 1024;
        r["dma_kb"] = mem.total_dma_allocated_size / 1024;
    }
    rknn_input_output_num io{};
    rknn_query(ctx, RKNN_QUERY_IN_OUT_NUM, &io, sizeof(io));
    std::vector<rknn_tensor_mem*> mems;
    nlohmann::json ins = nlohmann::json::array(), outs = nlohmann::json::array();
    uint32_t seed = 12345;
    for (uint32_t i = 0; i < io.n_input; i++) {
        rknn_tensor_attr a{};
        a.index = i;
        rknn_query(ctx, RKNN_QUERY_NATIVE_INPUT_ATTR, &a, sizeof(a));
        if (a.n_dims == 4 && (a.dims[3] == 3 || a.dims[1] == 3)) {
            a.type = RKNN_TENSOR_UINT8;
            a.fmt = RKNN_TENSOR_NHWC;
        } else {
            a.pass_through = 1;  // 与 RknnPilot 一致：非图像输入按原生格式直通
        }
        ins.push_back(attr_json(a));
        rknn_tensor_mem* m = rknn_create_mem(ctx, a.size_with_stride);
        auto* p = static_cast<uint8_t*>(m->virt_addr);
        for (uint32_t k = 0; k < a.size_with_stride; k++) {
            seed = seed * 1103515245u + 12345u;
            p[k] = static_cast<uint8_t>(seed >> 24);
        }
        rknn_set_io_mem(ctx, m, &a);
        mems.push_back(m);
    }
    for (uint32_t i = 0; i < io.n_output; i++) {
        rknn_tensor_attr a{};
        a.index = i;
        if (rknn_query(ctx, RKNN_QUERY_NATIVE_NHWC_OUTPUT_ATTR, &a, sizeof(a)) != RKNN_SUCC)
            rknn_query(ctx, RKNN_QUERY_NATIVE_OUTPUT_ATTR, &a, sizeof(a));
        outs.push_back(attr_json(a));
        rknn_tensor_mem* m = rknn_create_mem(ctx, a.size_with_stride);
        rknn_set_io_mem(ctx, m, &a);
        mems.push_back(m);
    }
    r["inputs"] = ins;
    r["outputs"] = outs;
    std::vector<double> ms;
    for (int i = 0; i < iters + 3; i++) {
        int64_t s = mono_ns();
        for (uint32_t k = 0; k < io.n_input; k++) rknn_mem_sync(ctx, mems[k], RKNN_MEMORY_SYNC_TO_DEVICE);
        ret = rknn_run(ctx, nullptr);
        for (uint32_t k = 0; k < io.n_output; k++)
            rknn_mem_sync(ctx, mems[io.n_input + k], RKNN_MEMORY_SYNC_FROM_DEVICE);
        double e = (mono_ns() - s) / 1e6;
        if (ret != RKNN_SUCC) {
            if (err) *err = "rknn_run 失败：" + std::to_string(ret);
            break;
        }
        if (i >= 3) ms.push_back(e);  // 前 3 次预热
    }
    for (auto* m : mems) rknn_destroy_mem(ctx, m);
    rknn_destroy(ctx);
    if (ms.empty()) return false;
    std::sort(ms.begin(), ms.end());
    double sum = 0;
    for (double v : ms) sum += v;
    r["iters"] = ms.size();
    r["mean_ms"] = sum / ms.size();
    r["p50_ms"] = ms[ms.size() / 2];
    r["p95_ms"] = ms[std::min(ms.size() - 1, ms.size() * 95 / 100)];
    r["max_ms"] = ms.back();
    r["min_ms"] = ms.front();
    return true;
}

}  // namespace fc

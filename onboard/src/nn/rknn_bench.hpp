// RKNN 模型基准：任意 .rknn，随机输入，统计初始化时间、推理延迟和内存占用。PC 构建总是返回 false。
#pragma once

#include <string>

#include "nlohmann/json.hpp"

namespace fc {

bool rknn_bench(const std::string& model_path, int iters, nlohmann::json* out, std::string* err);

}  // namespace fc

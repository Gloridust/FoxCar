# 驾驶网络的算力与内存评估（RV1106 NPU）

日期：2026-12-19。每个数字都注明来源：

- **板上实测**：负责人在 Luckfox Pico Ultra W（官方镜像 2025-06-07，`librknnmrt 1.6.0`，RKNPU 驱动 0.9.2，
  NPU 时钟 420 MHz）上用 `foxcar-bench` 测的，零拷贝接口，预热 3 次后跑 100–200 次，只计 NPU。
  原始记录见 [evaluation.md](evaluation.md)。
- **编译器**：RKNN-Toolkit2 1.6.0 转换时（`verbose=True`）编译器打印的逐层表（Network Layer Information Table）
  和内存统计，原文在 `.work/ml/models/<名字>.build.log`，摘要在 `<名字>.report.json`。
- **模拟器**：toolkit 1.6.0 的 PC 模拟器跑 int8 模型，和 onnxruntime 跑 fp32 模型逐帧对比。
- **推算**：按文中写明的假设算的，没有实测。

模型文件都在 `.work/ml/models/`（不入库），生成方法见 [train/README.md](../train/README.md)。

## 结论

1. **算力不是瓶颈。** 20 帧/秒的帧间隔是 50 ms。训练好的驾驶网络板上实测 0.29 ms（tiny）到 1.55 ms（medium）；
   作为参照，Luckfox 示例 RetinaFace 25 ms、YOLOv5 82 ms。**选型只看精度和闭环表现，不要为了省算力缩小模型**，
   NPU 时间到 10–20 ms 都可以接受。
2. **内存不是瓶颈。** 权重 135 KB–1.4 MB，中间张量 105–285 KB，每帧 NPU 读写 DDR 0.3–1.8 MB（20 帧/秒时不到 40 MB/s）。
   板上 Linux 可用 143 MB。
3. **所有算子都在 NPU 上。** 编译日志里每一层的 Target 都是 NPU；除以 255 和输入量化也编进了第一层。
4. **int8 量化误差可以忽略。** 模拟器上 steer 平均误差 0.002–0.003，约为 steer 输出标准差的 2%，受阻判定与 fp32 完全一致。
   板上实测结论一致：`pilot_small`、`pilot_medium` 板端 int8 对 PC fp32，steer 平均误差 0.0024、0.0018，受阻判定 100% 一致。
   带 aux 的模型要按原生格式直通写入 aux（见下文「int8 量化误差」），修好之前板端完全读不到 aux。
5. **CPU 开销小。** 每帧固定开销是预处理（NV12 320×192 → RGB 160×96）0.62 ms，后处理只有 3 个数的反量化。

在仿真数据上，`pilot_small` 的验证损失和闭环循迹最好；`pilot_medium` 在这点 CPU 训练量下验证损失不如 small，
但障碍物前停车稍好。候选模型和推荐见 [models/README.md](../models/README.md)，训练和闭环结果见 [train/README.md](../train/README.md)。

## 模型与编译器统计

| 模型 | aux | 参数 | MMACs | ONNX KB | RKNN KB | 权重内存 KB | 中间张量 KB | 每帧 DDR 读写 KB | 编译器周期 | 周期/420MHz (ms) | 板上实测均值 (ms) | CPU 上的算子 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| pilot_tiny | 否 | 136k | 10.0 | 533 | 164 | 135 | 105 | 279 | 82k | 0.20 | 0.29 | 无 |
| pilot_tiny_aux | 是 | 137k | 10.0 | 538 | 170 | 136 | 105 | 280 | 83k | 0.20 | 0.31 | 无 |
| pilot_small | 否 | 721k | 40.6 | 2821 | 746 | 710 | 105 | 913 | 211k | 0.50 | 0.62 | 无 |
| pilot_small_aux | 是 | 722k | 40.6 | 2826 | 752 | 711 | 105 | 914 | 211k | 0.50 | 0.67 | 无 |
| pilot_small_gap_untrained | 否 | 475k | 40.4 | 1859 | 510 | 474 | 105 | 675 | 172k | 0.41 | 0.60 | 无 |
| pilot_medium | 否 | 1397k | 149.1 | 5463 | 1411 | 1373 | 285 | 1838 | 512k | 1.22 | 1.55 | 无 |

- 参数和 MACs 从 ONNX 图里统计（BN 已折叠进卷积，只计卷积乘加）。aux 变体只比同尺寸的纯图像模型多一个 4→16 的 1×1 卷积。
- 「编译器周期」是逐层 `MaxCycles`（DDR 周期和 NPU 周期取大）之和，是编译器的静态估计。
  「周期/420MHz」按 NPU 时钟 420 MHz 换算（SDK 设备树 `rv1106.dtsi` 的 `ACLK_RKNN`；板上 `/proc/rknpu/freq`、
  时钟树 `aclk_npu_root` 都是 420000000，已核实）。
  「板上实测均值」是 `foxcar-bench rknn <模型> 200`，p95 比均值高不到 0.15 ms。
- 三个尺寸的编译器 DDR 周期都不少于 NPU 周期（tiny 64k 对 62k，small 180k 对 128k，medium 377k 对 368k），
  延迟主要受访存限制，不是乘加。
- 名字以 `_untrained` 结尾的是随机权重，只用来评估结构的开销，不能开车。

## 延迟

### 板上实测（负责人，`foxcar-bench rknn`）

| 模型 | 和本文哪个模型同结构 | 均值 | p95 | 初始化 |
| --- | --- | --- | --- | --- |
| pilot_tiny | — | 0.29 ms | 0.30 ms | 1.4 ms |
| pilot_tiny_aux | — | 0.31 ms | 0.31 ms | 1.4 ms |
| pilot_small | — | 0.62 ms | 0.63 ms | 3.1 ms |
| pilot_small_aux | — | 0.67 ms | 0.68 ms | 3.2 ms |
| pilot_small_gap_untrained | — | 0.60 ms | 0.61 ms | 2.4 ms |
| pilot_medium | — | 1.55 ms | 1.70 ms | 5.4 ms |
| chk_tiny（仿真数据训练的检查模型） | `pilot_tiny` | 0.33 ms | 0.33 ms | 1.3 ms |
| smoke_tiny（随机权重） | `pilot_tiny` | 0.31 ms | 0.32 ms | 1.5 ms |
| smoke_small_gap（随机权重） | `pilot_small_gap_untrained` | 0.60 ms | 0.61 ms | 2.4 ms |
| smoke_small_aux_spatial（随机权重，两个输入） | `pilot_small_aux`（`pilot_small` 少一个 aux 卷积） | 0.67 ms | 0.68 ms | 3.2 ms |
| RetinaFace（Luckfox 示例，640×640） | — | 25.1 ms | 25.4 ms | 13.6 ms |
| YOLOv5（Luckfox 示例，640×640） | — | 82.4 ms | 83.4 ms | 35.5 ms |

延迟只取决于结构，和权重无关（chk_tiny 与 smoke_tiny 相差 0.02 ms）。

### 编译器周期换算成板上延迟（推算）

| 结构 | 编译器周期 | 周期/420MHz | 板上实测 | 实测 / 换算 |
| --- | --- | --- | --- | --- |
| tiny | 82.5k | 0.196 ms | 0.31 ms | 1.6 |
| small，全局平均池化头 | 171.5k | 0.408 ms | 0.60 ms | 1.5 |
| small + aux，空间头 | 211.2k | 0.503 ms | 0.67 ms | 1.3 |

即「实测 ≈ 编译器周期 / 420 MHz × 1.3–1.6」，也可以写成「约 0.08 ms 固定开销 + 1.2 × 换算值」（三点最小二乘）。
小模型固定开销占比大，比例偏上限。按这条线性拟合推算 `pilot_medium`（512k 周期，1.22 ms）是 1.55 ms，
之后板上实测正好 1.55 ms，所以新结构可以先用编译器周期估延迟。

NPU 时钟已核实是 420 MHz。编译器周期的单位是不是 NPU 时钟周期仍没有官方说明，只是和实测吻合。

## 内存

| 项目 | 大小 | 来源 |
| --- | --- | --- |
| 权重 | tiny 135 KB，small 710 KB（gap 头 474 KB），medium 1373 KB | 编译器 `Total Weight Memory Size`；tiny、small 与板上 `RKNN_QUERY_MEM_SIZE` 一致 |
| 中间张量 | tiny、small 105 KB；medium 285 KB | 编译器 `Total Internal Memory Size`；tiny 与板上一致 |
| 输入缓冲 | 46 KB（96×160×3 uint8 NHWC；宽 160 已满足 16 对齐，没有行填充） | 计算 |
| 输出缓冲 | 16 字节（原生 NC1HWC2 格式，3 个通道补到 16） | 编译日志 |
| `.rknn` 文件 | 164 KB–1.4 MB | 文件大小 |
| 每帧 DDR 读写 | 0.28–1.84 MB | 编译器逐层 RW 列之和 |
| 守护进程常驻内存 | 4.1 MB（不接摄像头） | 板上实测，见 evaluation.md |

中间张量主要是第一层输出（tiny、small 是 48×80×16 int8 = 60 KB；medium 第一层 32 通道，翻倍）。
运行时库本身的开销（上下文、页表）没有公开数据，可以比较加载模型前后的进程 RSS（`foxcar-bench rknn` 输出里有 `rss_mb_start`、`rss_mb_after`）。

`rknn.eval_memory()`、`eval_perf()` 需要连着板子（adb + rknn_server）才能用，本文没有用。

## CPU 侧前后处理

| 步骤 | 每帧开销 | 来源 |
| --- | --- | --- |
| NV12 320×192 → RGB 160×96（Y 2×2 平均，色度直接用，BT.601 全范围），直接写进零拷贝输入缓冲 | 0.62 ms | 板上实测 |
| 除以 255、int8 量化 | 0 | 在 NPU 上（RV1106 不支持 CPU 侧 mean/std，toolkit 编进第一层） |
| aux 变体：4 个数按原生量化参数量化，直通（`pass_through`）写入第二个输入 | 微秒级 | 计算 |
| 输出：3 个 int8 反量化，受阻概率 (y+1)/2 | 微秒级 | 计算 |

每帧 CPU + NPU 合计约 1–2 ms，占 50 ms 帧间隔的 2–4%。以后要省这 0.6 ms 可以让 VPSS 直接出 160×96 RGB，现在没必要。

## int8 量化误差

| 模型 | 帧数 | steer 误差 均值 / p95 / 最大 | steer 输出标准差 | 均值误差 / 标准差 | steer 相关系数 | throttle 误差 均值 / 最大 | blocked 误差 均值 | 受阻判定一致 | 输出量化步长 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| pilot_tiny | 300 | 0.0022 / 0.0046 / 0.0071 | 0.108 | 2.0% | 0.9997 | 0.0029 / 0.0144 | 0.0026 | 100% | 0.0078 |
| pilot_tiny_aux | 300 | 0.0026 / 0.0060 / 0.0097 | 0.117 | 2.3% | 0.9997 | 0.0043 / 0.0155 | 0.0020 | 100% | 0.0078 |
| pilot_small | 300 | 0.0023 / 0.0053 / 0.0083 | 0.116 | 2.0% | 0.9997 | 0.0034 / 0.0106 | 0.0033 | 100% | 0.0078 |
| pilot_small_aux | 300 | 0.0029 / 0.0069 / 0.0113 | 0.121 | 2.4% | 0.9997 | 0.0050 / 0.0209 | 0.0029 | 100% | 0.0078 |
| pilot_medium | 300 | 0.0022 / 0.0046 / 0.0100 | 0.102 | 2.1% | 0.9997 | 0.0028 / 0.0092 | 0.0032 | 100% | 0.0078 |

- 对比用验证会话（seed 2000–2005，不参与训练和校准）抽 300 帧，模拟器 int8 vs onnxruntime fp32，输入都按训练口径预处理。
- 校准：100 帧，从训练数据里抽：10 帧受阻、5 帧起步，其余按转向（-1 到 1 分 10 档）轮流从各档抽，
  急弯帧的比例因此高于自然分布（有意覆盖左右弯）。量化算法 `normal`，`asymmetric_quantized-8`，`optimization_level=3`。
- 三路输出都经过 tanh，共用一个量化尺度，量化步长约 0.0078（2/255）。转向的分辨率因此约 0.0078 × 3 rad/s ≈ 0.02 rad/s。
- aux 变体的误差略大（throttle 最大误差约 0.02），仍远小于油门本身的预测误差（验证集平均约 0.1）。
### 板上实测（负责人，`onboard/tests/npu_parity.py`）

板端走车上的完整路径（NV12 → foxcar 预处理 → NPU int8），PC 上同一份输入跑 ONNX fp32。表里是平均绝对误差。

| 模型 | 帧数与 aux | steer | throttle | blocked | 受阻判定一致 |
| --- | --- | --- | --- | --- | --- |
| chk_tiny | 60 帧 | 0.0021 | 0.0028 | 0.0012 | 100% |
| pilot_small | 60 帧 | 0.0024 | 0.0035 | 0.0017 | 100% |
| pilot_medium | 60 帧 | 0.0018 | 0.0025 | 0.0015 | 100% |
| pilot_small_aux | 60 帧，会话里真实的 aux | 0.0025 | 0.0051 | 0.0015 | 100% |
| pilot_small_aux | 60 帧，随机 aux（-0.55..0.95） | 0.0035 | 0.0038 | 0.0015 | 100% |
| pilot_small_aux | 8 帧测试向量，对 toolkit 模拟器 | 0.0010 | 0.0029 | 0.0000 | 100% |
| pilot_tiny_aux | 60 帧，会话里真实的 aux | 0.0024 | 0.0045 | 0.0013 | 100% |
| pilot_tiny_aux | 8 帧测试向量，对 toolkit 模拟器 | 0.0020 | 0.0000 | 0.0000 | 100% |

- 板端预处理与训练预处理之差只贡献 0.0002–0.0003。
- 带 aux 的模型另外算了两个参照：ONNX 喂全零 aux、喂倒序 aux。随机 aux 时板端与这两个参照分别差 0.051 和 0.034（steer），
  远大于与正序的 0.0035，说明板端确实按正确的顺序和取值用上了 aux。
- **曾经的 bug**：RV1106 只有零拷贝接口。图像输入声明成 uint8 后由 NPU 硬件归一化；aux 是我们自己量化好的，
  必须设 `pass_through=1` 直通。之前没设，运行时并不转换，NPU 读的是一块从没写过的内部缓冲区：
  9 组完全不同的 aux 输出一模一样（油门 0.90，应为 0.58）。只喂全零 aux 的检查发现不了，已修复（`pilot_rknn.cpp`）。

## 上板测量方法

```bash
# 延迟、初始化时间、权重和中间张量大小、进程内存
foxcar-bench rknn pilot_small.rknn 100
# 守护进程里的完整路径：说明文件校验、NV12 预处理、NPU、反量化（用合成的测试帧）
foxcar-bench pilot pilot_small.rknn 100
# 数值一致性：同一批图像走板端 int8、PC fp32 两条路（需要 adb；.rknn 旁边要有同名 .json）
python onboard/tests/npu_parity.py --onnx .work/ml/onnx/pilot_small.onnx --rknn .work/ml/models/pilot_small.rknn \
    --dataset .work/ml/datasets/sim_val
# 带 aux 的模型：默认用会话里真实的 aux（--aux-source data），也可以 --aux-source random；
# --testvec 再和 toolkit 模拟器的输出比
python onboard/tests/npu_parity.py --onnx .work/ml/onnx/pilot_small_aux.onnx --rknn .work/ml/models/pilot_small_aux.rknn \
    --dataset .work/ml/datasets/sim_val --testvec .work/ml/models/pilot_small_aux.testvec
```

另外每个模型有 `<名字>.testvec/`：8 帧 96×160×3 原始 RGB（NHWC uint8），`expected.json` 里是每帧的 onnxruntime fp32 输出、
模拟器 int8 输出，aux 变体还有当帧的 aux。板上 int8 输出与 `rknn_sim` 应相差 0.01 以内。

建议补测：同时开摄像头、硬件编码和推流时的 NPU 延迟抖动（DDR 带宽争用）。

## 待测与风险

- 编译器周期的单位没有官方说明，只是和实测吻合。
- 量化误差都是在仿真画面上测的。真实画面的激活分布不同，换真实数据训练后要用真实帧重新校准、重新做板上对比。
- **aux 输入的量化范围来自校准数据。** 板上 aux 输入是 INT8、scale 0.00626、zp -31，能表示的范围只有 -0.61 到 0.99，
  因为校准帧里 aux 的最小、最大值就是 -0.61、0.99（仿真里没有倒车，角速度也不大）。真车上急转弯、倒车时，
  角速度、上一帧转向和油门低于 -0.61 的部分会被截断。用真实数据训练带 aux 的模型时，校准集要覆盖 aux 的设计范围
  （-1 到 1），比如补几帧 aux 取到 ±1 的样本。纯图像模型不受影响。

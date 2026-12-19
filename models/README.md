# 模型

存放导出的 ONNX 和 RKNN 模型。权重文件不入库。

每个模型在这里记一行：文件名、用途、输入尺寸、训练数据批次、板端实测帧率。

部署到板端是两个文件：`<名字>.rknn` + `<名字>.json`（说明文件，格式见 [docs/data-format.md](../docs/data-format.md)）。
转换流程见 [train/README.md](../train/README.md)，算力评估见 [docs/compute-nn.md](../docs/compute-nn.md)。

## 仿真数据训练的候选（2026-12-19）

文件都在 `.work/ml/models/`（不入库），ONNX 在 `.work/ml/onnx/`。全部是 rv1106 int8，toolkit 1.6.0，
输入 `image` 96×160 RGB（NHWC uint8），输出 `[1,3,1,1]` = tanh(`steer`, `throttle`, `blocked`)，`blocked_activation: tanh01`。
训练数据：仿真 56 个会话、45k 帧（`sim.generate` seed 1000–1031、1100–1123），只能用来验证链路，**不能上真车开**。

| 文件 | 用途 | 输入 | 训练数据 | 板端实测（NPU 单次推理） |
| --- | --- | --- | --- | --- |
| `pilot_small.rknn` + `.json` | **推荐的纯图像模型**：验证集最好，闭环横向偏差与专家相当 | `image` | 仿真，8 epoch（CPU） | 0.62 ms；板上 int8 与 fp32 一致（steer 误差 0.0024） |
| `pilot_small_aux.rknn` + `.json` | **aux 实验变体**：同 small 主干，多一个输入 `aux` `[1,4,1,1]` | `image` + `aux` | 同上，aux 整条置零概率 0.5 | 0.67 ms；板上 int8 与 fp32 一致（真实 aux，steer 误差 0.0025） |
| `pilot_tiny.rknn` + `.json` | 最小模型；与板上测过的 `chk_tiny` 同结构 | `image` | 同上 | 0.29 ms |
| `pilot_tiny_aux.rknn` + `.json` | tiny 的 aux 变体 | `image` + `aux` | 同上 | 0.31 ms；板上 int8 与 fp32 一致 |
| `pilot_medium.rknn` + `.json` | 最大模型；CPU 上训练量不够，验证集不如 small，障碍物前停车稍好 | `image` | 同上 | 1.55 ms；板上 int8 与 fp32 一致（steer 误差 0.0018） |
| `pilot_small_gap_untrained.rknn` | 随机权重，只用来测全局平均池化头的开销，不能开车 | `image` | 无 | 0.60 ms |
| `pilot_medium_untrained.rknn` | 随机权重，与 `pilot_medium` 同结构，已被训练版取代 | `image` | 无 | 未测 |

- `image` 是 `[1,96,160,3]` uint8 RGB；`aux` 是 `[v/v_max, w/w_max, 上一帧 steer, 上一帧 throttle]`。
- 对应的 ONNX 在 `.work/ml/onnx/<名字>.onnx`，转换报告 `<名字>.report.json`，上板对比用的测试向量 `<名字>.testvec/`。
- 推荐依据（仿真）：验证损失 small 0.605、medium 0.663、tiny 0.780；闭环横向偏差 small 1.55 cm、medium 2.01 cm、tiny 2.10 cm
  （专家 1.52 cm）。障碍物前停车 medium 稍好（12 次里碰撞 2 次，small 4 次），样本少。aux 变体闭环不如纯图像模型。
  详见 [train/README.md](../train/README.md) 和 [docs/compute-nn.md](../docs/compute-nn.md)。

板端实测一列：负责人在板上用 `foxcar-bench rknn` 测的 NPU 均值（200 次），数值一致性用 `onboard/tests/npu_parity.py`（60 帧）。
整车帧率由摄像头决定（20 帧/秒），NPU 推理只占每帧 50 ms 里的约 1 ms。

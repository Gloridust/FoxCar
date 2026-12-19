# 训练与模型导出

运行在 PC（RTX 3060 12G）上；没有 GPU 时自动用 CPU（慢，但小模型几分钟一个）。

## 流程

1. 从 `data/` 读取采集的数据（格式见 [docs/data-format.md](../docs/data-format.md)）
2. PyTorch 训练（`train.train`）
3. 导出 ONNX 和说明文件（`train.export_onnx`）
4. 用 RKNN-Toolkit2 **1.6.0** 量化成 int8 并转换为 `.rknn`（`train.rknn.convert`，在 Docker 里跑）
5. 部署到开发板：`.rknn` 和同名 `.json` 一起放 `models/`

没有真车数据时可以先用仿真器生成数据，整条链路一样，见 [sim/README.md](../sim/README.md)。

## 环境

训练环境（Python 3.10+ 都行，这台机器上是系统自带的 3.14）：

```bash
python3 -m venv .work/ml/venv
.work/ml/venv/bin/pip install torch --index-url https://download.pytorch.org/whl/cpu   # 3060 上换成 CUDA 版
.work/ml/venv/bin/pip install numpy pillow onnx onnxruntime
```

转换环境：板端官方镜像（2025-06-07）里的运行时是 `librknnmrt 1.6.0 (2de554906@2024-01-17)`，驱动 0.9.2。
新版 toolkit 生成的模型这个运行时可能拒绝加载，所以 toolkit 钉死在 1.6.0。1.6.0 的 wheel 只有 cp36–cp311、不在 PyPI，
用 Docker：

```bash
docker build -t foxcar-rknn:1.6.0 - < train/rknn/Dockerfile
```

## 命令

```bash
# 训练（默认只用图像；--aux 是带 aux 输入的实验变体）
python -m train.train --train data/ --val data_val/ --size small --out .work/ml/runs/small
# 导出 ONNX + 说明文件
python -m train.export_onnx --ckpt .work/ml/runs/small/best.pt --out .work/ml/onnx/pilot_small.onnx
# 转 RKNN（rv1106，int8），并在 toolkit 模拟器上和 onnxruntime 逐帧对比
docker run --rm --user $(id -u):$(id -g) -v $PWD:/repo -w /repo foxcar-rknn:1.6.0 \
    python -m train.rknn.convert --onnx .work/ml/onnx/pilot_small.onnx \
        --calib-sessions data/ --compare-sessions data_val/ --out-dir .work/ml/models
# 汇总成表（算力、内存、量化误差；--eval 给闭环评估表）
python -m train.report --models-dir .work/ml/models
python -m train.report --eval .work/ml/eval/closed_loop.json
# 读取器和增强的测试（标签规则、null 字段、标签错帧、翻转）
python -m train.test_foxdata
```

GPU：`--device auto`（默认）有 CUDA 就用，并自动开混合精度；3060 上可以把 `--batch` 和 `--steps-per-epoch` 调大。
没 GPU 时每个 epoch 用 `--steps-per-epoch` 控制步数（仿真数据 4.5 万帧，CPU 上 tiny 每 epoch 约 40 秒、small 约 1 分钟）。

## 图像预处理（必须和板端一致）

板端：相机 320×192 NV12 → Y 做 2×2 盒式平均降到 160×96，色度本来就是 160×96 直接用 →
JFIF 全范围 BT.601 转 RGB → uint8 NHWC `[1,96,160,3]` 喂给 NPU（除以 255 在模型里）。

训练：读录制的 320×192 JPEG，Pillow 解码成 RGB，`Image.reduce(2)`（2×2 盒式平均）。
**不要用双线性或带抗混叠的缩放**。实现在 `foxdata.load_frame()`；校准集、闭环评估用同一个函数。
仿真里两条路径（JPEG 解码 vs NV12）平均每像素相差约 1.6/255。

## 读取器（`foxdata.py`）

- 多个会话一起读；`--label-shift k`：第 i 帧图像配第 i+k 帧的标签（人的反应延迟），aux 里的「上一帧指令」同步错开。
- **哪些帧当标签**（`label_policy()`，与 data-format.md 一致）：只认人给的指令，按头分别屏蔽损失：

  | 帧 | steer | throttle | 说明 |
  | --- | --- | --- | --- |
  | `manual`，`src` 是 `gamepad` / `web` | 用 | 用 | |
  | `auto` / `auto_steer` 且 `takeover=true`（人在接管） | 用 | 用 | DAgger 纠偏，采样权重 `--takeover-weight`（默认 2） |
  | 同上，但摇杆在死区（0.15）内 | 不用 | `auto_steer` 用 | 人松手后板端还保持接管约 1 s（`takeover_release_s`），这段不是示范 |
  | `auto_steer` 未接管 | 不用 | 用 | 转向是模型自己的输出 |
  | `auto` 未接管 | 不用 | 不用 | 有受阻标签时只留给 blocked 头 |
  | `agent`，或 `src` 不是人 | 不用 | 不用 | |

  `nn_steer`、`nn_throttle`、`nn_blocked` 永远不当标签（加载了模型时守护进程每帧都会记）。
- 默认丢掉「油门为零且前方未受阻」的帧：人为停车、滑行、停着等待，画面里没有停车的理由。起步帧保留，并按 `--start-weight` 加权采样。
- 受阻标签由已有字段推出：`tof_mm ≤ --blocked-mm`（默认 350）或堵转事件前 10 帧内记 1；`tof_mm` 为 `null` 时记未知，不计损失。
- 只依赖 numpy 和 Pillow，转换容器里也能用（抽校准帧）。

## 模型（`models.py`）

普通 3×3 卷积 + BN + ReLU，5 级下采样到 3×5，再用 3×5 卷积核做「空间全连接」，头部全是 1×1 卷积，张量始终 4 维：

| 尺寸 | 参数 | MACs |
| --- | --- | --- |
| tiny | 136k | 10.0M |
| small | 721k | 40.6M |
| medium | 1.40M | 149M |

- 输入 `image` `[1,3,96,160]`（ONNX 里是 0–1 浮点；RKNN 里是 NHWC uint8，mean 0 / std 255 由 toolkit 放进模型）。
- aux 变体多一个输入 `aux` `[1,4,1,1]`，在池化后按通道拼接；训练时整条 aux 以 0.5 概率置零、逐元素 0.2 概率置零、上一帧指令加噪声。
- 输出 `[1,3,1,1]`，三路都经过 tanh：`[steer, throttle, blocked]`，受阻概率 = (y+1)/2（说明文件里 `"blocked_activation": "tanh01"`）。
  三路共用一个 int8 量化尺度，所以都限制在 [-1,1]，转向的量化步长约 2/255。
- 只用 Conv / ReLU / Concat / Tanh，RV1106 上全部在 NPU（toolkit 编译日志确认）。Gemm 在 RV1106 上走 CPU，所以不用。
- 损失：steer、throttle 用 MSE（各自除以训练集方差，按上面的规则逐帧屏蔽），blocked 用 BCE（logit = 2z，未知的帧不计）。

## 增强（`augment.py`）

水平翻转（steer、aux 的 w 和上一帧 steer 一起取反）、±6/±4 像素平移、少量 ±2° 旋转、亮度、对比度、饱和度、白平衡、噪声。

## 仿真数据上的结果（2026-12-19）

只用来验证整条链路、比较结构，**不代表真车表现**。

数据：`sim.generate` 生成训练 56 个会话（seed 1000–1031、1100–1123，每个 900 帧，53 个有障碍物），过滤后 45,366 帧；
验证 6 个会话（seed 2000–2005）3,078 帧。CPU 训练，每个模型 8 epoch × 180 步 × batch 128（约 4 遍数据）。命令：

```bash
python -m sim.generate --sessions 32 --frames 900 --seed 1000 --out .work/ml/datasets/sim_train
python -m sim.generate --sessions 24 --frames 900 --seed 1100 --obstacles on --out .work/ml/datasets/sim_train2
python -m sim.generate --sessions 6 --frames 600 --seed 2000 --obstacles on --out .work/ml/datasets/sim_val
python -m train.train --train .work/ml/datasets/sim_train .work/ml/datasets/sim_train2 --val .work/ml/datasets/sim_val \
    --size small --epochs 8 --steps-per-epoch 180 --workers 4 --out .work/ml/runs/pilot_small    # aux 变体加 --aux
python -m train.export_onnx --ckpt .work/ml/runs/pilot_small/best.pt --out .work/ml/onnx/pilot_small.onnx
# 转换同上，--calib 100 --compare 300；闭环：
python -m sim.evaluate --expert --model .work/ml/onnx/pilot_small.onnx --tracks 4 --seed 3000 --zero-aux-too --out closed_loop.json
```

这批数据是用改动前的写入器生成的（JPEG 质量在 80–92 之间随机，现在固定 85，少用了一次随机数），
所以现在用同样的 seed 生成的会话和这批不完全一样，结果会有小的出入。

| 模型 | 验证损失 | steer MAE | throttle MAE | 受阻 精确率 / 召回 | aux 全零时验证损失 | CPU 训练 |
| --- | --- | --- | --- | --- | --- | --- |
| pilot_tiny | 0.780 | 0.049 | 0.138 | 0.92 / 0.86 | — | 7.5 min |
| pilot_tiny_aux | 0.405 | 0.033 | 0.081 | 0.97 / 0.87 | 0.720 | 5.0 min |
| pilot_small | **0.605** | 0.040 | 0.121 | 0.85 / 0.94 | — | 8.8 min |
| pilot_small_aux | 0.485 | 0.035 | 0.096 | 0.87 / 0.94 | 0.677 | 21.3 min |
| pilot_medium | 0.663 | 0.043 | 0.124 | 1.00 / 0.96 | — | 24.3 min |

aux 模型的验证损失低，是因为 aux 里有实测速度和上一帧指令，油门几乎可以照抄，不说明开得更好；和纯图像模型比要看闭环。

闭环（`sim.evaluate`，4 条没见过的赛道 seed 3000–3003，每条跑一圈 + 3 个障碍物 + 8 次静止起步，输入按板端 NV12 口径）：

| 策略 | 跑完一圈（无出界） | 出界 | 平均横向偏差 cm | 平均速度 m/s | 停在障碍前 | 绕过 | 碰撞 | 卡住 | 受阻召回 | 受阻误报 | 静止起步 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 专家（生成数据用的） | 4/4 | 0 | 1.52 | 0.37 | 10/12 | 2 | 0 | 0 | 0.99 | 0.029 | 32/32 |
| pilot_tiny | 4/4 | 0 | 2.10 | 0.28 | 6/12 | 3 | 3 | 0 | 0.85 | 0.027 | 32/32 |
| pilot_tiny_aux | 4/4 | 0 | 2.35 | 0.31 | 5/12 | 3 | 4 | 0 | 0.84 | 0.003 | 32/32 |
| pilot_tiny_aux，aux 全零 | 4/4 | 0 | 2.08 | 0.28 | 6/12 | 3 | 3 | 0 | 0.85 | 0.005 | 32/32 |
| pilot_small | 4/4 | 0 | **1.55** | 0.30 | 6/12 | 2 | 4 | 0 | 0.90 | 0.027 | 32/32 |
| pilot_small_aux | 4/4 | 0 | 1.92 | 0.32 | 5/12 | 2 | 5 | 0 | 0.95 | 0.025 | 32/32 |
| pilot_small_aux，aux 全零 | 4/4 | 0 | 2.03 | 0.29 | 7/12 | 2 | 3 | 0 | 0.93 | 0.035 | 32/32 |
| pilot_medium | 4/4 | 0 | 2.01 | 0.28 | 8/12 | 2 | 2 | 0 | 0.92 | 0.017 | 32/32 |
| pilot_small + 油门死区 0.1 | 4/4 | 0 | 1.55 | 0.30 | 8/12 | 1 | 3 | 0 | 0.90 | 0.021 | 32/32 |
| pilot_tiny + 油门死区 0.1 | 4/4 | 0 | 2.10 | 0.28 | 8/12 | 1 | 3 | 0 | 0.82 | 0.029 | 32/32 |
| pilot_small + 受阻门控 | 3/4 | 0 | 1.67 | 0.23 | 8/12 | 2 | 2 | 1 | 0.88 | 0.046 | 32/32 |
| pilot_tiny + 受阻门控 | 4/4 | 0 | 2.09 | 0.28 | 9/12 | 1 | 2 | 0 | 0.81 | 0.014 | 32/32 |

「受阻召回 / 误报」是 blocked 头（概率 > 0.5）对照仿真测距（≤ 350 mm）的逐帧结果，只在障碍物测试里统计；
专家一行用的是它按真值算出的「行驶通道 0.35 m 内有障碍」。
障碍物每个策略只有 12 次，差一两次在噪声范围内。

看到的情况：

- **循迹没问题。** 所有模型 4 条新赛道都跑完、没出界，静止起步 32/32；pilot_small 的横向偏差和专家几乎一样。
- **停车是短板。** 模型在障碍物前只停住 5–8 次（专家 10 次），有 2–5 次碰撞。原因：验证集上「受阻且标签油门为 0」的帧，
  blocked 头的概率几乎都是 1，但油门头输出 0.04–0.09（MSE 回归到均值）。板端控制器有 PWM 死区补偿（`pwm_deadband`），
  任何非零油门都会让车往前蹭。加油门死区（|油门| < 0.1 当 0）能多停住 2 次；
  「受阻概率 > 0.5 时油门不超过 0」的门控碰撞最少，但误报会让车永远停着（pilot_small 有一圈 98% 的时间停在一个误报点）。
  板端如果要加这条规则，需要迟滞和超时。真车数据上还可以给油门用 L1/Huber 损失，或给停车帧加权。
- **aux 没有带来好处。** 带 aux 的模型横向偏差都比同尺寸纯图像模型大，碰撞更多（车速更高、更难停下）。
  同一个 aux 模型把 aux 全喂零后碰撞变少（small_aux 5→3、tiny_aux 4→3），横向偏差一个变好一个变差。
  静止起步没有出现「照抄速度、停着就不走」，说明 aux 置零训练起作用了。主模型用纯图像。
- **尺寸**：small 的验证损失和循迹最好；medium 的受阻头最好（碰撞最少），但在这点 CPU 训练量下 steer、throttle 不如 small，
  到 3060 上多训几轮再比。

## 模型约束

- 只用普通卷积结构。Rockchip 官方模型库对 RV1106 列出可用的只有 mobilenet 和 yolov5/v10/v11 一类模型，Transformer、分割、CLIP 都不在列表里
- 量化需要一批有代表性的校准图像，从真实采集数据里抽（默认 100 帧，按转向分桶覆盖左右弯，含受阻帧和起步帧）
- 量化后的模型要在板端对比精度，不能只看 PC 上的浮点结果；`convert` 会在 toolkit 模拟器上先对比一次

算力和内存评估见 [docs/compute-nn.md](../docs/compute-nn.md)。

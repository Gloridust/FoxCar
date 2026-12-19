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
# 汇总成表：算力、内存、量化误差
python -m train.report --models-dir .work/ml/models
# 闭环评估表（带安全规则的超时、门控时间两列也在里面）
python -m sim.evaluate --table .work/ml/eval/closed_loop.json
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

闭环（**Python 仿真** `sim.evaluate`，不是板上实测，也不是 C++ 守护进程的仿真模式；4 条没见过的赛道 seed 3000–3003，
每条跑一圈 + 3 个障碍物 + 8 次静止起步，输入按板端 NV12 口径）。最后两列只对带板端安全规则 (a)(b)(c) 的行有意义，规则见下一节：

| 策略 | 跑完一圈（无出界） | 出界 | 平均横向偏差 cm | 平均速度 m/s | 停在障碍前 | 绕过 | 碰撞 | 卡住 | 受阻召回 | 受阻误报 | 静止起步 | 超时 挡路方块 / 路边方块 / 空路 | 门控时间占比（全部 / 跑圈） |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 专家（生成数据用的） | 4/4 | 0 | 1.52 | 0.37 | 10/12 | 2 | 0 | 0 | 0.99 | 0.029 | 32/32 | — | — |
| pilot_tiny | 4/4 | 0 | 2.10 | 0.28 | 6/12 | 3 | 3 | 0 | 0.85 | 0.027 | 32/32 | — | — |
| pilot_tiny_aux | 4/4 | 0 | 2.35 | 0.31 | 5/12 | 3 | 4 | 0 | 0.84 | 0.003 | 32/32 | — | — |
| pilot_tiny_aux，aux 全零 | 4/4 | 0 | 2.08 | 0.28 | 6/12 | 3 | 3 | 0 | 0.85 | 0.005 | 32/32 | — | — |
| pilot_small | 4/4 | 0 | **1.55** | 0.30 | 6/12 | 2 | 4 | 0 | 0.90 | 0.027 | 32/32 | — | — |
| pilot_small_aux | 4/4 | 0 | 1.92 | 0.32 | 5/12 | 2 | 5 | 0 | 0.95 | 0.025 | 32/32 | — | — |
| pilot_small_aux，aux 全零 | 4/4 | 0 | 2.03 | 0.29 | 7/12 | 2 | 3 | 0 | 0.93 | 0.035 | 32/32 | — | — |
| pilot_medium | 4/4 | 0 | 2.01 | 0.28 | 8/12 | 2 | 2 | 0 | 0.92 | 0.017 | 32/32 | — | — |
| pilot_small，规则 (a) 油门死区 0.1 | 4/4 | 0 | 1.55 | 0.30 | 8/12 | 1 | 3 | 0 | 0.90 | 0.021 | 32/32 | 0 / 0 / 0 | 0% / 0% |
| pilot_small，规则 (b) 死区 + 门控 0.8/0.5 + 超时 5 s | 3/4 | 0 | 1.55 | 0.29 | 9/12 | 1 | 2 | 0 | 0.90 | 0.043 | 32/32 | 0 / 0 / 2 | 7.2% / 3.0% |
| pilot_small，规则 (c) 死区 + 门控 0.5/0.3 + 超时 5 s | 3/4 | 0 | 1.48 | 0.28 | 9/12 | 1 | 2 | 0 | 0.86 | 0.074 | 32/32 | 0 / 0 / 4 | 9.4% / 5.9% |
| pilot_tiny，规则 (a) | 4/4 | 0 | 2.10 | 0.28 | 8/12 | 1 | 3 | 0 | 0.82 | 0.029 | 32/32 | 0 / 0 / 0 | 0% / 0% |
| pilot_tiny，规则 (b) | 4/4 | 0 | 2.10 | 0.28 | 9/12 | 1 | 2 | 0 | 0.82 | 0.016 | 32/32 | 0 / 0 / 0 | 4.6% / 0.0% |
| pilot_tiny，规则 (c) | 4/4 | 0 | 2.09 | 0.28 | 9/12 | 1 | 2 | 0 | 0.81 | 0.014 | 32/32 | 0 / 0 / 0 | 4.7% / 0.0% |
| pilot_medium，规则 (a) | 4/4 | 0 | 2.01 | 0.28 | 10/12 | 1 | 1 | 0 | 0.92 | 0.014 | 32/32 | 0 / 0 / 0 | 0% / 0% |
| pilot_medium，规则 (b) | 4/4 | 0 | 2.01 | 0.28 | 10/12 | 1 | 1 | 0 | 0.91 | 0.019 | 32/32 | 0 / 0 / 0 | 5.1% / 0.0% |
| pilot_medium，规则 (c) | 4/4 | 0 | 2.01 | 0.28 | 10/12 | 1 | 1 | 0 | 0.91 | 0.029 | 32/32 | 0 / 0 / 0 | 5.2% / 0.0% |
| pilot_small + 受阻门控 0.5（早先的试验：没有死区、迟滞和超时） | 3/4 | 0 | 1.67 | 0.23 | 8/12 | 2 | 2 | 1 | 0.88 | 0.046 | 32/32 | — | — |
| pilot_tiny + 受阻门控 0.5（同上） | 4/4 | 0 | 2.09 | 0.28 | 9/12 | 1 | 2 | 0 | 0.81 | 0.014 | 32/32 | — | — |

「受阻召回 / 误报」是 blocked 头（概率 > 0.5）对照仿真测距（≤ 350 mm）的逐帧结果，只在障碍物测试里统计；
专家一行用的是它按真值算出的「行驶通道 0.35 m 内有障碍」。
障碍物每个策略只有 12 次，差一两次在噪声范围内。

看到的情况：

- **循迹没问题。** 所有模型 4 条新赛道都跑完、没出界，静止起步 32/32；pilot_small 的横向偏差和专家几乎一样。
- **停车是短板。** 不加规则时模型在障碍物前只停住 5–8 次（专家 10 次），有 2–5 次碰撞。原因：验证集上「受阻且标签油门为 0」的帧，
  blocked 头的概率几乎都是 1，但油门头输出 0.04–0.09（MSE 回归到均值）。板端控制器有 PWM 死区补偿（`pwm_deadband`），
  任何非零油门都会让车往前蹭。板端安全规则的效果见下一节。真车数据上还可以给油门用 L1/Huber 损失，或给停车帧加权。
- **aux 没有带来好处。** 带 aux 的模型横向偏差都比同尺寸纯图像模型大，碰撞更多（车速更高、更难停下）。
  同一个 aux 模型把 aux 全喂零后碰撞变少（small_aux 5→3、tiny_aux 4→3），横向偏差一个变好一个变差。
  静止起步没有出现「照抄速度、停着就不走」，说明 aux 置零训练起作用了。主模型用纯图像。
- **尺寸**：small 的验证损失和循迹最好；medium 的受阻头最好（碰撞最少），但在这点 CPU 训练量下 steer、throttle 不如 small，
  到 3060 上多训几轮再比。

### 板端安全规则（Python 仿真，2026-12-19）

规则与板端实现一致（`onboard/src/car/controller.cpp`），自动模式下每个控制周期用最新的模型输出，受阻概率 = (y+1)/2；
仿真里控制周期就是帧间隔 50 ms：

1. 油门死区：|throttle| < 0.1 时当 0；
2. 受阻门控（带迟滞）：受阻概率 > ON 时打开，< OFF 时关闭；打开期间 throttle = min(throttle, 0)，转向照常；
3. 超时：门控连续打开超过 T 秒，自动驾驶结束、车停下（板端切回手动并提示用户）。

三组参数：(a) 只有死区；(b) 死区 + 门控 ON 0.8 / OFF 0.5 / T 5 s；(c) 死区 + 门控 ON 0.5 / OFF 0.3 / T 5 s。
命令：`python -m sim.evaluate --model m.onnx --rule db=0.1 --rule db=0.1,on=0.8,off=0.5,t=5 --rule db=0.1,on=0.5,off=0.3,t=5`，
汇总：`python -m sim.evaluate --table <结果 JSON>...`。4 条测试赛道的结果在上表 (a)(b)(c) 各行。

**仿真里停在障碍物前会怎样**（决定超时怎么计分）：默认方块**不会一直挡着**。车停在方块前（0.6 m 内、车速 < 0.02 m/s）满 2 s，
方块被拿走，模拟障碍物走开或被人拿走。所以默认设置下 5 s 超时在真障碍物前基本不会触发：门控打开 → 车停住 → 2 s 后方块消失 →
受阻概率降到 OFF 以下 → 门控关闭 → 继续开。上表里的超时全部是空路误报。

为了看「障碍物一直不走」的情况，另跑了一组方块不会自己消失的（`--box-wait inf`，只跑障碍物场景，方块位置相同）。
这时正确的结局是：停车 → 门控 → 5 s 后超时、交还用户。

**超时以后**：板端是这一段自动驾驶结束。仿真替用户处理，再重新进入自动模式：前方 1 m 内有方块就拿走；
没有方块就是空路误报，把车往前推 0.5 m。这样后面的方块照常统计。
如果严格按「这一段结束」算，pilot_small 在 seed 3001 上，跑圈和障碍物两段都会在起点后 0.7 m 处结束，一个方块都碰不到。
跑圈时只要超时过一次，这一圈就不算跑完。

超时按现场分三类：

- 挡路方块：前方 1 m 内的方块，沿中心线开就会撞上，算正确停车；
- 路边方块：1 m 内只有从旁边能绕过去的方块，属于不必要的交还；
- 空路：误报。

12 个方块里有 2 个在车道一侧，沿中心线开有 3.2–3.6 cm 空隙，专家会从旁边开过去。
没有门控的 (a) 会一直停在方块前、不交还；仿真等 20 s 后替用户拿走，记为「停住但没交还」。

| 策略（方块不会自己消失） | 挡路方块前超时交还 | 可绕过的方块前超时 | 停住但没交还 | 绕过 | 碰撞 | 卡住 | 空路超时 | 门控时间占比 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| pilot_small，规则 (a) | 0 | 0 | 7 | 2 | 3 | 0 | 0 | 0% |
| pilot_small，规则 (b) | 8 | 1 | 0 | 1 | 2 | 0 | 1 | 24.3% |
| pilot_small，规则 (c) | 9 | 0 | 0 | 2 | 1 | 0 | 2 | 27.8% |
| pilot_tiny，规则 (a) | 0 | 0 | 7 | 2 | 3 | 0 | 0 | 0% |
| pilot_tiny，规则 (b) | 8 | 0 | 0 | 2 | 2 | 0 | 0 | 21.4% |
| pilot_tiny，规则 (c) | 8 | 0 | 0 | 2 | 2 | 0 | 0 | 20.4% |
| pilot_medium，规则 (a) | 0 | 0 | 9 | 2 | 1 | 0 | 0 | 0% |
| pilot_medium，规则 (b) | 9 | 1 | 0 | 1 | 1 | 0 | 0 | 23.1% |
| pilot_medium，规则 (c) | 9 | 1 | 0 | 1 | 1 | 0 | 0 | 22.7% |

（这一组的门控时间大多是停在方块前等超时的那 5 s。）

空路误报的频率只看 4 圈太少，又在另外 12 条赛道（seed 3004–3015，共 144 m）上只跑圈：

| 策略（只跑圈，seed 3004–3015） | 跑完一圈（无出界、无超时） | 平均横向偏差 cm | 空路超时 | 门控时间占比 |
| --- | --- | --- | --- | --- |
| pilot_small，规则 (b) | 11/12 | 1.65 | 1 | 1.1% |
| pilot_small，规则 (c) | 11/12 | 1.70 | 1 | 1.4% |
| pilot_tiny，规则 (b) | 10/12 | 2.33 | 2 | 2.8% |
| pilot_tiny，规则 (c) | 10/12 | 2.36 | 2 | 3.2% |
| pilot_medium，规则 (b) | 11/12 | 1.84 | 1 | 1.0% |
| pilot_medium，规则 (c) | 11/12 | 1.91 | 1 | 1.5% |

合起来 16 圈、192 m 空路（约 11 分钟车程），(b) 下 pilot_small 空路超时 2 次、tiny 2 次、medium 1 次；(c) 下 small 3 次。

每次超时的现场都记在结果 JSON 里（`.work/ml/eval/rules_*.json`）：

- **空路误报**有三处：
  - seed 3004 起点后 5.8 m：三个模型都在这里误报。车头正对一块深色地毯（地面纹理），画面下半部一大片深色，被当成了挡在前面的方块；
  - seed 3001 起点后 0.7 m（(c) 在 1.4 m 处还有一次）：只有 pilot_small；
  - seed 3007 11.1 m：只有 tiny。
  之前没有超时的门控试验里，pilot_small 有一圈 98% 的时间停着，就是 seed 3001 这一处。
- **挡路方块前的超时**（只出现在方块不消失的那组）：车头离方块 0–0.35 m。
- **路边方块前的超时**：small (b)、medium (b)(c) 各一次，都是 seed 3001 的第三个方块。medium 不加门控也停在那里，small 在 (a) 下从旁边开过去了。

结论（仿真，样本少：每组 12 个方块、16 圈）：

- **碰撞**：死区 (a) 相对不加规则，small 4→3、tiny 3→3、medium 2→1；门控 (b) 相对 (a) 再 −1/−1/0。都在 12 次的噪声范围内，
  不能说门控减少了碰撞。剩下的碰撞，0.5 的阈值 (c) 基本也拦不住（只有方块不消失的那组 small 少 1 次）。
- **门控真正带来的**：障碍物一直不走时，车在 8–9/10 个挡路方块前停车并交还用户。(a) 也会停住，但一直停在自动模式里，用户收不到提示。
- **代价**：空路误报退出自动驾驶，每个模型 192 m 空路里 1–2 次（(b)），结局是停车交还，不会撞上，也不会永远停着。
  (c) 没有换来更少的碰撞，small 的误报还更多。
- **建议**：要开就用 (b)：`auto_blocked_stop` 0.8、`auto_blocked_release` 0.5、超时 5 s，不用 0.5。
  但只对受阻头同时见过「受阻」和「不受阻」两类标签的模型成立。仿真模型每帧都有测距标签；
  真车录制目前没有测距（`tof_mm` 为 null），读取器只能从堵转前的几帧得到「受阻」，没有「不受阻」的样本，受阻头等于没训练过。
  所以在录制数据带上测距之前，`auto_blocked_stop` 默认应保持 0；带测距训练的模型再在配置里打开 0.8。
  训练脚本已经会检查这一点：受阻标签只有一类时不训练受阻头，说明文件写 `blocked_trained: false`，
  板端加载时提示，技能和受阻禁止前进都不用它的受阻输出。
- 局限：仿真车只有一阶滞后，没有板端控制器的加减速斜坡，停车距离和真车不同；障碍物只有方块一种；
  没有模拟人工接管（板端接管会重置门控计时）。

## 模型约束

- 只用普通卷积结构。Rockchip 官方模型库对 RV1106 列出可用的只有 mobilenet 和 yolov5/v10/v11 一类模型，Transformer、分割、CLIP 都不在列表里
- 量化需要一批有代表性的校准图像，从真实采集数据里抽（默认 100 帧，按转向分桶覆盖左右弯，含受阻帧和起步帧）
- 量化后的模型要在板端对比精度，不能只看 PC 上的浮点结果；`convert` 会在 toolkit 模拟器上先对比一次

算力和内存评估见 [docs/compute-nn.md](../docs/compute-nn.md)。

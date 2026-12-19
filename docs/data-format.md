# 数据与模型格式 v1

## 录制数据

板端每次录制生成一个会话目录。PC 上同步后放在 `data/<会话名>/`，结构不变。

存在哪里，每次开始录制时判断一次：

- 插着 U 盘（`/mnt/udisk` 是一个可写的挂载点）就存到 U 盘的 `foxcar/<会话名>/`，U 盘拿到 PC 上直接拷 `foxcar/` 里的目录。
- 否则存车上的 `/opt/foxcar/data/`（系统分区，约 5GB 可用；重新刷机会清空）。
- 插着 U 盘却用不上（只读、剩余不到 128MB、建不了目录）时存车上，网页弹出原因（事件 `record_storage`）。
- 只认挂载点：U 盘拔掉后 `/mnt/udisk` 只是系统分区上的空目录，不会往里写。

U 盘怎么接、要先做什么，见 [firmware/README.md](../firmware/README.md#u-盘)。

会话名是 `<日期>_<编号>`，编号在 U 盘和车上连续。车上还记着每个日期用过的最大编号（`/opt/foxcar/data/.last_session`，每个日期一行，留最近 64 个日期），所以 U 盘上的会话搬到 PC 后同一天再录，编号也接着往后排，不会和搬走的重名。板子掉电后时钟回到 2021-01-01（实测），系统时区是 UTC；手机网页连上车时会用手机的时间和时区校准（见 [protocol.md](protocol.md) 的 `hello`），所以先打开网页再录制，日期和 `created_wall` 才对。没校准时录的会话日期是 2021-01-01，编号照样递增，在校准前后的日期之间来回跳也不会重名。重刷系统会清掉这个记录，之后同一天的编号可能和以前搬到 PC 上的重复，合并数据前留意。

U 盘是 FAT32 或 exFAT 时，一个会话满 1800 帧（约 90 秒，配置项 `record_usb_split_frames`）自动结束，接着录下一个编号，新会话的 `meta.json` 里 `continued_from` 记着上一段。

为什么要分段：这两种文件系统在一个目录里新建文件，要把目录从头扫一遍，文件越多越慢。板上实测（回环设备，4KB 簇）：

| 文件系统 | 新建一个文件的耗时 | 一段 1800 帧、20 帧/秒的 CPU 占用 |
| --- | --- | --- |
| FAT32 | 约 0.7ms，目录里每多 1000 个文件多 6ms | 平均约 12%，段末约 23% |
| exFAT | 目录里每多 1000 个文件多约 3.7ms | 平均约 6%，段末约 13% |
| ext4 | 一直是 0.2–0.4ms | 不到 1% |

一段不分的话，FAT32 录到 5000 帧左右（4 分钟）每帧就要 30ms 以上，单核 CPU 吃不消；FAT32 的一个目录也最多只能放 3 万多个这种文件名的文件。CPU 紧张时可以把 `record_usb_split_frames` 调小（600 帧是 30 秒一段）。ext4 格式的 U 盘不分段。

U 盘格式怎么选：只在 Linux 上读的话用 **ext4**，最快、不分段，而且有日志，最适合直接断电关机的车。要在 Windows 上读就用 **exFAT**。不要用 FAT32。

```
<会话名>/                     例如 2026-12-20_001
  meta.json                   会话信息
  log.jsonl                   每帧一行
  frames/000000000.jpg        图像帧，320x192，质量 85，编号从 0 连续递增
```

下载：`GET /api/sessions/<id>.tar`，或 `host/foxcar_client.py` 的 `download_session()`。

### meta.json

```json
{
  "schema": 1,
  "session": "2026-12-20_001",
  "car_id": "foxcar-1",
  "sim": false,
  "created_wall": "2026-12-20T10:31:05+08:00",
  "created_mono_ns": 123456789000,
  "software": {"foxcar": "0.1.0", "git": "e41029d"},
  "camera": {"sensor": "SC3336", "width": 320, "height": 192, "fps": 20,
             "crop": [105, 13, 2199, 1270], "hfov_deg": null, "jpeg": "hw"},
  "vehicle": {"wheel_diameter_m": 0.065, "track_width_m": 0.163, "v_max": 0.5, "w_max": 3.0,
              "counts_per_rev": 211.2, "encoders": true},
  "notes": "",
  "frames": 1203,
  "dropped": 0,
  "duration_s": 60.2,
  "ended_wall": "2026-12-20T10:32:05+08:00"
}
```

- `camera.crop` 是图像在传感器原图（2304×1296）上对应的区域 `[x0, y0, x1, y1]`。板上的做法是 ISP 先把全视场缩到 352×198，再从中间裁 320×192，比例 5:3，和模型输入一致。仿真车的值不同，以文件为准。
- `camera.hfov_deg` 在标定前是 `null`。
- `camera.jpeg`：`hw` 是硬件编码器，`sw` 是软件编码（硬件不可用时的退路，色彩一致，只是慢）。
- `vehicle` 是录制时的参数快照，标定改了以后旧数据仍能正确换算。
- 最后四个字段在停止录制时写入。`dropped` 是写盘来不及而丢掉的帧数，丢帧不占编号，所以帧号仍然连续。
- U 盘上自动分段时，后面各段多一个 `continued_from`：上一段的会话名。各段的帧号都从 0 开始。
- 录制中途拔掉 U 盘或断电，这一段的 `meta.json` 只有开始时写的字段（没有最后四个），日志最后一行可能只写了一半，末尾的图像可能是空的或不完整。训练加载器跳过只写了一半的最后一行（中间行坏了照样报错），跳过空图像，并逐个核对每个会话最后 1200 帧的 JPEG 是否完整，前面已经写好的帧照常使用。

### log.jsonl

每帧一行 JSON。字段名固定，缺失的值写 `null`。

```json
{"i":512,"t_ns":123460000000,"frame":"frames/000000512.jpg",
 "mode":"manual","src":"gamepad","takeover":false,
 "steer":0.12,"throttle":0.35,
 "cmd_v":0.175,"cmd_w":0.36,
 "v_l":0.16,"v_r":0.19,"v":0.175,"w":0.18,
 "enc_l":10234,"enc_r":10310,"pwm_l":0.31,"pwm_r":0.35,
 "raw":{"lx":-0.12,"ly":0.0,"rx":0.0,"ry":0.0,"lt":0.0,"rt":0.35},
 "nn_steer":null,"nn_throttle":null,"nn_blocked":null,
 "battery_v":11.8,"tof_mm":null,"stall":false,"event":null}
```

| 字段 | 含义 |
| --- | --- |
| `i` | 帧序号，与文件名一致 |
| `t_ns` | 图像时间戳（`CLOCK_MONOTONIC` 纳秒）；拿不到曝光时间时用取帧时间 |
| `mode`、`src`、`takeover` | 当时的模式、生效来源、是否人工接管 |
| `steer`、`throttle` | 最终生效的归一化指令。是不是训练标签要看 `src`，见下文 |
| `cmd_v`、`cmd_w` | 换算后的目标线速度、角速度 |
| `v_l`、`v_r`、`v`、`w` | 编码器实测的左右轮速度和车体线速度、角速度 |
| `enc_l`、`enc_r` | 编码器累计计数 |
| `pwm_l`、`pwm_r` | 实际输出的占空比，带符号 |
| `raw` | 手柄或网页的原始轴值。`lx`、`rx` 向右为正，`ly`、`ry` 向上为正，所以 `steer = −lx` |
| `nn_*` | 模型在这一帧的输出（受阻是概率），没加载模型时为 `null` |
| `battery_v`、`tof_mm`、`stall` | 电池电压、前向测距、堵转标志 |
| `event` | 这一帧发生的事件代码，例如 `"stall"`、`"estop"`，平时为 `null` |

**哪些帧能当训练标签。** 只有人在开车的帧，`steer`、`throttle` 才是标签：

- `mode` 是 `manual` 且 `src` 是 `gamepad` 或 `web`：都用。
- `takeover=true` 且 `src` 是 `gamepad` 或 `web`：人在纠正模型，最有价值（DAgger），训练时加权。几种例外：
  - 人松手后板端还保持接管 `takeover_release_s`（1 秒），这段时间执行的是回中的摇杆，不是示范。`auto` 下转向、油门都在死区（`deadzone`）内的接管帧不用；`auto_steer` 下转向在死区内的接管帧只用油门。
  - `auto` 下接管是人完全控制。人只打方向、没给油门时车会减速，这时转向是示范，油门不是，只用转向。
- `mode` 是 `auto` 且没接管：`steer`、`throttle` 就是模型自己的输出，不能当标签，否则模型会学自己的错误。
- `mode` 是 `auto_steer` 且没接管：油门来自人，转向来自模型，只能用油门（这时 `src` 记的是 `nn`）。
- `mode` 是 `agent`：指令来自技能执行器，不当驾驶标签。
- 油门为零、前方又没受阻的帧（停着、松油门滑行）默认丢掉：画面里没有停下的理由，留着会教模型在空旷路面上无故停车。
  手动时只打方向、油门为零（原地转向）的帧也算这一类：多半是摆车；只留转向标签的话，这些画面里的油门不受约束，
  模型可能边转边往前开。要学原地转向脱困，等录制有测距（受阻标签）以后再定。

受阻标签从已有字段推出：`tof_mm` 小于阈值，或者堵转事件之前的若干帧，记为受阻；没装测距又没堵转的帧记为未知，不计这一项损失。具体规则见 `train/foxdata.py`。

**没装测距时受阻输出学不出来。** 这时只有堵转前的几帧是「受阻」，没有「不受阻」的帧，硬训会把受阻输出推成永远受阻。训练脚本发现受阻标签只缺一类时就不训练它，在说明文件里写 `blocked_trained: false`；板端加载这样的模型会提示，技能和受阻禁止前进都不用它的受阻输出（录制和遥测里仍记原始值）。

没装测距时车还可以靠油门输出学停车，但默认设置下学不到：「未知」按「没受阻」算，人在障碍物前停车的帧会被当成静止帧丢掉。训练时加 `--keep-idle` 保留它们，前提是录制时只在该停的地方停，否则模型会学会无故停顿。仿真里的对比见 [train/README.md](../train/README.md)「没有测距时」。绕开障碍物靠转向，不需要测距。

**标签对齐。** `steer`、`throttle` 取该帧时间戳时刻生效的指令。人的反应有延迟，训练时可以把标签整体往后错几帧（训练参数 `label_shift`），录制端不做处理。

## 模型

部署到板端的模型是两个文件，默认路径 `/userdata/foxcar/models/pilot.rknn`：

```
<名字>.rknn            NPU 模型（rknn-toolkit2 1.6.0 转换，和板上的 librknnmrt 1.6.0 一致）
<名字>.json            说明文件
```

### 输入输出约定

| 张量 | 形状 | 说明 |
| --- | --- | --- |
| 输入 `image` | `[1, 96, 160, 3]` uint8，NHWC，RGB | 原始像素。除以 255 由转换时的 `mean=0`、`std=255` 做进模型 |
| 输入 `aux`（可选） | `[1, 4, 1, 1]` float | `[v / v_max, w / w_max, 上一帧 steer, 上一帧 throttle]`，裁剪到 ±1。没接编码器（`v`、`w` 为 null）时板端喂推理时刻的指令速度，训练取上一行的 `cmd_v`、`cmd_w`（本行的已经朝本帧油门变化，会泄漏标签）。说明文件里 `aux_enabled=false` 时板端喂全零 |
| 输出 `out` | `[1, 3, 1, 1]` float | `tanh([steer, throttle, blocked])`，都在 [-1, 1]。受阻概率 = (y + 1) / 2 |

为什么都是 4 维：RV1106 的运行时只稳定支持 4 维输入输出，所以模型头用 1×1 卷积，不用全连接层。

板端要求：1 到 2 个输入、1 个输出，输出至少 3 个元素。以图像为主输入，`aux` 是可选的第二个输入。

### 预处理

训练和部署必须一致：

- **板端：** 摄像头给出 NV12 320×192。亮度做 2×2 平均降到 160×96，色度本来就是 160×96，直接用，再按 JFIF 全范围 BT.601 转 RGB。代码在 `onboard/src/camera/image.cpp` 的 `nv12_to_rgb_half`。
- **训练：** 录制的 JPEG 用 Pillow 解成 RGB，再 `Image.reduce(2)`，也就是 2×2 平均。不要用双线性或带抗混叠的缩放。代码在 `train/foxdata.py` 的 `load_frame`。

两条路在同一模型上的输出差：平均 0.0003（转向），用 `onboard/tests/npu_parity.py` 测得，见 [evaluation.md](evaluation.md)。

### 说明文件

```json
{
  "schema": 1,
  "name": "pilot_v1",
  "created": "2026-12-20T11:00:00+08:00",
  "input": {"width": 160, "height": 96, "format": "RGB", "layout": "NHWC"},
  "aux_enabled": false,
  "outputs": ["steer", "throttle", "blocked"],
  "blocked_activation": "tanh01",
  "blocked_trained": true,
  "v_max": 0.5,
  "w_max": 3.0,
  "label_shift_frames": 0,
  "train": {"sessions": ["2026-12-20_001"], "frames": 12000, "val_loss": 0.031,
            "blocked_labels": {"positive": 820, "negative": 9400}}
}
```

- `blocked_activation`：`tanh01` 表示第三个输出是 tanh 值，概率 = (y + 1) / 2；`sigmoid` 表示它是 logit。
- `blocked_trained`：受阻输出训练时是否同时见过「受阻」和「不受阻」两类标签（数量见 `train.blocked_labels`）。
  `false` 时板端的技能和受阻禁止前进不用它。没有这一项（旧模型）按 `true` 处理。
- 板端加载时校验 `schema`、输入尺寸和 `v_max`，不一致就拒绝加载，并发 `model` 事件。换了 `v_max` 要重新训练或改说明文件，因为油门的含义是 `v_max` 的比例。

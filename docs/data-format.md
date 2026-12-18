# 数据与模型格式 v1

## 录制数据

板端每次录制生成一个会话目录，PC 上同步后放在 `data/<会话名>/`，结构不变。

```
<会话名>/                     例如 2026-12-20_001
  meta.json                   会话信息
  log.jsonl                   每帧一行
  frames/000000000.jpg        图像帧，编号从 0 连续递增
```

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
  "camera": {"sensor": "SC3336", "width": 320, "height": 192, "fps": 20, "crop": [72, 0, 2232, 1296], "hfov_deg": null},
  "vehicle": {"wheel_diameter_m": 0.065, "track_width_m": 0.163, "v_max": 0.5, "w_max": 3.0, "counts_per_rev": 211.2},
  "notes": ""
}
```

- `camera.crop` 是从传感器原图（2304×1296）裁出的区域 `[x0, y0, x1, y1]`，再缩放到 `width × height`。默认裁成 5:3，与模型输入比例一致。
- `vehicle` 是录制时的参数快照，标定改了以后旧数据仍能正确换算。

### log.jsonl

每帧一行 JSON。字段名固定，缺失的值写 `null`。

```json
{"i":512,"t_ns":123460000000,"frame":"frames/000000512.jpg",
 "mode":"manual","src":"gamepad","takeover":false,
 "steer":0.12,"throttle":0.35,
 "cmd_v":0.175,"cmd_w":0.36,
 "v_l":0.16,"v_r":0.19,"v":0.175,"w":0.18,
 "enc_l":10234,"enc_r":10310,"pwm_l":0.31,"pwm_r":0.35,
 "raw":{"lx":0.12,"ly":0.0,"rx":0.0,"ry":0.0,"lt":0.0,"rt":0.35},
 "nn_steer":null,"nn_throttle":null,"nn_blocked":null,
 "battery_v":11.8,"tof_mm":null,"stall":false,"event":null}
```

| 字段 | 含义 |
| --- | --- |
| `i` | 帧序号，与文件名一致 |
| `t_ns` | 图像曝光时间戳（`CLOCK_MONOTONIC` 纳秒）；拿不到曝光时间时用取帧时间 |
| `mode`、`src`、`takeover` | 当时的模式、生效来源、是否人工接管 |
| `steer`、`throttle` | **训练标签**：最终生效的归一化指令（人工驾驶时就是人的输入） |
| `cmd_v`、`cmd_w` | 换算后的目标线速度、角速度 |
| `v_l`、`v_r`、`v`、`w` | 编码器实测的左右轮速度和车体线速度、角速度 |
| `enc_l`、`enc_r` | 编码器累计计数 |
| `pwm_l`、`pwm_r` | 实际输出的占空比，带符号 |
| `raw` | 手柄或网页的原始轴值 |
| `nn_*` | 模型在这一帧的输出，没跑模型时为 `null` |
| `battery_v`、`tof_mm`、`stall` | 电池电压、前向测距、堵转标志 |
| `event` | 这一帧发生的事件，例如 `"stall"`、`"estop"`，平时为 `null` |

**标签对齐**：`steer`、`throttle` 取该帧时间戳时刻生效的指令。人的反应有延迟，训练时可以把标签整体往后错几帧，由训练脚本参数控制，录制端不做处理。

## 模型

部署到板端的模型是两个文件：

```
models/<名字>.rknn            NPU 模型
models/<名字>.json            说明文件
```

### 输入输出约定

| 张量 | 形状 | 说明 |
| --- | --- | --- |
| 输入 `image` | `[1, 96, 160, 3]` uint8，NHWC，RGB | 录制图像缩放到 160×96。归一化（除以 255）写在模型里，板端直接喂原始像素 |
| 输入 `aux` | `[1, 4]` float | `[v / v_max, w / w_max, 上一帧 steer, 上一帧 throttle]`。说明文件里 `aux_enabled=false` 时板端喂全零 |
| 输出 | `[1, 3]` float | `[steer, throttle, blocked_logit]`：前两个经过 tanh，范围 [-1, 1]；第三个是「前方受阻」的 logit，sigmoid 后是概率 |

### 说明文件

```json
{
  "schema": 1,
  "name": "pilot_v1",
  "created": "2026-12-20T11:00:00+08:00",
  "input": {"width": 160, "height": 96, "format": "RGB", "layout": "NHWC"},
  "aux_enabled": true,
  "outputs": ["steer", "throttle", "blocked_logit"],
  "v_max": 0.5,
  "w_max": 3.0,
  "label_shift_frames": 0,
  "train": {"sessions": ["2026-12-20_001"], "frames": 12000, "val_loss": 0.031},
  "quantization": {"dtype": "int8", "calibration_frames": 200}
}
```

板端加载时校验 `schema`、输入尺寸和 `v_max`，不一致就拒绝加载并发 `event`。

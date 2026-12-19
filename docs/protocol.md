# 车辆接口协议 v1

板端守护进程 `foxcar` 对外只提供一套接口：HTTP + WebSocket，默认端口 8080。手机网页、PC 工具（`host/foxcar_client.py`）、DeepSeek 意图层、将来的第二块板都是这套接口的客户端。

约定见 [architecture.md](architecture.md)：`steer`、`throttle` ∈ [-1, 1]，正值分别是左转和前进；速度 m/s，角速度 rad/s，角度正值为左（逆时针）。

本文按 `onboard/src/app/app.cpp` 的实现写成；两者不一致时以代码为准，并请改正本文。

## HTTP

| 方法与路径 | 说明 |
| --- | --- |
| `GET /` | 遥控网页（`web_root` 目录的静态文件，`Cache-Control: no-cache`） |
| `GET /stream.mjpg` | MJPEG 视频流（`multipart/x-mixed-replace; boundary=frame`），可加 `?fps=N` 限速 |
| `GET /snapshot.jpg` | 最新一帧 JPEG |
| `GET /api/status` | `{"ok":true, ...}`，其余字段同 WebSocket 的 `telemetry` |
| `GET /api/info` | 版本、git、`sim`、`car_id`、`uptime_s`、`hal`（硬件描述）、`camera`、`rss_mb`、`data_dir`、`free_mb`（车上存储剩余）、`usb`、`record_to`（见下） |
| `GET /api/config` | `{"ok":true,"config":{"v_max":0.5,...}}`，只列可在线调整的参数 |
| `POST /api/config` | 请求体是部分字段，例如 `{"v_max":0.4}`；成功返回同上。改了不能在线调整的参数返回 400。修改会存进 `runtime_conf`，重启后仍生效 |
| `POST /api/cmd` | 请求体是一条 WebSocket 消息（见下文），返回 `{"ok":true,"reply":<回复或 null>}`。给不方便用 WebSocket 的脚本用 |
| `GET /api/sessions` | `{"ok":true,"sessions":[{"id","storage","frames","bytes","created","duration_s","active"}],"free_mb":N,"usb":{...},"record_to":"usb","record_note":"..."}`，U 盘和车上的会话合在一起按会话名排序 |
| `GET /api/sessions/<id>.tar[?storage=usb\|internal]` | 下载整个会话（tar 流，不压缩） |
| `DELETE /api/sessions/<id>[?storage=usb\|internal]` | `{"ok":true,"deleted":"<id>"}`；不存在返回 404，会话名不合法或正在录制返回 409 |
| `GET /api/model` | `{"ok":true,"loaded":bool,"path":"...","info":{...},"error":"..."}` |
| `POST /api/model/reload` | 重新加载模型文件。自动模式下会先切回手动。成功 200，失败 500 |
| `GET /api/wifi/status`、`GET /api/wifi/scan` | WiFi 状态、扫描结果 |
| `POST /api/wifi/connect` | `{"ssid":"...","psk":"..."}`，保存并切换到该网络 |
| `POST /api/wifi/ap` | `{"on":true}` 开关热点模式 |
| `GET /api/bt/devices` | 已知蓝牙设备 |
| `POST /api/bt/scan` | `{"seconds":8}` 扫描并返回发现的设备 |
| `POST /api/bt/pair` | `{"mac":"AA:BB:..."}` 配对、信任并连接 |
| `POST /api/bt/remove` | `{"mac":"AA:BB:..."}` 删除配对 |

- 错误统一返回 `{"ok":false,"error":"说明"}` 和 4xx/5xx 状态码；成功返回 `{"ok":true,...}`。
- `/api/info` 还有 `wall`（车上的当前时间，带时区偏移）和 `utc_offset_min`（客户端告诉车的时区，没收到过是 null），见 `hello`。
- 录制存储（规则见 [data-format.md](data-format.md)）：`usb` 是 `{"dir":"/mnt/udisk","mounted":true,"writable":true,"fs":"vfat","free_mb":N}`，没插 U 盘时只有 `dir` 和 `"mounted":false`；`record_to` 是下一次录制会存到哪里，`usb` 或 `internal`；插着 U 盘却用不上时 `record_note` 说明原因。会话的 `storage` 是它所在的存储。下载和删除不带 `storage` 时先找 U 盘再找车上，同名会话两边都有时要带上。
- 所有响应带 `Access-Control-Allow-Origin: *`，`OPTIONS` 预检返回 204。
- WiFi 和蓝牙接口由守护进程调用板端脚本实现，见文末「板端脚本」。

**强制门户。** 守护进程同时监听 `portal_port`（默认 80）。请求的 `Host` 不是车自己的地址时（手机连上热点后系统自动发的探测请求），一律 302 跳到 `http://<车的地址>/`，手机就会自动弹出遥控页面。板上没有 iptables，所以不做端口转发，由 foxcar 自己监听 80。

## WebSocket：`/ws`

消息都是 JSON 文本帧，必有字段 `type`。客户端一连上，车就先发一条 `hello`。

### 客户端发给车

```json
{"type":"hello","client":"web","proto":1,"time_ms":1797636600000,"tz_offset_min":480}
{"type":"drive","steer":0.12,"throttle":0.35,"raw":{"lx":-0.12,"ly":0.0,"rx":0.0,"ry":0.0,"lt":0.0,"rt":0.35}}
{"type":"mode","mode":"manual"}
{"type":"estop"}
{"type":"estop_clear"}
{"type":"record","on":true}
{"type":"skill","id":"s-17","name":"drive_for","args":{"distance_m":0.5,"speed":0.3}}
{"type":"skill_cancel","id":"s-17"}
{"type":"ping","t":1234}
```

- `hello`：`client` 是客户端名字，会出现在日志和事件里。手机网页还带上手机的时间和时区，用来校准车上的时钟（会话名里的日期、`meta.json` 里的时间都靠它）：
  - `time_ms`（unix 毫秒）：板子掉电后时钟回到 2021-01-01（实测）。系统时间早于 2025 年、`time_ms` 在 2025–2100 年之间并且晚 1 分钟以上时，车把系统时钟设成它，并写进硬件时钟 `/dev/rtc0`，然后发 `clock` 事件。只往后调，不往回拨：往回拨会让等待中的定时器卡住（板上工具链是 GCC 8，条件变量按墙上时间等待）。已经联网对过时（2025 年以后）就不动。仿真模式不动 PC 的时钟。
  - `tz_offset_min`（东正西负，北京时间是 480）：板子的系统时区是 UTC，车按这个偏移算本地日期和时间，并保存在 `runtime_conf` 同目录的 `utc_offset_min` 文件里，重启后接着用。没收到过就用系统时区（UTC）。
- `drive`：人工驾驶指令。网页摇杆或浏览器手柄按 20Hz 持续发送，松手也要继续发零值。
- `raw` 可选，是原始轴值，原样写进录制数据。约定和车载手柄一致：`lx`、`rx` 向右为正，`ly`、`ry` 向上为正，扳机 `lt`、`rt` ∈ [0, 1]。所以向左打方向时 `lx` 为负、`steer` 为正（`steer = −lx`）。
- `mode`：`manual`、`auto`、`auto_steer`、`agent` 之一，含义见下节。没有模型或没有摄像头时不能进 `auto`、`auto_steer`。
- `estop`：立即急停并锁定，直到收到 `estop_clear`。任何客户端都能触发。
- `skill`：只在 `agent` 模式下执行，见「技能」。

### 车发给客户端

```json
{"type":"hello","car":"foxcar","proto":1,"sim":false,"version":"0.1.0","car_id":"foxcar-1",
 "caps":{"camera":true,"motors":true,"encoders":true,"battery":true,"model":true,"v_max":0.5,"w_max":3.0}}
{"type":"telemetry","t_ns":123456789,"mode":"manual","src":"gamepad","estop":false,"watchdog":false,
 "steer":0.12,"throttle":0.35,"takeover":false,"cmd_v":0.21,"cmd_w":0.30,
 "v":0.21,"w":0.30,"v_l":0.18,"v_r":0.24,"enc_l":1520,"enc_r":1544,"pwm_l":0.31,"pwm_r":0.36,
 "odom":"encoder","pose":{"x":1.20,"y":0.35,"theta":0.52},
 "battery_v":11.8,"battery_low":false,"tof_mm":null,"stall":false,"blocked_gate":false,
 "recording":true,"rec_session":"2026-12-20_001","rec_frames":512,"rec_dropped":0,"rec_storage":"usb",
 "cam_fps":20.0,"stream_age_ms":40,"nn_fps":19.8,"nn_ms":0.9,
 "nn":{"steer":0.10,"throttle":0.30,"blocked":0.02},
 "gamepad":{"connected":true,"name":"Xbox Wireless Controller"},
 "skill":{"id":"s-17","name":"drive_for","state":"running","progress":0.4},
 "clients":2,"cpu":0.43,"mem_free_mb":61,"temp_c":45.2,"sim":false}
{"type":"ack","of":"mode","ok":false,"error":"没有摄像头，不能进入自动驾驶模式"}
{"type":"ack","of":"record","ok":true,"session":"2026-12-20_001","storage":"usb"}
{"type":"event","level":"warn","code":"stall","msg":"两轮堵转，已停车"}
{"type":"skill_result","id":"s-17","name":"drive_for","state":"succeeded",
 "detail":{"traveled_m":0.496,"turned_deg":0.0,"elapsed_s":2.02,"odometry":"encoder"}}
{"type":"pong","t":1234}
{"type":"error","error":"未知消息类型 foo"}
```

- `telemetry` 10Hz。字段为 `null` 表示该传感器不存在或暂无数据，例如没接编码器时 `v`、`w` 为 `null`，`odom` 为 `"estimated"`（按指令估算的里程）。
- `src`：当前生效的指令来源，`gamepad`、`web`、`nn`、`agent`、`none` 之一。
- `blocked_gate`：`auto` 模式下因为模型判断前方受阻而禁止前进（见「仲裁与安全」）。
- `tof_mm`：预留给测距模块，目前没有驱动，恒为 `null`。
- `ack`：`mode` 和 `record` 消息的回复。
- `event` 的 `level`：`info`、`warn`、`error`。`code` 有：`mode`、`estop`、`estop_clear`、`watchdog`、`takeover`、`takeover_end`、`stall`、`stall_cleared`、`battery_low`、`battery_cutoff`、`record_start`、`record_stop`（停止后剩下的帧写完、落盘才发；在这之前遥测的 `recording` 仍是 true，这时再开始录制会被拒绝）、`record_stopped`（空间不足、U 盘被拔出等原因自动停止，error）、`record_storage`（插着 U 盘却用不上，这次存车上，warn）、`record_split`（U 盘上一段满了，接着录下一个会话，info；网页只记日志不弹提示）、`gamepad`、`gamepad_lost`、`supervisor_lost`、`blocked`、`blocked_clear`、`blocked_timeout`、`blocked_untrained`、`camera`、`model`、`clock`（按手机时间校准了车上时钟，info）。
- `error`：消息不是合法 JSON，或 `type` 未知。

## 模式

| 模式 | 转向来自 | 油门来自 |
| --- | --- | --- |
| `manual` | 人 | 人 |
| `auto` | 模型 | 模型 |
| `auto_steer` | 模型 | 人 |
| `agent` | 技能执行器 | 技能执行器 |

急停是独立的锁存状态，不是一种模式：急停期间任何模式都输出零。

## 仲裁与安全

按以下顺序计算最终指令，前一条优先：

1. **急停**：锁存时输出零。
2. **看门狗**：当前生效的来源超过 `watchdog_ms`（300ms）没有新指令（模型推理超时同理）→ 输出零，并发 `watchdog` 事件。
3. **人工接管**：在 `auto`、`auto_steer`、`agent` 模式下，人的输入超过死区（任一轴绝对值 > 0.15；`auto_steer` 下只看转向）立即接管，录制数据标记 `takeover=true`；人松手 1 秒后交还。接管片段用于纠偏训练。
4. **人工来源之间**：手柄优先于网页。多个网页同时打开时，正在操作（输入不为零）的页面有控制权，其他页面持续发来的零值不会打断它；控制者松手 0.5 秒后其他页面才能接手。
5. **安全限制**：检测到堵转（占空比够大但轮速接近零超过 `stall_time_s`）→ 停车并发 `stall` 事件，指令回零后解除；电池电压低于 `battery_low_v` 时限速一半，低于 `battery_cutoff_v` 持续 3 秒停车。（规划中：接测距模块后，前方距离小于停车距离时油门上限为 0。还没实现。）
   `auto` 模式下对模型输出的两条处理（只改指令，录制的 `nn_*` 仍是模型原始输出）：
   - **油门死区**：模型油门绝对值小于 `nn_throttle_deadband`（0.1）时当作 0。模型想停车时油门输出常在 0.04~0.09，经过电机死区补偿会变成缓慢前蹭。`agent` 模式的 `follow_model` 技能同样处理。
   - **受阻禁止前进**（默认关闭）：`auto_blocked_stop` 设成大于 0（例如 0.8）后，模型的受阻概率超过它就禁止前进（只能转向、后退），降到 `auto_blocked_release`（0.5）以下才解除，进入和解除时分别发 `blocked`、`blocked_clear` 事件。人工接管期间重新计时。持续禁止前进超过 `auto_blocked_timeout_s`（5 秒）就切回 `manual` 并发 `blocked_timeout` 事件：误报时不会一直停着，真有障碍时也不会在人走近后突然起步。技能自己检查受阻（阈值固定 0.8），不受这几个参数影响。模型的说明文件写了 `blocked_trained: false`（训练数据缺受阻或不受阻标签，见 [data-format.md](data-format.md)）时，技能和这条规则都不用它的受阻输出；这时打开了这条规则，进入 `auto` 后会发一次 `blocked_untrained`（warn）事件，说明规则没有生效。
6. **限幅与斜坡**：速度不超过 `v_max`、`w_max`，加速度不超过 `accel_max`，减速允许两倍。

另外两条兜底：

- **遥控端全部断开**：在 `auto`、`auto_steer`、`agent` 模式下，如果没有任何 WebSocket 客户端、也没有车载手柄，持续 `supervisor_timeout_s`（1.5 秒）后切回 `manual`，车停下，并发 `supervisor_lost` 事件。设成 0 关闭这条。
- **进程异常退出**：sysfs PWM 的状态在进程死后仍会保留。启动脚本在 foxcar 退出后（包括被 `kill -9`、被 OOM 杀掉）要执行 `foxcar --safe-stop`，把占空比清零、STBY 拉低。

## 手柄映射

板端读 `/dev/input/event*`，按 Linux 输入事件码映射（Xbox 布局）：

| 控件 | 事件码 | 作用 |
| --- | --- | --- |
| 左摇杆 X | `ABS_X` | 转向（向左为正 `steer`） |
| 右扳机 | `ABS_RZ` 或 `ABS_GAS` | 前进油门（模拟量） |
| 左扳机 | `ABS_Z` 或 `ABS_BRAKE` | 后退油门（模拟量） |
| 右摇杆 Y | `ABS_RY`（有 `ABS_GAS` 时可能是 `ABS_RZ`） | 备用油门轴 |
| 方向键左右 | `ABS_HAT0X` | 数字量转向 |
| A | `BTN_SOUTH` | 开始或停止录制 |
| B | `BTN_EAST` | 急停 |
| X | `BTN_NORTH`（Xbox 手柄上 X 与 Y 的事件码因驱动而异） | 切换 `manual` / `auto` |
| Y | `BTN_WEST` | 切换 `manual` / `auto_steer` |
| 菜单键 | `BTN_START` | 清除急停 |

- 设备有 `ABS_GAS`、`ABS_BRAKE` 时，扳机用这两个轴，右摇杆用 `ABS_RX`/`ABS_RY`（没有时用 `ABS_Z`/`ABS_RZ`）。否则扳机用 `ABS_Z`/`ABS_RZ`。
- 轴的取值范围从设备的 `absinfo` 读取并归一化，不假设固定范围。
- 油门：见过扳机的模拟量变化后用「右扳机 − 左扳机」，扳机都松开时用右摇杆 Y 轴；从没见过扳机变化（数字扳机）就一直用右摇杆 Y 轴。
- 所有原始轴值写进录制数据。

## 技能（`agent` 模式）

意图层通过 `skill` 消息调用，板端用编码器闭环执行（没有编码器时按指令估算，`detail.odometry` 为 `"estimated"`），结果通过 `skill_result` 返回。同一时间只执行一个技能，新技能会以 `aborted`、`replaced` 取消旧技能。

| 名称 | 参数 | 说明 |
| --- | --- | --- |
| `stop` | 无 | 停车 |
| `drive_for` | `distance_m`（±5，负值后退）、`speed`（m/s） | 直线行驶指定距离，保持航向 |
| `turn` | `angle_deg`（±720，正值左转）、`w`（rad/s，可选） | 原地转向 |
| `arc` | `distance_m`、`angle_deg`、`speed` | 沿圆弧行驶 |
| `head_to` | `bearing_deg`（±180，正值偏左）、`distance_m`（0–5）、`speed` | 先转到相对方位再直行，配合「图上编号箭头」使用 |
| `follow_model` | `seconds`（0–120）、`max_speed` | 交给驾驶模型自动驾驶一段时间 |

**结果。** `state` 是 `succeeded`、`failed`、`aborted` 之一。`detail` 总是带 `traveled_m`、`turned_deg`、`elapsed_s`、`odometry`；失败或中止时还带 `reason`：

| state | reason | 含义 |
| --- | --- | --- |
| `failed` | `not_agent_mode` | 不在 `agent` 模式，立即返回 |
| `failed` | `estop` | 急停锁定中，立即返回 |
| `failed` | 说明文字 | 参数超范围或技能名未知，立即返回 |
| `failed` | `timeout` | 超时（按距离和速度估算再乘 2） |
| `failed` | `stall` | 堵转 |
| `failed` | `blocked` | 模型判断前方受阻（`blocked` > 0.8；模型的受阻输出没训练过时不检查） |
| `failed` | `no_model` | `follow_model` 但没有模型 |
| `aborted` | `estop` | 执行中急停 |
| `aborted` | `takeover` | 执行中人工接管 |
| `aborted` | `mode_changed` | 执行中模式被切换 |
| `aborted` | `replaced` | 被新技能取消 |
| `aborted` | `cancelled` | 收到 `skill_cancel` |

## 板端脚本

WiFi 和蓝牙操作由守护进程调用两个脚本完成，脚本在 `firmware/overlay/usr/bin/`，安装到 `/usr/bin/`。脚本把结果以一行 JSON 打印到标准输出（守护进程取最后一行），退出码 0 表示成功，超时会被结束。

```
foxcar-wifi status                  → {"ok":true,"mode":"sta","ssid":"Home","ip":"192.168.1.50","rssi":-52}
foxcar-wifi scan                    → {"ok":true,"networks":[{"ssid":"Home","rssi":-52,"secure":true}]}
foxcar-wifi connect <ssid> <psk>    → {"ok":true}
foxcar-wifi ap on|off               → {"ok":true,"ssid":"FoxCar-1A2B","ip":"192.168.4.1"}
foxcar-bt devices                   → {"ok":true,"devices":[{"mac":"..","name":"..","paired":true,"connected":true}]}
foxcar-bt scan <seconds>            → {"ok":true,"devices":[...]}
foxcar-bt pair <mac>                → {"ok":true}
foxcar-bt remove <mac>              → {"ok":true}
```

参数作为独立的 argv 传入，不经过 shell 拼接。仿真模式下守护进程不调用脚本，返回假数据。

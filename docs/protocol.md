# 车辆接口协议 v1

板端守护进程 `foxcar` 对外只提供一套接口：HTTP + WebSocket，默认端口 8080。手机网页、PC 工具、DeepSeek 意图层、将来的第二块板都是这套接口的客户端。

约定见 [architecture.md](architecture.md)：`steer`、`throttle` ∈ [-1, 1]，正值分别是左转和前进；速度 m/s，角速度 rad/s。

## HTTP

| 方法与路径 | 说明 |
| --- | --- |
| `GET /` | 遥控网页（`web/` 目录的静态文件） |
| `GET /stream.mjpg` | MJPEG 视频流（`multipart/x-mixed-replace; boundary=frame`） |
| `GET /snapshot.jpg` | 最新一帧 JPEG |
| `GET /api/status` | 状态 JSON，字段同 WebSocket 的 `telemetry` |
| `GET /api/config` | 可在线调整的参数 |
| `POST /api/config` | 修改参数，请求体是部分字段的 JSON，例如 `{"v_max":0.4}` |
| `GET /api/sessions` | 录制会话列表 |
| `GET /api/sessions/<id>.tar` | 下载整个会话（tar 流，不压缩） |
| `DELETE /api/sessions/<id>` | 删除会话 |
| `GET /api/model` | 当前加载的模型信息 |
| `POST /api/model/reload` | 重新加载模型文件 |
| `GET /api/wifi/status`、`GET /api/wifi/scan` | WiFi 状态、扫描结果 |
| `POST /api/wifi/connect` | `{"ssid":"...","psk":"..."}`，保存并切换到该网络 |
| `POST /api/wifi/ap` | `{"on":true}` 开关热点模式 |
| `GET /api/bt/devices` | 已知蓝牙设备 |
| `POST /api/bt/scan` | `{"seconds":8}` 扫描并返回发现的设备 |
| `POST /api/bt/pair` | `{"mac":"AA:BB:..."}` 配对、信任并连接 |
| `POST /api/bt/remove` | `{"mac":"AA:BB:..."}` 删除配对 |

错误统一返回 `{"ok":false,"error":"说明"}` 和 4xx/5xx 状态码；成功返回 `{"ok":true,...}`。

WiFi 和蓝牙接口由守护进程调用板端脚本实现，见文末「板端脚本」。

## WebSocket：`/ws`

消息都是 JSON 文本帧，必有字段 `type`。

### 客户端发给车

```json
{"type":"hello","client":"web","proto":1}
{"type":"drive","steer":0.12,"throttle":0.35,"raw":{"lx":0.12,"ly":0.0,"rx":0.0,"ry":0.0,"lt":0.0,"rt":0.35}}
{"type":"mode","mode":"manual"}
{"type":"estop"}
{"type":"estop_clear"}
{"type":"record","on":true}
{"type":"skill","id":"s-17","name":"drive_for","args":{"distance_m":0.5,"speed":0.3}}
{"type":"skill_cancel","id":"s-17"}
{"type":"ping","t":1234}
```

- `drive`：人工驾驶指令。网页摇杆或浏览器手柄按 20Hz 持续发送，松手也要继续发零值。`raw` 可选，是原始轴值，会原样写进录制数据。
- `mode`：`manual`、`auto`、`auto_steer`、`agent` 之一，含义见下节。
- `estop`：立即急停并锁定，直到收到 `estop_clear`。任何客户端都能触发。
- `skill`：只在 `agent` 模式下执行，见「技能」。

### 车发给客户端

```json
{"type":"hello","car":"foxcar","proto":1,"sim":false,"version":"0.1.0"}
{"type":"telemetry","t_ns":123456789,"mode":"manual","estop":false,"recording":true,
 "rec_session":"2026-12-20_001","rec_frames":512,"steer":0.12,"throttle":0.35,
 "src":"gamepad","takeover":false,"v":0.21,"w":0.30,"v_l":0.18,"v_r":0.24,
 "cmd_v":0.21,"cmd_w":0.30,"battery_v":11.8,"tof_mm":null,"stall":false,
 "cam_fps":20.0,"nn_fps":19.8,"nn_ms":12.5,"cpu":0.43,"mem_free_mb":61,
 "gamepad":{"connected":true,"name":"Xbox Wireless Controller"},
 "nn":{"steer":0.10,"throttle":0.30,"blocked":0.02},
 "skill":{"id":"s-17","name":"drive_for","state":"running","progress":0.4}}
{"type":"event","level":"warn","code":"stall","msg":"左轮堵转"}
{"type":"skill_result","id":"s-17","state":"succeeded","detail":{}}
{"type":"pong","t":1234}
```

- `telemetry` 10Hz。字段可能为 `null`，表示该传感器不存在或暂无数据。
- `src`：当前生效的指令来源，`gamepad`、`web`、`nn`、`agent`、`none` 之一。
- `event` 的 `level`：`info`、`warn`、`error`。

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
2. **看门狗**：当前生效的来源超过 300ms 没有新指令（模型推理超时同理）→ 输出零，并发 `event`。
3. **人工接管**：在 `auto`、`auto_steer`、`agent` 模式下，人的输入超过死区（任一轴绝对值 > 0.15）立即接管，录制数据标记 `takeover=true`；人松手 1 秒后交还。接管片段用于纠偏训练。
4. **人工来源之间**：手柄优先于网页。
5. **安全限制**：前方测距小于停车距离时，油门上限为 0（只能后退或原地转）；检测到堵转（目标速度不为零但实测速度接近零超过 0.5 秒）→ 停车并发 `stall` 事件；电池电压低于阈值时限速。
6. **限幅与斜坡**：速度不超过 `v_max`、`ω_max`，加速度不超过 `accel_max`。

## 手柄映射

板端读 `/dev/input/event*`，按 Linux 输入事件码映射（Xbox 布局）：

| 控件 | 事件码 | 作用 |
| --- | --- | --- |
| 左摇杆 X | `ABS_X` | 转向 |
| 右扳机 | `ABS_RZ` 或 `ABS_GAS` | 前进油门（模拟量） |
| 左扳机 | `ABS_Z` 或 `ABS_BRAKE` | 后退油门（模拟量） |
| 右摇杆 Y | `ABS_RY` | 备用油门轴（扳机是数字量的手柄用这个） |
| A | `BTN_SOUTH` | 开始或停止录制 |
| B | `BTN_EAST` | 急停 |
| X | `BTN_NORTH`（Xbox 手柄上 X 与 Y 的事件码因驱动而异，按名称适配） | 切换 `manual` / `auto` |
| Y | `BTN_WEST` | 切换 `manual` / `auto_steer` |
| 菜单键 | `BTN_START` | 清除急停 |

扳机和摇杆的取值范围从设备的 `absinfo` 读取并归一化，不假设固定范围。油门 = 右扳机 − 左扳机；如果扳机一直没有模拟量变化，自动改用右摇杆 Y 轴。所有原始轴值写进录制数据。

## 技能（`agent` 模式）

意图层通过 `skill` 消息调用，板端用编码器闭环执行，结果通过 `skill_result` 返回。同一时间只执行一个技能，新技能会取消旧技能。

| 名称 | 参数 | 说明 |
| --- | --- | --- |
| `stop` | 无 | 停车 |
| `drive_for` | `distance_m`（负值后退）、`speed`（m/s） | 直线行驶指定距离 |
| `turn` | `angle_deg`（正值左转）、`w`（rad/s，可选） | 原地转向 |
| `arc` | `distance_m`、`angle_deg`、`speed` | 沿圆弧行驶 |
| `follow_model` | `seconds`、`max_speed` | 交给驾驶模型自动驾驶一段时间 |
| `head_to` | `bearing_deg`、`distance_m`、`speed` | 先转到相对方位再直行，配合「图上编号箭头」使用 |

每个技能都有超时（默认按距离和速度估算再乘 2），超时、急停、堵转、前方受阻都会以 `failed` 或 `aborted` 结束，`detail.reason` 说明原因。

## 板端脚本

WiFi 和蓝牙操作由守护进程调用两个脚本完成，脚本放在 `firmware/overlay/`，安装到 `/usr/bin/`。脚本把结果以一行 JSON 打印到标准输出，退出码 0 表示成功。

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

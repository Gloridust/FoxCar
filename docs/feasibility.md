# FoxCar 可行性评估

评估日期：2026-12-19。标注「已核实」的内容来自文末资料，标注「上板核实」的内容在出厂系统的板子上查过；标注「待测」的内容必须接上硬件实测，不要当成结论。

同一天晚上的上板实测（NPU 和 CPU 基准、数值一致性、硬件 JPEG、引脚占用）见 [evaluation.md](evaluation.md)。实测推翻了本文最初的两处判断，已在原处改正：出厂系统**有** hostapd 和 dnsmasq，网页配网不用改固件；录制目录要放在系统分区，`/userdata` 只有 256MB。

## 结论速览

| 目标 | 可行性 | 一句话 |
| --- | --- | --- |
| 端到端驾驶 + 避障 | 高 | 小型卷积网络做行为克隆，板端 NPU 推理，实测每帧 0.3–0.7 毫秒。纯单目避障不可靠，建议加一个测距传感器兜底 |
| 遥控采集训练数据 | 高 | 手机网页遥控 + 看画面，出厂系统就能用；手柄蓝牙直连小车要自己编译固件。板端同步录制 |
| 自动漫游采集 | 中 | 依赖避障先跑通，之后是「随机漫游 + 堵转自恢复」 |
| 建图 | 板端实时 SLAM 不可行；离线建图可行 | 小车只负责录数据，PC 上用 3060 离线重建 |
| DeepSeek 意图理解操控 | 高 | `deepseek-flash` 已原生支持图像输入和工具调用。它是每秒不到一次的慢速规划器，不是闭环 VLA |

## 1. 硬件约束

**开发板 Luckfox Pico Ultra W（已核实）**

- RV1106G3，Cortex-A7 1.2GHz。单核是 RV1106 的芯片规格，wiki 规格表未写核数。
- 256MB DDR3L，8GB eMMC。
- NPU 1 TOPS，支持 INT4/INT8/INT16。
- 2.4GHz WiFi 6 + 蓝牙 5.2（AIC8800DC）。
- 排针 GPIO 全部是 3.3V 电平，ADC 和麦克风引脚是 1.8V。
- 官方系统是 Buildroot，C 库是 uclibc。CSI 摄像头教程明确只支持 Buildroot，不支持 Ubuntu。
- 摄像头官方适配 SC3336。

**这对软件意味着什么**

- 板端运行时用 C/C++ 交叉编译，链接 RKNN 的 C 运行时。官方固件带 Python3，适合上板初期写测试脚本和原型，控制循环和推理最终放在 C/C++ 里。
- 单核 + 256MB 是最紧的约束。编码、ISP、推理都走硬件，CPU 只做胶水、网络和控制循环。
- 出厂镜像开机会启动 `rkipc` 占用摄像头。官方教程让先执行 `RkLunch-stop.sh`，但这个脚本还会杀掉 udhcpc（上板核实），所以 foxcar 只结束 rkipc 进程本身。
- 出厂镜像把 GPIO1_C0–C7、D0–D3 的引脚复用配给了 RGB 屏（上板核实：`pinmux-pins` 显示归 `ff000000.syscon:rgb`），要用 `luckfox-config` 关掉才能释放给 PWM 和 GPIO；PWM8、PWM9 在设备树里是关闭的，关掉屏幕后再用设备树覆盖打开。
- eMMC 分区：系统分区 6GB（剩 5.5GB），`/userdata` 只有 256MB，`/oem` 512MB。录制数据放系统分区（上板核实）。

**两套硬件怎么用**

两个电机只够一台差速车（两驱 + 万向轮）。我按「一台车 + 一套备件」规划：第二块板和摄像头可以做备件、俯视定位相机，或者以后补两个电机做第二台车。

## 2. 端到端驾驶与避障

**方案**

行为克隆：遥控开车录下「图像 → 转向、油门」，在 3060 上训练一个小卷积网络，量化成 int8 导出 RKNN，板端 NPU 推理直接输出控制量。这条路线在没有 NPU 的树莓派上早已被验证过（Donkeycar 一类项目）。RV1106 的 CPU 和内存比树莓派弱，但推理由 NPU 承担。

回归式网络没有检测模型那种后处理，CPU 负担很小，适合这颗单核芯片。

**模型支持（已核实）**

- Rockchip 官方模型库对 RV1103/RV1106 是「有限支持」，列出可用的只有 mobilenet、yolov5、yolov10、yolo11、yolo26、LPRNet。
- 分割、CLIP、Whisper、Transformer 类模型都不在 RV1106 支持列表里。
- 结论：只用普通卷积结构，不要指望在板端跑 Transformer。

**帧率（上板实测）**

官方没有公布 RV1106 的帧率，所以在板上实测了，详见 [evaluation.md](evaluation.md)：

- 驾驶模型（160x96 输入，权重 135–711KB）：NPU 每帧 0.3–0.7 毫秒，20 帧/秒的预算是 50 毫秒，余量很大。
- 参考：Luckfox 示例的 RetinaFace 25 毫秒、YOLOv5（640x640）82 毫秒。
- CPU 侧：推理预处理 0.6 毫秒；录制用硬件 JPEG 0.84 毫秒，软件 JPEG 要 17 毫秒。

控制循环跑 50Hz，推理和录制跟摄像头走 20 帧/秒。

**避障**

- 行为克隆本身会学到一部分绕障行为，但只在见过的场景里可靠。
- 加一个「前方是否受阻」的二分类输出，数据好采、效果稳定。
- 有编码器就能检测堵转。堵转即撞上，可以自动生成碰撞标签，不用人工标注。
- 单目相机在玻璃、白墙、暗光下会失效。建议加一个 ToF 测距（VL53L1X 一类，十几元）做硬兜底，这一层不经过神经网络。

**局限**

- 泛化能力有限，换一个环境通常要补采数据。
- 电机 620 转/分，65mm 轮径，空载极速约 2.1 m/s，对室内太快。软件里要限速到 0.3–0.5 m/s 左右。

## 3. 遥控采集、自动漫游与建图

**遥控链路**

- 板端托管一个网页：虚拟摇杆 + 视频预览 + 录制开关，控制指令走 WebSocket。
- 板端必须有指令超时看门狗：断连或超过约 300ms 没收到指令就停车。

**官方固件现状（已核实，读自 Luckfox SDK 仓库里 Ultra W 的配置）**

| 项目 | 官方固件 | 影响 |
| --- | --- | --- |
| 内核蓝牙 | 开了基础蓝牙和串口 HCI | 蓝牙芯片能用 |
| 内核 HID | 未开启（`CONFIG_HID` 未设置），也没有 `BT_HIDP`、`UHID` | 蓝牙手柄连上也无法变成输入设备 |
| 内核输入 | 开了 `INPUT_EVDEV` | 手柄驱动加上后可以直接读 `/dev/input/event*` |
| BlueZ | bluetoothd 5.65，没有编译 HID、HOG 输入插件（上板核实） | 手柄配对后无法被接管 |
| 热点 | 有 hostapd 2.6 和 dnsmasq 2.85（带 DHCP），驱动支持客户端 + 热点同时开（上板核实；最初读 SDK 配置时判断错了） | 网页配网不用改固件 |
| 其他 | Python3（带 SSL、aiohttp、periphery）、CA 证书、NTP、curl | 板端可以直接用 Python 做原型；HTTPS 调用 DeepSeek 的条件也具备 |
| C 库 | uclibc | 交叉编译要用 SDK 自带工具链 |

结论：网页配网用出厂系统就能做；蓝牙手柄直连要改内核和 BlueZ 配置、自己编译固件。固件编译环境和配置改动见 [firmware/](../firmware/)。

**手柄直连小车蓝牙（推荐作为主方案）**

可行，需要改两处配置：

- 内核：开启 `HID`、`HID_GENERIC`、`UHID`、`BT_HIDP`、`HID_MICROSOFT`。可选 `HID_NINTENDO`（手柄切 Switch 模式时用）和 `INPUT_JOYDEV`。
- BlueZ：开启 HID 和 HOG 输入插件。

为什么两类都要开：Xbox 协议的蓝牙手柄多数走低功耗蓝牙（BLE HID），需要 `UHID` + HOG 插件；经典蓝牙 HID 手柄需要 `BT_HIDP` + HID 插件。盖世小鸡在各个模式下走哪种，配对后看一眼就知道，两种都开最省事。

板端程序直接读 `/dev/input/event*`，不依赖任何图形库。延迟比经手机中转低，手机也能腾出来只看画面。

待测：手柄在 Xbox 模式下能否配对成功；WiFi 和蓝牙共用 2.4GHz 时，图传和手柄延迟是否互相影响。

备选方案：手柄连手机，网页用浏览器的 Gamepad API 读取，经 WebSocket 发给车。不用改固件，适合固件编好之前先用。部分浏览器要求 HTTPS 才开放 Gamepad API，待测。

**手机网页配网**

可行，出厂系统已经有 hostapd 和 dnsmasq，不用改固件。没有 iptables，所以「连上热点自动弹出页面」靠 dnsmasq 把所有域名解析到车上，再由 foxcar 自己监听 80 端口跳转。流程：

1. 开机尝试连接已保存的 WiFi，约 20 秒没连上就开热点 `FoxCar-xxxx`。
2. 手机连上热点，打开配网页面（可以做成连上热点自动弹出），选择 WiFi、输入密码。
3. 板子保存配置，关闭热点，切回客户端模式入网。
4. 同一个页面还能做蓝牙手柄配对：扫描、点选、配对。

热点模式本身也可以当成「野外模式」：没有路由器时，手机直连小车遥控。

待测：AIC8800DC 驱动的热点模式是否稳定。驱动声明支持 1 个客户端 + 1 个热点同时开（`iw list`，上板核实），实际稳定性没测。

**零改动的过渡方案**

固件编好之前，在 `/data/wpa_supplicant.conf` 里预先写好手机热点的名称和密码，开机自动连手机热点（出厂系统由 `rkwifi_server` 读这个文件，上板核实）。

**数据录制**

- 在板端录制，图像、控制量、编码器读数用同一个时钟打时间戳，避免 WiFi 抖动造成错位。
- 存储粗估：320×192 JPEG、20 帧/秒，每帧 10–20KB，每小时约 1GB。录制放在 6GB 的系统分区（`/opt/foxcar/data`），每次采集后用 WiFi 传回 PC。注意重刷系统分区会清掉录制数据。插着 U 盘时录到 U 盘（要切 USB 主机模式、排针供电，见 [firmware/README.md](../firmware/README.md#u-盘)）。
- 录制协议从一开始就支持「自动驾驶中人工接管」：接管片段单独标记，用来做纠偏训练（DAgger），比单纯多采数据有效。

**自动漫游**

避障模型可用之后，加上「堵转 → 倒车 → 随机转向」的恢复动作即可。漫游时的堵转事件自动成为下一轮训练的碰撞样本。

**建图**

- 板端实时度量 SLAM 不现实：单核 A7、256MB、单目、没有 IMU。
- 可行路线是离线建图：小车录视频和里程计，PC 上跑 COLMAP 或学习型 SLAM 重建轨迹和地图，还可以进一步做 3D 高斯泼溅重建。
- 单目有尺度不确定问题，用轮式里程计或已知尺寸的 AprilTag 标定。
- 板端能做的是轻量拓扑地图：把走过的路存成一串图像特征，实现「示教一次，自动重走」。
- 建议加一个 IMU（MPU6050 或 ICM-42688，几元到十几元），里程计和离线建图都会明显变好。

## 4. DeepSeek 意图理解操控

**API 现状（已核实，官方文档 2026-12-19）**

- 模型名用 `deepseek-flash`（当前版本 V4.1-Flash-1214）。旧名 `deepseek-chat` / `deepseek-reasoner` 已公告停用，不要再用。
- 原生支持图像输入：`image_url` 内容块，支持 base64，每张图最多计 1024 token。
- 支持工具调用和 JSON 输出。兼容 OpenAI SDK，地址 `https://api.deepseek.com`。
- 价格（每百万 token，文档以 $ 标价）：输入 0.15–0.3，输出 0.6–1.2，非高峰时段半价。
- 另有独立的语音识别接口（WAV 或 Ogg Opus，单段不超过 120 秒）和语音合成接口。
- `deepseek-v4-pro` 不支持图像。

**定位要说清楚**

这不是闭环 VLA。真正的 VLA 模型在这块板子上跑不动，云端调用的延迟也做不了实时控制。可行的是分层结构：

- 慢脑（云端，每次调用秒级，延迟待测）：`deepseek-flash` 看一帧图像加一句指令，输出工具调用。
- 快脑（板端，15Hz 以上）：执行技能，例如前进一段、转向、朝目标靠近、跟随、探索、停车。
- 反射层（板端）：测距和堵转急停，任何上层指令都不能越过它。

**让大模型指方向的技巧**

大模型的像素级定位精度未知。更稳的做法是在图像上画几个带编号的候选方向箭头，让模型选编号。

**板端落地注意**

- 板端需要 HTTPS 客户端和 CA 证书。系统时间不对会导致证书校验失败，开机要先做 NTP 对时。
- API key 放在不入库的 `.env` 里。
- 先在 PC 上用 Python 开发意图层，通过和手机网页相同的 WebSocket 接口控制小车，稳定后再移植到板端。驾驶始终在板端。

**成本粗估**

每次调用约 2000 输入 token，每 2 秒一次，高峰时段约 1 美元/小时量级，非高峰减半。

**语音**

板子引出了模拟麦克风引脚和喇叭接口（已核实）。接上后可以做「说话 → 语音识别 → 意图 → 动作 + 语音回复」的完整闭环。

**通往板端小模型的路**

把（图像、指令、大模型给出的动作）记录下来，在 3060 上蒸馏成一个「指令条件」的小策略网络。指令限定为固定的几十条，板端就能离线执行。

## 5. 其他玩法

| 玩法 | 难度 | 说明 |
| --- | --- | --- |
| 示教重走 | 中 | 遥控走一遍路线，小车自己重复 |
| 目标跟随 | 低 | yolov5 检测人或宠物，视觉伺服跟随 |
| 自监督避障 | 中 | 用堵转当碰撞标签，小车越撞越会躲 |
| 大模型当老师 | 中 | 3060 上用大的深度估计模型给自采数据打标，蒸馏出板端可跑的小模型 |
| 俯视相机定位 | 中 | 第二块板固定在高处，识别车顶标记，得到真实位姿，可用于训练和自动打分 |
| 房间 3D 重建 | 中 | 采集视频后在 3060 上做高斯泼溅，得到可漫游的房间模型 |
| 重建场景里训练 | 高 | 在重建出的房间里做仿真训练，再迁移回实车 |
| 巡逻哨兵 | 低 | 定时巡逻，检测到人就推送，让 DeepSeek 写巡逻日记 |
| 双车互动 | 中 | 补两个电机后做跟车、追逐 |
| 两轮自平衡 | 高 | 电机套件本来就是平衡车布局。需要加 IMU，控制频率要 200Hz 以上，单核 Linux 用户态能否稳定做到待测 |
| AprilTag 回充 | 中 | 识别充电座标记自动对接 |

## 6. 第一阶段必须先测的事

1. 规划的 PWM 和 GPIO 引脚是否都可用：引脚复用被 RGB 屏占着，要先关屏；PWM8/9 要在设备树里打开（上板核实）。关屏后还要实测一次。
2. W 版的 WiFi/蓝牙模块占用了哪些排针引脚。
3. ~~小网络在 NPU 上的实际帧率~~：每帧 0.3–0.7 毫秒（上板实测）。相机 + 推理 + 推流同时运行时的 CPU 和内存余量还要接上摄像头测。
4. 编码器计数的 CPU 占用。边沿频率在 kHz 级，用户态轮询大概率吃不消，备选是内核态计数或十元级单片机经串口代管电机。
5. 电机堵转电流是否超过 TB6612 每路 1.2A 的持续电流。
6. 5V 排针能否直接给板子供电。
7. 自编固件后，盖世小鸡手柄在 Xbox 模式下能否蓝牙配对，WiFi 和蓝牙同时工作时的延迟。
8. AIC8800DC 的热点模式是否稳定（hostapd、dnsmasq 已确认在系统里）。
9. `deepseek-flash` 带图调用的实际延迟。

## 资料来源

- [Luckfox Pico Ultra 概览](https://wiki.luckfox.com/Luckfox-Pico-Ultra/)
- [Luckfox Pico Ultra PWM 与引脚图](https://wiki.luckfox.com/Luckfox-Pico-Ultra/PWM/)
- [Luckfox Pico Ultra WiFi/蓝牙](https://wiki.luckfox.com/Luckfox-Pico-Ultra/WiFi-BT/)
- [Luckfox Pico Ultra CSI 摄像头](https://wiki.luckfox.com/Luckfox-Pico-Ultra/CSI-Camera)
- [Luckfox Pico Ultra 音频](https://wiki.luckfox.com/Luckfox-Pico-Ultra/Audio)
- [Luckfox RKMPI 示例](https://wiki.luckfox.com/Luckfox-Pico-Pi/MPI/)
- [Luckfox Pico Pi CSI 摄像头（rkipc 与 RkLunch-stop.sh）](https://wiki.luckfox.com/Luckfox-Pico-Pi/CSI-Camera/)
- [Luckfox SDK：Ultra 板级配置](https://github.com/LuckfoxTECH/luckfox-pico/blob/main/project/cfg/BoardConfig_IPC/BoardConfig-EMMC-Buildroot-RV1106_Luckfox_Pico_Ultra-IPC.mk)
- [Luckfox SDK：内核配置](https://github.com/LuckfoxTECH/luckfox-pico/blob/main/sysdrv/source/kernel/arch/arm/configs/luckfox_rv1106_linux_defconfig)
- [Luckfox SDK：蓝牙内核配置片段](https://github.com/LuckfoxTECH/luckfox-pico/blob/main/sysdrv/source/kernel/arch/arm/configs/rv1106-bt.config)
- [Luckfox SDK：W 版 Buildroot 配置](https://github.com/LuckfoxTECH/luckfox-pico/blob/main/sysdrv/tools/board/buildroot/luckfox_pico_w_defconfig)
- [airockchip/rknn_model_zoo](https://github.com/airockchip/rknn_model_zoo)
- [DeepSeek 模型与价格](https://api-docs.deepseek.com/quick_start/pricing)
- [DeepSeek 视觉指南](https://api-docs.deepseek.com/guides/vision/)
- [DeepSeek 工具调用](https://api-docs.deepseek.com/guides/tool_calls/)
- [DeepSeek 语音识别](https://api-docs.deepseek.com/guides/asr/)
- [DeepSeek 更新日志](https://api-docs.deepseek.com/updates/)

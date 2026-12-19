# 算力评估与上板验证

日期：2026-12-19。板子是 Luckfox Pico Ultra W，出厂镜像 `Luckfox_Pico_Ultra_W_EMMC_250607`（内核 5.10.160），RKNN 运行时 librknnmrt 1.6.0，NPU 驱动 0.9.2。

测试时板子只插了 USB 线，没接摄像头、电机、编码器和电池，电机输出全程关闭（`motor_driver=none`）。下文的数字都是实测；估算会写明「估算」。

## 结论

- **算力够用，余量很大。** 训练好的驾驶模型在 NPU 上每帧 0.29 毫秒（tiny）到 1.55 毫秒（medium），20 帧/秒的时间预算是 50 毫秒。模型可以放心做大，不必为速度牺牲精度。
- **模型链路已打通。** 仿真数据 → 训练 → ONNX → RKNN int8 → 板端推理，在一份干净的仓库副本里从头跑通过。推荐的 `pilot_small` 板端输出和 PC 上 ONNX 平均误差 0.0024（相关系数 0.9996），带 aux 输入的模型也一致。
- **上板才发现的 bug 已修复。** 带 aux 输入的模型，板端写 aux 时没设直通（`pass_through`），NPU 根本读不到 aux，输出和 aux 无关（测试帧油门 0.90，应为 0.58）。只喂全零 aux 的检查发现不了，改用真实和随机的 aux 后发现。
- **CPU 不是瓶颈。** 推理预处理 0.6 毫秒，录制用硬件 JPEG 0.84 毫秒。软件 JPEG 要 17 毫秒，所以录制必须走硬件编码，代码里已经这样做了。
- **内存宽裕。** 守护进程常驻 4.1MB，系统可用 143MB。
- **还没上板验证的：** 摄像头的 ISP/VI 链路、电机和编码器、蓝牙手柄。前两项要接上硬件。蓝牙手柄需要的内核模块和 BlueZ 已经编好，编模块用的参考内核和板上内核逐个符号一致。在板上临时验证过（推到内存盘手动加载，没有安装）：13 个模块全部加载成功、`/dev/uhid` 出现、内核日志无错误；新编的 bluetoothd 加载了手柄需要的 input、hog 插件。正式安装会改开机行为，留到你在场时做；手柄配对还没试。
- **接电机前要先关 RGB 屏。** 电机和编码器要用的 GPIO1_C0–D3 的引脚复用被出厂设备树里的 RGB 屏驱动占着，PWM8/9 也是关闭的。
- **没有测距模块，车学不会在障碍物前停车。** 真车录制里 `tof_mm` 是空的，受阻标签只能来自堵转前的几帧，全是「受阻」，没有「不受阻」，受阻输出等于没训练。训练脚本现在会发现这种情况：不训练受阻头，在说明文件里写 `blocked_trained: false`；板端加载这样的模型会提示，技能和受阻禁止前进都不用它的受阻输出。要避障停车，得装测距模块（清单里是「建议」，还没写驱动）。
- **仿真闭环（Python 仿真 `sim.evaluate`，不是实车，也不是 C++ 守护进程）：** 模型油门死区消除了停车时的缓慢前蹭（单元测试验证），仿真里循迹没变差。受阻禁止前进（0.8 / 0.5 / 5 秒）在障碍物一直不走时，8–9/10 次停车并交还用户；代价是 192 米空路里误报退出 1–2 次。样本少（每组 12 个方块），碰撞次数的差别在噪声范围内。所以它默认关闭，详见 [train/README.md](../train/README.md)。

## NPU

`foxcar-bench rknn <模型>`：零拷贝接口，预热 3 次后跑 100 次（训练好的模型跑 200 次）。NPU 时钟 420 MHz（`/proc/rknpu/freq`）。

| 模型 | 说明 | 输入 | 权重 | 均值 | p95 | 初始化 |
| --- | --- | --- | --- | --- | --- | --- |
| pilot_tiny | 仿真数据训练，tiny | 160x96 | 135 KB | 0.29 ms | 0.30 ms | 1.4 ms |
| pilot_tiny_aux | 同上，带 aux | 160x96 + 4 | 136 KB | 0.31 ms | 0.31 ms | 1.4 ms |
| pilot_small | 同上，small（推荐） | 160x96 | 710 KB | 0.62 ms | 0.63 ms | 3.1 ms |
| pilot_small_aux | 同上，small 带 aux | 160x96 + 4 | 711 KB | 0.67 ms | 0.68 ms | 3.2 ms |
| pilot_medium | 同上，medium | 160x96 | 1373 KB | 1.55 ms | 1.70 ms | 5.4 ms |
| chk_tiny | 训练流程用仿真数据训出的检查模型 | 160x96 | 135 KB | 0.33 ms | 0.33 ms | 1.3 ms |
| smoke_tiny | 随机权重，tiny 结构 | 160x96 | 135 KB | 0.31 ms | 0.32 ms | 1.5 ms |
| smoke_small_gap | 随机权重，small 结构 | 160x96 | 473 KB | 0.60 ms | 0.61 ms | 2.4 ms |
| smoke_small_aux_spatial | 随机权重，带 4 维 aux 输入 | 160x96 + 4 | 711 KB | 0.67 ms | 0.68 ms | 3.2 ms |
| RetinaFace | Luckfox 示例，人脸检测 | 640x640 | 447 KB | 25.1 ms | 25.4 ms | 13.6 ms |
| YOLOv5 | Luckfox 示例，目标检测 | 640x640 | 7.1 MB | 82.4 ms | 83.4 ms | 35.5 ms |

YOLOv5 约 12 帧/秒，所以「目标跟随」这类玩法可行，但要和驾驶模型错开帧。

## CPU

`foxcar-bench cpu`。板子是单核 Cortex-A7 1.2GHz，右列是开发用笔记本（i5-1135G7）的数字，用来对比量级。

| 项目 | 板子 | 笔记本 |
| --- | --- | --- |
| 推理预处理：NV12 320x192 → RGB 160x96 | 0.62 ms | 0.05 ms |
| 软件 JPEG，320x192，质量 85 | 16.8 ms | 1.3 ms |
| 软件 JPEG，512x288，质量 60 | 31.4 ms | 2.7 ms |
| 硬件 JPEG（VENC），320x192，质量 85 | 0.84 ms | — |
| 一条遥测消息的 JSON 序列化 | 0.06 ms | 0.003 ms |
| 控制器计算一次 | 0.002 ms | 0.0001 ms |
| memcpy 带宽 | 692 MB/s | 25 GB/s |
| fp32 点积 | 496 MFLOPS | 2115 MFLOPS |

**满负荷估算。** 自动驾驶且录制时，每帧在 CPU 上的固定开销约 2 毫秒：预处理、拷贝进编码器、写文件。20 帧/秒合计约 4%。网页视频流由硬件编码器直接出 JPEG，CPU 只负责转发。WiFi 驱动和网络协议栈的开销没有测，估计总占用在 15–30%。接上摄像头后要实测一次。

## 数值一致性

`onboard/tests/npu_parity.py`：60 帧仿真验证集图像，最早用 chk_tiny 模型做的完整三路对比。

| 对比 | 转向 | 油门 | 受阻概率 | 受阻判断一致 |
| --- | --- | --- | --- | --- |
| 板端 int8 vs PC 上 ONNX fp32（同一输入） | MAE 0.0021，r=0.9995 | MAE 0.0028 | MAE 0.0012 | 100% |
| 部署预处理 vs 训练预处理（都用 ONNX） | MAE 0.0003 | MAE 0.0010 | MAE 0.0003 | 100% |
| 总误差：板端 vs 训练口径 | MAE 0.0021 | MAE 0.0032 | MAE 0.0014 | 100% |

模型输出本身的标准差：转向 0.075、油门 0.148。误差约为输出波动的 3%，对控制没有影响。

训练好的候选模型（板端 int8 vs ONNX fp32，同一输入，60 帧）：

| 模型 | aux | 转向 MAE | 油门 MAE | 受阻 MAE | 受阻判断一致 |
| --- | --- | --- | --- | --- | --- |
| pilot_small | — | 0.0024 | 0.0035 | 0.0017 | 100% |
| pilot_medium | — | 0.0018 | 0.0025 | 0.0015 | 100% |
| pilot_small_aux | 会话里真实的 aux | 0.0025 | 0.0051 | 0.0015 | 100% |
| pilot_small_aux | 随机 aux | 0.0035 | 0.0038 | 0.0015 | 100% |
| pilot_tiny_aux | 会话里真实的 aux | 0.0024 | 0.0045 | 0.0013 | 100% |

带 aux 的模型还和 RKNN 工具链的模拟器比过（8 帧测试向量）：pilot_small_aux 转向差 0.0010、油门差 0.0029。修复前同样的比较差 0.11 和 0.23。
aux 输入的量化范围来自校准数据，只有 -0.61 到 0.99，真车上急转弯、倒车会截断，详见 [compute-nn.md](compute-nn.md)。

## 硬件 JPEG 色彩

`foxcar-bench venc` 编码一张彩条图，拉回 PC 解码后和原图比较：

- 全范围：黑 1、白 255。
- U/V 顺序正确：红条解出来 (254,0,2)，蓝条 (0,0,254)。
- 平均误差 2.35/255，软件编码是 2.07/255。

所以录制的 JPEG 和板端推理看到的像素是同一套色彩约定，训练和部署一致。

## 守护进程

配置 `motor_driver=none`，不接摄像头：

- 常驻内存 4.1MB，5 个线程，空闲 CPU 约 0.4%。
- 通过 USB（adb 端口转发）的 WebSocket 往返延迟：中位 7.5 毫秒，p95 50 毫秒。WiFi 下没测。
- 网页驾驶指令能算出 PWM 占空比，但不会输出到引脚。看门狗按时触发。
- 没有摄像头时先检测传感器，不进 rkaiq，否则进程会被厂商库直接搞崩。之后拒绝进入自动模式。

## 引脚与外设

`foxcar-bench gpioinfo` 只读查询 GPIO 层面的占用；引脚复用要临时挂载 debugfs 看 `pinctrl/*/pinmux-pins`（查完已卸载）。

- GPIO 层面：电机方向、STBY、编码器用的 GPIO1_C0–C3、GPIO1_C6、GPIO1_D0–D3 都没被申请。SPI0 没启用。
- 引脚复用层面：GPIO1_C0–C7、GPIO1_D0–D3（引脚 48–59）全部被 RGB 屏驱动 `ff000000.syscon:rgb` 占着，功能是 `lcd`。GPIO 单独申请还能用，但 PWM 打不开，屏幕驱动重新上电时还会把引脚切回去。所以**先用 `luckfox-config` 关闭 RGB 屏，重启生效**，再打开 PWM。
- PWM8 和 PWM9（GPIO1_C4/C5）在出厂设备树里是关闭的，现在只有 pwmchip1。关掉 RGB 屏后用设备树覆盖打开，详见 [firmware/](../firmware/)。
- ADC 通道 0（GPIO4_C0）空载就读满量程 1023，板上有上拉，接分压会偏高。通道 1（GPIO4_C1）空载在 256 左右跳动，属于悬空。电池分压改接通道 1，程序默认也读通道 1。
- 悬空的 ADC 读数会在 4–7V 之间乱跳。程序要求连续 2 秒读数合理（3S 电池 8.4–13.2V）才认为接了电池，不会误报低电压。

## 出厂系统里有什么

| 项目 | 情况 | 影响 |
| --- | --- | --- |
| 热点 | hostapd 2.6、dnsmasq 2.85（带 DHCP）、iw 显示支持 AP，可以 1 个客户端 + 1 个热点同时开 | 网页配网不用改固件 |
| 防火墙 | 没有 iptables | 强制门户由 foxcar 自己监听 80 端口 |
| 蓝牙 | bluetoothd 5.65，但没编译 input/HOG 插件；内核没有 HID、UHID | 蓝牙手柄直连必须重编固件 |
| Python | 3.11.6，带 periphery、aiohttp | 上板写测试脚本方便 |
| 摄像头程序 | RkLunch.sh 会启动 rkipc；RkLunch-stop.sh 还会杀掉 udhcpc | foxcar 只结束 rkipc 进程，不调用 RkLunch-stop.sh |
| 负载 | 空闲时 load average 约 10，来自内核线程的不可中断睡眠，不占 CPU | 看 CPU 占用要看 /proc/stat，不要看 load |

## 验证矩阵

| 模块 | 板上实测 | 只在 PC 上测过 | 还没测 |
| --- | --- | --- | --- |
| RKNN 推理 | 6 个候选模型的基准、数值一致性（含 aux 输入，和工具链模拟器对比） | | 接摄像头、推流时的延迟抖动 |
| 训练流程 | 干净副本训出的模型能在板上加载运行；说明文件 `blocked_trained=false` 时板端不用受阻输出 | 干净副本里：仿真生成 → 训练 → ONNX → RKNN；仿真闭环评估；受阻标签缺一类时不训练受阻头（两类都有、只有一类、没有，三种数据） | GPU（CUDA/AMP）训练、真实数据 |
| 硬件 JPEG | 速度、色彩 | | |
| HTTP、WebSocket | 接口、延迟（USB） | MJPEG、强制门户（仿真端到端） | WiFi 下的带宽和延迟 |
| 控制器：仲裁、看门狗、急停、接管、堵转、电池保护、模型油门死区、受阻禁止前进 | 网页驾驶算出占空比，看门狗 | 190 项单元测试、56 项端到端测试；规则在 Python 仿真里闭环评估过 | 接真电机 |
| 电池检测 | 悬空和上拉两种情况的判定 | | 接分压后的读数和校准 |
| 摄像头（ISP、VI、视频流） | 没接摄像头时的检测和降级 | 仿真摄像头 | 接 SC3336 后的全部链路 |
| TB6612 电机、编码器 | GPIO 层面空闲；引脚复用被 RGB 屏占着 | 仿真车 | 关 RGB 屏、开 PWM8/9 后接实物 |
| `--safe-stop` | | | 接实物后测 |
| 录制与下载 | | 仿真录制；手动、auto 接管、auto_steer 三种会话由训练加载器逐帧核对标签 | 实车录制 |
| 手机网页 | | 浏览器连真守护进程（仿真）：驾驶、模式、录制、急停、设置 | 真手机 |
| 车载手柄（evdev） | | 映射逻辑的单元测试（USB、蓝牙、数字扳机三类手柄） | 装模块和新 bluetoothd 后配对盖世小鸡 |
| 固件（内核模块、BlueZ、开机脚本、安装脚本） | `install-stock.sh --check`：36703 个内核符号、内存段大小与参考内核一致；13 个模块手动加载、卸载正常，`/dev/uhid` 出现；新 bluetoothd 加载 input、hog 插件 | 73 项板端脚本测试、14 项安装脚本测试（假 adb）；预演模式核对过安装位置和示例配置的路径一致 | `--apply`、开机自动加载、热点配网 |
| DeepSeek 意图层 | | 178 项离线测试，其中一项连真守护进程（仿真），每种动作工具各执行一次，距离、角度和单位一致 | 真 API、真车 |
| 车身 | | 干涉和视场检查 | 打印试装 |

## 接上硬件后要先测的事

1. 接 SC3336：VI 通道 1 能否直接输出 352x198，视频流延迟，满负荷时的 CPU 占用和温度。
2. 用 `luckfox-config` 关 RGB 屏并重启，再打开 PWM8/9，接电机：转向和方向是否正确、死区多大、编码器方向和每转计数。先架空轮子测。
3. 电池分压接 ADC 通道 1，用万用表校准 `battery_divider`。
4. `firmware/install-stock.sh --apply` 装好模块和新 bluetoothd 后：盖世小鸡在 Xbox 模式下能否配对，WiFi 视频流和手柄同时工作时的延迟。
5. WiFi 下视频流的实际帧率。
6. 自动驾驶先只开油门死区（默认已开）。`auto_blocked_stop`（受阻禁止前进）默认关闭：没有测距时受阻输出训练不出来（见结论）。装了测距、用带测距的录制训练的模型，再在设置里打开 0.8。

安装（`--apply`）、关 RGB 屏、重启以后开机会发生这些（安装前先在 `onboard/` 执行 `make dist`）：

- S35 加载 13 个模块，新 bluetoothd 启动。
- S98 配网：没保存过 WiFi，或 30 秒连不上，就开热点 `FoxCar-XXXX`（192.168.4.1，密码在 `/userdata/foxcar/ap.conf`）。想保留厂商的 WiFi 行为，在 `/etc/default/foxcar` 写 `FOXCAR_NET=0`。
- S99 启动守护进程，配置 `/etc/foxcar.conf` 由示例生成，其中 `motor_driver=tb6612`。PWM8/9 出现后电机输出就是通的：没有指令时占空比为零，但第一次接电机请架空轮子。
- 没有装模型（`model_path` 指向 `/userdata/foxcar/models/pilot.rknn`，模型只在 `.work/` 里），所以只能手动开，自动模式不可用。仿真训练的模型不适合真车，要先录真车数据训练。
- 录制数据在系统分区 `/opt/foxcar/data`，重新刷机会清空，刷机前先下载。

## 怎么复现

```bash
cd onboard && make host test target
```

```bash
python3 onboard/tests/e2e_sim.py
```

```bash
adb push onboard/build/target/foxcar-bench.stripped /userdata/foxcar/bin/foxcar-bench
```

```bash
adb shell 'LD_LIBRARY_PATH=/oem/usr/lib /userdata/foxcar/bin/foxcar-bench cpu'
```

`npu_parity.py` 的用法见文件开头的说明，需要装了 onnxruntime 的 Python 环境。

智能体的测试（需要 `pytest`、`pytest-asyncio`；连真守护进程的那一项要先 `make host`）：

```bash
cd agent && python -m pytest
```

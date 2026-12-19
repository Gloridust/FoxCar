# 算力评估与上板验证

日期：2026-12-19。板子是 Luckfox Pico Ultra W，出厂镜像 `Luckfox_Pico_Ultra_W_EMMC_250607`（内核 5.10.160），RKNN 运行时 librknnmrt 1.6.0，NPU 驱动 0.9.2。

测试时板子只插了 USB 线，没接摄像头、电机、编码器和电池，电机输出全程关闭（`motor_driver=none`）。下文的数字都是实测；估算会写明「估算」。

## 结论

- **算力够用，余量很大。** 驾驶模型在 NPU 上每帧 0.3–0.7 毫秒，20 帧/秒的时间预算是 50 毫秒。模型可以放心做大，不必为速度牺牲精度。
- **模型链路已打通。** 训练 → ONNX → RKNN int8 → 板端推理，板端输出和 PC 上 ONNX 的相关系数 0.9995，平均误差约 0.002。
- **CPU 不是瓶颈。** 推理预处理 0.6 毫秒，录制用硬件 JPEG 0.84 毫秒。软件 JPEG 要 17 毫秒，所以录制必须走硬件编码，代码里已经这样做了。
- **内存宽裕。** 守护进程常驻 4.1MB，系统可用 143MB。
- **还没上板验证的：** 摄像头的 ISP/VI 链路、电机和编码器、蓝牙手柄。前两项要接上硬件，蓝牙手柄要重编固件。
- **接电机前要先关 RGB 屏。** 电机和编码器要用的 GPIO1_C0–D3 的引脚复用被出厂设备树里的 RGB 屏驱动占着，PWM8/9 也是关闭的。

## NPU

`foxcar-bench rknn <模型>`：零拷贝接口，预热 3 次后跑 100 次。

| 模型 | 说明 | 输入 | 权重 | 均值 | p95 | 初始化 |
| --- | --- | --- | --- | --- | --- | --- |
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

`onboard/tests/npu_parity.py`：60 帧仿真验证集图像，chk_tiny 模型。

| 对比 | 转向 | 油门 | 受阻概率 | 受阻判断一致 |
| --- | --- | --- | --- | --- |
| 板端 int8 vs PC 上 ONNX fp32（同一输入） | MAE 0.0021，r=0.9995 | MAE 0.0028 | MAE 0.0012 | 100% |
| 部署预处理 vs 训练预处理（都用 ONNX） | MAE 0.0003 | MAE 0.0010 | MAE 0.0003 | 100% |
| 总误差：板端 vs 训练口径 | MAE 0.0021 | MAE 0.0032 | MAE 0.0014 | 100% |

模型输出本身的标准差：转向 0.075、油门 0.148。误差约为输出波动的 3%，对控制没有影响。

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
| RKNN 推理 | 基准、数值一致性 | | |
| 硬件 JPEG | 速度、色彩 | | |
| HTTP、WebSocket | 接口、延迟（USB） | MJPEG、强制门户（仿真端到端） | WiFi 下的带宽和延迟 |
| 控制器：仲裁、看门狗、急停、接管、堵转、电池保护 | 网页驾驶算出占空比，看门狗 | 141 项单元测试、49 项端到端测试 | 接真电机 |
| 电池检测 | 悬空和上拉两种情况的判定 | | 接分压后的读数和校准 |
| 摄像头（ISP、VI、视频流） | 没接摄像头时的检测和降级 | 仿真摄像头 | 接 SC3336 后的全部链路 |
| TB6612 电机、编码器 | GPIO 层面空闲；引脚复用被 RGB 屏占着 | 仿真车 | 关 RGB 屏、开 PWM8/9 后接实物 |
| `--safe-stop` | | | 接实物后测 |
| 录制与下载 | | 仿真录制；训练代码能读 | 实车录制 |
| 手机网页 | | 浏览器连真守护进程（仿真）：驾驶、模式、录制、急停、设置 | 真手机 |
| 车载手柄（evdev） | | | 要重编固件 |
| DeepSeek 意图层 | | 177 项离线测试，连真守护进程（仿真）跑过任务 | 真 API |
| 车身 | | 干涉和视场检查 | 打印试装 |

## 接上硬件后要先测的事

1. 接 SC3336：VI 通道 1 能否直接输出 352x198，视频流延迟，满负荷时的 CPU 占用和温度。
2. 用 `luckfox-config` 关 RGB 屏并重启，再打开 PWM8/9，接电机：转向和方向是否正确、死区多大、编码器方向和每转计数。先架空轮子测。
3. 电池分压接 ADC 通道 1，用万用表校准 `battery_divider`。
4. 重编固件后：盖世小鸡在 Xbox 模式下能否配对，WiFi 视频流和手柄同时工作时的延迟。
5. WiFi 下视频流的实际帧率。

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

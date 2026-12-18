# 板端运行时

运行在 Luckfox Pico Ultra W 上的 C/C++ 程序，在 PC 上交叉编译。驾驶相关的一切都在这里，不依赖 PC。

## 计划的模块

- 相机：经 ISP 取图，硬件编码推流
- 推理：加载 RKNN 模型，NPU 推理
- 电机：PWM 与方向控制，编码器计数，速度闭环
- 安全：指令超时看门狗，堵转检测，测距急停，低电压保护
- 服务：HTTP 托管遥控页面，WebSocket 收发控制与状态
- 录制：图像、控制量、编码器同步落盘

## 约束

- 系统是 Buildroot，用 Luckfox SDK 自带的交叉编译工具链
- 单核 CPU、256MB 内存。编码和推理走硬件，CPU 上不做图像处理
- 跑自己的程序前先执行 `RkLunch-stop.sh`，停掉默认占用摄像头的 `rkipc`
- 相机到 NPU 的流程以 Luckfox 官方 RKMPI 示例为起点

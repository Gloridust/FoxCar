# FoxCar

用低成本硬件做一台无人驾驶小车的探索项目。训练在本地 PC（RTX 3060 12G）上做，驾驶完全在开发板上跑。

## 硬件

- 主控：Luckfox Pico Ultra W（RV1106G3，256MB 内存，1 TOPS NPU，WiFi 6 + 蓝牙）
- 摄像头：SC3336 300 万像素
- 驱动：TB6612FNG
- 电机：JGA25-370 霍尔编码减速电机 12V 620 转/分，2WD 套件（带支架、65mm 轮子、底板）
- 电源：3S 3500mAh 电池 + UBEC 5V 5A
- 车身：3D 打印

## 目标

1. 端到端自动驾驶和避障
2. 遥控采集训练数据，自动漫游，离线建图
3. 接入 DeepSeek API 做意图理解和操控

## 文档

- [可行性评估](docs/feasibility.md)：三个目标能不能做、怎么做、风险在哪
- [硬件清单、供电与接线](docs/hardware.md)
- [路线图](docs/roadmap.md)

## 目录

目录按「代码在哪里运行」划分。

| 目录 | 运行位置 | 内容 |
| --- | --- | --- |
| `docs/` | | 评估、硬件、路线图 |
| `hardware/3d-print/` | | 车身模型：`cad/` 源文件，`stl/` 导出件，`ref/` 电机套件图纸 |
| `hardware/wiring/` | | 接线图和照片 |
| `firmware/` | PC 上编译 | 基于 Luckfox SDK 的内核与 Buildroot 配置改动 |
| `onboard/` | 开发板 | C/C++ 运行时：相机、推理、电机、网络服务 |
| `web/` | 手机浏览器 | 遥控页面，由开发板托管 |
| `host/` | PC | 手柄遥控、数据同步与回放、离线建图 |
| `train/` | PC（3060） | 训练、ONNX 导出、RKNN 转换 |
| `agent/` | PC，之后移植到开发板 | DeepSeek 意图层 |
| `models/` | | 导出的模型，权重文件不入库 |
| `data/` | | 采集的数据集，不入库 |
| `scripts/` | PC | 烧录、联网、部署脚本 |

## 当前状态

项目刚初始化，只有文档和目录骨架。下一步是[路线图](docs/roadmap.md)的阶段 0：上板与摸底。

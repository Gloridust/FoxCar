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
- [算力评估与上板验证](docs/evaluation.md)：板上实测的 NPU、CPU、数值一致性，以及哪些模块验证过
- [系统架构](docs/architecture.md)：各部分怎么配合，为什么板载程序用 C++、两块板怎么用
- [车辆接口协议](docs/protocol.md)：HTTP + WebSocket，网页、PC 工具、意图层都走这一套
- [数据与模型格式](docs/data-format.md)：录制会话、训练标签、模型输入输出
- [硬件清单、供电与接线](docs/hardware.md)
- [路线图](docs/roadmap.md)

## 目录

目录按「代码在哪里运行」划分。

| 目录 | 运行位置 | 内容 |
| --- | --- | --- |
| `docs/` | | 评估、架构、协议、数据格式、硬件、路线图 |
| `hardware/3d-print/` | | 车身模型：`cad/` OpenSCAD 源文件，`stl/` 打印件，`preview/` 预览图 |
| `hardware/wiring/` | | 接线图和照片 |
| `firmware/` | PC 上编译 | 基于 Luckfox SDK 的内核与 Buildroot 配置改动 |
| `onboard/` | 开发板 | C++ 守护进程 `foxcar`：控制、相机、推理、录制、网络服务；也能在 PC 上以仿真模式运行 |
| `web/` | 手机浏览器 | 遥控页面，由开发板托管 |
| `host/` | PC | 协议客户端 `foxcar_client.py`（状态、指令、下载会话） |
| `sim/` | PC | 简易仿真器：生成和车上格式一样的训练数据，闭环评估模型 |
| `train/` | PC（3060） | 训练、ONNX 导出、RKNN 转换 |
| `agent/` | PC，之后移植到开发板 | DeepSeek 意图层 |
| `models/` | | 导出的模型，权重文件不入库 |
| `data/` | | 采集的数据集，不入库 |
| `scripts/` | PC | 烧录、联网、部署脚本 |

## 当前状态

2026-12-19：各端代码的第一版已经完成，能在 PC 上用仿真车跑通全流程：遥控、录制、用仿真数据训练、转成板端模型、自动驾驶。板上验证了模型推理（数值与 PC 一致）、硬件 JPEG、网络服务，以及蓝牙手柄需要的内核模块和 BlueZ（临时加载，没有安装）。还没接摄像头、电机，车身也还没打印。哪些验证过、哪些没有，见 [evaluation.md](docs/evaluation.md) 的验证矩阵。

## 快速开始

在 PC 上不接硬件跑起来（需要 g++ 和 make）：

```bash
cd onboard && make host test
```

```bash
./build/host/foxcar --sim
```

然后浏览器打开 <http://localhost:8080>，就能用仿真车遥控、录制、切自动驾驶。端到端测试（用装了 numpy、Pillow 的 Python 运行时，还会检查录制的会话能被训练代码正确读出标签）：

```bash
python3 onboard/tests/e2e_sim.py
```

交叉编译板端程序（需要 x86_64 Linux）：

```bash
scripts/fetch_deps.sh
```

```bash
cd onboard && make target
```

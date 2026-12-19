# DeepSeek 意图层

把一句话（或一段语音）变成小车的一串技能调用。先在 PC 上用 Python 运行，通过和遥控网页相同的 HTTP + WebSocket 接口（[protocol.md](../docs/protocol.md)）控制小车，稳定后再移植到开发板。

## 结构

- 慢脑：`deepseek-flash` 看一帧带标注的图像加数值状态，输出工具调用。每次调用是秒级延迟，大约 0.5–1 Hz
- 快脑：板端执行技能（`stop`、`drive_for`、`turn`、`arc`、`follow_model`、`head_to`），编码器闭环
- 反射层：板端的测距、堵转、急停和看门狗，意图层不能越过它

大模型从不直接控制电机。意图层只发 `skill` 消息，从不发 `drive`，也从不发 `estop_clear`。

一步的流程：

1. 停车，取 `/snapshot.jpg` 和最新遥测
2. 在图上画 5–9 个带编号的候选方向箭头和一个「0 = 掉头」选项，把速度、电池、测距、上一个动作的结果写在图上方的信息栏里，同样的数字也写进文字提示
3. 模型调用工具，例如 `head_to(arrow=3, distance_m=0.6, reason=...)`
4. 校验并截断参数，箭头编号换算成方位角，通过 WebSocket 发 `{"type":"skill",...}`
5. 等 `skill_result`，把结果和新画面交回给模型，回到第 2 步

结束条件：模型连续两次确认 `done(success=true)`（中间必须看过一张新画面，借鉴 VLMnav），或者放弃、超出步数/距离/时间/费用预算、急停、人工接管、模式被切走、连接断开。

## 安装

需要 Python 3.11 以上（开发时用的是 3.14）。

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r agent/requirements-dev.txt   # 只运行不测试的话装 requirements.txt 就够
```

依赖只有 `aiohttp` 和 `Pillow`（测试另需 `pytest`、`pytest-asyncio`）。没有用 OpenAI SDK：直接收发 JSON，保证模型返回的 assistant 消息原样放回对话历史。

## 配置

把仓库根目录的 `.env.example` 复制为 `.env` 并填写。`.env` 不入库。命令行参数优先于 `.env`，进程环境变量优先于 `.env` 文件。

| 变量 | 说明 |
| --- | --- |
| `DEEPSEEK_API_KEY` | 必填（离线模式除外） |
| `DEEPSEEK_BASE_URL` | 默认 `https://api.deepseek.com` |
| `DEEPSEEK_MODEL` | 默认 `deepseek-flash`。`deepseek-v4-pro` 不支持图像，不能用 |
| `FOXCAR_HOST` | 小车地址，例如 `192.168.1.50`（默认端口 8080）或 `192.168.1.50:8080` |
| `FOXCAR_CAM_HFOV_DEG`、`FOXCAR_CAM_PITCH_DEG`、`FOXCAR_CAM_HEIGHT_M` | 可选。快照画面的水平视场角、摄像头下倾角、离地高度，默认 90°、20°、0.12 m（按车身模型：镜头离地 120mm、下俯 20°，模组标称对角视场 98.3° 换算成 16:9 画面的水平视场），**需要在实车上标定** |
| `DEEPSEEK_THINKING` | 可选，`enabled` 或 `disabled`，会发送 `{"thinking":{"type":...}}`。默认不发送，用 API 默认值（思考模式） |
| `FOXCAR_AGENT_LOG_DIR` | 可选，运行记录目录，默认 `agent/runs/` |

## 使用

在 `agent/` 目录下运行：

```bash
cd agent

# 离线演示：本机假小车 + 假模型，不需要 API key，也不连小车
python -m foxcar_agent "去找红色的杯子" --mock

# 实车
python -m foxcar_agent "去找红色的杯子" --car http://192.168.1.50:8080
python -m foxcar_agent "去找红色的杯子" --max-steps 10 --max-distance 3

# 语音指令：先转文字再执行
python -m foxcar_agent --voice 指令.wav
```

常用参数（`--help` 看全部）：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--car URL` | `.env` 的 `FOXCAR_HOST` | 小车地址 |
| `--mock` | | 离线模式。不读 `.env`，不能和 `--car` 同时用 |
| `--max-steps N` | 20 | 最多调用模型的次数 |
| `--max-distance M` | 8 | 整个任务累计行驶距离上限（米，按下达的距离计） |
| `--timeout S` | 300 | 任务总时限（秒） |
| `--max-cost USD` | 0.5 | 费用上限，按高价估算 |
| `--voice FILE` | | 16 位 PCM WAV 或 Ogg Opus，≤120 秒，≤8 MiB；先在本地检查格式再上传 |
| `--arrows N` | 7 | 候选箭头数量 5–9 |
| `--hfov`、`--pitch`、`--cam-height` | 见上表 | 相机参数 |
| `--detail low/high` | low | 每步自动画面的清晰度。模型可以用 `look(detail="high")` 临时要高清图 |
| `--image-in tool/user` | tool | 新画面放在工具结果消息里，还是单独的用户消息里，见「未验证的假设」 |
| `--keep-images K` | 2 | 对话里只保留最近 K 张图，更早的换成文字占位，控制 token |
| `--snapshot FILE` | | 只取一帧画面、画上箭头后保存，用于标定相机参数，见「图上的箭头」 |
| `--log-dir DIR`、`--no-log` | `agent/runs/` | 运行记录 |

退出码：0 任务完成；1 任务未完成（放弃、超预算、急停等）；2 参数或配置错误；130 被 Ctrl+C 或 SIGTERM 中断（中断时同样会先发停车）。

## 离线模式与测试

`--mock` 在本机 127.0.0.1 上起两个服务：

- 假小车（`foxcar_agent/mock/fake_car.py`）：按 protocol.md 提供 `/ws`、`/snapshot.jpg`、`/api/status`，用运动学模拟执行技能，用和箭头相同的相机模型渲染一个有红杯子、蓝箱子的场景。技能的结果和原因按 `onboard/src` 的实现：不在 `agent` 模式或急停时技能立即失败（`not_agent_mode`、`estop`）；新技能会中止旧技能（`replaced`）；急停锁存；前方测距小于 0.2 米时前进会以 `blocked` 失败。还能注入失败、卡死、急停、人工接管、断线、拒绝切换模式
- 假 DeepSeek（`foxcar_agent/mock/fake_llm.py`）：提供 `/chat/completions` 和 `/v1/tools/asr`，按脚本或策略返回带 `reasoning_content` 的工具调用，并记录每个请求。`--mock` 用的演示策略读取模拟器里目标的真实位置，但只能通过箭头编号和工具调用来驾驶

真实的 `CarClient` 和 `DeepSeekClient` 通过本机的 HTTP 和 WebSocket 与它们通信，所以离线模式走的是完整代码路径，只差真实网络和真实模型。

```bash
cd agent
python -m pytest            # 约 170 个测试，几十秒
```

测试期间任何非本机的网络连接和 DNS 查询都会直接报错（`tests/conftest.py`），所以测试不可能调用真实 API。覆盖：箭头几何、参数校验与截断、任务循环（成功、技能失败、技能卡死、急停、人工接管、断线、模型超时、任务超时、Ctrl+C 取消、各种模型错误）、`reasoning_content` 原样回传、token 与费用统计、语音文件检查、命令行。

其余测试连的都是上面的 Python 假车。`tests/test_real_daemon.py` 改连真正的板端守护进程（仿真模式 `onboard/build/host/foxcar --sim`，模型仍是假的）：每种动作工具各执行一次，检查守护进程报告的距离、角度和单位与请求一致，画面是守护进程给的 JPEG，结束时车停着。没编译守护进程时跳过，先执行 `cd onboard && make host`。

## 图上的箭头

- 相机按理想针孔模型处理：水平视场角 `hfov`、下倾角 `pitch`、离地高度 `h`。地面上方位角 β、距离 d 的点投影到图像上，箭头从画面底部中央画到这个点（默认 d = 1 米）
- 方位角正值在左，和 `turn` 技能的 `angle_deg` 一致。箭头从左到右编号 1..N，均匀分布在可用视场的 85% 以内（可用视场考虑了下倾，保证箭头的消失点在画面内）
- 前向测距（ToF）锥角 ±12.5° 内的箭头：读数小于 0.25 米时标为灰色受阻，不能选；否则 `head_to` 的距离不超过「读数 − 0.15 米」
- 图上的文字一律是 ASCII（板端没有中文字体），不用红色，避免和场景里的红色物体混淆
- 画面左侧的 0.5m/1m/2m 刻度和箭头位置都依赖相机参数。参数不准时箭头仍然可用（编号和方位角是一一对应的），只是指向的地面位置会偏

标定方法：车正前方 1 米和左前方（例如前 1 米、左 0.5 米）各放一个标记，反复运行

```bash
python -m foxcar_agent --car 192.168.1.50 --snapshot calib.jpg --hfov 90 --pitch 20 --cam-height 0.12
```

调整参数直到 `calib.jpg` 里的「1m」刻度和箭头末端落在标记上，再把数值写进 `.env`。`--snapshot` 只读：只请求 `/snapshot.jpg` 和 `/api/status`，不连 WebSocket、不切模式、不发技能、不调用模型，也不需要 API key。

## 工具

| 工具 | 参数（单位写在名字里） | 发给小车的技能 |
| --- | --- | --- |
| `head_to` | `arrow`（0–N）、`distance_m`、`speed_mps`、`reason` | `head_to {bearing_deg, distance_m, speed}`；`arrow=0` 是 `turn {angle_deg:180}` |
| `drive_for` | `distance_m`（负值后退）、`speed_mps`、`reason` | `drive_for {distance_m, speed}` |
| `turn` | `angle_deg`（正值左转）、`turn_rate_radps`、`reason` | `turn {angle_deg, w}` |
| `arc` | `distance_m`、`angle_deg`、`speed_mps`、`reason` | `arc {distance_m, angle_deg, speed}` |
| `follow_model` | `duration_s`、`max_speed_mps`、`reason` | `follow_model {seconds, max_speed}` |
| `stop` | `reason` | `stop` |
| `look` | `detail`、`reason` | 不动，下一张图用指定清晰度 |
| `say` | `text` | 打印给用户（以后接语音合成） |
| `done` | `success`、`summary` | 结束任务 |

默认上限：单次前进 1.5 米、后退 0.3 米（后方没有传感器）、速度 0.05–0.30 m/s、转角 ±180°、角速度 0.3–2.0 rad/s、`follow_model` 0.5–10 秒。上限写在工具的 JSON Schema 里，代码里再截断一次，截断会在工具结果的 `notes` 里告诉模型。

## 安全

- 工具白名单。未知工具、不合法的 JSON、NaN/无穷大/布尔值当数字、不存在的箭头编号一律拒绝，不执行。模型没有给出可用的工具调用时会被提示改正，连续第 4 次就结束任务
- 箭头编号必须是最近一张图上画出来的；受阻的箭头不能选。离散选择只拒绝不截断，连续数值只截断
- 每次模型回复只执行一个运动动作，其余的跳过并告知模型
- 预算：最大步数、累计行驶距离（下达时就计入，偏保守，超出时先缩短再拒绝）、任务总时限、费用上限（按高价估算）
- 每个等待都有时限，并且不超过任务剩余时间：模型调用、取图、等技能结果。技能超过「预计时间 × 2 + 6 秒」（比板端自己的技能超时更晚，正常情况下由板端先报 `timeout`）还没结果，就发 `skill_cancel` 和 `stop`。切换模式被小车拒绝（`ack` 的 `ok` 为 false）时立即结束
- 急停、人工接管、模式被切走、WebSocket 断开都会立即结束任务，不再询问模型。开始时小车处于急停就拒绝开始
- 任何退出路径（正常结束、异常、超时、Ctrl+C、SIGTERM）都会在 `finally` 里发 `stop`：先取消正在执行的技能，再发停车技能；连接已断时会重连一次再发
- 不执行任何模型生成的代码，参数只用 `json.loads` 解析
- API key 不写进任何日志；离线模式不读 `.env`，并强制把模型地址指向本机假服务；没有 key 时在任何网络请求之前就报错

## 运行记录

每次任务一个目录，默认在 `agent/runs/`（已被 .gitignore 忽略），用于以后蒸馏板端小模型：

```
runs/20261219-064249_cac4c0/
  meta.json               指令、系统提示词、工具定义、配置（不含 key）
  obs_000_raw.jpg         小车原始画面
  obs_000_annotated.jpg   模型实际看到的图
  step_001.json           这一步的观察文字、遥测、箭头、模型回复（含 reasoning_content）、
                          工具调用与校验结果、技能结果、耗时、token 用量、费用
  summary.json            结果、总步数、总距离、总 token 与费用、小车事件
  conversation.json       完整对话，图片换成文件名
```

## 费用估算

按项目给出的 `deepseek-flash` 价格：输入 0.15–0.30 美元、输出 0.60–1.20 美元每百万 token，非高峰时段半价。区间两端分别对应什么（例如是否是缓存命中价）没有核实，所以程序把每次调用的费用报告成一个区间，按 API 返回的 `usage` 实际计算，任务结束时打印。

粗估（假设）：固定前缀（系统提示词 + 工具定义）约 2000 token；每张图最多 1024 token，对话里保留 2 张；思考模式下 `reasoning_content` 要回传，历史每步约增加 700 token；每次输出约 500 token（大部分是推理）。

| 场景 | 输入 token | 输出 token | 高峰时段 | 非高峰 |
| --- | --- | --- | --- | --- |
| 单次调用（第 1 步） | 约 4,000 | 约 500 | $0.001–0.002 | 减半 |
| 10 步的任务 | 约 72,000 | 约 5,000 | $0.014–0.027 | 减半 |
| 20 步的任务 | 约 213,000 | 约 10,000 | $0.04–0.08 | 减半 |
| 连续运行 1 小时（约 5 秒一步） | 约 770 万 | 约 36 万 | $1.4–2.7 | 减半 |

固定前缀如果命中 DeepSeek 的上下文缓存会更便宜。每次任务默认最多 0.5 美元（`--max-cost`）。

## 未验证的假设

没有 API key，下面这些只在离线环境里按假设实现，接上真实 API 和实车后要逐条确认：

- **图片放在工具结果消息里**（`--image-in tool`，默认）：来自 caragent 项目的经验，官方文档没写。如果 API 返回 400，程序会自动把图片挪到用户消息里重试一次，并在本次任务剩余步骤里沿用；也可以直接用 `--image-in user`
- **思考模式下回传 `reasoning_content`**：整个任务是一个用户回合加多轮工具调用，所有 assistant 消息原样回传。没有核实新用户消息（例如模型没调工具时的纠正提示）之后旧的 `reasoning_content` 是否会被拒绝
- **`thinking` 参数**：`DEEPSEEK_THINKING` 发送的 `{"thinking":{"type":"enabled|disabled"}}` 格式没有核实，默认不发送
- **`usage` 字段名**（`prompt_cache_hit_tokens`、`completion_tokens_details.reasoning_tokens`）：按 DeepSeek 以往的格式解析，缺失时按 0 计
- **语音识别的返回格式**：没有文档，按 `text`、`transcript`、`result`、`data`、`segments` 依次查找
- **价格区间的含义和非高峰时段**：见上一节
- **`low` 清晰度的图像 token 数**：只知道每张图最多 1024 token
- **协议细节**：protocol.md 没写下面几点。假车按 2026-12-19 时 `onboard/src`（`app.cpp`、`car/skills.cpp`，仍在开发）的行为实现，板端代码改了要同步，否则只有 `tests/test_real_daemon.py` 能发现不一致：
  - `head_to` 的 `bearing_deg` 正值是左（和 `turn` 一致）
  - `skill_result` 的 `detail.reason`：`not_agent_mode`、`estop`、`takeover`、`mode_changed`、`replaced`、`cancelled`、`stall`、`blocked`、`timeout`、`no_model`，另有 `traveled_m`、`turned_deg`、`elapsed_s`。意图层把 `succeeded` 以外的状态都当失败，原样把 `detail` 交给模型；`reason` 为 `estop`、`takeover`、`mode_changed` 时结束任务
  - 不在 `agent` 模式时收到技能：立即返回 `failed`/`not_agent_mode`。意图层会先切到 `agent` 模式并等遥测确认
  - 意图层的 WebSocket 断开时，正在执行的技能是否继续（假车继续执行，意图层会重连发停车）
  - `/snapshot.jpg` 的分辨率（按录制分辨率 320×192 测试；任何尺寸都会缩放到 640 宽再标注）
- **相机参数**：默认值是猜的，必须标定

## 已知限制

- 对话历史没有压缩，20 步的任务最后一次调用约 1.8 万输入 token。以后可以在步数多时用文字摘要重开对话
- 累计距离按下达的距离计算，没有用板端 `skill_result` 里的 `traveled_m`
- 任务结束后只发停车，不切换模式，小车停在 `agent` 模式（没有技能时输出为零）
- 没有自由空间检测，只有前向测距锥内的箭头会被标为受阻
- `say` 只打印，还没有接语音合成

## 代码结构

```
foxcar_agent/
  __main__.py   命令行
  config.py     .env 解析、配置与上限
  geometry.py   相机模型与箭头几何
  annotate.py   在图上画箭头和数值
  prompts.py    系统提示词与每步的观察文字
  tools.py      工具定义、参数校验与截断、换算成技能
  car.py        小车客户端（HTTP + WebSocket）
  llm.py        DeepSeek 客户端
  asr.py        语音识别
  mission.py    任务循环
  cost.py       token 与费用统计
  runlog.py     运行记录
  mock/         假小车、假 DeepSeek、离线演示
tests/          pytest
```

## 移植到板端

- 需要 HTTPS 客户端和 CA 证书。系统时间不对会导致证书校验失败，开机先做 NTP 对时
- 图像标注用 Pillow，板端如果没有 Pillow，可以改成让 `foxcar` 守护进程直接输出带箭头的画面

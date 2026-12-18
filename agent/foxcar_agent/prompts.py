"""Prompt text: the system prompt, per-step observation text and the image banner.

Text sent to the model is Chinese (the owner's language). Text drawn on the
image is ASCII only, because the board has no CJK font.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from .config import AgentConfig
from .geometry import Arrow

SYSTEM_PROMPT = """\
你是 FoxCar 的导航大脑。FoxCar 是一辆在室内地面上行驶的小型差速小车（两个驱动轮加一个万向轮，车宽约 0.2 米），车头有一个前视摄像头。
你不能直接控制电机，只能调用工具让车上的技能执行器完成一个动作。每个动作做完后小车会停下，你会收到动作结果和一张新的摄像头画面。

画面说明：
- 图片顶部的黑色信息栏是数值状态（英文缩写）：obs 观察编号，step 步数，t 已用时间，dist 已行驶/预算距离，v 速度 m/s，bat 电池电压，tof 前方测距（米，unknown 表示没有数据），last 上一个动作的结果。数值以文字为准，不要从像素去估计。
- 从画面底部中央发出的黄色箭头是候选方向，箭头末端圆圈里是编号，从左到右为 1 到 {arrow_count}。箭头末端大约是地面上 {arrow_length:g} 米远的位置。灰色的箭头表示前方测距判定该方向受阻，不能选。
- 左下角的 0 表示原地掉头（转 180 度）。
- 画面左侧的刻度（如 0.5m、1m、2m）是地面距离参考，前提是相机参数标定准确，只能作为粗略参考。
- 文字里还会列出每个编号对应的方位角（度，正值在左，负值在右）。

行动规则：
1. 每次回复只调用一个运动工具（head_to、drive_for、turn、arc、follow_model）。可以同时调用 say。多余的运动指令会被跳过。
2. 目标在画面里时，优先用 head_to 选一个编号箭头，并给出合适的 distance_m（不要冲过目标，最后一段宁可短一些）。目标不在画面里时，用 turn 原地转向寻找（例如每次 45 到 90 度），或者选 0 掉头。
3. 每个运动工具都要填写 reason，用一句话说明为什么这样做。
4. 距离、速度、角度都有上限：单次最远 {max_step_m:g} 米，后退最多 {max_reverse_m:g} 米，速度 {speed_min:g} 到 {speed_max:g} 米/秒。超出会被截断，结果里会告诉你实际执行的数值。角度正值左转，负值右转。
5. 整个任务最多 {max_steps} 步、总行驶 {max_distance:g} 米、{timeout:g} 秒。注意节省步数。
6. 小车有自己的避障和急停。动作可能因受阻（blocked）、堵转（stall）、急停（estop）、超时（timeout）而失败或中止，请看结果里的 state 和 detail 再决定下一步，不要盲目重复同一个失败的动作。
7. 目标达成时调用 done(success=true, summary=...)。系统会再给你一张新画面，确认无误后需要再调用一次 done(success=true) 才算结束。如果确实无法完成，调用 done(success=false) 说明原因。
8. 看不清细节时可以调用 look(detail="high") 要一张更清晰的画面。
9. 需要对人说话时用 say，内容简短，用用户的语言。
"""


def system_prompt(cfg: AgentConfig) -> str:
    lim = cfg.limits
    return SYSTEM_PROMPT.format(
        arrow_count=cfg.arrows.count,
        arrow_length=cfg.arrows.length_m,
        max_step_m=lim.max_step_m,
        max_reverse_m=lim.max_reverse_m,
        speed_min=lim.speed_min_mps,
        speed_max=lim.speed_max_mps,
        max_steps=lim.max_steps,
        max_distance=lim.max_total_distance_m,
        timeout=lim.mission_timeout_s,
    )


def _fmt(value: Any, digits: int = 2, unit: str = "", *, unknown: str = "unknown") -> str:
    if value is None or isinstance(value, bool):
        return unknown
    try:
        return f"{float(value):.{digits}f}{unit}"
    except (TypeError, ValueError):
        return unknown


def tof_text(telemetry: Mapping[str, Any], unknown: str = "unknown") -> str:
    tof = telemetry.get("tof_mm")
    if tof is None:
        return unknown
    return _fmt(float(tof) / 1000.0, 2, "m", unknown=unknown)


def arrows_text(arrows: Iterable[Arrow]) -> str:
    parts = ["0=原地掉头"]
    for a in arrows:
        side = "正前" if a.bearing_deg == 0 else ("左" if a.bearing_deg > 0 else "右")
        blocked = "，受阻" if a.blocked else ""
        parts.append(f"{a.index}={a.bearing_deg:+.0f}°（{side}{blocked}）")
    return "；".join(parts)


def observation_text(
    *,
    obs_no: int,
    next_step: int,
    max_steps: int,
    elapsed_s: float,
    timeout_s: float,
    distance_m: float,
    max_distance_m: float,
    telemetry: Mapping[str, Any],
    arrows: Iterable[Arrow],
    detail: str,
    last_action: str | None,
) -> str:
    nn = telemetry.get("nn") if isinstance(telemetry.get("nn"), Mapping) else {}
    stall = telemetry.get("stall")
    lines = [
        f"【观察 {obs_no}】接下来是第 {next_step}/{max_steps} 步。已用时 {elapsed_s:.0f}/{timeout_s:.0f} 秒，"
        f"已行驶 {distance_m:.2f}/{max_distance_m:g} 米。画面清晰度 {detail}。",
        f"车辆状态：速度 {_fmt(telemetry.get('v'), 2, ' m/s', unknown='未知')}，"
        f"电池 {_fmt(telemetry.get('battery_v'), 1, ' V', unknown='未知')}，"
        f"前方测距 {tof_text(telemetry, unknown='未知')}，"
        f"堵转 {'是' if stall else ('否' if stall is not None else '未知')}，"
        f"驾驶模型判断前方受阻的概率 {_fmt(nn.get('blocked'), 2, unknown='未知')}。",
        f"候选方向（方位角正值在左）：{arrows_text(arrows)}。",
    ]
    if last_action:
        lines.append(f"上一个动作：{last_action}")
    return "\n".join(lines)


def _ascii(text: str) -> str:
    return text.encode("ascii", "replace").decode("ascii")


def banner_lines(
    *,
    obs_no: int,
    next_step: int,
    max_steps: int,
    elapsed_s: float,
    distance_m: float,
    max_distance_m: float,
    telemetry: Mapping[str, Any],
    last_short: str | None,
) -> list[str]:
    return [
        _ascii(
            f"obs {obs_no}  step {next_step}/{max_steps}  t={elapsed_s:.0f}s  "
            f"dist={distance_m:.1f}/{max_distance_m:g}m"
        ),
        _ascii(
            f"v={_fmt(telemetry.get('v'), 2, 'm/s')}  bat={_fmt(telemetry.get('battery_v'), 1, 'V')}  "
            f"tof={tof_text(telemetry)}  stall={telemetry.get('stall')}"
        ),
        _ascii(f"last: {last_short or '-'}"),
    ]


CONFIRM_DONE_TEXT = (
    "收到。请仔细看这张新画面确认目标确实已经达成：确认无误就再调用一次 done(success=true)；"
    "如果还没达成，就继续行动。"
)

NO_TOOL_TEXT = "你上一条回复没有调用任何工具。请通过工具行动：每次一个运动动作，或者调用 done 结束任务。"

"""Tool whitelist, JSON schemas and argument validation.

The model only ever sees these tools. Every argument is validated and
continuous magnitudes are clamped again here, whatever the schema said.
Discrete choices (arrow numbers, enums) are rejected, never clamped.
Nothing the model sends is ever evaluated as code.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from .config import Limits
from .geometry import TURN_AROUND_INDEX, Arrow

MOTION_TOOLS = ("head_to", "drive_for", "turn", "arc", "follow_model")
ALL_TOOLS = (*MOTION_TOOLS, "stop", "look", "say", "done")


class ArgError(ValueError):
    pass


@dataclass(frozen=True)
class ToolContext:
    limits: Limits
    arrows: Mapping[int, Arrow]  # arrows drawn on the most recent image
    tof_margin_m: float = 0.15


@dataclass
class ValidatedCall:
    call_id: str
    name: str
    kind: str  # "motion" | "stop" | "look" | "say" | "done"
    args: dict[str, Any]  # cleaned, in tool units
    notes: list[str] = field(default_factory=list)
    skill: str | None = None  # protocol skill name
    skill_args: dict[str, Any] | None = None  # protocol argument names
    distance_m: float = 0.0  # counted against the mission distance budget
    est_duration_s: float = 0.0  # nominal execution time

    def describe(self) -> str:
        shown = {k: v for k, v in self.args.items() if k != "reason"}
        inner = ", ".join(f"{k}={v}" for k, v in shown.items())
        return f"{self.name}({inner})"


@dataclass
class ToolCallError:
    call_id: str
    name: str
    error: str


# --------------------------------------------------------------------------- schemas


def _num(desc: str, lo: float, hi: float) -> dict:
    return {"type": "number", "description": desc, "minimum": lo, "maximum": hi}


def _reason(limits: Limits) -> dict:
    return {
        "type": "string",
        "description": "一句话说明为什么这样做（会记录下来）",
        "maxLength": limits.reason_max_chars,
    }


def _fn(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


def tool_schemas(limits: Limits, arrow_count: int) -> list[dict]:
    """OpenAI-style tool definitions. Limits come from ``limits``."""
    speed = _num(
        f"速度（米/秒），默认 {limits.default_speed_mps}", limits.speed_min_mps, limits.speed_max_mps
    )
    return [
        _fn(
            "head_to",
            "选图上一个编号箭头：小车先原地转到该方向，再直行 distance_m 米。0 表示原地掉头（转 180°，不前进）。",
            {
                "arrow": {
                    "type": "integer",
                    "description": f"箭头编号，0–{arrow_count}；灰色受阻的箭头不能选",
                    "minimum": 0,
                    "maximum": arrow_count,
                },
                "distance_m": _num(
                    f"转向后直行的距离（米），默认 {limits.default_head_to_m}",
                    limits.min_move_m,
                    limits.max_step_m,
                ),
                "speed_mps": speed,
                "reason": _reason(limits),
            },
            ["arrow", "reason"],
        ),
        _fn(
            "drive_for",
            "直线行驶。正值前进，负值后退（后方没有传感器，后退距离很小）。",
            {
                "distance_m": _num("距离（米），负值后退", -limits.max_reverse_m, limits.max_step_m),
                "speed_mps": speed,
                "reason": _reason(limits),
            },
            ["distance_m", "reason"],
        ),
        _fn(
            "turn",
            "原地转向。正值左转，负值右转。用于寻找画面外的目标。",
            {
                "angle_deg": _num("转动角度（度），正值左转", -180.0, 180.0),
                "turn_rate_radps": _num(
                    "转动角速度（弧度/秒），可选", limits.turn_rate_min_radps, limits.turn_rate_max_radps
                ),
                "reason": _reason(limits),
            },
            ["angle_deg", "reason"],
        ),
        _fn(
            "arc",
            "沿圆弧前进 distance_m 米，同时车头转过 angle_deg 度（正值向左）。",
            {
                "distance_m": _num("弧长（米）", limits.min_move_m, limits.max_step_m),
                "angle_deg": _num("车头转过的角度（度），正值向左", -180.0, 180.0),
                "speed_mps": speed,
                "reason": _reason(limits),
            },
            ["distance_m", "angle_deg", "reason"],
        ),
        _fn(
            "follow_model",
            "把方向盘交给车上的驾驶模型自动行驶一段时间（会自己避障、沿路走）。",
            {
                "duration_s": _num("持续时间（秒）", limits.follow_min_s, limits.follow_max_s),
                "max_speed_mps": _num(
                    f"最高速度（米/秒），默认 {limits.default_speed_mps}",
                    limits.speed_min_mps,
                    limits.speed_max_mps,
                ),
                "reason": _reason(limits),
            },
            ["duration_s", "reason"],
        ),
        _fn("stop", "立即停车。任何时候都可以调用。", {"reason": _reason(limits)}, []),
        _fn(
            "look",
            "不移动，重新拍一张画面。看不清细节时用 detail=high 要高清图。",
            {
                "detail": {"type": "string", "enum": ["low", "high"], "description": "图像细节，默认 high"},
                "reason": _reason(limits),
            },
            ["reason"],
        ),
        _fn(
            "say",
            "对用户说一句话（简短，用用户的语言）。不影响小车运动。",
            {"text": {"type": "string", "description": "要说的话", "maxLength": limits.say_max_chars}},
            ["text"],
        ),
        _fn(
            "done",
            "结束任务。success=true 表示目标已达成：系统会再给一张新画面，确认无误需要再调用一次 done(success=true)。"
            "success=false 表示放弃。",
            {
                "success": {"type": "boolean", "description": "任务是否完成"},
                "summary": {"type": "string", "description": "结果说明", "maxLength": limits.say_max_chars},
            },
            ["success", "summary"],
        ),
    ]


# --------------------------------------------------------------------------- coercion


def _as_number(args: Mapping[str, Any], key: str, notes: list[str], *, default: float | None = None) -> float:
    if key not in args or args[key] is None:
        if default is None:
            raise ArgError(f"缺少参数 {key}")
        return default
    value = args[key]
    if isinstance(value, bool):
        raise ArgError(f"{key} 必须是数字，收到布尔值")
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            raise ArgError(f"{key} 必须是数字，收到 {value!r}") from None
        notes.append(f"{key} 是字符串，已按数字处理")
    else:
        raise ArgError(f"{key} 必须是数字")
    if not math.isfinite(number):
        raise ArgError(f"{key} 不是有限数")
    return number


def _as_int(args: Mapping[str, Any], key: str) -> int:
    if key not in args or args[key] is None:
        raise ArgError(f"缺少参数 {key}")
    value = args[key]
    if isinstance(value, bool):
        raise ArgError(f"{key} 必须是整数")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("+-").isdigit():
        return int(value.strip())
    raise ArgError(f"{key} 必须是整数，收到 {value!r}")


def _as_bool(args: Mapping[str, Any], key: str) -> bool:
    if key not in args or args[key] is None:
        raise ArgError(f"缺少参数 {key}")
    value = args[key]
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    raise ArgError(f"{key} 必须是 true 或 false")


def _as_text(args: Mapping[str, Any], key: str, max_chars: int, notes: list[str], *, required: bool) -> str:
    value = args.get(key)
    if value is None:
        if required:
            raise ArgError(f"缺少参数 {key}")
        return ""
    if not isinstance(value, str):
        raise ArgError(f"{key} 必须是字符串")
    text = value.strip()
    if len(text) > max_chars:
        notes.append(f"{key} 超过 {max_chars} 字，已截断")
        text = text[:max_chars]
    return text


def _clamp(value: float, lo: float, hi: float, key: str, notes: list[str]) -> float:
    if value < lo:
        notes.append(f"{key}={value:g} 低于下限，按 {lo:g} 执行")
        return lo
    if value > hi:
        notes.append(f"{key}={value:g} 超过上限，按 {hi:g} 执行")
        return hi
    return value


def _reason_of(args: Mapping[str, Any], limits: Limits, notes: list[str]) -> str:
    reason = _as_text(args, "reason", limits.reason_max_chars, notes, required=False)
    if not reason:
        notes.append("没有填写 reason")
    return reason


def _r(value: float, digits: int = 3) -> float:
    return round(value, digits) + 0.0


# --------------------------------------------------------------------------- validation


def parse_arguments(raw: Any) -> dict[str, Any]:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        raise ArgError("arguments 必须是 JSON 字符串")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ArgError(f"arguments 不是合法 JSON：{exc.msg}") from None
    if not isinstance(value, dict):
        raise ArgError("arguments 必须是 JSON 对象")
    return value


def validate_tool_call(call: Mapping[str, Any], ctx: ToolContext) -> ValidatedCall | ToolCallError:
    """Validate one ``tool_calls`` entry from the model."""
    call_id = str(call.get("id") or "")
    function = call.get("function") if isinstance(call.get("function"), Mapping) else {}
    name = str(function.get("name") or "")
    if call.get("type", "function") != "function":
        return ToolCallError(call_id, name, f"不支持的调用类型 {call.get('type')!r}")
    if name not in ALL_TOOLS:
        return ToolCallError(call_id, name, f"没有名为 {name!r} 的工具，可用：{', '.join(ALL_TOOLS)}")
    notes: list[str] = []
    try:
        args = parse_arguments(function.get("arguments"))
        allowed = _ALLOWED_KEYS[name]
        extra = sorted(k for k in args if k not in allowed)
        if extra:
            notes.append(f"忽略未知参数：{', '.join(extra)}")
        return _VALIDATORS[name](call_id, args, ctx, notes)
    except ArgError as exc:
        return ToolCallError(call_id, name, str(exc))


def _estimate_turn_s(angle_deg: float, rate: float) -> float:
    return abs(math.radians(angle_deg)) / rate


def _v_head_to(call_id: str, args: Mapping[str, Any], ctx: ToolContext, notes: list[str]) -> ValidatedCall:
    lim = ctx.limits
    arrow_no = _as_int(args, "arrow")
    reason = _reason_of(args, lim, notes)
    if arrow_no == TURN_AROUND_INDEX:
        return ValidatedCall(
            call_id,
            "head_to",
            "motion",
            {"arrow": 0, "reason": reason},
            notes,
            skill="turn",
            skill_args={"angle_deg": 180.0},
            distance_m=0.0,
            est_duration_s=_estimate_turn_s(180.0, lim.assumed_turn_rate_radps),
        )
    arrow = ctx.arrows.get(arrow_no)
    if arrow is None:
        valid = ", ".join(str(i) for i in [0, *sorted(ctx.arrows)])
        raise ArgError(f"图上没有编号 {arrow_no} 的箭头，可选：{valid}")
    if arrow.blocked:
        raise ArgError(f"箭头 {arrow_no} 方向被前方测距判定为受阻，换一个方向")
    distance = _as_number(args, "distance_m", notes, default=lim.default_head_to_m)
    distance = _clamp(distance, lim.min_move_m, lim.max_step_m, "distance_m", notes)
    if arrow.free_m is not None:
        cap = arrow.free_m - ctx.tof_margin_m
        if cap < lim.min_move_m:
            raise ArgError(f"箭头 {arrow_no} 方向前方只有 {arrow.free_m:.2f} 米空间，不能前进")
        if distance > cap:
            notes.append(f"前方测距 {arrow.free_m:.2f} 米，distance_m 缩短为 {cap:.2f}")
            distance = cap
    speed = _as_number(args, "speed_mps", notes, default=lim.default_speed_mps)
    speed = _clamp(speed, lim.speed_min_mps, lim.speed_max_mps, "speed_mps", notes)
    distance, speed = _r(distance), _r(speed)
    return ValidatedCall(
        call_id,
        "head_to",
        "motion",
        {"arrow": arrow_no, "distance_m": distance, "speed_mps": speed, "reason": reason},
        notes,
        skill="head_to",
        skill_args={"bearing_deg": arrow.bearing_deg, "distance_m": distance, "speed": speed},
        distance_m=distance,
        est_duration_s=_estimate_turn_s(arrow.bearing_deg, lim.assumed_turn_rate_radps) + distance / speed,
    )


def _v_drive_for(call_id: str, args: Mapping[str, Any], ctx: ToolContext, notes: list[str]) -> ValidatedCall:
    lim = ctx.limits
    distance = _as_number(args, "distance_m", notes)
    distance = _clamp(distance, -lim.max_reverse_m, lim.max_step_m, "distance_m", notes)
    if abs(distance) < lim.min_move_m:
        raise ArgError(f"distance_m 太小（至少 {lim.min_move_m} 米）")
    speed = _as_number(args, "speed_mps", notes, default=lim.default_speed_mps)
    speed = _clamp(speed, lim.speed_min_mps, lim.speed_max_mps, "speed_mps", notes)
    reason = _reason_of(args, lim, notes)
    distance, speed = _r(distance), _r(speed)
    return ValidatedCall(
        call_id,
        "drive_for",
        "motion",
        {"distance_m": distance, "speed_mps": speed, "reason": reason},
        notes,
        skill="drive_for",
        skill_args={"distance_m": distance, "speed": speed},
        distance_m=abs(distance),
        est_duration_s=abs(distance) / speed,
    )


def _v_turn(call_id: str, args: Mapping[str, Any], ctx: ToolContext, notes: list[str]) -> ValidatedCall:
    lim = ctx.limits
    angle = _clamp(_as_number(args, "angle_deg", notes), -180.0, 180.0, "angle_deg", notes)
    if abs(angle) < 1.0:
        raise ArgError("angle_deg 太小（至少 1 度）")
    skill_args: dict[str, Any] = {"angle_deg": _r(angle, 1)}
    clean: dict[str, Any] = {"angle_deg": _r(angle, 1)}
    rate = lim.assumed_turn_rate_radps
    if args.get("turn_rate_radps") is not None:
        rate = _clamp(
            _as_number(args, "turn_rate_radps", notes),
            lim.turn_rate_min_radps,
            lim.turn_rate_max_radps,
            "turn_rate_radps",
            notes,
        )
        skill_args["w"] = clean["turn_rate_radps"] = _r(rate)
    clean["reason"] = _reason_of(args, lim, notes)
    return ValidatedCall(
        call_id,
        "turn",
        "motion",
        clean,
        notes,
        skill="turn",
        skill_args=skill_args,
        distance_m=0.0,
        est_duration_s=_estimate_turn_s(angle, rate),
    )


def _v_arc(call_id: str, args: Mapping[str, Any], ctx: ToolContext, notes: list[str]) -> ValidatedCall:
    lim = ctx.limits
    distance = _clamp(_as_number(args, "distance_m", notes), lim.min_move_m, lim.max_step_m, "distance_m", notes)
    angle = _clamp(_as_number(args, "angle_deg", notes), -180.0, 180.0, "angle_deg", notes)
    speed = _as_number(args, "speed_mps", notes, default=lim.default_speed_mps)
    speed = _clamp(speed, lim.speed_min_mps, lim.speed_max_mps, "speed_mps", notes)
    reason = _reason_of(args, lim, notes)
    distance, angle, speed = _r(distance), _r(angle, 1), _r(speed)
    return ValidatedCall(
        call_id,
        "arc",
        "motion",
        {"distance_m": distance, "angle_deg": angle, "speed_mps": speed, "reason": reason},
        notes,
        skill="arc",
        skill_args={"distance_m": distance, "angle_deg": angle, "speed": speed},
        distance_m=distance,
        est_duration_s=distance / speed,
    )


def _v_follow_model(call_id: str, args: Mapping[str, Any], ctx: ToolContext, notes: list[str]) -> ValidatedCall:
    lim = ctx.limits
    duration = _clamp(_as_number(args, "duration_s", notes), lim.follow_min_s, lim.follow_max_s, "duration_s", notes)
    speed = _as_number(args, "max_speed_mps", notes, default=lim.default_speed_mps)
    speed = _clamp(speed, lim.speed_min_mps, lim.speed_max_mps, "max_speed_mps", notes)
    reason = _reason_of(args, lim, notes)
    duration, speed = _r(duration, 2), _r(speed)
    return ValidatedCall(
        call_id,
        "follow_model",
        "motion",
        {"duration_s": duration, "max_speed_mps": speed, "reason": reason},
        notes,
        skill="follow_model",
        skill_args={"seconds": duration, "max_speed": speed},
        distance_m=_r(duration * speed),  # upper bound
        est_duration_s=duration,
    )


def _v_stop(call_id: str, args: Mapping[str, Any], ctx: ToolContext, notes: list[str]) -> ValidatedCall:
    reason = _as_text(args, "reason", ctx.limits.reason_max_chars, notes, required=False)
    return ValidatedCall(
        call_id, "stop", "stop", {"reason": reason}, notes, skill="stop", skill_args={}, est_duration_s=0.5
    )


def _v_look(call_id: str, args: Mapping[str, Any], ctx: ToolContext, notes: list[str]) -> ValidatedCall:
    detail = args.get("detail", "high")
    if detail is None:
        detail = "high"
    if detail not in ("low", "high"):
        raise ArgError("detail 只能是 low 或 high")
    reason = _as_text(args, "reason", ctx.limits.reason_max_chars, notes, required=False)
    return ValidatedCall(call_id, "look", "look", {"detail": detail, "reason": reason}, notes)


def _v_say(call_id: str, args: Mapping[str, Any], ctx: ToolContext, notes: list[str]) -> ValidatedCall:
    text = _as_text(args, "text", ctx.limits.say_max_chars, notes, required=True)
    if not text:
        raise ArgError("text 不能为空")
    return ValidatedCall(call_id, "say", "say", {"text": text}, notes)


def _v_done(call_id: str, args: Mapping[str, Any], ctx: ToolContext, notes: list[str]) -> ValidatedCall:
    success = _as_bool(args, "success")
    summary = _as_text(args, "summary", ctx.limits.say_max_chars, notes, required=False)
    return ValidatedCall(call_id, "done", "done", {"success": success, "summary": summary}, notes)


_VALIDATORS = {
    "head_to": _v_head_to,
    "drive_for": _v_drive_for,
    "turn": _v_turn,
    "arc": _v_arc,
    "follow_model": _v_follow_model,
    "stop": _v_stop,
    "look": _v_look,
    "say": _v_say,
    "done": _v_done,
}

_ALLOWED_KEYS = {
    "head_to": {"arrow", "distance_m", "speed_mps", "reason"},
    "drive_for": {"distance_m", "speed_mps", "reason"},
    "turn": {"angle_deg", "turn_rate_radps", "reason"},
    "arc": {"distance_m", "angle_deg", "speed_mps", "reason"},
    "follow_model": {"duration_s", "max_speed_mps", "reason"},
    "stop": {"reason"},
    "look": {"detail", "reason"},
    "say": {"text"},
    "done": {"success", "summary"},
}


def skill_timeout_s(call: ValidatedCall, limits: Limits) -> float:
    """Client-side backstop: the car's own timeout is about 2x the estimate."""
    return max(limits.min_skill_timeout_s, 2.0 * call.est_duration_s + limits.skill_margin_s)


def shrink_to_budget(call: ValidatedCall, remaining_m: float, limits: Limits) -> ValidatedCall | None:
    """Shorten a motion so it fits the remaining distance budget (``None`` if it cannot)."""
    if call.distance_m <= remaining_m:
        return call
    if remaining_m < limits.min_move_m:
        return None
    note = f"本次任务距离预算只剩 {remaining_m:.2f} 米"
    if call.skill in ("drive_for", "head_to", "arc") and call.skill_args is not None:
        old = float(call.skill_args["distance_m"])
        new = _r(math.copysign(remaining_m, old))
        return replace(
            call,
            args={**call.args, "distance_m": new},
            skill_args={**call.skill_args, "distance_m": new},
            notes=[*call.notes, f"{note}，distance_m 缩短为 {abs(new):.2f}"],
            distance_m=abs(new),
        )
    if call.skill == "follow_model" and call.skill_args is not None:
        speed = float(call.skill_args["max_speed"])
        duration = _r(remaining_m / speed, 2)
        if duration < limits.follow_min_s:
            return None
        return replace(
            call,
            args={**call.args, "duration_s": duration},
            skill_args={**call.skill_args, "seconds": duration},
            notes=[*call.notes, f"{note}，duration_s 缩短为 {duration:g}"],
            distance_m=_r(duration * speed),
            est_duration_s=duration,
        )
    return None

import json
import math

import pytest

from foxcar_agent.config import Limits
from foxcar_agent.geometry import Arrow
from foxcar_agent.tools import (
    ALL_TOOLS,
    MOTION_TOOLS,
    ToolCallError,
    ToolContext,
    ValidatedCall,
    shrink_to_budget,
    skill_timeout_s,
    tool_schemas,
    validate_tool_call,
)

LIM = Limits()


def arrows(blocked: set[int] = frozenset(), free: dict[int, float] | None = None) -> dict[int, Arrow]:
    bearings = [30.0, 20.0, 10.0, 0.0, -10.0, -20.0, -30.0]
    free = free or {}
    return {
        i: Arrow(i, b, (320, 383), (320 - 10 * b, 160), 1.0, i in blocked, free.get(i))
        for i, b in enumerate(bearings, start=1)
    }


CTX = ToolContext(LIM, arrows())


def call(name: str, args, call_id: str = "c1") -> dict:
    raw = args if isinstance(args, str) else json.dumps(args)
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": raw}}


def ok(name: str, args, ctx: ToolContext = CTX) -> ValidatedCall:
    v = validate_tool_call(call(name, args), ctx)
    assert isinstance(v, ValidatedCall), v
    return v


def err(name: str, args, ctx: ToolContext = CTX) -> str:
    v = validate_tool_call(call(name, args), ctx)
    assert isinstance(v, ToolCallError), v
    return v.error


# --------------------------------------------------------------------------- schema


def test_schema_is_the_whitelist_and_advertises_limits() -> None:
    schemas = tool_schemas(LIM, 7)
    names = [s["function"]["name"] for s in schemas]
    assert names == list(ALL_TOOLS)
    by_name = {s["function"]["name"]: s["function"]["parameters"] for s in schemas}
    for name in MOTION_TOOLS:
        params = by_name[name]
        assert "reason" in params["properties"] and "reason" in params["required"]
        assert params["additionalProperties"] is False
    head = by_name["head_to"]["properties"]
    assert head["arrow"]["maximum"] == 7 and head["arrow"]["minimum"] == 0
    assert head["speed_mps"]["maximum"] == LIM.speed_max_mps
    assert by_name["drive_for"]["properties"]["distance_m"]["minimum"] == -LIM.max_reverse_m
    assert by_name["drive_for"]["properties"]["distance_m"]["maximum"] == LIM.max_step_m
    assert by_name["turn"]["properties"]["angle_deg"]["maximum"] == 180.0
    assert by_name["follow_model"]["properties"]["duration_s"]["maximum"] == LIM.follow_max_s
    # units are in the parameter names
    for params in by_name.values():
        for key in params["properties"]:
            if params["properties"][key].get("type") == "number":
                assert key.endswith(("_m", "_mps", "_deg", "_s", "_radps")), key
    json.dumps(schemas)  # serialisable


# --------------------------------------------------------------------------- rejection


@pytest.mark.parametrize("name", ["drive", "estop_clear", "exec", "", "set_mode"])
def test_unknown_tools_rejected(name: str) -> None:
    assert "没有名为" in err(name, {})


def test_non_function_type_rejected() -> None:
    v = validate_tool_call({"id": "x", "type": "code", "function": {"name": "stop", "arguments": "{}"}}, CTX)
    assert isinstance(v, ToolCallError)


@pytest.mark.parametrize("raw", ["{not json", "[1, 2]", '"text"', "42"])
def test_bad_argument_json_rejected(raw: str) -> None:
    assert err("drive_for", raw)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), True, None, [1], {"a": 1}, "fast"])
def test_bad_numbers_rejected(value) -> None:
    raw = json.dumps({"distance_m": value, "reason": "x"}, allow_nan=True)
    assert err("drive_for", raw)


def test_missing_required_number_rejected() -> None:
    assert "distance_m" in err("drive_for", {"reason": "x"})
    assert "angle_deg" in err("turn", {"reason": "x"})


def test_too_small_motions_rejected() -> None:
    assert err("drive_for", {"distance_m": 0.01, "reason": "x"})
    assert err("turn", {"angle_deg": 0.2, "reason": "x"})


# --------------------------------------------------------------------------- clamping


def test_clamps_continuous_values_with_notes() -> None:
    v = ok("drive_for", {"distance_m": 5.0, "speed_mps": 0.9, "reason": "go"})
    assert v.skill_args == {"distance_m": LIM.max_step_m, "speed": LIM.speed_max_mps}
    assert len(v.notes) == 2 and all("上限" in n for n in v.notes)
    v = ok("drive_for", {"distance_m": -2.0, "speed_mps": 0.001, "reason": "back"})
    assert v.skill_args == {"distance_m": -LIM.max_reverse_m, "speed": LIM.speed_min_mps}
    assert v.distance_m == pytest.approx(LIM.max_reverse_m)
    v = ok("turn", {"angle_deg": 400, "turn_rate_radps": 9, "reason": "spin"})
    assert v.skill_args == {"angle_deg": 180.0, "w": LIM.turn_rate_max_radps}
    v = ok("follow_model", {"duration_s": 60, "max_speed_mps": 2, "reason": "follow"})
    assert v.skill_args == {"seconds": LIM.follow_max_s, "max_speed": LIM.speed_max_mps}
    assert v.distance_m == pytest.approx(LIM.follow_max_s * LIM.speed_max_mps)
    v = ok("arc", {"distance_m": 0.5, "angle_deg": -500, "reason": "curve"})
    assert v.skill_args == {"distance_m": 0.5, "angle_deg": -180.0, "speed": LIM.default_speed_mps}


def test_numeric_strings_accepted_with_note() -> None:
    v = ok("drive_for", {"distance_m": "0.5", "reason": "x"})
    assert v.skill_args["distance_m"] == 0.5
    assert any("字符串" in n for n in v.notes)


def test_missing_reason_is_a_note_not_an_error() -> None:
    v = ok("drive_for", {"distance_m": 0.5})
    assert any("reason" in n for n in v.notes)


def test_unknown_keys_ignored_with_note() -> None:
    v = ok("turn", {"angle_deg": 45, "reason": "x", "code": "os.system('rm -rf /')"})
    assert v.skill_args == {"angle_deg": 45.0}
    assert any("code" in n for n in v.notes)


def test_long_text_truncated() -> None:
    v = ok("say", {"text": "很" * 500})
    assert len(v.args["text"]) == LIM.say_max_chars
    assert err("say", {"text": "   "})


# --------------------------------------------------------------------------- protocol mapping


def test_protocol_argument_names() -> None:
    assert ok("drive_for", {"distance_m": 0.5, "speed_mps": 0.2, "reason": "x"}).skill_args == {
        "distance_m": 0.5,
        "speed": 0.2,
    }
    assert ok("turn", {"angle_deg": -45, "reason": "x"}).skill_args == {"angle_deg": -45.0}
    assert ok("follow_model", {"duration_s": 3, "reason": "x"}).skill_args == {
        "seconds": 3.0,
        "max_speed": LIM.default_speed_mps,
    }
    stop = ok("stop", {})
    assert (stop.skill, stop.skill_args, stop.kind) == ("stop", {}, "stop")


def test_head_to_maps_arrow_to_bearing() -> None:
    v = ok("head_to", {"arrow": 2, "distance_m": 0.8, "speed_mps": 0.25, "reason": "toward cup"})
    assert v.skill == "head_to"
    assert v.skill_args == {"bearing_deg": 20.0, "distance_m": 0.8, "speed": 0.25}
    assert v.distance_m == 0.8
    assert v.est_duration_s == pytest.approx(math.radians(20) / LIM.assumed_turn_rate_radps + 0.8 / 0.25)
    v = ok("head_to", {"arrow": 4.0, "reason": "x"})  # integral float accepted, defaults filled in
    assert v.skill_args == {"bearing_deg": 0.0, "distance_m": LIM.default_head_to_m, "speed": LIM.default_speed_mps}


def test_head_to_zero_is_turn_around() -> None:
    v = ok("head_to", {"arrow": 0, "reason": "dead end"})
    assert (v.skill, v.skill_args, v.distance_m) == ("turn", {"angle_deg": 180.0}, 0.0)


@pytest.mark.parametrize("arrow", [8, -1, 99, 2.5, "two", True])
def test_head_to_rejects_arrows_not_drawn(arrow) -> None:
    assert err("head_to", {"arrow": arrow, "reason": "x"})


def test_head_to_rejects_arrows_missing_from_last_image() -> None:
    five = ToolContext(LIM, {i: a for i, a in arrows().items() if i <= 5})
    assert "可选" in err("head_to", {"arrow": 6, "reason": "x"}, five)


def test_head_to_blocked_and_tof_capped() -> None:
    ctx = ToolContext(LIM, arrows(blocked={4}, free={3: 0.5, 4: 0.1, 5: 0.18}))
    assert "受阻" in err("head_to", {"arrow": 4, "reason": "x"}, ctx)
    assert err("head_to", {"arrow": 5, "reason": "x"}, ctx)  # 0.18 - 0.15 margin is too short
    v = ok("head_to", {"arrow": 3, "distance_m": 1.2, "reason": "x"}, ctx)
    assert v.skill_args["distance_m"] == pytest.approx(0.35)
    assert any("测距" in n for n in v.notes)


def test_done_and_look() -> None:
    assert ok("done", {"success": True, "summary": "到了"}).args == {"success": True, "summary": "到了"}
    assert ok("done", {"success": "false", "summary": ""}).args["success"] is False
    assert err("done", {"success": 1, "summary": "x"})
    assert ok("look", {"reason": "x"}).args["detail"] == "high"
    assert err("look", {"detail": "ultra"})


def test_budget_shrinking() -> None:
    v = ok("drive_for", {"distance_m": 1.0, "reason": "x"})
    s = shrink_to_budget(v, 0.4, LIM)
    assert s is not None and s.skill_args["distance_m"] == 0.4 and s.distance_m == 0.4
    back = ok("drive_for", {"distance_m": -0.3, "reason": "x"})
    assert shrink_to_budget(back, 0.2, LIM).skill_args["distance_m"] == -0.2
    assert shrink_to_budget(v, 0.01, LIM) is None
    f = ok("follow_model", {"duration_s": 10, "max_speed_mps": 0.2, "reason": "x"})
    s = shrink_to_budget(f, 1.0, LIM)
    assert s.skill_args["seconds"] == 5.0 and s.distance_m == pytest.approx(1.0)
    turn = ok("turn", {"angle_deg": 90, "reason": "x"})
    assert shrink_to_budget(turn, 0.0, LIM) is turn  # turning costs no distance


def test_skill_timeout_is_a_backstop_above_the_cars_own() -> None:
    # onboard/src/car/skills.cpp timeouts: drive_for/arc 2d/v+3, turn 2a/w+3 (w default 1.5),
    # head_to 2a/1.5 + 2d/v + 4, follow_model s+2, stop 1. The client must wait longer.
    cases = [
        (ok("drive_for", {"distance_m": 1.0, "speed_mps": 0.1, "reason": "x"}), 2 * 1.0 / 0.1 + 3),
        (ok("arc", {"distance_m": 0.5, "angle_deg": 90, "speed_mps": 0.3, "reason": "x"}), 2 * 0.5 / 0.3 + 3),
        (ok("turn", {"angle_deg": 180, "reason": "x"}), 2 * math.pi / 1.5 + 3),
        (ok("turn", {"angle_deg": 90, "turn_rate_radps": 0.3, "reason": "x"}), 2 * (math.pi / 2) / 0.3 + 3),
        (ok("head_to", {"arrow": 1, "distance_m": 1.5, "speed_mps": 0.05, "reason": "x"}),
         2 * math.radians(30) / 1.5 + 2 * 1.5 / 0.05 + 4),
        (ok("head_to", {"arrow": 0, "reason": "x"}), 2 * math.pi / 1.5 + 3),
        (ok("follow_model", {"duration_s": 10, "reason": "x"}), 10 + 2),
        (ok("stop", {}), 1),
    ]
    for call, car_timeout in cases:
        assert skill_timeout_s(call, LIM) > car_timeout + 1.0, call.name

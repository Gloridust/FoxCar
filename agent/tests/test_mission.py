"""The mission loop end to end: real clients, fake car and fake DeepSeek over loopback."""

import asyncio
import json
import time

import pytest

from conftest import TEST_KEY, make_limits
from foxcar_agent.mock.fake_llm import assistant, tool_call
from foxcar_agent.prompts import NO_TOOL_TEXT


def head_to(arrow: int, distance: float = 0.5, **kw) -> dict:
    return tool_call("head_to", {"arrow": arrow, "distance_m": distance, "reason": "朝目标走", **kw})


def drive(distance: float, speed: float = 0.25) -> dict:
    return tool_call("drive_for", {"distance_m": distance, "speed_mps": speed, "reason": "前进"})


def turn(angle: float) -> dict:
    return tool_call("turn", {"angle_deg": angle, "reason": "找目标"})


def done(success: bool = True, summary: str = "到了") -> dict:
    return tool_call("done", {"success": success, "summary": summary})


def motion_skills(sim) -> list[dict]:
    return [m for m in sim.skills() if m["name"] != "stop"]


def last_message_is_stop(sim) -> bool:
    last = sim.received[-1]
    return last["type"] == "skill" and last["name"] == "stop"


def tool_text(message: dict) -> str:
    content = message["content"]
    if isinstance(content, str):
        return content
    return "\n".join(p.get("text", "") for p in content if p.get("type") == "text")


def images_in(request: dict) -> int:
    return sum(
        1
        for m in request["messages"]
        if isinstance(m.get("content"), list)
        for p in m["content"]
        if p.get("type") == "image_url"
    )


# --------------------------------------------------------------------------- success


async def test_success_needs_done_twice_and_stops_at_the_end(harness) -> None:
    harness.llm.script.extend(
        [assistant(head_to(4, 0.5)), assistant(done()), assistant(done(summary="确认到了"))]
    )
    result, mission = await harness.run()
    assert result.outcome == "success" and result.success
    assert result.steps == 3 and result.stop_sent
    assert result.distance_m == pytest.approx(0.5)
    # mode first, then the initial stop, then the action, then the final stop
    kinds = [(m["type"], m.get("mode") or m.get("name")) for m in harness.sim.received if m["type"] != "hello"]
    assert kinds[0] == ("mode", "agent")
    assert kinds[1] == ("skill", "stop")
    assert [m["name"] for m in motion_skills(harness.sim)] == ["head_to"]
    assert motion_skills(harness.sim)[0]["args"] == {"bearing_deg": 0.0, "distance_m": 0.5, "speed": 0.2}
    assert last_message_is_stop(harness.sim)
    assert harness.sim.x == pytest.approx(0.5, abs=0.02)
    # the first done asked for confirmation with a fresh image
    third = harness.llm.requests[2]["messages"]
    assert third[-1]["role"] == "tool" and "need_confirmation" in tool_text(third[-1])
    assert any(p.get("type") == "image_url" for p in third[-1]["content"])
    assert not any(m["type"] == "estop_clear" for m in harness.sim.received)


async def test_motion_between_dones_resets_the_confirmation(harness) -> None:
    harness.llm.script.extend(
        [assistant(done()), assistant(turn(20)), assistant(done()), assistant(done())]
    )
    result, _ = await harness.run()
    assert result.outcome == "success" and result.steps == 4


async def test_two_dones_in_one_reply_still_need_a_fresh_look(harness) -> None:
    harness.llm.script.extend([assistant(done(), done()), assistant(done())])
    result, _ = await harness.run()
    assert result.outcome == "success" and result.steps == 2


async def test_done_false_gives_up(harness) -> None:
    harness.llm.script.append(assistant(done(False, "看不到杯子")))
    result, _ = await harness.run()
    assert (result.outcome, result.success, result.summary) == ("gave_up", False, "看不到杯子")
    assert result.stop_sent and last_message_is_stop(harness.sim)


# --------------------------------------------------------------------------- failures fed back


async def test_skill_failure_is_fed_back_to_the_model(harness) -> None:
    harness.sim.injection.fail[1] = {"state": "failed", "reason": "stall"}
    harness.llm.script.extend([assistant(drive(0.5)), assistant(turn(30)), assistant(done()), assistant(done())])
    result, mission = await harness.run()
    assert result.outcome == "success"
    feedback = harness.llm.requests[1]["messages"][-1]
    payload = json.loads(tool_text(feedback).split("\n\n")[0])
    assert payload["ok"] is False and payload["state"] == "failed" and payload["detail"] == {"reason": "stall"}
    assert "stall" in tool_text(feedback)  # also in the observation's "上一个动作" line
    assert mission.records[0]["tool_calls"][0]["result"]["state"] == "failed"


async def test_hanging_skill_times_out_is_cancelled_and_reported(harness) -> None:
    harness.sim.injection.hang.add(1)
    cfg = harness.config(limits=make_limits(min_skill_timeout_s=0.3, skill_margin_s=0.0))
    harness.llm.script.extend([assistant(drive(0.1, 0.3)), assistant(done(False, "卡住了"))])
    result, _ = await harness.run(cfg)
    assert result.outcome == "gave_up"
    payload = json.loads(tool_text(harness.llm.requests[1]["messages"][-1]).split("\n\n")[0])
    assert payload["state"] == "timeout" and "取消" in payload["error"]
    skill_id = motion_skills(harness.sim)[0]["id"]
    assert {"type": "skill_cancel", "id": skill_id} in harness.sim.received
    assert harness.sim._skill is None


# --------------------------------------------------------------------------- interrupts


@pytest.mark.parametrize("kind", ["estop", "takeover"])
async def test_estop_or_takeover_ends_mission_without_asking_the_model(harness, kind: str) -> None:
    getattr(harness.sim.injection, kind).add(1)
    harness.llm.script.extend([assistant(drive(1.0)), assistant(turn(90)), assistant(done())])
    result, _ = await harness.run()
    assert result.outcome == kind and not result.success
    assert len(harness.llm.requests) == 1
    assert result.stop_sent and last_message_is_stop(harness.sim)
    assert not any(m["type"] == "estop_clear" for m in harness.sim.received)


async def test_estop_at_start_refuses_to_begin(harness) -> None:
    harness.sim.estop = True
    result, _ = await harness.run()
    assert result.outcome == "estop"
    assert harness.llm.requests == []
    assert not any(m["type"] == "mode" for m in harness.sim.received)
    assert motion_skills(harness.sim) == []


async def test_dropped_connection_ends_mission_and_still_stops(harness) -> None:
    harness.sim.injection.drop_connection.add(1)
    harness.llm.script.extend([assistant(drive(1.0)), assistant(done())])
    result, _ = await harness.run()
    assert result.outcome == "car_disconnected"
    assert result.stop_sent
    assert harness.sim._skill is None  # the reconnecting stop cancelled the orphaned skill
    assert [m["type"] for m in harness.sim.received].count("hello") == 2


# --------------------------------------------------------------------------- time, errors, cancellation


async def test_hanging_llm_hits_the_mission_timeout(harness) -> None:
    harness.llm.hang_requests = 100
    cfg = harness.config(limits=make_limits(mission_timeout_s=1.5, llm_timeout_s=60.0))
    t0 = time.monotonic()
    result, _ = await harness.run(cfg)
    assert result.outcome == "timeout"
    assert time.monotonic() - t0 < 4.0
    assert result.stop_sent and last_message_is_stop(harness.sim)


async def test_hanging_skill_bounded_by_mission_time(harness) -> None:
    harness.sim.injection.hang.add(1)
    cfg = harness.config(limits=make_limits(mission_timeout_s=1.0, min_skill_timeout_s=30.0))
    harness.llm.script.extend([assistant(drive(1.0)), assistant(done())])
    t0 = time.monotonic()
    result, _ = await harness.run(cfg)
    assert result.outcome == "timeout"
    assert time.monotonic() - t0 < 3.0
    assert result.stop_sent and harness.sim._skill is None


async def test_llm_error_still_stops_the_car(harness) -> None:
    harness.llm.fail_statuses.append(400)
    result, _ = await harness.run()
    assert result.outcome == "llm_error" and "400" in result.summary
    assert result.stop_sent and last_message_is_stop(harness.sim)


async def test_cancelling_mid_skill_sends_stop(harness) -> None:
    harness.sim.injection.hang.add(1)
    harness.llm.script.append(assistant(drive(1.0)))
    mission, car, llm = harness.mission(harness.config())
    task = asyncio.create_task(mission.run("去找红色的杯子"))
    for _ in range(300):
        if harness.sim._skill is not None:
            break
        await asyncio.sleep(0.01)
    assert harness.sim._skill is not None and harness.sim._skill["name"] == "drive_for"
    skill_id = harness.sim._skill["id"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await car.close()
    await llm.close()
    assert mission.result is not None and mission.result.outcome == "cancelled"
    assert mission.result.stop_sent
    assert {"type": "skill_cancel", "id": skill_id} in harness.sim.received
    assert harness.sim._skill is None and last_message_is_stop(harness.sim)


# --------------------------------------------------------------------------- model mistakes


async def test_only_one_motion_per_reply(harness) -> None:
    harness.llm.script.extend(
        [
            assistant(drive(0.3), turn(90), tool_call("say", {"text": "出发"})),
            assistant(done()),
            assistant(done()),
        ]
    )
    result, mission = await harness.run()
    assert result.outcome == "success"
    assert [m["name"] for m in motion_skills(harness.sim)] == ["drive_for"]
    results = [c["result"] for c in mission.records[0]["tool_calls"]]
    assert results[1]["skipped"] is True
    assert harness.said == ["出发"]


async def test_invalid_calls_are_never_executed_and_retries_are_bounded(harness) -> None:
    bad = [
        assistant(tool_call("exec", {"code": "import os"})),
        assistant(tool_call("drive_for", "{broken json")),
        assistant(tool_call("drive_for", {"distance_m": "fast", "reason": "x"})),
        assistant(head_to(42)),
    ]
    harness.llm.script.extend(bad)
    cfg = harness.config(limits=make_limits(max_corrections=3))
    result, mission = await harness.run(cfg)
    assert result.outcome == "model_misbehaving"
    assert motion_skills(harness.sim) == []
    assert len(harness.llm.requests) == 4
    errors = [c["tool_calls"][0]["result"]["error"] for c in mission.records]
    assert "没有名为" in errors[0] and "JSON" in errors[1] and "数字" in errors[2] and "42" in errors[3]


async def test_reply_without_tool_calls_gets_a_correction_with_image(harness) -> None:
    harness.llm.script.extend(
        [assistant(content="我觉得应该往前走"), assistant(drive(0.3)), assistant(done()), assistant(done())]
    )
    result, _ = await harness.run()  # image_in="tool" by default
    assert result.outcome == "success"
    correction = harness.llm.requests[1]["messages"][-1]
    assert correction["role"] == "user"
    assert NO_TOOL_TEXT in tool_text(correction)
    assert any(p.get("type") == "image_url" for p in correction["content"])


async def test_arrow_must_exist_on_the_last_image(harness) -> None:
    cfg = harness.config()
    cfg.arrows = type(cfg.arrows)(count=5)
    harness.llm.script.extend([assistant(head_to(7)), assistant(done(False, "x"))])
    result, mission = await harness.run(cfg)
    assert "7" in mission.records[0]["tool_calls"][0]["result"]["error"]
    assert motion_skills(harness.sim) == []


# --------------------------------------------------------------------------- budgets


async def test_distance_budget_shrinks_then_refuses(harness) -> None:
    cfg = harness.config(limits=make_limits(max_total_distance_m=0.8))
    harness.llm.script.extend(
        [assistant(drive(0.5)), assistant(drive(0.5)), assistant(drive(0.5)), assistant(done(False, "没距离了"))]
    )
    result, mission = await harness.run(cfg)
    assert [m["args"]["distance_m"] for m in motion_skills(harness.sim)] == [0.5, 0.3]
    assert result.distance_m == pytest.approx(0.8)
    third = mission.records[2]["tool_calls"][0]["result"]
    assert third["ok"] is False and "预算" in third["error"]
    assert any("预算" in n for n in mission.records[1]["tool_calls"][0]["result"]["notes"])


async def test_max_steps(harness) -> None:
    cfg = harness.config(limits=make_limits(max_steps=3))
    harness.llm.script.extend([assistant(turn(30)) for _ in range(5)])
    result, _ = await harness.run(cfg)
    assert result.outcome == "max_steps" and result.steps == 3
    assert len(harness.llm.requests) == 3


async def test_cost_budget_and_token_accounting(harness) -> None:
    cfg = harness.config(limits=make_limits(max_cost_usd=0.5))
    usage = {
        "prompt_tokens": 1_000_000,
        "completion_tokens": 100_000,
        "prompt_cache_hit_tokens": 600_000,
        "prompt_cache_miss_tokens": 400_000,
        "completion_tokens_details": {"reasoning_tokens": 80_000},
    }
    harness.llm.script.extend([{"message": assistant(turn(30)), "usage": usage} for _ in range(5)])
    result, mission = await harness.run(cfg)
    # each call costs 0.30 + 0.12 = 0.42 at the high price: two calls exceed $0.50
    assert result.outcome == "cost_budget" and len(harness.llm.requests) == 2
    u = result.usage
    assert (u["calls"], u["prompt_tokens"], u["completion_tokens"]) == (2, 2_000_000, 200_000)
    assert (u["cache_hit_tokens"], u["reasoning_tokens"]) == (1_200_000, 160_000)
    assert u["usd_low"] == pytest.approx(2 * (0.15 + 0.06))
    assert u["usd_high"] == pytest.approx(2 * (0.30 + 0.12))
    assert mission.records[1]["cost"]["total_usd_high"] == pytest.approx(0.84)


# --------------------------------------------------------------------------- conversation on the wire


def check_tool_ids_answered(messages: list[dict]) -> None:
    """Every tool_call id is answered by exactly one tool message before the next assistant turn."""
    for i, msg in enumerate(messages):
        if msg.get("role") != "assistant" or not msg.get("tool_calls"):
            continue
        ids = [c["id"] for c in msg["tool_calls"]]
        answers = []
        for later in messages[i + 1 :]:
            if later.get("role") == "assistant":
                break
            if later.get("role") == "tool":
                answers.append(later["tool_call_id"])
        assert sorted(answers) == sorted(ids)


@pytest.mark.parametrize("image_in", ["tool", "user"])
async def test_reasoning_content_echoed_unchanged(harness, image_in: str) -> None:
    script = [
        assistant(turn(30), reasoning="R1：目标可能在左边，先左转看看。"),
        assistant(tool_call("say", {"text": "在找"}), turn(-60), reasoning="R2：左边没有，向右转。"),
        assistant(head_to(3, 0.4), reasoning="R3：看到了，在 3 号箭头方向。"),
        assistant(tool_call("look", {"detail": "high", "reason": "看清楚"}), reasoning="R4：要看清楚。"),
        assistant(done(), reasoning="R5：到了。"),
        assistant(done(), reasoning="R6：确认。"),
    ]
    harness.llm.script.extend(script)
    cfg = harness.config(image_in=image_in, keep_images=2)
    result, mission = await harness.run(cfg)
    assert result.outcome == "success"
    requests, sent = harness.llm.requests, harness.llm.assistant_messages
    assert len(requests) == len(sent) == 6
    for n in range(len(sent) - 1):
        nxt = requests[n + 1]["messages"]
        assistants = [m for m in nxt if m.get("role") == "assistant"]
        # every earlier reply is present, byte for byte, in order
        assert [json.dumps(m, ensure_ascii=False) for m in assistants] == [
            json.dumps(m, ensure_ascii=False) for m in sent[: n + 1]
        ]
        check_tool_ids_answered(nxt)
    for req in requests:
        assert images_in(req) <= 2
        assert req["messages"][0]["role"] == "system"
    assert images_in(requests[-1]) == 2
    # look(detail=high) asked for a high-detail image next
    newest_image = [
        p for m in requests[4]["messages"] if isinstance(m.get("content"), list) for p in m["content"]
        if p.get("type") == "image_url"
    ][-1]
    assert newest_image["image_url"]["detail"] == "high"
    last = requests[1]["messages"]
    if image_in == "tool":
        assert last[-1]["role"] == "tool" and isinstance(last[-1]["content"], list)
    else:
        assert last[-2]["role"] == "tool" and isinstance(last[-2]["content"], str)
        assert last[-1]["role"] == "user" and images_in({"messages": [last[-1]]}) == 1


async def test_run_directory_contents_and_no_secrets(harness) -> None:
    harness.llm.script.extend([assistant(head_to(4, 0.5), reasoning="想"), assistant(done()), assistant(done())])
    result, _ = await harness.run()
    run_dir = harness.tmp_path / "runs"
    (run,) = list(run_dir.iterdir())
    assert str(run) == result.run_dir
    names = sorted(p.name for p in run.iterdir())
    for expected in ("meta.json", "summary.json", "conversation.json", "step_001.json", "step_003.json",
                     "obs_000_raw.jpg", "obs_000_annotated.jpg", "obs_002_annotated.jpg"):
        assert expected in names
    step = json.loads((run / "step_001.json").read_text())
    assert step["observation"]["image_annotated"] == "obs_000_annotated.jpg"
    assert "候选方向" in step["observation"]["text"]
    assert step["response"]["message"]["reasoning_content"] == "想"
    assert step["tool_calls"][0]["result"]["state"] == "succeeded"
    assert set(step["timings"]) >= {"llm_s", "step_s"} and step["response"]["usage"]["prompt_tokens"] > 0
    meta = json.loads((run / "meta.json").read_text())
    assert meta["instruction"] == "去找红色的杯子" and meta["config"]["api_key_set"] is True
    for path in run.iterdir():
        data = path.read_bytes()
        assert TEST_KEY.encode() not in data
        if path.suffix == ".json":
            assert b"base64," not in data
    conversation = json.loads((run / "conversation.json").read_text())
    urls = [p["image_url"]["url"] for m in conversation if isinstance(m.get("content"), list)
            for p in m["content"] if p.get("type") == "image_url"]
    assert urls[0] == "obs_000_annotated.jpg"


async def test_rejected_tool_images_fall_back_to_user_messages(harness) -> None:
    harness.llm.reject_tool_images = True
    harness.llm.script.extend(
        [assistant(turn(30), reasoning="R1"), assistant(drive(0.3), reasoning="R2"), assistant(done()), assistant(done())]
    )
    result, mission = await harness.run()  # default image_in="tool"
    assert result.outcome == "success"
    assert mission.image_in == "user" and "string" in mission.image_fallback
    requests, sent = harness.llm.requests, harness.llm.assistant_messages
    assert len(requests) == 5 and len(sent) == 4  # one rejected request, retried once
    for req in requests[2:]:
        assert not any(m["role"] == "tool" and isinstance(m["content"], list) for m in req["messages"])
        assert 1 <= images_in(req) <= 2
        check_tool_ids_answered(req["messages"])
    assistants = [m for m in requests[-1]["messages"] if m["role"] == "assistant"]
    assert [json.dumps(m, ensure_ascii=False) for m in assistants] == [
        json.dumps(m, ensure_ascii=False) for m in sent[:3]
    ]
    summary = json.loads((harness.tmp_path / "runs").glob("*/summary.json").__next__().read_text())
    assert summary["image_in"] == "user" and summary["image_fallback"]


async def test_other_400s_are_not_retried_as_image_problems(harness) -> None:
    harness.llm.script.append(assistant(turn(30)))
    harness.llm.fail_statuses.extend([])
    cfg = harness.config()
    mission, car, llm = harness.mission(cfg)
    harness.llm.script.append(assistant(done()))
    # first request has no tool messages, so a 400 there must surface as llm_error
    harness.llm.fail_statuses.append(400)
    try:
        result = await mission.run("x")
    finally:
        await car.close()
        await llm.close()
    assert result.outcome == "llm_error" and mission.image_in == "tool"
    assert len(harness.llm.requests) == 1


async def test_unwritable_log_dir_does_not_stop_the_mission(harness) -> None:
    blocker = harness.tmp_path / "not_a_dir"
    blocker.write_text("x")
    cfg = harness.config(log_dir=blocker / "runs")
    harness.llm.script.extend([assistant(done()), assistant(done())])
    result, _ = await harness.run(cfg)
    assert result.outcome == "success" and result.run_dir is None


async def test_mode_refused_ends_before_any_skill(harness) -> None:
    harness.sim.refuse_modes.add("agent")
    result, _ = await harness.run()
    assert result.outcome == "car_error" and "refused" in result.summary
    assert harness.llm.requests == [] and motion_skills(harness.sim) == []

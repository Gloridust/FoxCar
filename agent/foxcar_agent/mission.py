"""The mission loop.

stop and look -> ask the model -> validate the tool calls -> run at most one
skill -> feed the result and a fresh annotated image back -> repeat.

Safety properties:

* every await is bounded by the remaining mission time;
* a ``stop`` is sent in ``finally`` on every exit path, including task
  cancellation (Ctrl-C / SIGTERM) and exceptions;
* estop, human takeover, a mode change or a dropped connection end the
  mission immediately (the model is not asked again);
* tool arguments are validated and clamped, arrow numbers must exist on the
  last image, one motion per model reply, distance / step / time / cost budgets.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

from . import __version__
from .annotate import annotate_frame
from .car import (
    INTERRUPT_DISCONNECTED,
    INTERRUPT_ESTOP,
    INTERRUPT_MODE,
    INTERRUPT_TAKEOVER,
    CarClient,
    CarError,
)
from .config import AgentConfig
from .cost import CostTracker
from .geometry import Arrow
from .llm import DeepSeekClient, LLMError
from .prompts import (
    CONFIRM_DONE_TEXT,
    NO_TOOL_TEXT,
    banner_lines,
    observation_text,
    system_prompt,
)
from .runlog import RunLogger, redact_messages
from .tools import (
    ToolCallError,
    ToolContext,
    ValidatedCall,
    shrink_to_budget,
    skill_timeout_s,
    tool_schemas,
    validate_tool_call,
)

log = logging.getLogger(__name__)

OUTCOME_TEXT = {
    "success": "任务完成",
    "gave_up": "模型放弃了任务",
    "max_steps": "达到最大步数仍未完成",
    "timeout": "任务超时",
    "cost_budget": "估算费用达到上限",
    "estop": "急停",
    "takeover": "人工接管",
    "mode_changed": "小车被切换出 agent 模式",
    "car_disconnected": "与小车的连接断开",
    "car_error": "小车通信错误",
    "llm_error": "大模型调用失败",
    "model_misbehaving": "模型连续多次没有给出可用的工具调用",
    "cancelled": "任务被中断",
    "error": "内部错误",
}

INTERRUPT_OUTCOMES = {
    INTERRUPT_ESTOP: "estop",
    INTERRUPT_TAKEOVER: "takeover",
    INTERRUPT_MODE: "mode_changed",
    INTERRUPT_DISCONNECTED: "car_disconnected",
}


class MissionTimeout(Exception):
    pass


@dataclass
class Observation:
    no: int
    text: str
    data_url: str
    detail: str
    arrows: list[Arrow]
    telemetry: dict[str, Any]
    raw_file: str | None
    annotated_file: str | None
    duration_s: float

    def image_part(self) -> dict[str, Any]:
        return {"type": "image_url", "image_url": {"url": self.data_url, "detail": self.detail}}

    def log_dict(self) -> dict[str, Any]:
        return {
            "no": self.no,
            "text": self.text,
            "detail": self.detail,
            "image_raw": self.raw_file,
            "image_annotated": self.annotated_file,
            "telemetry": self.telemetry,
            "arrows": [a.to_dict() for a in self.arrows],
            "duration_s": round(self.duration_s, 3),
        }


@dataclass
class MissionResult:
    outcome: str
    success: bool
    summary: str
    steps: int
    distance_m: float
    duration_s: float
    usage: dict[str, Any]
    stop_sent: bool
    run_dir: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _image_count(content: Any) -> int:
    if not isinstance(content, list):
        return 0
    return sum(1 for p in content if isinstance(p, dict) and p.get("type") == "image_url")


def prune_images(messages: list[dict[str, Any]], keep: int) -> list[dict[str, Any]]:
    """Copy of ``messages`` keeping only the newest ``keep`` images.

    Older image parts are replaced by a text placeholder in a *copy* of their
    (tool or user) message. Assistant messages are passed through as the very
    same objects, so their content and ``reasoning_content`` go back unchanged.
    """
    out = list(messages)
    seen = 0
    for i in range(len(out) - 1, -1, -1):
        msg = out[i]
        if msg.get("role") == "assistant":
            continue
        n = _image_count(msg.get("content"))
        if n == 0:
            continue
        if seen + n <= keep:
            seen += n
            continue
        seen = keep
        texts = [p.get("text", "") for p in msg["content"] if isinstance(p, dict) and p.get("type") == "text"]
        texts.append("[较早的画面已省略]")
        new = {k: v for k, v in msg.items() if k != "content"}
        new["content"] = "\n".join(t for t in texts if t)
        out[i] = new
    return out


def has_tool_images(messages: list[dict[str, Any]]) -> bool:
    return any(m.get("role") == "tool" and _image_count(m.get("content")) for m in messages)


def images_to_user_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copy where images carried by tool messages move into a user message that
    follows that run of tool messages. Assistant messages are untouched."""
    out: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []

    def flush() -> None:
        if pending:
            out.append({"role": "user", "content": [{"type": "text", "text": "新画面："}, *pending]})
            pending.clear()

    for msg in messages:
        if msg.get("role") == "tool" and isinstance(msg.get("content"), list):
            parts = [p for p in msg["content"] if isinstance(p, dict)]
            texts = [p.get("text", "") for p in parts if p.get("type") == "text"]
            pending.extend(p for p in parts if p.get("type") == "image_url")
            out.append({**{k: v for k, v in msg.items() if k != "content"}, "content": "\n".join(texts)})
            continue
        if msg.get("role") != "tool":
            flush()
        out.append(msg)
    flush()
    return out


def _short_result(call: ValidatedCall, res: dict[str, Any]) -> tuple[str, str]:
    """(Chinese line for the prompt, ASCII line for the image banner)."""
    args = {k: v for k, v in call.args.items() if k != "reason"}
    arg_text = ", ".join(f"{k}={v}" for k, v in args.items())
    state = res.get("state") or ("ok" if res.get("ok") else "error")
    reason = (res.get("detail") or {}).get("reason") if isinstance(res.get("detail"), dict) else None
    dur = res.get("duration_s")
    zh = f"{call.name}({arg_text}) → {state}"
    if reason:
        zh += f"（原因：{reason}）"
    if dur is not None:
        zh += f"，用时 {dur} 秒"
    if res.get("error"):
        zh += f"；{res['error']}"
    if call.name == "head_to":
        short = f"head_to #{call.args.get('arrow')} {state}"
    else:
        short = f"{call.name} {state}"
    if reason:
        short += f" ({reason})"
    if dur is not None:
        short += f" {dur}s"
    return zh, short


class Mission:
    def __init__(
        self,
        cfg: AgentConfig,
        car: CarClient,
        llm: DeepSeekClient,
        *,
        logger: RunLogger | None = None,
        on_say: Callable[[str], None] | None = None,
        report: Callable[[str], None] | None = None,
    ) -> None:
        cfg.validate()
        self.cfg = cfg
        self.car = car
        self.llm = llm
        self.logger = logger
        self.on_say = on_say or (lambda text: print(f"[小车说] {text}", flush=True))
        self.report = report or log.info
        self.cost = CostTracker(cfg.pricing)
        self.tools = tool_schemas(cfg.limits, cfg.arrows.count)
        self.system = system_prompt(cfg)
        self.messages: list[dict[str, Any]] = []
        self.records: list[dict[str, Any]] = []
        self.said: list[str] = []
        self.step = 0
        self.obs_no = -1
        self.distance_m = 0.0
        self.arrows: dict[int, Arrow] = {}
        self.corrections = 0
        self.done_pending_step: int | None = None
        self.image_in = cfg.image_in  # may switch to "user" once if the API rejects tool images
        self.image_fallback: str | None = None
        self.result: MissionResult | None = None
        self.instruction = ""
        self._image_files: dict[str, str] = {}
        self._t0 = time.monotonic()
        self._deadline = self._t0 + cfg.limits.mission_timeout_s
        self._connected = False
        self._last_short: str | None = None

    # ------------------------------------------------------------------ time

    def _remaining(self) -> float:
        return self._deadline - time.monotonic()

    def _timeout(self, cap: float) -> float:
        remaining = self._remaining()
        if remaining <= 0:
            raise MissionTimeout()
        return min(cap, remaining)

    # ------------------------------------------------------------------ entry point

    async def run(self, instruction: str) -> MissionResult:
        lim = self.cfg.limits
        self.instruction = instruction
        self._t0 = time.monotonic()
        self._deadline = self._t0 + lim.mission_timeout_s
        if self.logger is None and self.cfg.log_dir is not None:
            try:
                self.logger = RunLogger(
                    self.cfg.log_dir,
                    instruction,
                    {
                        "version": __version__,
                        "system_prompt": self.system,
                        "tools": self.tools,
                        "config": self.cfg.snapshot(),
                        "car_url": self.car.base_url,
                    },
                )
            except OSError as exc:
                log.error("cannot create run directory under %s: %s (continuing without logs)", self.cfg.log_dir, exc)
                self.report(f"  无法创建运行记录目录（{exc}），本次不保存记录")
        outcome, summary = "error", ""
        cancelled = False
        try:
            async with asyncio.timeout(lim.mission_timeout_s + 10.0):  # backstop only
                outcome, summary = await self._run(instruction)
        except (MissionTimeout, TimeoutError):
            outcome, summary = "timeout", f"超过任务时限 {lim.mission_timeout_s:g} 秒"
        except asyncio.CancelledError:
            outcome, summary = "cancelled", OUTCOME_TEXT["cancelled"]
            cancelled = True
        except LLMError as exc:
            outcome = "timeout" if self._remaining() <= 0 else "llm_error"
            summary = str(exc)
        except CarError as exc:
            outcome = INTERRUPT_OUTCOMES.get(self.car.interrupt or "", "car_error")
            summary = str(exc)
        except Exception as exc:  # noqa: BLE001 - the car must still be stopped
            log.exception("mission failed")
            outcome, summary = "error", f"{type(exc).__name__}: {exc}"
        finally:
            stop_sent = await self._final_stop()
            self.result = self._finish(outcome, summary, stop_sent)
        if cancelled:
            raise asyncio.CancelledError()
        return self.result

    async def _final_stop(self) -> bool:
        """Stop the car whatever happened. Shielded so a second cancel cannot skip it."""
        self.car.disarm()
        if not self._connected:
            return False
        task = asyncio.ensure_future(self.car.safe_stop(timeout_s=3.0))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            log.warning("cancelled while stopping; the stop request continues in the background")
            return False

    def _finish(self, outcome: str, summary: str, stop_sent: bool) -> MissionResult:
        result = MissionResult(
            outcome=outcome,
            success=outcome == "success",
            summary=summary or OUTCOME_TEXT.get(outcome, outcome),
            steps=self.step,
            distance_m=round(self.distance_m, 3),
            duration_s=round(time.monotonic() - self._t0, 2),
            usage=self.cost.summary(),
            stop_sent=stop_sent,
            run_dir=str(self.logger.dir) if self.logger else None,
        )
        if self.logger is not None:
            try:
                self.logger.write_json(
                    "summary.json",
                    {
                        **result.to_dict(),
                        "instruction": self.instruction,
                        "image_in": self.image_in,
                        "image_fallback": self.image_fallback,
                        "said": self.said,
                        "car_hello": self.car.car_hello,
                        "car_events": list(self.car.events),
                    },
                )
                self.logger.write_json("conversation.json", redact_messages(self.messages, self._image_files))
            except OSError:
                log.exception("could not write run summary")
        return result

    # ------------------------------------------------------------------ main loop

    def _interrupt_outcome(self) -> tuple[str, str]:
        outcome = INTERRUPT_OUTCOMES.get(self.car.interrupt or "", "car_error")
        return outcome, OUTCOME_TEXT[outcome]

    async def _run(self, instruction: str) -> tuple[str, str]:
        cfg, lim, car = self.cfg, self.cfg.limits, self.car
        if not car.connected:
            await car.connect(timeout_s=self._timeout(5.0))
        self._connected = True
        telemetry = await car.wait_telemetry(self._timeout(3.0))
        if telemetry.get("estop"):
            return "estop", "小车处于急停状态，需要人工解除后再开始任务"
        await car.set_mode("agent", timeout_s=self._timeout(3.0))
        car.arm("agent")
        if car.interrupt:
            return self._interrupt_outcome()
        stopped = await car.run_skill("stop", {}, timeout_s=self._timeout(3.0))
        if car.interrupt:
            return self._interrupt_outcome()
        if not stopped.ok:
            log.warning("initial stop returned %s", stopped.state)

        obs = await self._observe(cfg.image_detail, None)
        self.messages = [
            {"role": "system", "content": self.system},
            {
                "role": "user",
                "content": [{"type": "text", "text": f"任务：{instruction}\n\n{obs.text}"}, obs.image_part()],
            },
        ]
        for step in range(1, lim.max_steps + 1):
            self.step = step
            if self._remaining() <= 0:
                return "timeout", f"超过任务时限 {lim.mission_timeout_s:g} 秒"
            if self.cost.usd_high >= lim.max_cost_usd:
                return "cost_budget", f"估算费用（高价）已达上限 ${lim.max_cost_usd:g}"
            t_step = time.monotonic()
            request = prune_images(self.messages, cfg.keep_images)
            try:
                res = await self.llm.chat(request, self.tools, timeout_s=self._timeout(lim.llm_timeout_s))
            except LLMError as exc:
                # Images inside tool results are an unverified assumption: if the API
                # rejects the request, move them into user messages once and stay there.
                if exc.status != 400 or self.image_in != "tool" or not has_tool_images(request):
                    raise
                log.warning("API rejected images in tool messages (%s); switching to user messages", exc)
                self.report(f"  API 拒绝了工具结果里的图片（{exc}），改为放在用户消息里重试")
                self.image_in = "user"
                self.image_fallback = str(exc)
                self.messages = images_to_user_messages(self.messages)
                request = prune_images(self.messages, cfg.keep_images)
                res = await self.llm.chat(request, self.tools, timeout_s=self._timeout(lim.llm_timeout_s))
            call_cost = self.cost.add(res.usage)
            message = res.message
            self.messages.append(message)  # exactly as returned, reasoning_content included
            record: dict[str, Any] = {
                "step": step,
                "observation": obs.log_dict(),
                "request": {
                    "messages": len(request),
                    "images": sum(_image_count(m.get("content")) for m in request),
                    "bytes": res.request_bytes,
                },
                "response": {
                    "id": res.response_id,
                    "model": res.model,
                    "message": message,
                    "finish_reason": res.finish_reason,
                    "latency_s": round(res.latency_s, 3),
                    "attempts": res.attempts,
                    "usage": res.usage.to_dict(),
                },
                "cost": {
                    **call_cost,
                    "total_usd_low": round(self.cost.usd_low, 6),
                    "total_usd_high": round(self.cost.usd_high, 6),
                },
            }
            self.report(f"[第 {step} 步] 模型用时 {res.latency_s:.1f} 秒")
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                self.report(f"  模型：{content.strip()[:300]}")
            calls = message.get("tool_calls")
            t_exec = time.monotonic()
            finish: tuple[str, str] | None
            new_obs: Observation | None
            try:
                if isinstance(calls, list) and calls:
                    finish, new_obs = await self._handle_calls(calls, record)
                else:
                    finish, new_obs = await self._handle_no_tool(record)
            finally:
                record["distance_m_total"] = round(self.distance_m, 3)
                record["timings"] = {
                    "llm_s": round(res.latency_s, 3),
                    "exec_and_observe_s": round(time.monotonic() - t_exec, 3),
                    "step_s": round(time.monotonic() - t_step, 3),
                }
                self._write_step(step, record)
            if finish is not None:
                return finish
            assert new_obs is not None
            obs = new_obs
        return "max_steps", f"用完 {lim.max_steps} 步仍未完成"

    def _write_step(self, step: int, record: dict[str, Any]) -> None:
        self.records.append(record)
        if self.logger is not None:
            try:
                self.logger.write_step(step, record)
            except OSError:
                log.exception("could not write step log")

    async def _handle_no_tool(self, record: dict[str, Any]) -> tuple[tuple[str, str] | None, Observation | None]:
        self.corrections += 1
        record["tool_calls"] = []
        record["note"] = "no tool call"
        if self.corrections > self.cfg.limits.max_corrections:
            return ("model_misbehaving", OUTCOME_TEXT["model_misbehaving"]), None
        obs = await self._observe(self.cfg.image_detail, ("（上一条回复没有调用工具）", "no tool call"))
        # No tool message can carry the image here, so it always goes in a user message.
        self.messages.append(
            {"role": "user", "content": [{"type": "text", "text": f"{NO_TOOL_TEXT}\n\n{obs.text}"}, obs.image_part()]}
        )
        return None, obs

    async def _handle_calls(
        self, calls: list[Any], record: dict[str, Any]
    ) -> tuple[tuple[str, str] | None, Observation | None]:
        lim = self.cfg.limits
        ctx = ToolContext(lim, dict(self.arrows), self.cfg.arrows.tof_margin_m)
        results: list[tuple[str, dict[str, Any]]] = []
        entries: list[dict[str, Any]] = []
        record["tool_calls"] = entries
        motion_done = False
        usable = False
        finish: tuple[str, str] | None = None
        next_detail = self.cfg.image_detail
        last_zh: list[str] = []
        last_short: list[str] = []
        for call in calls:
            call = call if isinstance(call, dict) else {}
            fn = call.get("function") if isinstance(call.get("function"), dict) else {}
            call_id = str(call.get("id") or "")
            entry: dict[str, Any] = {"id": call_id, "name": fn.get("name"), "arguments": fn.get("arguments")}
            entries.append(entry)
            if finish is not None:
                res: dict[str, Any] = {"ok": False, "skipped": True, "error": "任务已结束，未执行"}
                entry["result"] = res
                results.append((call_id, res))
                continue
            v = validate_tool_call(call, ctx)
            if isinstance(v, ToolCallError):
                res = {"ok": False, "error": v.error}
                entry.update(valid=False, error=v.error, result=res)
                results.append((call_id, res))
                self.report(f"  × {v.name or '?'}：{v.error}")
                continue
            usable = True
            entry.update(valid=True, args=v.args, notes=v.notes)
            if v.kind == "motion":
                if motion_done:
                    res = {"ok": False, "skipped": True, "error": "每次回复只执行一个运动动作，这个被跳过了"}
                else:
                    motion_done = True
                    self.done_pending_step = None
                    res, v = await self._run_motion(v)
                    entry["args"] = v.args
                    zh, short = _short_result(v, res)
                    last_zh.append(zh)
                    last_short.append(short)
                    if self.car.interrupt:
                        finish = self._interrupt_outcome()
            elif v.kind == "stop":
                res = await self._run_stop(v)
                zh, short = _short_result(v, res)
                last_zh.append(zh)
                last_short.append(short)
                if self.car.interrupt:
                    finish = self._interrupt_outcome()
            elif v.kind == "look":
                next_detail = v.args["detail"]
                res = {"ok": True, "message": "不移动，新画面见下"}
            elif v.kind == "say":
                self._say(v.args["text"])
                res = {"ok": True}
            else:  # done
                res, finish = self._handle_done(v)
            if v.notes:
                res.setdefault("notes", v.notes)
            entry["result"] = res
            results.append((call_id, res))

        if usable:
            self.corrections = 0
        else:
            self.corrections += 1
            if finish is None and self.corrections > lim.max_corrections:
                finish = ("model_misbehaving", OUTCOME_TEXT["model_misbehaving"])

        tool_msgs = [
            {"role": "tool", "tool_call_id": cid, "content": json.dumps(res, ensure_ascii=False)}
            for cid, res in results
        ]
        if finish is not None:
            self.messages.extend(tool_msgs)
            return finish, None
        obs = await self._observe(
            next_detail, ("；".join(last_zh), "; ".join(last_short)) if last_zh else None
        )
        if self.image_in == "tool" and tool_msgs:
            last = tool_msgs[-1]
            last["content"] = [{"type": "text", "text": f"{last['content']}\n\n{obs.text}"}, obs.image_part()]
            self.messages.extend(tool_msgs)
        else:
            self.messages.extend(tool_msgs)
            self.messages.append({"role": "user", "content": [{"type": "text", "text": obs.text}, obs.image_part()]})
        return None, obs

    def _handle_done(self, v: ValidatedCall) -> tuple[dict[str, Any], tuple[str, str] | None]:
        summary = v.args.get("summary") or ""
        if not v.args["success"]:
            self.report(f"  模型放弃：{summary}")
            return {"ok": True, "message": "任务结束（未完成）"}, ("gave_up", summary or OUTCOME_TEXT["gave_up"])
        if not self.cfg.confirm_done or (
            self.done_pending_step is not None and self.done_pending_step < self.step
        ):
            self.report(f"  模型确认完成：{summary}")
            return {"ok": True, "message": "任务完成"}, ("success", summary or OUTCOME_TEXT["success"])
        self.done_pending_step = self.step
        self.report(f"  模型认为已完成，等待确认：{summary}")
        return {"ok": True, "status": "need_confirmation", "message": CONFIRM_DONE_TEXT}, None

    async def _run_motion(self, v: ValidatedCall) -> tuple[dict[str, Any], ValidatedCall]:
        lim = self.cfg.limits
        remaining_m = lim.max_total_distance_m - self.distance_m
        fitted = shrink_to_budget(v, remaining_m, lim)
        if fitted is None:
            return (
                {
                    "ok": False,
                    "state": "rejected",
                    "error": f"本次任务的行驶距离预算（{lim.max_total_distance_m:g} 米）已用完，只能原地转向或结束任务",
                },
                v,
            )
        v = fitted
        assert v.skill is not None and v.skill_args is not None
        timeout = min(skill_timeout_s(v, lim), self._timeout(1e9))
        self.distance_m += v.distance_m  # counted before execution: conservative
        self.report(f"  执行 {v.describe()}  理由：{v.args.get('reason') or '-'}")
        out = await self.car.run_skill(v.skill, v.skill_args, timeout)
        detail = f"（{out.detail.get('reason')}）" if out.detail.get("reason") else ""
        self.report(f"  → {out.state}{detail}，{out.duration_s:.1f} 秒")
        res: dict[str, Any] = {
            "ok": out.ok,
            "state": out.state,
            "executed": {"skill": v.skill, "args": v.skill_args},
            "detail": out.detail,
            "duration_s": round(out.duration_s, 2),
        }
        if out.state == "timeout":
            res["error"] = "小车没有在预期时间内报告结果，已取消该技能并停车"
        if out.interrupt:
            res["interrupt"] = out.interrupt
        return res, v

    async def _run_stop(self, v: ValidatedCall) -> dict[str, Any]:
        self.report(f"  执行 stop  理由：{v.args.get('reason') or '-'}")
        out = await self.car.run_skill("stop", {}, timeout_s=max(0.5, min(3.0, self._remaining())))
        return {"ok": out.ok, "state": out.state, "detail": out.detail, "duration_s": round(out.duration_s, 2)}

    def _say(self, text: str) -> None:
        self.said.append(text)
        try:
            self.on_say(text)
        except Exception:  # noqa: BLE001 - output problems must not break the loop
            log.exception("say callback failed")

    # ------------------------------------------------------------------ observation

    async def _observe(self, detail: str, last: tuple[str, str] | None) -> Observation:
        cfg, lim = self.cfg, self.cfg.limits
        t0 = time.monotonic()
        # Snapshot and post-action telemetry together; telemetry must be newer than t0
        # so the numbers describe the stopped car, not the last tick of the motion.
        jpeg, telemetry = await asyncio.gather(
            self.car.snapshot(timeout_s=self._timeout(lim.snapshot_timeout_s)),
            self.car.fresh_telemetry(t0, timeout_s=self._timeout(0.5)),
        )
        tof = telemetry.get("tof_mm")
        tof_mm = float(tof) if isinstance(tof, (int, float)) and not isinstance(tof, bool) else None
        self.obs_no += 1
        elapsed = time.monotonic() - self._t0
        next_step = self.step + 1
        if last is not None:
            self._last_short = last[1]
        banner = banner_lines(
            obs_no=self.obs_no,
            next_step=next_step,
            max_steps=lim.max_steps,
            elapsed_s=elapsed,
            distance_m=self.distance_m,
            max_distance_m=lim.max_total_distance_m,
            telemetry=telemetry,
            last_short=self._last_short,
        )
        frame = await asyncio.to_thread(
            annotate_frame,
            jpeg,
            cfg.camera,
            cfg.arrows,
            banner,
            tof_mm=tof_mm,
            out_width=cfg.image_width,
        )
        self.arrows = {a.index: a for a in frame.arrows}
        text = observation_text(
            obs_no=self.obs_no,
            next_step=next_step,
            max_steps=lim.max_steps,
            elapsed_s=elapsed,
            timeout_s=lim.mission_timeout_s,
            distance_m=self.distance_m,
            max_distance_m=lim.max_total_distance_m,
            telemetry=telemetry,
            arrows=frame.arrows,
            detail=detail,
            last_action=last[0] if last else None,
        )
        raw_file = annotated_file = None
        if self.logger is not None:
            try:
                raw_file = self.logger.save_image(f"obs_{self.obs_no:03d}_raw.jpg", jpeg)
                annotated_file = self.logger.save_image(f"obs_{self.obs_no:03d}_annotated.jpg", frame.jpeg)
            except OSError:
                log.exception("could not save images")
        data_url = "data:image/jpeg;base64," + base64.b64encode(frame.jpeg).decode("ascii")
        if annotated_file:
            self._image_files[data_url] = annotated_file
        return Observation(
            no=self.obs_no,
            text=text,
            data_url=data_url,
            detail=detail,
            arrows=frame.arrows,
            telemetry=telemetry,
            raw_file=raw_file,
            annotated_file=annotated_file,
            duration_s=time.monotonic() - t0,
        )

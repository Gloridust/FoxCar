"""``--mock``: run the real clients against a local fake car and a fake DeepSeek.

``DemoPolicy`` plays the model. It cheats by reading the simulator's ground
truth for the target, but it answers through the same arrow numbers and tool
calls a real model would use, so the whole loop is exercised over real
localhost HTTP and WebSocket connections.
"""

from __future__ import annotations

import re
from typing import Any

from aiohttp import web

from ..config import AgentConfig
from .fake_car import FakeCarSim
from .fake_llm import FakeDeepSeek, assistant, tool_call

MOCK_API_KEY = "mock-offline-key"
_ARROW_RE = re.compile(r"(\d+)=([+-]\d+)°（([^）]*)）")


def _latest_texts(body: dict[str, Any]) -> list[str]:
    """Text parts of the newest non-assistant messages (after the last assistant turn)."""
    texts: list[str] = []
    for msg in reversed(body.get("messages", [])):
        if msg.get("role") == "assistant":
            break
        content = msg.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts.extend(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return texts


class DemoPolicy:
    """Greedy target seeker that talks in tool calls, like the real model should."""

    def __init__(self, sim: FakeCarSim, target: str = "red_cup", reach_m: float = 0.45) -> None:
        self.sim = sim
        self.target = target
        self.reach_m = reach_m
        self.calls = 0

    def __call__(self, body: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        texts = _latest_texts(body)
        joined = "\n".join(texts)
        arrows = [
            (int(i), float(b), "受阻" in extra) for i, b, extra in _ARROW_RE.findall(joined)
        ]
        bearing, dist = self.sim.target_bearing_distance(self.target)
        thought = f"目标方位约 {bearing:+.0f} 度，距离约 {dist:.2f} 米。"
        if dist <= self.reach_m:
            summary = f"红色的杯子就在车前约 {dist:.2f} 米处"
            if "need_confirmation" in joined:
                return assistant(tool_call("done", {"success": True, "summary": summary}), reasoning=thought + "新画面确认目标仍在正前方。")
            return assistant(
                tool_call("say", {"text": "找到红色的杯子了"}),
                tool_call("done", {"success": True, "summary": summary}),
                reasoning=thought + "已经到达目标附近。",
            )
        usable = [a for a in arrows if not a[2]]
        max_b = max((abs(a[1]) for a in arrows), default=0.0)
        calls = []
        if self.calls == 1:
            calls.append(tool_call("say", {"text": "好的，我来找红色的杯子"}))
        if not usable or abs(bearing) > max_b + 4:
            angle = max(-90.0, min(90.0, bearing))
            calls.append(
                tool_call(
                    "turn",
                    {"angle_deg": round(angle), "reason": "目标不在候选箭头范围内，先转向"},
                )
            )
            return assistant(*calls, reasoning=thought + "先原地转向。")
        best = min(usable, key=lambda a: abs(a[1] - bearing))
        step = max(0.1, min(1.0, dist - 0.35))
        calls.append(
            tool_call(
                "head_to",
                {
                    "arrow": best[0],
                    "distance_m": round(step, 2),
                    "speed_mps": 0.25,
                    "reason": f"箭头 {best[0]}（{best[1]:+.0f}°）最接近目标方向",
                },
            )
        )
        return assistant(*calls, reasoning=thought + f"选箭头 {best[0]}。")


async def _serve(app: web.Application) -> tuple[web.AppRunner, str]:
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    host, port = runner.addresses[0][:2]
    return runner, f"http://{host}:{port}"


class MockEnvironment:
    """Async context manager that serves a fake car and a fake DeepSeek on 127.0.0.1."""

    def __init__(
        self,
        cfg: AgentConfig,
        *,
        time_scale: float = 0.2,
        sim: FakeCarSim | None = None,
        llm: FakeDeepSeek | None = None,
    ) -> None:
        self.sim = sim or FakeCarSim(camera=cfg.camera, time_scale=time_scale)
        self.llm = llm or FakeDeepSeek(policy=DemoPolicy(self.sim))
        self.api_key = MOCK_API_KEY
        self.car_url = ""
        self.llm_url = ""
        self._runners: list[web.AppRunner] = []

    async def __aenter__(self) -> MockEnvironment:
        car_runner, self.car_url = await _serve(self.sim.make_app())
        self._runners.append(car_runner)
        llm_runner, self.llm_url = await _serve(self.llm.make_app())
        self._runners.append(llm_runner)
        return self

    async def __aexit__(self, *exc: object) -> None:
        for runner in reversed(self._runners):
            await runner.cleanup()
        self._runners.clear()

    def apply(self, cfg: AgentConfig) -> None:
        """Point a config at the fakes (forces the loopback LLM URL whatever the environment says)."""
        cfg.base_url = self.llm_url
        cfg.api_key = self.api_key
        cfg.car_url = self.car_url

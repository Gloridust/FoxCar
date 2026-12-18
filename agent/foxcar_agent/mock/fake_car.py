"""A fake FoxCar: kinematic simulation plus an aiohttp server speaking docs/protocol.md.

Semantics follow onboard/src (app.cpp, car/skills.cpp) as of 2026-12-19:

* a skill outside ``agent`` mode fails at once (``failed`` / ``not_agent_mode``);
* a skill during estop fails at once (``failed`` / ``estop``); estop latches
  until ``estop_clear`` and aborts the running skill (``aborted`` / ``estop``);
* a new skill aborts the running one (``aborted`` / ``replaced``);
* ``skill_cancel`` aborts it (``aborted`` / ``cancelled``);
* forward motion stops with ``failed`` / ``blocked`` when the ToF reading is
  below the stop distance (the real car uses the driving model's blocked
  probability and the reflex layer instead);
* finished skills report ``traveled_m``, ``turned_deg`` and ``elapsed_s``.

``time_scale`` < 1 makes simulated seconds pass faster (tests use 0.01).
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import math
import time
from dataclasses import dataclass, field
from typing import Any

from aiohttp import WSMsgType, web
from PIL import Image, ImageDraw

from ..config import CameraConfig
from ..geometry import CameraModel


@dataclass
class SceneObject:
    name: str
    x: float  # world metres; the car starts at (0, 0) facing +x
    y: float
    radius: float
    height: float
    color: tuple[int, int, int]


def default_scene() -> list[SceneObject]:
    return [
        SceneObject("red_cup", 2.2, 0.9, 0.05, 0.12, (220, 20, 20)),
        SceneObject("blue_box", 1.2, -0.35, 0.18, 0.30, (40, 70, 200)),
        SceneObject("green_bin", 0.6, 1.6, 0.15, 0.35, (40, 150, 60)),
    ]


@dataclass
class Injection:
    """Failure injection, applied to the n-th skill (1-based count of skills received in agent mode)."""

    fail: dict[int, dict[str, Any]] = field(default_factory=dict)  # n -> {"state": ..., "reason": ...}
    hang: set[int] = field(default_factory=set)  # never finish
    estop: set[int] = field(default_factory=set)  # estop halfway through
    takeover: set[int] = field(default_factory=set)  # human takes over halfway through
    drop_connection: set[int] = field(default_factory=set)  # close every WebSocket halfway through


class FakeCarSim:
    STOP_DISTANCE_M = 0.20
    TOF_CONE_DEG = 12.5
    TOF_MAX_M = 2.0

    def __init__(
        self,
        *,
        camera: CameraConfig | None = None,
        time_scale: float = 1.0,
        width: int = 320,
        height: int = 192,
        scene: list[SceneObject] | None = None,
        tof_present: bool = True,
        telemetry_hz: float = 10.0,
    ) -> None:
        self.camera = camera or CameraConfig()
        self.time_scale = time_scale
        self.width = width
        self.height = height
        self.scene = default_scene() if scene is None else scene
        self.tof_present = tof_present
        self.telemetry_period_s = max(0.005, (1.0 / telemetry_hz) * min(1.0, max(time_scale, 0.05)))
        self.x = 0.0
        self.y = 0.0
        self.yaw = 0.0  # rad, + = left (counter-clockwise)
        self.v = 0.0
        self.w = 0.0
        self.mode = "manual"
        self.estop = False
        self.takeover = False
        self.battery_v = 11.8
        self.odometer_m = 0.0
        self.yaw_total = 0.0  # unwrapped heading change, rad
        self.injection = Injection()
        self.refuse_modes: set[str] = set()  # modes the fake answers with ack ok=false
        self.received: list[dict[str, Any]] = []  # every client message, in order
        self.results: list[dict[str, Any]] = []  # every skill_result sent
        self.skill_count = 0
        self.snapshots = 0
        self._skill: dict[str, Any] | None = None  # {"id","name","task","progress"}
        self._clients: set[web.WebSocketResponse] = set()
        self._t0 = time.monotonic_ns()

    # ------------------------------------------------------------------ world

    def rel(self, wx: float, wy: float) -> tuple[float, float]:
        """World point -> (forward, left) relative to the car."""
        dx, dy = wx - self.x, wy - self.y
        c, s = math.cos(self.yaw), math.sin(self.yaw)
        return (c * dx + s * dy, -s * dx + c * dy)

    def target_bearing_distance(self, name: str) -> tuple[float, float]:
        obj = next(o for o in self.scene if o.name == name)
        f, l = self.rel(obj.x, obj.y)
        return math.degrees(math.atan2(l, f)), math.hypot(f, l)

    def tof_m(self) -> float | None:
        if not self.tof_present:
            return None
        best = self.TOF_MAX_M
        for obj in self.scene:
            f, l = self.rel(obj.x, obj.y)
            if f <= 0:
                continue
            bearing = math.degrees(math.atan2(l, f))
            # angular half-size of the object widens the cone a little
            half = math.degrees(math.atan2(obj.radius, math.hypot(f, l)))
            if abs(bearing) <= self.TOF_CONE_DEG + half:
                best = min(best, max(0.0, math.hypot(f, l) - obj.radius))
        return best

    def telemetry(self) -> dict[str, Any]:
        tof = self.tof_m()
        skill = None
        if self._skill is not None:
            skill = {
                "id": self._skill["id"],
                "name": self._skill["name"],
                "state": "running",
                "progress": round(self._skill["progress"], 2),
            }
        half_track = 0.163 / 2
        return {
            "type": "telemetry",
            "t_ns": time.monotonic_ns() - self._t0,
            "mode": self.mode,
            "estop": self.estop,
            "recording": False,
            "rec_session": None,
            "rec_frames": 0,
            "steer": 0.0,
            "throttle": 0.0,
            "src": "agent" if self._skill else "none",
            "takeover": self.takeover,
            "v": round(self.v, 3),
            "w": round(self.w, 3),
            "v_l": round(self.v - self.w * half_track, 3),
            "v_r": round(self.v + self.w * half_track, 3),
            "cmd_v": round(self.v, 3),
            "cmd_w": round(self.w, 3),
            "battery_v": self.battery_v,
            "tof_mm": None if tof is None else round(tof * 1000.0),
            "stall": False,
            "cam_fps": 20.0,
            "nn_fps": None,
            "nn_ms": None,
            "cpu": 0.3,
            "mem_free_mb": 60,
            "gamepad": {"connected": False, "name": None},
            "nn": None,
            "skill": skill,
        }

    def render_jpeg(self) -> bytes:
        """Synthetic camera frame of the scene, using the same pinhole model as the arrows."""
        self.snapshots += 1
        cam = CameraModel(self.camera.hfov_deg, self.camera.pitch_deg, self.camera.height_m, self.width, self.height)
        img = Image.new("RGB", (self.width, self.height), (196, 200, 206))
        draw = ImageDraw.Draw(img)
        hy = max(0.0, min(float(self.height), cam.horizon_y()))
        draw.rectangle([0, hy, self.width, self.height], fill=(128, 116, 104))
        # floor grid every 0.5 m in world coordinates, for a sense of motion
        for gx in [i * 0.5 for i in range(-8, 9)]:
            self._floor_line(draw, cam, (gx, -4.0), (gx, 4.0))
            self._floor_line(draw, cam, (-4.0, gx), (4.0, gx))
        h = self.camera.height_m
        visible = []
        for obj in self.scene:
            f, l = self.rel(obj.x, obj.y)
            if f <= 0.05:
                continue
            visible.append((math.hypot(f, l), obj, f, l))
        for _, obj, f, l in sorted(visible, key=lambda t: -t[0]):
            base = cam.project(f, l, -h)
            top = cam.project(f, l, obj.height - h)
            if base is None or top is None:
                continue
            half_w = cam.fx * obj.radius / base[2]
            draw.rectangle([base[0] - half_w, top[1], base[0] + half_w, base[1]], fill=obj.color)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        return buf.getvalue()

    def _floor_line(self, draw: ImageDraw.ImageDraw, cam: CameraModel, a: tuple, b: tuple) -> None:
        pts = []
        for i in range(21):
            t = i / 20
            wx, wy = a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t
            f, l = self.rel(wx, wy)
            if f < 0.15:
                continue
            p = cam.project_ground(f, l)
            if p is not None:
                pts.append(p)
        if len(pts) >= 2:
            draw.line(pts, fill=(112, 100, 90), width=1)

    # ------------------------------------------------------------------ messaging

    async def broadcast(self, msg: dict[str, Any]) -> None:
        text = json.dumps(msg, ensure_ascii=False)
        for ws in list(self._clients):
            if ws.closed:
                self._clients.discard(ws)
                continue
            with contextlib.suppress(ConnectionError, RuntimeError):
                await ws.send_str(text)

    async def event(self, level: str, code: str, msg: str) -> None:
        await self.broadcast({"type": "event", "level": level, "code": code, "msg": msg})

    async def handle(self, ws: web.WebSocketResponse, msg: dict[str, Any]) -> None:
        self.received.append(msg)
        kind = msg.get("type")
        if kind == "hello":
            await ws.send_str(
                json.dumps({"type": "hello", "car": "foxcar", "proto": 1, "sim": True, "version": "fake-0.1"})
            )
            await ws.send_str(json.dumps(self.telemetry()))
        elif kind == "ping":
            await ws.send_str(json.dumps({"type": "pong", "t": msg.get("t")}))
        elif kind == "mode":
            mode = msg.get("mode")
            if mode in self.refuse_modes:
                await ws.send_str(json.dumps({"type": "ack", "of": "mode", "ok": False, "error": "refused"}))
            elif mode in ("manual", "auto", "auto_steer", "agent"):
                if mode != self.mode and self.mode == "agent" and self._skill is not None:
                    await self._abort_current("aborted", "mode_changed")
                self.mode = mode
                await ws.send_str(json.dumps({"type": "ack", "of": "mode", "ok": True}))
            else:
                await ws.send_str(json.dumps({"type": "ack", "of": "mode", "ok": False, "error": "未知模式"}))
            await self.broadcast(self.telemetry())
        elif kind == "estop":
            await self.trigger_estop()
        elif kind == "estop_clear":
            self.estop = False
            await self.broadcast(self.telemetry())
        elif kind == "skill":
            await self._start_skill(msg)
        elif kind == "skill_cancel":
            if self._skill is not None and self._skill["id"] == msg.get("id"):
                await self._abort_current("aborted", "cancelled")
        elif kind == "drive":
            pass  # the fake ignores manual driving

    async def trigger_estop(self) -> None:
        self.estop = True
        self.v = self.w = 0.0
        if self._skill is not None:
            await self._abort_current("aborted", "estop")
        await self.event("error", "estop", "急停")
        await self.broadcast(self.telemetry())

    async def trigger_takeover(self) -> None:
        self.takeover = True
        if self._skill is not None:
            await self._abort_current("aborted", "takeover")
        await self.broadcast(self.telemetry())

    async def _send_result(self, sid: str, state: str, detail: dict[str, Any]) -> None:
        msg = {"type": "skill_result", "id": sid, "state": state, "detail": detail}
        self.results.append(msg)
        await self.broadcast(msg)
        await self.broadcast(self.telemetry())  # state changed: push telemetry right away

    def _progress_detail(self, skill: dict[str, Any] | None) -> dict[str, Any]:
        if skill is None:
            return {}
        return {
            "traveled_m": round(self.odometer_m - skill["odo0"], 3),
            "turned_deg": round(math.degrees(self.yaw_total - skill["yaw_total0"]), 1),
            "elapsed_s": round((time.monotonic() - skill["t0"]) / max(self.time_scale, 1e-9), 2),
            "odometry": "estimated",
        }

    async def _abort_current(self, state: str, reason: str) -> None:
        current, self._skill = self._skill, None
        self.v = self.w = 0.0
        if current is None:
            return
        task = current["task"]
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        await self._send_result(current["id"], state, {"reason": reason, **self._progress_detail(current)})

    async def _start_skill(self, msg: dict[str, Any]) -> None:
        sid = str(msg.get("id"))
        name = msg.get("name")
        args = msg.get("args") or {}
        if self.mode != "agent":
            await self._send_result(sid, "failed", {"reason": "not_agent_mode"})
            return
        if self.estop:
            await self._send_result(sid, "failed", {"reason": "estop"})
            return
        if self._skill is not None:
            await self._abort_current("aborted", "replaced")
        if name == "stop":
            self.v = self.w = 0.0
            await self._send_result(sid, "succeeded", {})
            await self.broadcast(self.telemetry())
            return
        try:
            plan = self._plan(name, args)
        except (KeyError, TypeError, ValueError) as exc:
            await self._send_result(sid, "failed", {"reason": "bad_args", "msg": str(exc)})
            return
        self.skill_count += 1
        n = self.skill_count
        self._skill = {
            "id": sid,
            "name": name,
            "task": None,
            "progress": 0.0,
            "odo0": self.odometer_m,
            "yaw_total0": self.yaw_total,
            "t0": time.monotonic(),
        }
        self._skill["task"] = asyncio.create_task(self._execute(sid, n, plan))

    @staticmethod
    def _plan(name: str, args: dict[str, Any]) -> list[tuple[float, float, float]]:
        """Segments of (duration_s, v, w)."""

        def turn_seg(angle_deg: float, w: float = 1.0) -> tuple[float, float, float]:
            rad = math.radians(float(angle_deg))
            w = abs(float(w))
            return (abs(rad) / w, 0.0, math.copysign(w, rad))

        if name == "drive_for":
            d, s = float(args["distance_m"]), abs(float(args["speed"]))
            return [(abs(d) / s, math.copysign(s, d), 0.0)]
        if name == "turn":
            return [turn_seg(args["angle_deg"], args.get("w", 1.0))]
        if name == "arc":
            d, s = float(args["distance_m"]), abs(float(args["speed"]))
            dur = abs(d) / s
            return [(dur, math.copysign(s, d), math.radians(float(args["angle_deg"])) / dur)]
        if name == "follow_model":
            return [(float(args["seconds"]), 0.8 * float(args["max_speed"]), 0.0)]
        if name == "head_to":
            d, s = float(args["distance_m"]), abs(float(args["speed"]))
            segs = []
            if abs(float(args["bearing_deg"])) > 0.5:
                segs.append(turn_seg(args["bearing_deg"]))
            segs.append((d / s, s, 0.0))
            return segs
        raise ValueError(f"unknown skill {name!r}")

    async def _execute(self, sid: str, n: int, plan: list[tuple[float, float, float]]) -> None:
        inj = self.injection
        total = sum(seg[0] for seg in plan) or 1e-6
        done_t = 0.0
        dt = 0.05
        try:
            if n in inj.fail:
                await asyncio.sleep(0.2 * self.time_scale)
                spec = inj.fail[n]
                self._skill = None
                await self._send_result(sid, spec.get("state", "failed"), {"reason": spec.get("reason", "stall")})
                return
            if n in inj.hang:
                await asyncio.Event().wait()  # until cancelled
            for duration, v, w in plan:
                t = 0.0
                while t < duration:
                    step = min(dt, duration - t)
                    await asyncio.sleep(step * self.time_scale)
                    tof = self.tof_m()
                    if v > 0 and tof is not None and tof < self.STOP_DISTANCE_M:
                        self.v = self.w = 0.0
                        current, self._skill = self._skill, None
                        await self._send_result(sid, "failed", {"reason": "blocked", **self._progress_detail(current)})
                        return
                    self.v, self.w = v, w
                    self.yaw = (self.yaw + w * step + math.pi) % (2 * math.pi) - math.pi
                    self.yaw_total += w * step
                    self.x += v * step * math.cos(self.yaw)
                    self.y += v * step * math.sin(self.yaw)
                    self.odometer_m += abs(v) * step
                    t += step
                    done_t += step
                    if self._skill is not None:
                        self._skill["progress"] = done_t / total
                    if done_t >= total / 2:
                        if n in inj.estop:
                            inj.estop.discard(n)
                            await self.trigger_estop()
                            return
                        if n in inj.takeover:
                            inj.takeover.discard(n)
                            await self.trigger_takeover()
                            return
                        if n in inj.drop_connection:
                            inj.drop_connection.discard(n)
                            for ws in list(self._clients):
                                await ws.close()
                            await asyncio.Event().wait()  # keep "driving" until cancelled
            self.v = self.w = 0.0
            current, self._skill = self._skill, None
            await self._send_result(sid, "succeeded", self._progress_detail(current))
        except asyncio.CancelledError:
            self.v = self.w = 0.0
            raise

    # ------------------------------------------------------------------ server

    async def _telemetry_loop(self, ws: web.WebSocketResponse) -> None:
        while not ws.closed:
            await asyncio.sleep(self.telemetry_period_s)
            with contextlib.suppress(ConnectionError, RuntimeError):
                await ws.send_str(json.dumps(self.telemetry()))

    async def ws_handler(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=10.0)
        await ws.prepare(request)
        self._clients.add(ws)
        ticker = asyncio.create_task(self._telemetry_loop(ws))
        try:
            async for raw in ws:
                if raw.type != WSMsgType.TEXT:
                    continue
                try:
                    msg = json.loads(raw.data)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict):
                    await self.handle(ws, msg)
        finally:
            ticker.cancel()
            self._clients.discard(ws)
        return ws

    async def snapshot_handler(self, request: web.Request) -> web.Response:
        return web.Response(body=self.render_jpeg(), content_type="image/jpeg")

    async def status_handler(self, request: web.Request) -> web.Response:
        return web.json_response(self.telemetry())

    async def shutdown(self) -> None:
        if self._skill is not None and self._skill["task"] is not None:
            self._skill["task"].cancel()
        for ws in list(self._clients):
            with contextlib.suppress(Exception):
                await ws.close()

    def make_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/ws", self.ws_handler)
        app.router.add_get("/snapshot.jpg", self.snapshot_handler)
        app.router.add_get("/api/status", self.status_handler)

        async def on_shutdown(_app: web.Application) -> None:
            await self.shutdown()

        app.on_shutdown.append(on_shutdown)
        return app

    # ------------------------------------------------------------------ helpers for tests

    def skills(self) -> list[dict[str, Any]]:
        return [m for m in self.received if m.get("type") == "skill"]

    def skill_names(self) -> list[str]:
        return [m.get("name") for m in self.skills()]

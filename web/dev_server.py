#!/usr/bin/env python3
"""FoxCar 模拟车：在 PC 上实现 docs/protocol.md v1，用来开发遥控网页。

    python web/dev_server.py --port 8080 --web-root web

依赖 aiohttp 和 Pillow。提供：静态网页、/stream.mjpg（合成画面）、/snapshot.jpg、
全部 /api/* 接口（WiFi、蓝牙、会话、模型都是假数据）、/ws（10Hz 遥测、模式、
急停锁存、300ms 看门狗、人工接管、录制计数、技能），以及简单的差速运动学。
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import io
import json
import logging
import math
import random
import re
import tarfile
import time
from pathlib import Path

from aiohttp import WSMsgType, web
from PIL import Image, ImageDraw, ImageFont

PROTO = 1
VERSION = "0.1.0-dev"
MODES = ("manual", "auto", "auto_steer", "agent")
CONTROL_HZ = 50
TELEMETRY_HZ = 10
RECORD_FPS = 20.0
RECORD_SIZE = (320, 192)
TRACK_WIDTH_M = 0.163

log = logging.getLogger("mockcar")

# 可在线修改的参数：键名和默认值与 onboard/src/common/config.cpp 里 runtime=true 的项一致。
# 值：(默认值, 最小值, 最大值)；默认值的类型决定校验方式（bool / int / float）。
CONFIG_SPEC = {
    "v_max": (0.5, 0.05, 2.0),
    "w_max": (3.0, 0.1, 10.0),
    "accel_max": (1.5, 0.1, 10.0),
    "alpha_max": (12.0, 0.5, 50.0),
    "pwm_max": (0.8, 0.1, 1.0),
    "pwm_deadband": (0.08, 0.0, 0.5),
    "watchdog_ms": (300, 50, 2000),
    "deadzone": (0.15, 0.0, 0.5),
    "takeover_release_s": (1.0, 0.0, 10.0),
    "speed_kp": (0.6, 0.0, 10.0),
    "speed_ki": (2.0, 0.0, 50.0),
    "closed_loop": (True, None, None),
    "stall_pwm": (0.35, 0.0, 1.0),
    "stall_speed": (0.03, 0.0, 0.5),
    "stall_time_s": (0.6, 0.1, 5.0),
    "battery_low_v": (10.2, 6.0, 13.0),
    "battery_cutoff_v": (9.6, 6.0, 13.0),
}

# 技能参数：True 表示必填
SKILLS = {
    "stop": {},
    "drive_for": {"distance_m": True, "speed": True},
    "turn": {"angle_deg": True, "w": False},
    "arc": {"distance_m": True, "angle_deg": True, "speed": True},
    "follow_model": {"seconds": True, "max_speed": True},
    "head_to": {"bearing_deg": True, "distance_m": True, "speed": True},
}

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
}

SESSION_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")

# 赛道中线是一个椭圆，车从 (0,0) 朝 +x 出发，正好在中线上逆时针行驶
TRACK_CENTER = (0.0, 1.9)
TRACK_A, TRACK_B = 2.6, 1.9
TRACK_HALF = 0.32
POSTS = [  # (x, y, 颜色)
    (0.0, 1.9, (240, 120, 30)),
    (4.2, 1.6, (40, 110, 230)),
    (-4.0, 2.6, (235, 200, 40)),
    (0.6, 4.9, (220, 50, 50)),
    (1.8, -1.3, (60, 190, 90)),
    (-1.9, -1.1, (240, 120, 30)),
    (3.0, 4.2, (160, 80, 200)),
    (-2.8, 4.4, (40, 110, 230)),
]


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def finite(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def wall_iso(ts=None):
    return dt.datetime.fromtimestamp(time.time() if ts is None else ts).astimezone().isoformat(timespec="seconds")


def r3(x):
    return round(float(x), 3)


class ApiError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status
        self.msg = msg


# ---------------------------------------------------------------- 合成画面


class Scene:
    """极简合成相机：地面网格、胶带赛道和几根彩色立柱，按车的位姿做透视投影。"""

    def __init__(self, width, height, hfov_deg=100.0, cam_h=0.12, pitch_deg=14.0):
        self.w, self.h = width, height
        self.f = (width / 2) / math.tan(math.radians(hfov_deg) / 2)
        self.cx, self.cy = width / 2, height / 2
        self.cam_h = cam_h
        p = math.radians(pitch_deg)
        self.cp, self.sp = math.cos(p), math.sin(p)
        self.horizon = self.cy - self.f * math.tan(p)
        self.bg = self._background()
        n = 96
        self.track = []
        for k in (-1, 1):
            a, b = TRACK_A + k * TRACK_HALF, TRACK_B + k * TRACK_HALF
            self.track.append([(TRACK_CENTER[0] + a * math.cos(2 * math.pi * i / n),
                                TRACK_CENTER[1] + b * math.sin(2 * math.pi * i / n)) for i in range(n + 1)])
        size = max(11, height // 26)
        try:
            self.font = ImageFont.load_default(size=size)
        except TypeError:  # Pillow < 10.1
            self.font = ImageFont.load_default()

    def _background(self):
        img = Image.new("RGB", (self.w, self.h))
        d = ImageDraw.Draw(img)
        hz = int(self.horizon)
        for y in range(self.h):
            if y < hz:
                t = y / max(1, hz)
                c = (int(70 + 70 * t), int(105 + 70 * t), int(150 + 60 * t))
            else:
                t = (y - hz) / max(1, self.h - hz)
                c = (int(92 - 30 * t), int(88 - 28 * t), int(80 - 26 * t))
            d.line([(0, y), (self.w, y)], fill=c)
        return img

    def _cam(self, px, py, pz, pose):
        x, y, th = pose
        dx, dy = px - x, py - y
        c, s = math.cos(th), math.sin(th)
        fwd = c * dx + s * dy
        left = -s * dx + c * dy
        up = pz - self.cam_h
        return (fwd * self.cp - up * self.sp, left, fwd * self.sp + up * self.cp)  # depth, left, up

    def _px(self, q):
        depth, left, up = q
        return (self.cx - self.f * left / depth, self.cy - self.f * up / depth)

    def _seg(self, d, a, b, pose, fill, width):
        qa, qb = self._cam(*a, pose), self._cam(*b, pose)
        near = 0.08
        if qa[0] < near and qb[0] < near:
            return
        if qa[0] < near or qb[0] < near:
            if qa[0] < near:
                qa, qb = qb, qa
            t = (qa[0] - near) / (qa[0] - qb[0])
            qb = tuple(qa[i] + t * (qb[i] - qa[i]) for i in range(3))
        d.line([self._px(qa), self._px(qb)], fill=fill, width=width)

    def render(self, st, quality=70):
        img = self.bg.copy()
        d = ImageDraw.Draw(img)
        pose = (st["x"], st["y"], st["th"])
        gx, gy = round(st["x"]), round(st["y"])
        span = 9
        for i in range(-span, span + 1):
            self._seg(d, (gx + i, gy - span, 0), (gx + i, gy + span, 0), pose, (110, 108, 98), 1)
            self._seg(d, (gx - span, gy + i, 0), (gx + span, gy + i, 0), pose, (110, 108, 98), 1)
        for line in self.track:
            for a, b in zip(line, line[1:]):
                self._seg(d, (a[0], a[1], 0), (b[0], b[1], 0), pose, (235, 235, 225), 3)
        posts = []
        for px, py, color in POSTS:
            base = self._cam(px, py, 0.0, pose)
            if 0.15 < base[0] < 20:
                posts.append((base, self._cam(px, py, 0.28, pose), color))
        for base, top, color in sorted(posts, key=lambda p: -p[0][0]):
            (bx, by), (_, ty) = self._px(base), self._px(top)
            half = max(1.0, self.f * 0.045 / base[0])
            d.rectangle([bx - half, ty, bx + half, by], fill=color, outline=(20, 20, 20))
            d.rectangle([bx - half, ty + (by - ty) * 0.35, bx + half, ty + (by - ty) * 0.5], fill=(245, 245, 245))
        stamp = time.strftime("%H:%M:%S", time.localtime()) + f".{int(time.time() * 10) % 10}"
        d.text((6, self.h - self.font.size - 6), f"FOXCAR SIM  #{st['frame']}  {stamp}", fill=(255, 255, 255),
               font=self.font, stroke_width=2, stroke_fill=(0, 0, 0))
        if st.get("estop"):
            d.text((self.w - 6, 6), "E-STOP", fill=(255, 60, 60), font=self.font, anchor="ra",
                   stroke_width=2, stroke_fill=(0, 0, 0))
        if st.get("recording"):
            d.ellipse([6, 6, 6 + self.font.size, 6 + self.font.size], fill=(230, 30, 30))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality)
        return buf.getvalue()


class Camera:
    """只在有人看视频时才渲染；所有 MJPEG 连接共享同一帧（板端也是一路编码多路分发）。"""

    def __init__(self, car, fps, size):
        self.car = car
        self.fps = fps
        self.scene = Scene(*size)
        self.clients = 0
        self.frame = None
        self.seq = 0
        self.cond = asyncio.Condition()

    async def run(self):
        loop = asyncio.get_running_loop()
        period = 1.0 / self.fps
        while True:
            t0 = time.monotonic()
            if self.clients > 0:
                jpeg = await loop.run_in_executor(None, self.scene.render, self.car.pose_snapshot())
                async with self.cond:
                    self.frame = jpeg
                    self.seq += 1
                    self.cond.notify_all()
            await asyncio.sleep(max(0.005, period - (time.monotonic() - t0)))

    async def next_frame(self, last_seq):
        async with self.cond:
            await self.cond.wait_for(lambda: self.seq != last_seq and self.frame is not None)
            return self.frame, self.seq

    async def snapshot(self):
        if self.frame is not None and self.clients > 0:
            return self.frame
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.scene.render, self.car.pose_snapshot())


# ---------------------------------------------------------------- 车辆状态


class Client:
    _next_id = 1

    def __init__(self, ws, peer):
        self.id = Client._next_id
        Client._next_id += 1
        self.ws = ws
        self.peer = peer
        self.drive_n = 0
        self.drive_last = 0.0
        self.max_gap = 0.0
        self.window_t0 = time.monotonic()
        self.was_driving = False
        self.last_cmd = (0.0, 0.0)


class Skill:
    def __init__(self, sid, name, args, car):
        self.id, self.name, self.args = sid, name, args
        self.state = "running"
        self.progress = 0.0
        self.t0 = time.monotonic()
        self.phase = 0
        self.odo_mark = car.odo
        self.th_mark = car.th
        self.th_hold = car.th
        self.ended_at = None
        self.timeout = self._estimate_timeout(car)

    def _estimate_timeout(self, car):
        a = self.args
        v_max, w_max = car.cfg["v_max"], car.cfg["w_max"]

        def drive_t(dist, speed):
            return abs(dist) / max(0.02, min(abs(speed), v_max))

        def turn_t(deg, w):
            return abs(math.radians(deg)) / max(0.1, min(abs(w), w_max))

        if self.name == "drive_for" or self.name == "arc":
            t = drive_t(a["distance_m"], a["speed"])
        elif self.name == "turn":
            t = turn_t(a["angle_deg"], a.get("w") or 1.5)
        elif self.name == "head_to":
            t = turn_t(a["bearing_deg"], 1.5) + drive_t(a["distance_m"], a["speed"])
        elif self.name == "follow_model":
            t = abs(a["seconds"])
        else:
            t = 0.5
        return t * 2 + 1.0  # 按距离和速度估算再乘 2，另加 1 秒起步余量

    def brief(self):
        return {"id": self.id, "name": self.name, "state": self.state, "progress": round(self.progress, 3)}


class MockCar:
    def __init__(self, args):
        self.args = args
        self.web_root = Path(args.web_root).resolve()
        self.cfg = {k: v[0] for k, v in CONFIG_SPEC.items()}
        self.clients: set[Client] = set()
        self.events: list[dict] = []
        self.started = time.monotonic()
        # 模式与安全
        self.mode = "manual"
        self.estop = False
        self.takeover = False
        self.takeover_last = 0.0
        self.human = (0.0, 0.0)
        self.human_t = 0.0
        self.human_client = None
        self.wd_tripped = True  # 还没收到过指令时不报看门狗
        self.wd_active = False
        self.low_batt_warned = False
        # 输出与运动学
        self.steer = self.throttle = 0.0
        self.src = "none"
        self.cmd_v = self.cmd_w = 0.0
        self.v = self.w = self.v_l = self.v_r = 0.0
        self.x = self.y = 0.0
        self.th = 0.0  # 不取模，方便技能累计转角
        self.odo = 0.0
        self.battery_base = 12.35
        self.battery_v = 12.35
        self.nn = {"steer": 0.0, "throttle": 0.0, "blocked": 0.02}
        self.nn_loaded = True
        self.model_loaded_at = wall_iso()
        self.frame_no = 0
        # 录制
        self.recording = False
        self.rec_session = None
        self.rec_frames = 0
        self.rec_t0 = 0.0
        self.rec_wall = 0.0
        self.sessions: dict[str, dict] = {}
        # 技能
        self.skill: Skill | None = None
        # 假的 WiFi 与蓝牙
        self.wifi = {"mode": "sta", "ssid": "Home", "ip": "192.168.1.50", "rssi": -52}
        self.wifi_sta = dict(self.wifi)
        self.networks = [
            {"ssid": "Home", "rssi": -52, "secure": True},
            {"ssid": "Office-2.4G", "rssi": -67, "secure": True},
            {"ssid": "Neighbor", "rssi": -81, "secure": True},
            {"ssid": "CoffeeShop", "rssi": -74, "secure": False},
        ]
        self.bt_known = {
            "E4:17:D8:2A:11:03": {"mac": "E4:17:D8:2A:11:03", "name": "GameSir-T4 Pro", "paired": True, "connected": True},
        }
        self.bt_nearby = [
            {"mac": "98:B6:E9:40:5C:21", "name": "Xbox Wireless Controller", "paired": False, "connected": False},
            {"mac": "5A:3C:11:77:E0:9F", "name": None, "paired": False, "connected": False},
            {"mac": "E4:17:D8:2A:11:03", "name": "GameSir-T4 Pro", "paired": True, "connected": True},
        ]
        self.scene_rec = Scene(*RECORD_SIZE, pitch_deg=14.0)
        self.camera = Camera(self, args.fps, args.size)
        self._seed_sessions()

    # ------------------------------------------------------------ 工具

    def emit(self, level, code, msg):
        self.events.append({"type": "event", "level": level, "code": code, "msg": msg})
        log.info("[event] %s %s: %s", level, code, msg)

    def pose_snapshot(self):
        self.frame_no += 1
        return {"x": self.x, "y": self.y, "th": self.th, "frame": self.frame_no,
                "estop": self.estop, "recording": self.recording}

    # ------------------------------------------------------------ 控制循环

    async def control_loop(self):
        period = 1.0 / CONTROL_HZ
        nxt = time.monotonic()
        while True:
            nxt += period
            self.step(period)
            if self.events:
                evs, self.events = self.events, []
                for ev in evs:
                    await self.broadcast(ev)
            delay = nxt - time.monotonic()
            if delay < -0.5:  # 卡顿太久就不追帧了
                nxt = time.monotonic()
            await asyncio.sleep(max(0.0, delay))

    def update_nn(self, now):
        """假模型：沿赛道中线做纯追踪，再加一点噪声。"""
        if not self.nn_loaded:
            self.nn = None
            return
        cx, cy = TRACK_CENTER
        phi = math.atan2((self.y - cy) / TRACK_B, (self.x - cx) / TRACK_A)
        tx = cx + TRACK_A * math.cos(phi + 0.5)
        ty = cy + TRACK_B * math.sin(phi + 0.5)
        c, s = math.cos(self.th), math.sin(self.th)
        dx, dy = tx - self.x, ty - self.y
        fwd, left = c * dx + s * dy, -s * dx + c * dy
        thr = 0.5 + 0.05 * math.sin(now * 0.7)
        if fwd <= 0.05:
            steer = math.copysign(1.0, left)
        else:
            kappa = 2 * left / max(1e-3, fwd * fwd + left * left)
            steer = kappa * max(0.15, thr * self.cfg["v_max"]) / self.cfg["w_max"]
        steer = clamp(steer + random.gauss(0, 0.015), -1, 1)
        blocked = 0.02
        for px, py, _ in POSTS:
            d = math.hypot(px - self.x, py - self.y)
            ang = math.atan2(py - self.y, px - self.x) - self.th
            ang = math.atan2(math.sin(ang), math.cos(ang))
            if d < 0.8 and abs(ang) < 0.35:
                blocked = max(blocked, clamp(1.2 - d * 1.4, 0.02, 0.98))
        self.nn = {"steer": r3(steer), "throttle": r3(thr), "blocked": r3(blocked)}

    def step(self, dt_s):
        now = time.monotonic()
        cfg = self.cfg
        self.update_nn(now)

        human_fresh = self.human_t > 0 and (now - self.human_t) <= cfg["watchdog_ms"] / 1000.0
        hs, ht = self.human if human_fresh else (0.0, 0.0)
        human_active = human_fresh and max(abs(hs), abs(ht)) > cfg["deadzone"]

        steer = thr = 0.0
        src = "none"
        uses_human = False
        if self.mode == "manual":
            uses_human = True
            if human_fresh:
                steer, thr, src = hs, ht, "web"
        elif self.mode == "auto":
            if self.nn:
                steer, thr, src = self.nn["steer"], self.nn["throttle"], "nn"
        elif self.mode == "auto_steer":
            uses_human = True  # 油门来自人
            if self.nn:
                steer, thr, src = self.nn["steer"], ht, "nn"
        elif self.mode == "agent":
            if self.skill and self.skill.state == "running":
                steer, thr = self.skill_step(now)
                src = "agent"

        # 人工接管（auto / auto_steer / agent）
        if self.mode != "manual":
            if human_active:
                if not self.takeover:
                    self.emit("info", "takeover", "人工接管")
                self.takeover = True
                self.takeover_last = now
            elif self.takeover and now - self.takeover_last > cfg["takeover_release_s"]:
                self.takeover = False
                self.emit("info", "takeover_end", "交还自动驾驶")
            if self.takeover:
                steer, thr, src = hs, ht, ("web" if human_fresh else "none")
                uses_human = True
        else:
            self.takeover = False

        # 看门狗：生效的人工来源超过 watchdog_ms 没有新指令
        self.wd_active = uses_human and not human_fresh
        if self.human_t > 0 and not human_fresh and not self.wd_tripped:
            self.wd_tripped = True
            if uses_human:
                self.emit("warn", "watchdog", f"网页指令超时（>{cfg['watchdog_ms']}ms），已停车")

        # 急停锁存：任何模式都输出零
        if self.estop:
            steer = thr = 0.0
            src = "none"

        # 低电压
        if self.battery_v < cfg["battery_cutoff_v"]:
            steer = thr = 0.0
        if self.battery_v < cfg["battery_low_v"]:
            thr *= 0.5
            if not self.low_batt_warned:
                self.low_batt_warned = True
                self.emit("warn", "battery_low", f"电池电压低（{self.battery_v:.1f}V），已限速")

        self.steer, self.throttle, self.src = clamp(steer, -1, 1), clamp(thr, -1, 1), src

        # 限幅与斜坡
        tv = self.throttle * cfg["v_max"]
        tw = self.steer * cfg["w_max"]
        if self.estop:
            self.cmd_v = self.cmd_w = 0.0
        else:
            self.cmd_v += clamp(tv - self.cmd_v, -cfg["accel_max"] * dt_s, cfg["accel_max"] * dt_s)
            self.cmd_w += clamp(tw - self.cmd_w, -cfg["alpha_max"] * dt_s, cfg["alpha_max"] * dt_s)

        # 车体：一阶滞后 + 编码器噪声
        k = dt_s / 0.12
        v = self.v + (self.cmd_v - self.v) * k
        w = self.w + (self.cmd_w - self.w) * k
        half = TRACK_WIDTH_M / 2
        vl, vr = v - w * half, v + w * half
        if abs(self.cmd_v) + abs(self.cmd_w) > 1e-3:
            vl += random.gauss(0, 0.004)
            vr += random.gauss(0, 0.004)
        elif abs(vl) < 0.002 and abs(vr) < 0.002:
            vl = vr = 0.0
        self.v_l, self.v_r = vl, vr
        self.v, self.w = (vl + vr) / 2, (vr - vl) / TRACK_WIDTH_M
        self.th += self.w * dt_s
        self.x += self.v * math.cos(self.th) * dt_s
        self.y += self.v * math.sin(self.th) * dt_s
        self.odo += abs(self.v) * dt_s

        load = abs(self.v) / max(0.05, cfg["v_max"]) + 0.2 * abs(self.w) / max(0.1, cfg["w_max"])
        self.battery_base -= 0.00004 * load * dt_s * CONTROL_HZ / 50
        self.battery_v = self.battery_base - 0.25 * load + random.gauss(0, 0.01)

        if self.recording:
            self.rec_frames = int((now - self.rec_t0) * RECORD_FPS)
        if self.skill and self.skill.state != "running" and self.skill.ended_at and now - self.skill.ended_at > 3.0:
            self.skill = None

    # ------------------------------------------------------------ 技能

    def finish_skill(self, state, detail):
        sk = self.skill
        if not sk or sk.state != "running":
            return
        sk.state = state
        sk.ended_at = time.monotonic()
        if state == "succeeded":
            sk.progress = 1.0
        self.events.append({"type": "skill_result", "id": sk.id, "name": sk.name, "state": state, "detail": detail})
        log.info("[skill] %s %s -> %s %s", sk.id, sk.name, state, json.dumps(detail, ensure_ascii=False))

    def skill_step(self, now):
        sk, a, cfg = self.skill, self.skill.args, self.cfg
        v_max, w_max = cfg["v_max"], cfg["w_max"]
        elapsed = now - sk.t0
        if elapsed > sk.timeout:
            self.finish_skill("failed", {"reason": "timeout"})
            return 0.0, 0.0
        if sk.name == "stop":
            self.finish_skill("succeeded", {})
            return 0.0, 0.0
        if sk.name == "follow_model":
            sk.progress = clamp(elapsed / max(0.1, a["seconds"]), 0, 1)
            if elapsed >= a["seconds"]:
                self.finish_skill("succeeded", {"distance_m": r3(self.odo - sk.odo_mark)})
                return 0.0, 0.0
            if not self.nn:
                self.finish_skill("failed", {"reason": "no_model"})
                return 0.0, 0.0
            return self.nn["steer"], min(self.nn["throttle"], abs(a["max_speed"]) / v_max)
        turning = sk.name == "turn" or (sk.name == "head_to" and sk.phase == 0)
        if turning:
            ang = math.radians(a["angle_deg"] if sk.name == "turn" else a["bearing_deg"])
            w_lim = abs(a.get("w") or 1.5)
            turned = self.th - sk.th_mark
            remaining = abs(ang) - turned * math.copysign(1, ang)
            if sk.name == "turn":
                sk.progress = clamp(1 - remaining / max(1e-3, abs(ang)), 0, 1)
            else:
                sk.progress = 0.3 * clamp(1 - remaining / max(1e-3, abs(ang)), 0, 1)
            if remaining <= 0.03:
                if sk.name == "turn":
                    self.finish_skill("succeeded", {"angle_deg": round(math.degrees(turned), 1)})
                    return 0.0, 0.0
                sk.phase = 1
                sk.odo_mark = self.odo
                sk.th_hold = self.th
                return 0.0, 0.0
            w = math.copysign(min(w_lim, w_max, max(0.4, remaining * 3.0)), ang)
            return w / w_max, 0.0
        # 直行（drive_for、head_to 第二段）或圆弧
        dist, speed = a["distance_m"], abs(a["speed"])
        target = abs(dist)
        done = self.odo - sk.odo_mark
        frac = clamp(done / max(1e-3, target), 0, 1)
        sk.progress = 0.3 + 0.7 * frac if sk.name == "head_to" else frac
        if done >= target - 0.005:
            self.finish_skill("succeeded", {"distance_m": r3(math.copysign(done, dist))})
            return 0.0, 0.0
        v = min(speed, v_max, max(0.06, (target - done) * 2.5))
        thr = math.copysign(v / v_max, dist)
        if sk.name == "arc":
            w = math.radians(a["angle_deg"]) / (target / max(0.02, min(speed, v_max)))
            return clamp(w / w_max, -1, 1), thr
        err = sk.th_hold - self.th
        return clamp(2.5 * err / w_max, -1, 1), thr

    def start_skill(self, msg):
        sid = msg.get("id")
        name = msg.get("name")
        args = msg.get("args") or {}
        if not isinstance(sid, str) or not sid:
            self.emit("error", "bad_message", "skill 缺少 id")
            return
        if self.skill and self.skill.state == "running":
            self.finish_skill("aborted", {"reason": "replaced"})
        sk = None
        reason = None
        if self.mode != "agent":
            reason = "not_agent_mode"
        elif self.estop:
            reason = "estop"
        elif name not in SKILLS:
            reason = f"未知技能 {name}"
        elif not isinstance(args, dict):
            reason = "bad_args"
        else:
            for key, required in SKILLS[name].items():
                if key in args and args[key] is not None and not finite(args[key]):
                    reason = f"bad_args: {key}"
                elif required and key not in args:
                    reason = f"bad_args: 缺少 {key}"
        if reason is None:
            try:
                sk = Skill(sid, name, args, self)
            except (KeyError, TypeError, ValueError) as e:
                reason = f"bad_args: {e}"
        if reason is not None:
            self.events.append({"type": "skill_result", "id": sid, "name": name, "state": "failed",
                                "detail": {"reason": reason}})
            log.info("[skill] %s %s rejected: %s", sid, name, reason)
            return
        self.skill = sk
        log.info("[skill] %s %s start %s (timeout %.1fs)", sid, name, json.dumps(args, ensure_ascii=False), sk.timeout)

    # ------------------------------------------------------------ 录制与会话

    def _session_payload(self, sid, frames, created_ts, seed):
        """生成会话的 meta.json、log.jsonl 和一张复用的 JPEG（所有帧共用，省内存）。"""
        rnd = random.Random(seed)
        st = {"x": rnd.uniform(-1, 1), "y": rnd.uniform(-0.5, 0.5), "th": rnd.uniform(-0.5, 0.5),
              "frame": 0, "estop": False, "recording": False}
        jpeg = self.scene_rec.render(st, quality=85)
        meta = {
            "schema": 1, "session": sid, "car_id": "foxcar-1", "sim": True,
            "created_wall": wall_iso(created_ts), "created_mono_ns": int(seed * 1e9),
            "software": {"foxcar": VERSION, "git": "mock"},
            "camera": {"sensor": "sim", "width": RECORD_SIZE[0], "height": RECORD_SIZE[1], "fps": RECORD_FPS,
                       "crop": [72, 0, 2232, 1296], "hfov_deg": None},
            "vehicle": {"wheel_diameter_m": 0.065, "track_width_m": TRACK_WIDTH_M, "v_max": self.cfg["v_max"],
                        "w_max": self.cfg["w_max"], "counts_per_rev": 211.2},
            "notes": "dev_server.py 生成的假数据",
        }
        lines = []
        t_ns = int(seed * 1e9)
        for i in range(frames):
            s = round(0.4 * math.sin(i / 37.0), 3)
            th = round(0.35 + 0.1 * math.sin(i / 53.0), 3)
            v = round(th * 0.5, 3)
            lines.append(json.dumps({
                "i": i, "t_ns": t_ns + i * 50_000_000, "frame": f"frames/{i:09d}.jpg",
                "mode": "manual", "src": "web", "takeover": False, "steer": s, "throttle": th,
                "cmd_v": v, "cmd_w": round(s * 3.0, 3), "v_l": v, "v_r": v, "v": v, "w": round(s * 2.5, 3),
                "enc_l": i * 30, "enc_r": i * 30, "pwm_l": round(th * 0.8, 3), "pwm_r": round(th * 0.8, 3),
                "raw": {"lx": -s, "ly": 0.0, "rx": 0.0, "ry": th, "lt": 0.0, "rt": 0.0},
                "nn_steer": None, "nn_throttle": None, "nn_blocked": None,
                "battery_v": 12.1, "tof_mm": None, "stall": False, "event": None,
            }, separators=(",", ":")))
        log_bytes = ("\n".join(lines) + "\n").encode() if lines else b""
        meta_bytes = json.dumps(meta, ensure_ascii=False, indent=2).encode()

        def member(n):
            return 512 + (n + 511) // 512 * 512

        total = member(0) * 2 + member(len(meta_bytes)) + member(len(log_bytes)) + frames * member(len(jpeg)) + 1024
        total = (total + 10239) // 10240 * 10240
        return {"jpeg": jpeg, "meta": meta_bytes, "log": log_bytes, "bytes": total}

    def add_session(self, sid, frames, created_ts, duration_s):
        payload = self._session_payload(sid, frames, created_ts, seed=created_ts % 100000)
        self.sessions[sid] = {"id": sid, "frames": frames, "created": wall_iso(created_ts),
                              "duration_s": round(duration_s, 1), "created_ts": created_ts, **payload}

    def _seed_sessions(self):
        yesterday = time.time() - 86400
        day = dt.date.fromtimestamp(yesterday).isoformat()
        self.add_session(f"{day}_001", 600, yesterday - 3600, 30.0)
        self.add_session(f"{day}_002", 1450, yesterday - 1800, 72.5)

    def new_session_id(self):
        day = dt.date.today().isoformat()
        n = 1
        while f"{day}_{n:03d}" in self.sessions:
            n += 1
        return f"{day}_{n:03d}"

    def set_recording(self, on):
        if on and not self.recording:
            self.recording = True
            self.rec_session = self.new_session_id()
            self.rec_frames = 0
            self.rec_t0 = time.monotonic()
            self.rec_wall = time.time()
            self.emit("info", "record_start", f"开始录制 {self.rec_session}")
        elif not on and self.recording:
            self.recording = False
            dur = time.monotonic() - self.rec_t0
            self.add_session(self.rec_session, self.rec_frames, self.rec_wall, dur)
            self.emit("info", "record_stop", f"录制结束 {self.rec_session}，{self.rec_frames} 帧")

    def session_list(self):
        out = []
        for s in sorted(self.sessions.values(), key=lambda s: s["created_ts"], reverse=True):
            out.append({"id": s["id"], "frames": s["frames"], "bytes": s["bytes"], "created": s["created"],
                        "duration_s": s["duration_s"], "active": False})
        if self.recording:
            out.insert(0, {"id": self.rec_session, "frames": self.rec_frames, "bytes": self.rec_frames * 9000,
                           "created": wall_iso(self.rec_wall),
                           "duration_s": round(time.monotonic() - self.rec_t0, 1), "active": True})
        return out

    # ------------------------------------------------------------ 遥测

    def telemetry(self):
        jitter = random.uniform(-0.3, 0.2)
        return {
            "type": "telemetry", "t_ns": time.monotonic_ns(), "mode": self.mode, "estop": self.estop,
            "recording": self.recording, "rec_session": self.rec_session, "rec_frames": self.rec_frames,
            "steer": r3(self.steer), "throttle": r3(self.throttle), "src": self.src, "takeover": self.takeover,
            "v": r3(self.v), "w": r3(self.w), "v_l": r3(self.v_l), "v_r": r3(self.v_r),
            "cmd_v": r3(self.cmd_v), "cmd_w": r3(self.cmd_w), "battery_v": round(self.battery_v, 2),
            "tof_mm": None, "stall": False, "cam_fps": round(RECORD_FPS + jitter, 1),
            "nn_fps": round(19.8 + jitter, 1) if self.nn else None,
            "nn_ms": round(12.5 + random.uniform(-0.8, 0.8), 1) if self.nn else None,
            "cpu": round(random.uniform(0.35, 0.5), 2), "mem_free_mb": 61,
            "gamepad": {"connected": False, "name": None},
            "nn": dict(self.nn) if self.nn else None,
            "skill": self.skill.brief() if self.skill else None,
            # 以下字段不在 protocol.md 里，与 onboard 守护进程一致
            "rec_dropped": 0, "battery_low": self.battery_v < self.cfg["battery_low_v"], "watchdog": self.wd_active,
            "temp_c": round(52 + random.uniform(-0.5, 0.5), 1),
            "pose": {"x": r3(self.x), "y": r3(self.y), "theta": r3(self.th)},
        }

    async def telemetry_loop(self):
        period = 1.0 / TELEMETRY_HZ
        while True:
            t0 = time.monotonic()
            if self.clients:
                await self.broadcast(self.telemetry())
            await asyncio.sleep(max(0.0, period - (time.monotonic() - t0)))

    async def broadcast(self, msg):
        text = json.dumps(msg, ensure_ascii=False)
        clients = list(self.clients)
        results = await asyncio.gather(*(asyncio.wait_for(c.ws.send_str(text), 1.0) for c in clients),
                                       return_exceptions=True)
        for c, res in zip(clients, results):
            if isinstance(res, Exception):
                log.info("[ws] #%d %s 发送失败（%s），断开", c.id, c.peer, type(res).__name__)
                self.clients.discard(c)
                asyncio.ensure_future(c.ws.close())

    async def rate_logger(self):
        while True:
            await asyncio.sleep(2.0)
            now = time.monotonic()
            for c in list(self.clients):
                span = max(1e-3, now - c.window_t0)
                n, gap = c.drive_n, c.max_gap
                c.drive_n, c.max_gap, c.window_t0 = 0, 0.0, now
                if n:
                    log.info("[drive] #%d %s %.1f Hz（最大间隔 %d ms）steer=%+.2f throttle=%+.2f",
                             c.id, c.peer, n / span, gap * 1000, *c.last_cmd)
                    c.was_driving = True
                elif c.was_driving:
                    log.info("[drive] #%d %s 停止发送（0 Hz）", c.id, c.peer)
                    c.was_driving = False

    # ------------------------------------------------------------ WebSocket

    async def ws_handler(self, request):
        ws = web.WebSocketResponse(max_msg_size=64 * 1024)
        await ws.prepare(request)
        client = Client(ws, request.remote or "?")
        self.clients.add(client)
        log.info("[ws] #%d %s 已连接（共 %d 个）", client.id, client.peer, len(self.clients))
        await ws.send_str(json.dumps(self.hello_msg()))
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    await self.on_message(client, msg.data)
                elif msg.type == WSMsgType.ERROR:
                    break
        finally:
            self.clients.discard(client)
            if self.human_client is client:
                self.human_client = None
            log.info("[ws] #%d %s 已断开", client.id, client.peer)
        return ws

    def hello_msg(self):
        # protocol.md 的字段之外，car_id 和 caps 与 onboard 守护进程一致
        return {"type": "hello", "car": "foxcar", "proto": PROTO, "sim": True, "version": VERSION,
                "car_id": "foxcar-sim",
                "caps": {"camera": True, "motors": True, "encoders": True, "model": self.nn_loaded,
                         "v_max": self.cfg["v_max"], "w_max": self.cfg["w_max"]}}

    async def reply(self, client, msg):
        try:
            await client.ws.send_str(json.dumps(msg, ensure_ascii=False))
        except Exception:
            pass

    async def on_message(self, client, text):
        try:
            m = json.loads(text)
        except ValueError:
            await self.reply(client, {"type": "error", "error": "不是合法的 JSON"})
            return
        if not isinstance(m, dict):
            return
        t = m.get("type")
        if self.args.verbose and t != "drive":
            log.info("[ws] #%d <- %s", client.id, text[:200])
        if t == "drive":
            s, th = m.get("steer"), m.get("throttle")
            if not (finite(s) and finite(th)):
                await self.reply(client, {"type": "event", "level": "error", "code": "bad_message",
                                          "msg": "drive 的 steer/throttle 必须是数字"})
                return
            now = time.monotonic()
            if client.drive_last:
                client.max_gap = max(client.max_gap, now - client.drive_last)
            client.drive_last = now
            client.drive_n += 1
            client.last_cmd = (float(s), float(th))
            self.human = (clamp(float(s), -1, 1), clamp(float(th), -1, 1))
            self.human_t = now
            self.human_client = client
            self.wd_tripped = False
            if self.args.verbose and client.drive_n == 1:
                log.info("[ws] #%d <- %s", client.id, text[:200])
        elif t == "hello":
            skew = ""
            if finite(m.get("time_ms")):
                skew = f" time_ms 与本机相差 {m['time_ms'] / 1000 - time.time():+.1f}s"
            log.info("[ws] #%d hello client=%s proto=%s%s", client.id, m.get("client"), m.get("proto"), skew)
            if m.get("proto") != PROTO:
                await self.reply(client, {"type": "event", "level": "error", "code": "proto",
                                          "msg": f"协议版本不匹配：车是 {PROTO}，客户端是 {m.get('proto')}"})
            await self.reply(client, self.hello_msg())
        elif t == "ping":
            await self.reply(client, {"type": "pong", "t": m.get("t")})
        elif t == "mode":
            mode = m.get("mode")
            if mode not in MODES:
                self.emit("warn", "mode", f"未知模式：{mode}")
                await self.reply(client, {"type": "ack", "of": "mode", "ok": False, "error": "未知模式"})
            else:
                if mode != self.mode:
                    log.info("[mode] %s -> %s（#%d）", self.mode, mode, client.id)
                    if self.mode == "agent" and self.skill and self.skill.state == "running":
                        self.finish_skill("aborted", {"reason": "mode_changed"})
                    self.mode = mode
                    self.takeover = False
                    self.emit("info", "mode", f"模式：{mode}")
                await self.reply(client, {"type": "ack", "of": "mode", "ok": True})
        elif t == "estop":
            if not self.estop:
                self.estop = True
                self.emit("warn", "estop", f"急停已触发（客户端 #{client.id}）")
            if self.skill and self.skill.state == "running":
                self.finish_skill("aborted", {"reason": "estop"})
        elif t == "estop_clear":
            if self.estop:
                self.estop = False
                self.emit("info", "estop_clear", f"急停已解除（客户端 #{client.id}）")
        elif t == "record":
            on = m.get("on")
            if not isinstance(on, bool):
                await self.reply(client, {"type": "ack", "of": "record", "ok": False, "error": "record 需要布尔字段 on"})
            else:
                self.set_recording(on)
                await self.reply(client, {"type": "ack", "of": "record", "ok": True, "session": self.rec_session or ""})
        elif t == "skill":
            self.start_skill(m)
        elif t == "skill_cancel":
            if self.skill and self.skill.state == "running" and self.skill.id == m.get("id"):
                self.finish_skill("aborted", {"reason": "cancelled"})
        else:
            await self.reply(client, {"type": "error", "error": f"未知消息类型 {t}"})
        if self.events:
            evs, self.events = self.events, []
            for ev in evs:
                await self.broadcast(ev)

    # ------------------------------------------------------------ 视频

    async def stream_handler(self, request):
        resp = web.StreamResponse(headers={
            "Content-Type": "multipart/x-mixed-replace; boundary=frame",
            "Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache",
        })
        await resp.prepare(request)
        self.camera.clients += 1
        log.info("[video] %s 开始看视频（%d 路）", request.remote, self.camera.clients)
        seq = -1
        try:
            while True:
                jpeg, seq = await self.camera.next_frame(seq)
                head = b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpeg)
                await resp.write(head + jpeg + b"\r\n")
        except (ConnectionError, asyncio.CancelledError, RuntimeError):
            pass
        finally:
            self.camera.clients -= 1
            log.info("[video] %s 停止看视频（%d 路）", request.remote, self.camera.clients)
        return resp

    async def snapshot_handler(self, request):
        jpeg = await self.camera.snapshot()
        return web.Response(body=jpeg, content_type="image/jpeg", headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------------ HTTP API

    @staticmethod
    async def body(request):
        try:
            data = await request.json()
        except Exception:
            raise ApiError(400, "请求体不是合法的 JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "请求体必须是 JSON 对象")
        return data

    async def api_status(self, request):
        t = self.telemetry()
        t.pop("type")
        return web.json_response({"ok": True, **t})

    async def api_info(self, request):
        # 不在 protocol.md 里；onboard 守护进程和 host/foxcar_client.py 用到
        used = sum(s["bytes"] for s in self.sessions.values()) >> 20
        return web.json_response({"ok": True, "version": VERSION, "git": "mock", "sim": True, "car_id": "foxcar-sim",
                                  "uptime_s": int(time.monotonic() - self.started), "hal": "dev_server.py 模拟",
                                  "camera": f"合成画面 {self.camera.scene.w}x{self.camera.scene.h}",
                                  "rss_mb": None, "data_dir": "(内存)", "free_mb": max(0, 5600 - used)})

    async def api_config_get(self, request):
        return web.json_response({"ok": True, "config": self.cfg})

    async def api_config_post(self, request):
        data = await self.body(request)
        if not data:
            raise ApiError(400, "没有要修改的参数")
        new = dict(self.cfg)
        for key, val in data.items():
            if key not in CONFIG_SPEC:
                raise ApiError(400, f"未知或不可在线修改的参数：{key}")
            default, lo, hi = CONFIG_SPEC[key]
            if isinstance(default, bool):
                if not isinstance(val, bool):
                    raise ApiError(400, f"{key} 必须是 true 或 false")
            else:
                if not finite(val):
                    raise ApiError(400, f"{key} 必须是数字")
                if isinstance(default, int):
                    if float(val) != int(val):
                        raise ApiError(400, f"{key} 必须是整数")
                    val = int(val)
                else:
                    val = float(val)
                if not lo <= val <= hi:
                    raise ApiError(400, f"{key} 超出范围 [{lo}, {hi}]")
            new[key] = val
        if new["battery_cutoff_v"] > new["battery_low_v"]:
            raise ApiError(400, "battery_cutoff_v 不能高于 battery_low_v")
        self.cfg = new
        log.info("[config] %s", json.dumps(data, ensure_ascii=False))
        return web.json_response({"ok": True, "config": self.cfg})

    async def api_sessions(self, request):
        used = sum(s["bytes"] for s in self.sessions.values()) >> 20
        return web.json_response({"ok": True, "sessions": self.session_list(), "free_mb": max(0, 5600 - used)})

    def _get_session(self, request):
        sid = request.match_info["sid"]
        if not SESSION_RE.match(sid):
            raise ApiError(400, "会话名不合法")
        if self.recording and sid == self.rec_session:
            raise ApiError(409, "该会话正在录制，先停止录制")
        s = self.sessions.get(sid)
        if not s:
            raise ApiError(404, f"会话不存在：{sid}")
        return s

    async def api_session_tar(self, request):
        s = self._get_session(request)
        sid = s["id"]
        resp = web.StreamResponse(headers={
            "Content-Type": "application/x-tar",
            "Content-Disposition": f'attachment; filename="{sid}.tar"',
            "Cache-Control": "no-store",
        })
        await resp.prepare(request)

        class Sink:
            def __init__(self):
                self.chunks = []

            def write(self, b):
                self.chunks.append(bytes(b))
                return len(b)

            def take(self):
                out, self.chunks = b"".join(self.chunks), []
                return out

        sink = Sink()
        tf = tarfile.open(fileobj=sink, mode="w|", format=tarfile.USTAR_FORMAT)
        mtime = int(s["created_ts"])

        def add_dir(name):
            info = tarfile.TarInfo(name)
            info.type, info.mode, info.mtime = tarfile.DIRTYPE, 0o755, mtime
            tf.addfile(info)

        def add_file(name, data):
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o644, mtime
            tf.addfile(info, io.BytesIO(data))

        add_dir(f"{sid}/")
        add_file(f"{sid}/meta.json", s["meta"])
        add_file(f"{sid}/log.jsonl", s["log"])
        add_dir(f"{sid}/frames/")
        await resp.write(sink.take())
        for i in range(s["frames"]):
            add_file(f"{sid}/frames/{i:09d}.jpg", s["jpeg"])
            if i % 64 == 63:
                await resp.write(sink.take())
        tf.close()
        await resp.write(sink.take())
        await resp.write_eof()
        log.info("[sessions] 下载 %s.tar（%d 帧）", sid, s["frames"])
        return resp

    async def api_session_delete(self, request):
        s = self._get_session(request)
        del self.sessions[s["id"]]
        log.info("[sessions] 删除 %s", s["id"])
        return web.json_response({"ok": True, "deleted": s["id"]})

    def model_info(self):
        # 形状与 onboard 一致：{"loaded","path","info":{说明文件},"error"?}；loaded_at 是模拟车多给的
        return {
            "loaded": self.nn_loaded, "path": "/userdata/foxcar/models/pilot.rknn", "loaded_at": self.model_loaded_at,
            "info": {
                "schema": 1, "name": "pilot_v1", "created": "2026-12-20T11:00:00+08:00",
                "input": {"width": 160, "height": 96, "format": "RGB", "layout": "NHWC"},
                "aux_enabled": True, "outputs": ["steer", "throttle", "blocked_logit"],
                "v_max": 0.5, "w_max": 3.0, "label_shift_frames": 0,
                "train": {"sessions": ["2026-12-20_001"], "frames": 12000, "val_loss": 0.031},
                "quantization": {"dtype": "int8", "calibration_frames": 200},
            },
        }

    async def api_model(self, request):
        return web.json_response({"ok": True, **self.model_info()})

    async def api_model_reload(self, request):
        await asyncio.sleep(0.6)
        self.nn_loaded = True
        self.model_loaded_at = wall_iso()
        self.emit("info", "model_reload", "模型已重新加载：pilot_v1")
        return web.json_response({"ok": True, **self.model_info()})

    async def api_wifi_status(self, request):
        return web.json_response({"ok": True, **self.wifi})

    async def api_wifi_scan(self, request):
        await asyncio.sleep(1.2)
        nets = [dict(n, rssi=n["rssi"] + random.randint(-3, 3)) for n in self.networks]
        return web.json_response({"ok": True, "networks": sorted(nets, key=lambda n: -n["rssi"])})

    async def api_wifi_connect(self, request):
        data = await self.body(request)
        ssid, psk = data.get("ssid"), data.get("psk", "")
        if not isinstance(ssid, str) or not ssid.strip():
            raise ApiError(400, "缺少 ssid")
        if not isinstance(psk, str):
            raise ApiError(400, "psk 必须是字符串")
        if psk and not 8 <= len(psk) <= 63:
            raise ApiError(400, "WPA 密码长度应为 8–63 个字符")
        await asyncio.sleep(1.5)
        if ssid == "Neighbor":  # 固定失败，用来测试错误显示
            raise ApiError(500, "密码错误或信号太弱")
        rssi = next((n["rssi"] for n in self.networks if n["ssid"] == ssid), -60)
        self.wifi = {"mode": "sta", "ssid": ssid, "ip": f"192.168.1.{random.randint(20, 220)}", "rssi": rssi}
        self.wifi_sta = dict(self.wifi)
        log.info("[wifi] 连接到 %s（真车上这一步会断开当前连接）", ssid)
        return web.json_response({"ok": True})

    async def api_wifi_ap(self, request):
        data = await self.body(request)
        on = data.get("on")
        if not isinstance(on, bool):
            raise ApiError(400, "on 必须是 true 或 false")
        await asyncio.sleep(0.8)
        if on:
            self.wifi = {"mode": "ap", "ssid": "FoxCar-1A2B", "ip": "192.168.4.1", "rssi": None}
        else:
            self.wifi = dict(self.wifi_sta)
        log.info("[wifi] 热点 %s", "开启" if on else "关闭")
        return web.json_response({"ok": True, "ssid": self.wifi["ssid"], "ip": self.wifi["ip"]})

    async def api_bt_devices(self, request):
        return web.json_response({"ok": True, "devices": list(self.bt_known.values())})

    async def api_bt_scan(self, request):
        data = await self.body(request)
        seconds = data.get("seconds", 8)
        if not finite(seconds) or not 1 <= seconds <= 60:
            raise ApiError(400, "seconds 应在 1–60 之间")
        await asyncio.sleep(min(float(seconds), 10.0))
        found = []
        for d in self.bt_nearby:
            known = self.bt_known.get(d["mac"])
            found.append(dict(known) if known else dict(d))
        return web.json_response({"ok": True, "devices": found})

    def _mac(self, data):
        mac = data.get("mac")
        if not isinstance(mac, str) or not MAC_RE.match(mac):
            raise ApiError(400, "mac 格式应为 AA:BB:CC:DD:EE:FF")
        return mac.upper()

    async def api_bt_pair(self, request):
        mac = self._mac(await self.body(request))
        dev = next((d for d in self.bt_nearby if d["mac"] == mac), None)
        if dev is None:
            raise ApiError(404, "没找到这个设备，先扫描")
        await asyncio.sleep(1.5)
        if dev["name"] is None:  # 固定失败，用来测试错误显示
            raise ApiError(500, "设备没有响应")
        self.bt_known[mac] = dict(dev, paired=True, connected=True)
        log.info("[bt] 配对 %s %s", mac, dev["name"])
        return web.json_response({"ok": True})

    async def api_bt_remove(self, request):
        mac = self._mac(await self.body(request))
        if mac not in self.bt_known:
            raise ApiError(404, "不是已配对的设备")
        del self.bt_known[mac]
        log.info("[bt] 删除 %s", mac)
        return web.json_response({"ok": True})

    # ------------------------------------------------------------ 静态文件

    async def static_handler(self, request):
        rel = request.match_info.get("tail", "")
        if rel.startswith("api/") or rel == "api":
            raise ApiError(404, f"未知接口：{request.path}")
        if rel in ("", "/"):
            rel = "index.html"
        parts = [p for p in rel.split("/") if p]
        if any(p.startswith(".") for p in parts) or rel.endswith(".py"):
            raise web.HTTPNotFound()
        path = (self.web_root / "/".join(parts)).resolve()
        if self.web_root not in path.parents or not path.is_file():
            raise web.HTTPNotFound()
        mime = MIME.get(path.suffix.lower(), "application/octet-stream")
        return web.Response(body=path.read_bytes(), headers={"Content-Type": mime, "Cache-Control": "no-store"})

    # ------------------------------------------------------------ 组装

    def build_app(self):
        @web.middleware
        async def errors(request, handler):
            t0 = time.monotonic()
            is_api = request.path.startswith("/api/")
            try:
                resp = await handler(request)
            except ApiError as e:
                resp = web.json_response({"ok": False, "error": e.msg}, status=e.status)
            except web.HTTPException as e:
                if not is_api:
                    raise
                msg = "不支持的请求方法" if e.status == 405 else (e.reason or f"HTTP {e.status}")
                resp = web.json_response({"ok": False, "error": msg}, status=e.status)
            except Exception as e:  # noqa: BLE001
                if not is_api:
                    raise
                log.exception("API 出错")
                resp = web.json_response({"ok": False, "error": f"内部错误：{e}"}, status=500)
            if is_api and request.path != "/api/status":
                log.info("[api] %s %s -> %s（%d ms）", request.method, request.path, resp.status,
                         (time.monotonic() - t0) * 1000)
            return resp

        app = web.Application(middlewares=[errors])
        r = app.router
        r.add_get("/ws", self.ws_handler)
        r.add_get("/stream.mjpg", self.stream_handler)
        r.add_get("/snapshot.jpg", self.snapshot_handler)
        r.add_get("/api/status", self.api_status)
        r.add_get("/api/info", self.api_info)
        r.add_get("/api/config", self.api_config_get)
        r.add_post("/api/config", self.api_config_post)
        r.add_get("/api/sessions", self.api_sessions)
        r.add_get(r"/api/sessions/{sid:[^/]+}.tar", self.api_session_tar)
        r.add_delete(r"/api/sessions/{sid:[^/]+}", self.api_session_delete)
        r.add_get("/api/model", self.api_model)
        r.add_post("/api/model/reload", self.api_model_reload)
        r.add_get("/api/wifi/status", self.api_wifi_status)
        r.add_get("/api/wifi/scan", self.api_wifi_scan)
        r.add_post("/api/wifi/connect", self.api_wifi_connect)
        r.add_post("/api/wifi/ap", self.api_wifi_ap)
        r.add_get("/api/bt/devices", self.api_bt_devices)
        r.add_post("/api/bt/scan", self.api_bt_scan)
        r.add_post("/api/bt/pair", self.api_bt_pair)
        r.add_post("/api/bt/remove", self.api_bt_remove)
        r.add_get("/{tail:.*}", self.static_handler)

        tasks = []

        async def on_startup(app):
            loop = asyncio.get_running_loop()
            for coro in (self.control_loop(), self.telemetry_loop(), self.rate_logger(), self.camera.run()):
                tasks.append(loop.create_task(coro))

        async def on_shutdown(app):
            for c in list(self.clients):
                await c.ws.close()

        async def on_cleanup(app):
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        app.on_startup.append(on_startup)
        app.on_shutdown.append(on_shutdown)
        app.on_cleanup.append(on_cleanup)
        return app


def main():
    p = argparse.ArgumentParser(description="FoxCar 模拟车（开发遥控网页用）")
    p.add_argument("--host", default="0.0.0.0", help="监听地址，默认 0.0.0.0（同一局域网的手机也能访问）")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--web-root", default=str(Path(__file__).resolve().parent), help="网页目录，默认是本文件所在目录")
    p.add_argument("--fps", type=float, default=15.0, help="视频流帧率")
    p.add_argument("--size", default="640x384", help="视频分辨率，宽x高")
    p.add_argument("-v", "--verbose", action="store_true", help="打印收到的每条 WebSocket 消息（drive 只打印第一条）")
    args = p.parse_args()
    try:
        w, h = (int(v) for v in args.size.lower().split("x"))
        args.size = (w, h)
    except ValueError:
        p.error("--size 格式应为 宽x高，例如 640x384")
    if not (Path(args.web_root) / "index.html").is_file():
        p.error(f"{args.web_root} 里没有 index.html")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s.%(msecs)03d %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    car = MockCar(args)
    log.info("FoxCar 模拟车 %s：http://%s:%d/  网页目录 %s", VERSION, args.host, args.port, car.web_root)
    web.run_app(car.build_app(), host=args.host, port=args.port, print=None, shutdown_timeout=1.0,
                access_log=None)


if __name__ == "__main__":
    main()

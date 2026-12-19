"""专家驾驶员：纯跟踪（pure pursuit）+ 按曲率的速度规划，输出连续油门。

另外模拟真人采集时的几种行为：
- 周期性停车再从静止起步（录「起步」片段，docs/architecture.md「连续油门」第 4 条）；
- 遇到车道里的障碍物减速停在它前面，等障碍物被拿走再走（产生「受阻」样本）；
- 噪声注入：实际执行的转向叠加一段平滑扰动，标签仍写专家在当前状态下的指令（DART/DAgger 式纠偏数据）。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from sim.track import Track, _smooth_closed, _wrap
from sim.vehicle import CAR_FRONT, CAR_HALF_W


@dataclass
class Command:
    steer: float          # 标签（专家指令）
    throttle: float
    exec_steer: float     # 实际执行（可能叠加了噪声）
    exec_throttle: float
    blocking_dist: float  # 前方挡路障碍物到车头的沿路距离，没有为 inf
    blocking_box: object
    noise: bool
    phase: str


class Expert:
    def __init__(self, track: Track, rng: np.random.Generator, v_max: float = 0.5, w_max: float = 3.0,
                 noise_rate: float | None = None, stop_rate: float | None = None):
        self.tr, self.rng, self.v_max, self.w_max = track, rng, v_max, w_max
        u = rng.uniform
        self.v_cruise = u(0.26, 0.45)
        self.a_lat = u(0.18, 0.32)
        self.a_acc = u(0.5, 1.0)
        self.a_brake = u(0.6, 1.1)    # 弯道前减速
        self.a_obs = u(0.25, 0.5)     # 为障碍物减速：比弯道温和，人会提前松油门，接近过程有十几到几十帧
        self.d_stop = u(0.10, 0.18)
        self.ld0, self.k_ld = u(0.20, 0.28), u(0.3, 0.6)
        self.noise_rate = u(0.15, 0.4) if noise_rate is None else noise_rate
        self.stop_rate = (1.0 / u(8.0, 18.0)) if stop_rate is None else stop_rate
        # 驾驶线：中心线加一个平滑的横向偏移（不同「司机」的习惯）
        amp = u(0.0, 0.05)
        knots = rng.uniform(-1, 1, 12)
        knots[-1] = knots[0]
        self.offset = amp * np.interp(np.arange(track.n), np.linspace(0, track.n, 12), knots)
        # 速度规划：曲率限速，再反向传播制动距离（闭环跑两圈）
        k = _smooth_closed(np.abs(track.kappa), max(1, int(0.2 / track.ds)))
        vc = np.minimum(self.v_cruise, np.sqrt(self.a_lat / np.maximum(k, 1e-3)))
        vc = np.maximum(vc, 0.12)
        v = vc.copy()
        for _ in range(2):
            for i in range(track.n - 1, -1, -1):
                j = (i + 1) % track.n
                v[i] = min(v[i], np.sqrt(v[j] ** 2 + 2 * self.a_brake * 0.7 * track.ds))
        self.v_profile = v
        self.idx = None
        self.thr = 0.0
        self.phase = "hold"
        self.phase_t = u(0.5, 1.5)
        self.noise_t = 0.0
        self.noise_T = 1.0
        self.noise_A = 0.0
        self.noise_B = 0.0
        self.style_gain = 1.0

    def style(self) -> dict:
        return {k: round(float(getattr(self, k)), 3) for k in
                ("v_cruise", "a_lat", "a_acc", "a_brake", "a_obs", "d_stop", "ld0", "k_ld", "noise_rate", "stop_rate")}

    def reset(self, idx: int, hold: float = 1.0):
        self.idx = idx
        self.thr = 0.0
        self.phase, self.phase_t = "hold", hold
        self.noise_t = 0.0

    def blocking(self, x: float, y: float, s_car: float, boxes) -> tuple[float, object]:
        """车道里挡住驾驶线的最近障碍物：返回车头到障碍物近端的沿路距离。"""
        tr = self.tr
        best, bb = np.inf, None
        for b in boxes:
            if not b.on_lane:
                continue
            ahead = (b.s - s_car) % tr.length
            if ahead > tr.length - 0.5:  # 已经在车后
                continue
            ext = max(b.hx, b.hy)
            i = tr.idx(b.s)
            lat_b = float(np.dot(np.array([b.x, b.y]) - tr.pts[i], tr.nrm[i]))
            lat_path = self.offset[i]
            if abs(lat_b - lat_path) < ext + CAR_HALF_W + 0.04:
                d = ahead - ext - CAR_FRONT
                if d < best:
                    best, bb = d, b
        return best, bb

    def command(self, x, y, yaw, v_meas, dt, boxes) -> Command:
        tr, rng = self.tr, self.rng
        self.idx = tr.nearest((x, y), self.idx)
        i = self.idx
        s_car = i * tr.ds
        lat = float(np.dot(np.array([x, y]) - tr.pts[i], tr.nrm[i]))
        # 纯跟踪
        ld = float(np.clip(self.ld0 + self.k_ld * abs(v_meas), 0.2, 0.5))
        j = int((i + round(ld / tr.ds)) % tr.n)
        tgt = tr.pts[j] + self.offset[j] * tr.nrm[j]
        c, s = np.cos(yaw), np.sin(yaw)
        dx, dy = tgt[0] - x, tgt[1] - y
        tx, ty = c * dx + s * dy, -s * dx + c * dy
        kappa = 2 * ty / max(tx * tx + ty * ty, 1e-4)
        # 目标速度
        if rng.random() < dt / 3.0:
            self.style_gain = float(np.clip(self.style_gain + rng.normal(0, 0.03), 0.92, 1.06))
        v_des = self.v_profile[i] * self.style_gain
        dist, box = self.blocking(x, y, s_car, boxes)
        if dist < 2.0:
            v_des = min(v_des, np.sqrt(2 * self.a_obs * max(dist - self.d_stop, 0.0)))
            if dist - self.d_stop < 0.015:
                v_des = 0.0
        # 停车 / 起步状态机
        self.phase_t -= dt
        if self.phase == "drive":
            if rng.random() < self.stop_rate * dt and dist > 1.5 and self.noise_t <= 0:
                self.phase = "stop"
        elif self.phase == "stop":
            v_des = 0.0
            if self.thr <= 0.0 and abs(v_meas) < 0.02:
                self.phase, self.phase_t = "hold", rng.uniform(0.4, 1.6)
        elif self.phase == "hold":
            v_des = 0.0
            if self.phase_t <= 0:
                self.phase = "drive"
        # 油门：加速按 a_acc 限斜率；松油门（停车）几帧内归零；为障碍物减速跟随 v_des
        target = v_des / self.v_max
        if target > self.thr:
            self.thr = min(target, self.thr + self.a_acc * dt / self.v_max)
        else:
            rate = 6.0 if self.phase in ("stop", "hold") else 2.0
            self.thr = max(target, self.thr - rate * dt / self.v_max)
        throttle = float(np.clip(self.thr, 0, 1))
        steer = float(np.clip(kappa * throttle * self.v_max / self.w_max, -1, 1))
        # 噪声注入（只在正常行驶、离障碍物远、还在车道里的时候）
        ok = self.phase == "drive" and v_meas > 0.1 and dist > 1.2 and abs(lat) < tr.half_width - 0.05
        if self.noise_t > 0 and not ok:
            self.noise_t = 0.0
        if self.noise_t <= 0 and ok and rng.random() < self.noise_rate * dt:
            self.noise_T = self.noise_t = rng.uniform(0.3, 1.2)
            self.noise_A = rng.choice([-1, 1]) * rng.uniform(0.25, 0.7)
            self.noise_B = rng.uniform(-0.2, 0.2)
        es, et = steer, throttle
        noisy = self.noise_t > 0
        if noisy:
            ph = 1 - self.noise_t / self.noise_T
            es = float(np.clip(steer + self.noise_A * np.sin(np.pi * ph), -1, 1))
            et = float(np.clip(throttle * (1 + self.noise_B), 0, 1))
            self.noise_t -= dt
        return Command(steer, throttle, es, et, dist, box, noisy, self.phase)

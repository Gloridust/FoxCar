"""差速车运动学：左右轮转速一阶滞后跟踪目标，编码器计数、PWM、电池电压按板端会记录的样子模拟。

换算与板端一致（docs/architecture.md）：v = throttle × v_max，ω = steer × w_max，
左右轮目标速度 v ∓ ω × 轮距 / 2。正 ω 为左转（逆时针）。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

# 与 docs/data-format.md 示例一致的车辆参数
VEHICLE = {"wheel_diameter_m": 0.065, "track_width_m": 0.163, "v_max": 0.5, "w_max": 3.0, "counts_per_rev": 211.2}

CAR_FRONT = 0.14   # 车头到后轴中心（米）
CAR_REAR = 0.06    # 车尾到后轴中心
CAR_HALF_W = 0.09  # 车身半宽


@dataclass
class DiffDrive:
    rng: np.random.Generator
    x: float = 0.0
    y: float = 0.0
    yaw: float = 0.0
    tau: float = 0.15                 # 轮速一阶滞后时间常数（秒）
    wheel_err: tuple = (0.0, 0.0)     # 左右轮实际半径相对标称值的误差（比例）
    p: dict = field(default_factory=lambda: dict(VEHICLE))
    battery_v: float = 12.4

    def __post_init__(self):
        self.wl = 0.0  # 左右轮转速（rad/s）
        self.wr = 0.0
        self.enc_l = 0.0
        self.enc_r = 0.0
        self._enc_prev = (0, 0)
        self.pwm = (0.0, 0.0)
        self.v_meas = (0.0, 0.0, 0.0, 0.0)  # v_l, v_r, v, w（编码器测得）
        self.blocked_time = 0.0
        self.stall = False

    @property
    def r(self) -> float:
        return self.p["wheel_diameter_m"] / 2

    def targets(self, steer: float, throttle: float):
        v = float(np.clip(throttle, -1, 1)) * self.p["v_max"]
        w = float(np.clip(steer, -1, 1)) * self.p["w_max"]
        b = self.p["track_width_m"]
        return v, w, v - w * b / 2, v + w * b / 2

    def step(self, steer: float, throttle: float, dt: float, collide=None, substeps: int = 5):
        """推进 dt 秒。collide(x, y, yaw) 返回 True 表示该位姿与障碍物相交，此时车不动、轮子堵住。"""
        cmd_v, cmd_w, tl, tr = self.targets(steer, throttle)
        h = dt / substeps
        a = 1 - np.exp(-h / self.tau)
        hit = False
        for _ in range(substeps):
            self.wl += a * (tl / self.r - self.wl)
            self.wr += a * (tr / self.r - self.wr)
            vl = self.wl * self.r * (1 + self.wheel_err[0])  # 地面实际速度
            vr = self.wr * self.r * (1 + self.wheel_err[1])
            v = (vl + vr) / 2
            w = (vr - vl) / self.p["track_width_m"]
            ny = self.yaw + w * h
            mid = self.yaw + w * h / 2
            nx, nyy = self.x + v * np.cos(mid) * h, self.y + v * np.sin(mid) * h
            if collide is not None and collide(nx, nyy, ny):
                hit = True
                self.wl *= 0.0  # 顶住障碍物：轮子堵转
                self.wr *= 0.0
                continue
            self.x, self.y, self.yaw = nx, nyy, ny
            cpr = self.p["counts_per_rev"]
            self.enc_l += self.wl * h / (2 * np.pi) * cpr
            self.enc_r += self.wr * h / (2 * np.pi) * cpr
        # 编码器测速：按帧差分，带计数量化
        el, er = int(np.floor(self.enc_l)), int(np.floor(self.enc_r))
        k = np.pi * self.p["wheel_diameter_m"] / self.p["counts_per_rev"] / dt
        ml, mr = (el - self._enc_prev[0]) * k, (er - self._enc_prev[1]) * k
        self._enc_prev = (el, er)
        self.v_meas = (ml, mr, (ml + mr) / 2, (mr - ml) / self.p["track_width_m"])
        # 堵转判定与 protocol.md 一致：目标速度不为零但实测接近零超过 0.5 秒
        if abs(cmd_v) > 0.05 and abs(self.v_meas[2]) < 0.02:
            self.blocked_time += dt
        else:
            self.blocked_time = 0.0
        self.stall = self.blocked_time > 0.5
        # PWM：前馈 + 比例 + 静摩擦补偿，电压越低占空比越大
        vfree = 2.1 * self.battery_v / 12.0
        def duty(t, m):
            d = t / vfree + 0.6 * (t - m) + (0.06 * np.sign(t) if abs(t) > 1e-3 else 0.0)
            return float(np.clip(d, -1, 1))
        self.pwm = (duty(tl, ml), duty(tr, mr))
        load = (abs(self.pwm[0]) + abs(self.pwm[1])) / 2
        self.battery_v -= dt * 0.3 / 3600
        return dict(cmd_v=cmd_v, cmd_w=cmd_w, hit=hit,
                    battery=self.battery_v - 0.25 * load + 0.01 * self.rng.standard_normal())

    def footprint(self, x=None, y=None, yaw=None) -> np.ndarray:
        x = self.x if x is None else x
        y = self.y if y is None else y
        yaw = self.yaw if yaw is None else yaw
        c, s = np.cos(yaw), np.sin(yaw)
        loc = np.array([[CAR_FRONT, CAR_HALF_W], [-CAR_REAR, CAR_HALF_W], [-CAR_REAR, -CAR_HALF_W], [CAR_FRONT, -CAR_HALF_W]])
        return loc @ np.array([[c, s], [-s, c]]) + np.array([x, y])


def obb_overlap(a: np.ndarray, b: np.ndarray) -> bool:
    """两个凸四边形（[4,2] 角点）是否相交，分离轴定理。"""
    for poly in (a, b):
        for i in range(4):
            e = poly[(i + 1) % 4] - poly[i]
            n = np.array([-e[1], e[0]])
            pa, pb = a @ n, b @ n
            if pa.max() < pb.min() or pb.max() < pa.min():
                return False
    return True

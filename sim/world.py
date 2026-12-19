"""把赛道、场景、相机、车辆、障碍物和专家组合起来，按 20 Hz 一帧推进。"""

from __future__ import annotations

import numpy as np

from sim.camera import Camera
from sim.expert import Expert
from sim.render import Renderer
from sim.scene import Box, Floor, Panorama, random_box
from sim.track import Track, _wrap, make_track
from sim.vehicle import CAR_FRONT, VEHICLE, DiffDrive, obb_overlap

FPS = 20
TOF_MAX_MM = 4000  # VL53L1X 长距离模式量程；视野内没有目标时记量程上限


class World:
    def __init__(self, seed: int, obstacles: bool | None = None, texel: float = 0.005,
                 noise_rate: float | None = None, stop_rate: float | None = None):
        self.seed = seed
        rng = self.rng = np.random.default_rng(seed)
        self.track: Track = make_track(rng)
        self.floor = Floor(self.track, rng, texel=texel)
        self.pano = Panorama(rng)
        u = rng.uniform
        self.cam = Camera(cam_h=u(0.11, 0.13), pitch_deg=u(18.0, 22.0), cam_x=u(0.08, 0.12),
                          roll_deg=u(-1.0, 1.0), yaw_deg=u(-1.0, 1.0))
        self.renderer = Renderer(self.cam, self.floor, self.pano, rng)
        self.car = DiffDrive(rng, tau=u(0.10, 0.22), wheel_err=(u(-0.02, 0.02), u(-0.02, 0.02)),
                             battery_v=u(11.6, 12.5))
        self.expert = Expert(self.track, rng, VEHICLE["v_max"], VEHICLE["w_max"], noise_rate, stop_rate)
        self.obstacles = (rng.random() < 0.85) if obstacles is None else obstacles
        self.boxes: list[Box] = []
        self.t = 0.0
        self.next_block = u(3.0, 10.0)
        self.wait = 0.0
        self.wait_limit = 2.0
        self.exposure = 1.0
        self.stall_reported = False
        i0 = int(rng.integers(0, self.track.n))
        self.place(i0)

    # ---- 位姿 ----
    def place(self, i: int, lat: float = 0.0, dyaw: float = 0.0, hold: float | None = None):
        tr = self.track
        p = tr.pts[i] + lat * tr.nrm[i]
        self.car.x, self.car.y = float(p[0]), float(p[1])
        self.car.yaw = float(tr.heading(i) + dyaw)
        self.car.wl = self.car.wr = 0.0
        self.expert.reset(i, self.rng.uniform(0.5, 1.5) if hold is None else hold)

    def frenet(self):
        i, lat, h = self.track.frenet((self.car.x, self.car.y), self.expert.idx)
        return i, lat, float(_wrap(self.car.yaw - h))

    # ---- 障碍物 ----
    def _spawn(self, on_lane: bool, ahead_lo: float, ahead_hi: float):
        tr = self.track
        s_car = self.expert.idx * tr.ds if self.expert.idx is not None else 0.0
        for _ in range(10):
            s = (s_car + self.rng.uniform(ahead_lo, ahead_hi)) % tr.length
            b = random_box(self.rng, tr, s, on_lane)
            if all(np.hypot(b.x - o.x, b.y - o.y) > 0.8 for o in self.boxes):
                self.boxes.append(b)
                return b
        return None

    def _manage_boxes(self, dt: float, blocking_dist: float, blocking_box, v: float):
        if not self.obstacles:
            return
        tr = self.track
        s_car = self.expert.idx * tr.ds
        # 已经在车后面的障碍物移走
        behind = [b for b in self.boxes if (b.s - s_car) % tr.length > tr.length - 1.5]
        if behind:
            self.boxes = [b for b in self.boxes if b not in behind]
            if any(b.on_lane for b in behind) and not any(b.on_lane for b in self.boxes):
                self.next_block = self.t + self.rng.uniform(2.0, 7.0)
        if sum(not b.on_lane for b in self.boxes) < 2 and self.rng.random() < dt / 2.0:
            self._spawn(False, 2.0, 6.0)
        # 车道里的障碍物：车停在它前面等一会儿，然后「被人拿走」
        if blocking_box is not None and blocking_dist < self.expert.d_stop + 0.06 and abs(v) < 0.02:
            self.wait += dt
            if self.wait > self.wait_limit:
                self.boxes = [b for b in self.boxes if b is not blocking_box]
                self.wait = 0.0
                self.next_block = self.t + self.rng.uniform(2.0, 7.0)
        else:
            self.wait = 0.0
            self.wait_limit = self.rng.uniform(1.0, 3.0)
        if self.t > self.next_block and not any(b.on_lane for b in self.boxes):
            self._spawn(True, 2.0, 4.0)
            self.next_block = np.inf

    def collide(self, x, y, yaw) -> bool:
        if not self.boxes:
            return False
        fp = self.car.footprint(x, y, yaw)
        for b in self.boxes:
            if np.hypot(b.x - x, b.y - y) < 0.5 and obb_overlap(fp, b.corners()):
                return True
        return False

    def tof_mm(self) -> int:
        """车头中心的单点测距：±13.5° 视场内（VL53L1X 27°）到障碍物的最近距离，加 5 mm 噪声。"""
        c, s = np.cos(self.car.yaw), np.sin(self.car.yaw)
        ox, oy = self.car.x + c * CAR_FRONT, self.car.y + s * CAR_FRONT
        best = TOF_MAX_MM / 1000.0
        for b in self.boxes:
            if np.hypot(b.x - ox, b.y - oy) > best + 0.3:
                continue
            cb, sb = np.cos(b.yaw), np.sin(b.yaw)
            lx, ly = cb * (ox - b.x) + sb * (oy - b.y), -sb * (ox - b.x) + cb * (oy - b.y)
            for a in np.radians(np.linspace(-13.5, 13.5, 9)):
                dxw, dyw = np.cos(self.car.yaw + a), np.sin(self.car.yaw + a)
                dx, dy = cb * dxw + sb * dyw, -sb * dxw + cb * dyw
                with np.errstate(divide="ignore", invalid="ignore"):
                    t1, t2 = (-b.hx - lx) / dx, (b.hx - lx) / dx
                    t3, t4 = (-b.hy - ly) / dy, (b.hy - ly) / dy
                tn = np.nanmax([min(t1, t2), min(t3, t4)])
                tf = np.nanmin([max(t1, t2), max(t3, t4)])
                if tn <= tf and tn > 0:
                    best = min(best, tn)
        if best >= TOF_MAX_MM / 1000.0:
            return TOF_MAX_MM
        return int(round(best * 1000 + self.rng.normal(0, 5)))

    # ---- 推进一帧 ----
    def render(self) -> np.ndarray:
        if self.rng.random() < 0.05:
            self.exposure = float(np.clip(self.exposure + self.rng.normal(0, 0.02), 0.9, 1.1))
        return self.renderer.render(self.car.x, self.car.y, self.car.yaw, self.boxes, self.exposure)

    def step_expert(self, dt: float = 1.0 / FPS) -> dict:
        """专家开一帧：返回这一帧的标签、执行指令和传感器（在推进之前采样，与图像同一时刻）。"""
        car = self.car
        v_meas = car.v_meas[2]
        cmd = self.expert.command(car.x, car.y, car.yaw, v_meas, dt, self.boxes)
        rec = dict(steer=cmd.steer, throttle=cmd.throttle, exec_steer=cmd.exec_steer,
                   exec_throttle=cmd.exec_throttle, noise=cmd.noise, phase=cmd.phase,
                   blocked_gt=bool(cmd.blocking_dist < 0.35), tof_mm=self.tof_mm() if self.obstacles else None,
                   v_l=car.v_meas[0], v_r=car.v_meas[1], v=car.v_meas[2], w=car.v_meas[3],
                   enc_l=int(np.floor(car.enc_l)), enc_r=int(np.floor(car.enc_r)),
                   pwm_l=car.pwm[0], pwm_r=car.pwm[1], stall=car.stall, event=None)
        out = car.step(cmd.exec_steer, cmd.exec_throttle, dt, self.collide)
        rec.update(cmd_v=out["cmd_v"], cmd_w=out["cmd_w"], battery_v=out["battery"])
        if car.stall and not self.stall_reported:
            rec["event"] = "stall"
            self.stall_reported = True
        if not car.stall:
            self.stall_reported = False
        self.t += dt
        self._manage_boxes(dt, cmd.blocking_dist, cmd.blocking_box, car.v_meas[2])
        # 撞上后（堵转超过 1 秒）把障碍物移走；严重偏离赛道就把车放回中心线
        if car.blocked_time > 1.0:
            n0 = sum(b.on_lane for b in self.boxes)
            self.boxes = [b for b in self.boxes if np.hypot(b.x - car.x, b.y - car.y) > 0.45]
            if n0 and not any(b.on_lane for b in self.boxes):
                self.next_block = self.t + self.rng.uniform(2.0, 7.0)
        i, lat, dh = self.frenet()
        if abs(lat) > self.track.half_width + 0.3 or abs(dh) > 1.8:
            self.place(i)
            rec["event"] = rec["event"] or "sim_reset"
        return rec

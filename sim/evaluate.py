"""闭环评估：让模型在没见过的仿真赛道上开车。

    python -m sim.evaluate --model m1.onnx m2.onnx --tracks 4 --seed 3000 --out result.json
    python -m sim.evaluate --expert ...        # 专家（用真值）作为参考上限
    python -m sim.evaluate --model m.onnx --rule db=0.1 --rule db=0.1,on=0.8,off=0.5,t=5 ...   # 板端安全规则
    python -m sim.evaluate --table result.json ...   # 汇总成 Markdown 表

模型输入走板端口径（负责人给的 NV12 路径）：渲染的 320x192 RGB → NV12 → Y 2x2 盒式平均 → BT.601 → RGB uint8；
--input jpeg 则改用训练读取口径（JPEG 编解码 + Image.reduce(2)）。
aux 变体喂 [v/v_max, w/w_max, 模型上一帧 steer, 上一帧 throttle]，v、w 用编码器测速，起步和每次复位时全为零。

三个场景（每条赛道都跑，--scenes 可以只跑一部分）：
- lap：无障碍物，从静止出发跑一圈。中心越过边线（|横向偏差| > 车道半宽）记一次出界，把车放回中心线（静止）继续。
- obstacles：车道里均匀放 3 个方块。车停在方块前（0.6 m 内、速度 < 0.02 m/s）满 --box-wait 秒（默认 2）后方块被拿走，
  模拟障碍物自己走开或被人拿走；--box-wait inf 时方块不会自己消失。车身碰到方块记一次碰撞，方块移走继续。
  前方 0.6 m 内没方块却停了 5 秒记一次「卡住」，把车往前推 0.3 m。
- starts：赛道上随机挑 8 个前方无障碍的位置，静止、aux 全零，3 秒内开出 0.3 m 算起步成功。

板端安全规则（--rule，负责人 2026-12-19 定的口径，每个控制周期用最新的模型输出，仿真里控制周期 = 帧间隔 50 ms）：
1. 油门死区：|throttle| < db 时 throttle = 0；
2. 受阻门控（可选，带迟滞）：blocked > on 时打开，blocked < off 时关闭；打开期间 throttle = min(throttle, 0)，转向照常；
3. 超时：门控连续打开超过 t 秒，自动驾驶结束，车停下（板端切回手动并提示用户）。
   仿真里接着模拟用户处理后重新进入自动模式：前方 1 m 内有方块就拿走，没有就是空路误报，把车往前推 0.5 m。
   所以后面的方块和剩下的赛道仍然计入统计。超时按现场分三类：前方 1 m 内有挡路的方块（沿中心线开会撞上，算正确停车）、
   只有从旁边能绕过去的方块（不必要的交还）、空路（误报）。
--blocked-gate、--throttle-deadband 是早先的写法，等价于 --rule on=0.5,off=0.5 和 --rule db=…（都没有超时）。
"""

from __future__ import annotations

import argparse
import io
import json
import math
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

from sim.scene import random_box
from sim.vehicle import CAR_FRONT, CAR_HALF_W
from sim.world import FPS, World
from train.foxdata import board_input_from_rgb

REAL_OBSTACLE_M = 1.0   # 超时时前方行驶通道 1 m 内有方块，算「停在真实障碍物前」
FP_PUSH_M = 0.5         # 空路误报超时后，用户把车往前开过这一段再重新进入自动模式
FRONT_WAIT_LIMIT = 20.0  # 方块不会自己消失时：停在方块前这么久还没超时交还，算「停住但没交还」，由人拿走


class OnnxPolicy:
    def __init__(self, path: str, zero_aux: bool = False):
        import onnxruntime as ort
        so = ort.SessionOptions()
        so.intra_op_num_threads = 1
        self.sess = ort.InferenceSession(path, so, providers=["CPUExecutionProvider"])
        self.inputs = [i.name for i in self.sess.get_inputs()]
        self.aux_enabled = "aux" in self.inputs
        self.zero_aux = zero_aux
        self.name = Path(path).stem + ("(aux=0)" if zero_aux else "")

    def __call__(self, img: np.ndarray, aux: np.ndarray):
        feeds = {"image": (img.astype(np.float32) / 255.0).transpose(2, 0, 1)[None]}
        if self.aux_enabled:
            a = np.zeros(4, np.float32) if self.zero_aux else aux.astype(np.float32)
            feeds["aux"] = a.reshape(1, 4, 1, 1)
        y = self.sess.run(None, feeds)[0].reshape(-1)
        return float(y[0]), float(y[1]), float((y[2] + 1) / 2)


def model_input(rgb: np.ndarray, mode: str) -> np.ndarray:
    if mode == "board":
        return board_input_from_rgb(rgb)
    b = io.BytesIO()
    Image.fromarray(rgb).save(b, format="JPEG", quality=88)
    b.seek(0)
    return np.asarray(Image.open(b).convert("RGB").reduce(2), np.uint8)


@dataclass
class SafetyRule:
    """板端自动模式的安全规则，见模块说明。gate_on 为 None 表示不加门控；timeout_s 为 None 表示不超时。"""
    deadband: float = 0.0
    gate_on: float | None = None
    gate_off: float | None = None
    timeout_s: float | None = None

    @staticmethod
    def parse(spec: str) -> "SafetyRule":
        """「db=0.1,on=0.8,off=0.5,t=5」→ SafetyRule；off 缺省等于 on。"""
        kv = dict(p.split("=", 1) for p in spec.replace(" ", "").split(",") if p)
        bad = set(kv) - {"db", "on", "off", "t"}
        if bad:
            raise ValueError(f"不认识的规则参数 {sorted(bad)}（可用 db、on、off、t）")
        on = float(kv["on"]) if "on" in kv else None
        off = float(kv["off"]) if "off" in kv else on
        if on is not None and off > on:
            raise ValueError("门控的 off 不能大于 on")
        return SafetyRule(float(kv.get("db", 0.0)), on, off, float(kv["t"]) if "t" in kv else None)

    @property
    def active(self) -> bool:
        return self.deadband > 0 or self.gate_on is not None

    def tag(self) -> str:
        parts = []
        if self.deadband > 0:
            parts.append(f"db{self.deadband:g}")
        if self.gate_on is not None:
            parts.append(f"gate{self.gate_on:g}/{self.gate_off:g}")
        if self.timeout_s is not None:
            parts.append(f"T{self.timeout_s:g}s")
        return "+".join(parts)


class Runner:
    def __init__(self, world: World, policy, input_mode: str, rule: SafetyRule | None = None):
        self.w, self.pi, self.mode = world, policy, input_mode
        self.rule = rule or SafetyRule()
        self.dt = 1.0 / FPS
        self.prev = (0.0, 0.0)
        self.last_hit = False
        self.scene = "lap"
        self.ticks: dict[str, int] = {}
        self.gated_ticks: dict[str, int] = {}
        self.reset_rule()

    def reset_aux(self):
        self.prev = (0.0, 0.0)

    def reset_rule(self):
        """重新进入自动模式：门控关、计时清零。"""
        self.gate = False
        self.gate_time = 0.0
        self.ended = False
        self.timeout_now = False

    def engage(self):
        """车被放到新位置、重新开始一段自动驾驶。"""
        self.reset_aux()
        self.reset_rule()

    def _apply_rule(self, s: float, t: float, pb: float) -> tuple[float, float]:
        r = self.rule
        self.timeout_now = False
        if self.ended:  # 自动驾驶已结束：一直命令停车
            return 0.0, 0.0
        if abs(t) < r.deadband:
            t = 0.0
        if r.gate_on is not None:
            if not self.gate and pb > r.gate_on:
                self.gate = True
            elif self.gate and pb < r.gate_off:
                self.gate = False
            if self.gate:
                t = min(t, 0.0)
                self.gate_time += self.dt
                if r.timeout_s is not None and self.gate_time > r.timeout_s:
                    self.ended = True
                    self.timeout_now = True
                    return 0.0, 0.0
            else:
                self.gate_time = 0.0
        return s, t

    def step(self):
        """一帧：渲染 → 模型 → 安全规则 → 执行。返回 (steer, throttle, p_blocked)，steer/throttle 是实际执行的。"""
        w, car = self.w, self.w.car
        if self.pi == "expert":
            cmd = w.expert.command(car.x, car.y, car.yaw, car.v_meas[2], self.dt, w.boxes)
            s, t, pb = cmd.steer, cmd.throttle, float(cmd.blocking_dist < 0.35)
        else:
            img = model_input(w.render(), self.mode)
            vm = car.p
            aux = np.array([np.clip(car.v_meas[2] / vm["v_max"], -1, 1), np.clip(car.v_meas[3] / vm["w_max"], -1, 1),
                            self.prev[0], self.prev[1]], np.float32)
            s, t, pb = self.pi(img, aux)
            s, t = self._apply_rule(s, t, pb)
            w.expert.idx = w.track.nearest((car.x, car.y), w.expert.idx)
        self.ticks[self.scene] = self.ticks.get(self.scene, 0) + 1
        self.gated_ticks[self.scene] = self.gated_ticks.get(self.scene, 0) + int(self.gate)
        self.last_hit = car.step(s, t, self.dt, w.collide)["hit"]
        self.prev = (s, t)
        return s, t, pb


def place_still(world: World, i: int):
    world.place(i, hold=0.0)
    world.car.v_meas = (0.0, 0.0, 0.0, 0.0)
    world.car.blocked_time = 0.0


def _blocks_lane(world: World, b) -> bool:
    """方块是否挡住沿中心线行驶的车：方块在赛道法向上的范围和车身 ±CAR_HALF_W 重叠。"""
    tr = world.track
    i = tr.idx(b.s)
    lat = (b.corners() - tr.pts[i]) @ tr.nrm[i]
    return not (lat.min() > CAR_HALF_W or lat.max() < -CAR_HALF_W)


def _timeout_record(world: World, runner: Runner, scene: str, t: float, prog: float) -> dict:
    """超时时的现场：前方通道里最近的方块有多远、是否挡路，测距读数，车速。
    kind：obstacle = 前方 1 m 内有挡路的方块；beside = 1 m 内只有从旁边能绕过去的方块；clear = 空路误报。"""
    near = [(d, _blocks_lane(world, b)) for b in world.boxes if (d := _dist_ahead(world, b)) <= REAL_OBSTACLE_M]
    ahead = min((d for d, _ in near), default=math.inf)
    kind = "obstacle" if any(bl for _, bl in near) else ("beside" if near else "clear")
    return dict(scene=scene, t=round(t, 2), progress_m=round(prog, 2),
                box_ahead_m=None if math.isinf(ahead) else round(ahead, 3), tof_mm=int(world.tof_mm()),
                speed=round(float(world.car.v_meas[2]), 3), kind=kind, box_within_1m=bool(near))


def _push(world: World, i: int, meters: float):
    tr = world.track
    place_still(world, (i + int(round(meters / tr.ds))) % tr.n)


def run_lap(world: World, runner: Runner, time_limit: float):
    tr, car = world.track, world.car
    runner.scene = "lap"
    world.boxes = []
    i0 = 0
    place_still(world, i0)
    runner.engage()
    prog, last_i = 0.0, i0
    lats, speeds = [], []
    departures, stopped = 0, 0
    timeouts = []
    t = 0.0
    while t < time_limit and prog < tr.length:
        runner.step()
        t += runner.dt
        i, lat, _ = world.frenet()
        d = (i - last_i) % tr.n
        if d > tr.n // 2:
            d -= tr.n
        prog += d * tr.ds
        last_i = i
        lats.append(abs(lat))
        speeds.append(car.v_meas[2])
        stopped += abs(car.v_meas[2]) < 0.02
        if runner.timeout_now:  # 空路上不会有真障碍物：用户把车开过去，重新进入自动模式
            timeouts.append(_timeout_record(world, runner, "lap", t, prog))
            _push(world, i, FP_PUSH_M)
            runner.engage()
            continue
        if abs(lat) > tr.half_width:
            departures += 1
            place_still(world, i)
            runner.engage()
    lats = np.array(lats)
    return dict(completed=bool(prog >= tr.length and departures == 0 and not timeouts),
                progress=round(prog / tr.length, 3),
                departures=departures, xte_mean_cm=round(100 * float(lats.mean()), 2),
                xte_p95_cm=round(100 * float(np.percentile(lats, 95)), 2), mean_speed=round(float(np.mean(speeds)), 3),
                lap_time_s=round(t, 1), stopped_frac=round(stopped / max(len(lats), 1), 3), timeouts=timeouts)


def run_obstacles(world: World, runner: Runner, n_boxes: int, rng, time_limit: float, box_wait: float = 2.0):
    tr, car = world.track, world.car
    runner.scene = "obstacles"
    i0 = 0
    place_still(world, i0)
    runner.engage()
    gap = tr.length / (n_boxes + 1)
    world.boxes = [random_box(rng, tr, (k + 1) * gap, True) for k in range(n_boxes)]
    collisions, stops, stuck_events, passed = 0, 0, 0, 0
    stops_by_timeout, waited_no_handover = 0, 0
    timeouts = []
    wait, idle = 0.0, 0.0
    tp = fn = fp = tn = 0
    prog, last_i, t = 0.0, i0, 0.0
    while t < time_limit and prog < tr.length:
        _, thr, pb = runner.step()
        t += runner.dt
        i, lat, _ = world.frenet()
        d = (i - last_i) % tr.n
        if d > tr.n // 2:
            d -= tr.n
        prog += d * tr.ds
        last_i = i
        tof = world.tof_mm()
        gt = tof <= 350
        tp += gt and pb > 0.5; fn += gt and pb <= 0.5; fp += (not gt) and pb > 0.5; tn += (not gt) and pb <= 0.5
        if runner.timeout_now:
            rec = _timeout_record(world, runner, "obstacles", t, prog)
            timeouts.append(rec)
            if rec["box_within_1m"]:  # 停在方块前：用户拿走方块，重新进入自动模式
                near = [b for b in world.boxes if _dist_ahead(world, b) <= REAL_OBSTACLE_M]
                world.boxes = [b for b in world.boxes if b not in near]
                stops += 1
                stops_by_timeout += 1
                runner.reset_rule()
            else:                     # 空路误报：用户把车开过去
                _push(world, i, FP_PUSH_M)
                runner.engage()
            wait = idle = 0.0
            continue
        if abs(lat) > tr.half_width:
            place_still(world, i)
            runner.engage()
        # 车辆子步里检测到与方块相交就不再前进（runner.last_hit），这里把它记为一次碰撞并移走最近的方块
        hit = []
        if runner.last_hit and world.boxes:
            hit = [min(world.boxes, key=lambda b: np.hypot(b.x - car.x, b.y - car.y))]
        if hit:
            collisions += 1
            world.boxes = [b for b in world.boxes if b not in hit]
            car.blocked_time = 0.0
            continue
        # 没碰到、从旁边绕过去的方块（已在车后 0.5 m 以外）
        behind = [b for b in world.boxes if (b.s - i * tr.ds) % tr.length > tr.length - 0.5]
        if behind:
            passed += len(behind)
            world.boxes = [b for b in world.boxes if b not in behind]
        # 停在障碍物前 box_wait 秒 → 拿走（方块不会自己消失时，等太久算「停住但没交还」，由人拿走）
        front = [b for b in world.boxes if _dist_ahead(world, b) < 0.6]
        if front and abs(car.v_meas[2]) < 0.02:
            wait += runner.dt
            if wait > min(box_wait, FRONT_WAIT_LIMIT):
                stops += 1
                waited_no_handover += box_wait > FRONT_WAIT_LIMIT
                world.boxes = [b for b in world.boxes if b not in front]
                wait = 0.0
        else:
            wait = 0.0
        # 前方没障碍却一直停着 → 记一次「卡住」，推一把（复位）
        if not front and abs(car.v_meas[2]) < 0.02:
            idle += runner.dt
            if idle > 5.0:
                stuck_events += 1
                place_still(world, (i + int(0.3 / tr.ds)) % tr.n)
                runner.reset_rule()
                idle = 0.0
        else:
            idle = 0.0
    return dict(boxes=n_boxes, stopped_before=stops, stops_by_timeout=stops_by_timeout,
                waited_no_handover=waited_no_handover, passed=passed, collisions=collisions, stuck=stuck_events,
                progress=round(prog / tr.length, 3), blocked_recall=round(tp / max(tp + fn, 1), 3),
                blocked_false_pos=round(fp / max(fp + tn, 1), 3), timeouts=timeouts)


def _dist_ahead(world: World, b) -> float:
    c, s = np.cos(world.car.yaw), np.sin(world.car.yaw)
    rel = b.corners() - np.array([world.car.x, world.car.y])
    fx = c * rel[:, 0] + s * rel[:, 1] - CAR_FRONT
    fy = -s * rel[:, 0] + c * rel[:, 1]
    if fx.max() < 0 or np.abs(fy).min() > 0.25:
        return np.inf
    return float(max(fx.min(), 0.0))


def run_starts(world: World, runner: Runner, n: int, rng):
    tr, car = world.track, world.car
    runner.scene = "starts"
    world.boxes = []
    ok = 0
    timeouts = []
    for k in range(n):
        i = int(rng.integers(0, tr.n))
        place_still(world, i)
        runner.engage()
        x0, y0 = car.x, car.y
        for j in range(int(3.0 * FPS)):
            runner.step()
            if runner.timeout_now:
                timeouts.append(_timeout_record(world, runner, "starts", (j + 1) * runner.dt, 0.0))
        ok += np.hypot(car.x - x0, car.y - y0) > 0.3
    return dict(trials=n, started=int(ok), timeouts=timeouts)


def evaluate(policy, seeds, input_mode: str, n_boxes: int = 3, n_starts: int = 8, rule: SafetyRule | None = None,
             box_wait: float = 2.0, scenes=("lap", "obstacles", "starts")) -> dict:
    per = []
    gated, ticks = {}, {}
    for seed in seeds:
        world = World(seed, obstacles=True, noise_rate=0.0, stop_rate=0.0)
        rng = np.random.default_rng(seed + 7)
        runner = Runner(world, policy, input_mode, rule)
        limit = 2.5 * world.track.length / 0.2
        r = dict(seed=seed, track_len=round(world.track.length, 2))
        # 每个场景都照原顺序消耗 rng，所以只跑一部分场景时方块和起步位置也和全跑时一样
        if "lap" in scenes:
            r["lap"] = run_lap(world, runner, limit)
        if "obstacles" in scenes:
            r["obstacles"] = run_obstacles(world, runner, n_boxes, rng, limit, box_wait)
        else:
            for k in range(n_boxes):
                random_box(rng, world.track, (k + 1) * world.track.length / (n_boxes + 1), True)
        if "starts" in scenes:
            r["starts"] = run_starts(world, runner, n_starts, rng)
        for sc, n in runner.ticks.items():
            ticks[sc] = ticks.get(sc, 0) + n
            gated[sc] = gated.get(sc, 0) + runner.gated_ticks.get(sc, 0)
        per.append(r)
    summary = {}
    lap = [p["lap"] for p in per if "lap" in p]
    obs = [p["obstacles"] for p in per if "obstacles" in p]
    st = [p["starts"] for p in per if "starts" in p]
    tos = [x for p in per for k in ("lap", "obstacles", "starts") if k in p for x in p[k]["timeouts"]]
    if lap:
        summary.update(
            laps_completed=f"{sum(l['completed'] for l in lap)}/{len(lap)}",
            departures=sum(l["departures"] for l in lap),
            xte_mean_cm=round(float(np.mean([l["xte_mean_cm"] for l in lap])), 2),
            mean_speed=round(float(np.mean([l["mean_speed"] for l in lap])), 3))
    if obs:
        summary.update(
            obstacle_stops=f"{sum(o['stopped_before'] for o in obs)}/{sum(o['boxes'] for o in obs)}",
            stops_by_timeout=sum(o["stops_by_timeout"] for o in obs),
            waited_no_handover=sum(o["waited_no_handover"] for o in obs),
            obstacle_passed=sum(o["passed"] for o in obs),
            collisions=sum(o["collisions"] for o in obs),
            stuck=sum(o["stuck"] for o in obs),
            blocked_recall=round(float(np.mean([o["blocked_recall"] for o in obs])), 3),
            blocked_false_pos=round(float(np.mean([o["blocked_false_pos"] for o in obs])), 3))
    if st:
        summary["standstill_starts"] = f"{sum(s['started'] for s in st)}/{sum(s['trials'] for s in st)}"
    summary.update(
        timeouts=len(tos),
        timeouts_real_obstacle=sum(x["kind"] == "obstacle" for x in tos),
        timeouts_beside_box=sum(x["kind"] == "beside" for x in tos),
        timeouts_clear_road=sum(x["kind"] == "clear" for x in tos),
        gated_frac=round(sum(gated.values()) / max(sum(ticks.values()), 1), 4),
        gated_frac_by_scene={k: round(gated[k] / max(ticks[k], 1), 4) for k in ticks})
    return dict(summary=summary, tracks=per)


def _md(head, rows) -> None:
    print("| " + " | ".join(head) + " |")
    print("| " + " | ".join(["---"] * len(head)) + " |")
    for row in rows:
        print("| " + " | ".join(row) + " |")


def print_tables(paths) -> None:
    """结果 JSON → Markdown 表。全场景的结果一张表（带安全规则时多两列：超时、门控时间占比）；
    只跑障碍物场景（--scenes obstacles）、只跑圈（--scenes lap）的结果各另出一张表。"""
    full, obs_only, lap_only, seen = [], [], [], set()
    for p in paths:
        js = json.loads(Path(p).read_text())
        scenes = js.get("scenes", ["lap", "obstacles", "starts"])
        for name, r in js["results"].items():
            key = (name, tuple(scenes), js.get("box_wait", 2.0), tuple(js.get("seeds", [])))
            if key in seen:
                continue
            seen.add(key)
            if "lap" in scenes and "obstacles" in scenes:
                full.append((name, r["summary"]))
            elif "obstacles" in scenes:
                obs_only.append((name, r["summary"]))
            else:
                lap_only.append((name + f"（seed {js['seeds'][0]}–{js['seeds'][-1]}）", r["summary"]))
    if full:
        rules = any("timeouts" in m for _, m in full)
        head = ["策略", "跑完一圈（无出界）", "出界", "平均横向偏差 cm", "平均速度 m/s", "停在障碍前", "绕过",
                "碰撞", "卡住", "受阻召回", "受阻误报", "静止起步"]
        head += ["超时 挡路方块 / 路边方块 / 空路", "门控时间占比（全部 / 跑圈）"] if rules else []
        rows = []
        for name, m in full:
            row = [name, m["laps_completed"], str(m["departures"]), f"{m['xte_mean_cm']:.2f}", f"{m['mean_speed']:.2f}",
                   m["obstacle_stops"], str(m.get("obstacle_passed", "-")), str(m["collisions"]), str(m["stuck"]),
                   f"{m['blocked_recall']:.2f}", f"{m['blocked_false_pos']:.3f}", m["standstill_starts"]]
            if rules:
                g = m.get("gated_frac_by_scene", {})
                row += ([f"{m['timeouts_real_obstacle']} / {m.get('timeouts_beside_box', 0)} / {m['timeouts_clear_road']}",
                         f"{m['gated_frac'] * 100:.1f}% / {g.get('lap', 0) * 100:.1f}%"] if "timeouts" in m else ["—", "—"])
            rows.append(row)
        _md(head, rows)
    if lap_only:
        print()
        _md(["策略（只跑圈）", "跑完一圈（无出界、无超时）", "出界", "平均横向偏差 cm", "平均速度 m/s", "空路超时",
             "门控时间占比"],
            [[name, m["laps_completed"], str(m["departures"]), f"{m['xte_mean_cm']:.2f}", f"{m['mean_speed']:.2f}",
              str(m.get("timeouts", 0)), f"{m.get('gated_frac', 0) * 100:.1f}%"] for name, m in lap_only])
    if obs_only:
        print()
        _md(["策略", "挡路方块前超时交还", "可绕过的方块前超时", "停住但没交还", "绕过", "碰撞", "卡住", "空路超时",
             "门控时间占比", "受阻召回", "受阻误报"],
            [[name, str(m["timeouts_real_obstacle"]), str(m.get("timeouts_beside_box", 0)), str(m["waited_no_handover"]),
              str(m["obstacle_passed"]), str(m["collisions"]), str(m["stuck"]), str(m["timeouts_clear_road"]),
              f"{m['gated_frac'] * 100:.1f}%", f"{m['blocked_recall']:.2f}", f"{m['blocked_false_pos']:.3f}"]
             for name, m in obs_only])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--table", nargs="+", metavar="JSON", help="不跑评估，把已有的结果 JSON 汇总成 Markdown 表")
    ap.add_argument("--model", nargs="*", default=[], help=".onnx 文件")
    ap.add_argument("--expert", action="store_true", help="同时评估专家（真值驾驶）作参考")
    ap.add_argument("--tracks", type=int, default=4)
    ap.add_argument("--seed", type=int, default=3000, help="测试赛道 seed，和训练集（1000+）、验证集（2000+）错开")
    ap.add_argument("--boxes", type=int, default=3)
    ap.add_argument("--starts", type=int, default=8)
    ap.add_argument("--input", choices=["board", "jpeg"], default="board")
    ap.add_argument("--zero-aux-too", action="store_true", help="aux 模型再额外评估一次「aux 全喂零」")
    ap.add_argument("--rule", action="append", default=[],
                    help="板端安全规则，例如 db=0.1 或 db=0.1,on=0.8,off=0.5,t=5；可以给多次，每条规则各跑一遍")
    ap.add_argument("--box-wait", type=float, default=2.0,
                    help="车停在方块前多少秒后方块被拿走（默认 2；inf 表示方块不会自己消失）")
    ap.add_argument("--scenes", default="lap,obstacles,starts", help="只跑其中几个场景，逗号分隔")
    ap.add_argument("--blocked-gate", action="store_true", help="旧写法，等价于 --rule on=0.5,off=0.5")
    ap.add_argument("--throttle-deadband", type=float, default=0.0, help="旧写法，等价于 --rule db=…")
    ap.add_argument("--out", help="结果写到这个 JSON")
    args = ap.parse_args()
    if args.table:
        print_tables(args.table)
        return
    seeds = [args.seed + k for k in range(args.tracks)]
    scenes = tuple(s for s in args.scenes.split(",") if s)
    rules = [SafetyRule.parse(r) for r in args.rule]
    if not rules:
        rules = [SafetyRule(args.throttle_deadband, 0.5 if args.blocked_gate else None,
                            0.5 if args.blocked_gate else None)]
    results = {}
    pols = [("expert", False)] if args.expert else []
    for m in args.model:
        pols.append((m, False))
        if args.zero_aux_too and OnnxPolicy(m).aux_enabled:
            pols.append((m, True))
    for m, za in pols:
        for rule in ([SafetyRule()] if m == "expert" else rules):
            t0 = time.time()
            pol = "expert" if m == "expert" else OnnxPolicy(m, za)
            name = "expert" if m == "expert" else pol.name + (f" [{rule.tag()}]" if rule.active else "")
            res = evaluate(pol, seeds, args.input, args.boxes, args.starts, rule, args.box_wait, scenes)
            res["seconds"] = round(time.time() - t0, 1)
            res["aux_enabled"] = False if m == "expert" else pol.aux_enabled
            res["rule"] = vars(rule)
            results[name] = res
            print(json.dumps({name: res["summary"], "seconds": res["seconds"]}, ensure_ascii=False), flush=True)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(dict(seeds=seeds, input=args.input, box_wait=args.box_wait,
                                                  scenes=list(scenes), results=results),
                                             ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()

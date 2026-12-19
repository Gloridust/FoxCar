"""闭环评估：让模型在没见过的仿真赛道上开车。

    python -m sim.evaluate --model m1.onnx m2.onnx --tracks 4 --seed 3000 --out result.json
    python -m sim.evaluate --expert ...        # 专家（用真值）作为参考上限

模型输入走板端口径（负责人给的 NV12 路径）：渲染的 320x192 RGB → NV12 → Y 2x2 盒式平均 → BT.601 → RGB uint8；
--input jpeg 则改用训练读取口径（JPEG 编解码 + Image.reduce(2)）。
aux 变体喂 [v/v_max, w/w_max, 模型上一帧 steer, 上一帧 throttle]，v、w 用编码器测速，起步和每次复位时全为零。

三个场景（每条赛道都跑）：
- lap：无障碍物，从静止出发跑一圈。中心越过边线（|横向偏差| > 车道半宽）记一次出界，把车放回中心线（静止）继续。
- obstacles：车道里每隔几米放一个方块。车停在方块前 2 秒后方块被拿走；车身碰到方块记一次碰撞，方块移走继续。
- starts：赛道上随机挑 8 个前方无障碍的位置，静止、aux 全零，3 秒内开出 0.3 m 算起步成功。
默认直接用模型的油门；--blocked-gate 模拟板端可选的安全规则（受阻概率 > 0.5 时油门不超过 0），
--throttle-deadband 模拟油门死区（|油门| 小于它时当 0）。
"""

from __future__ import annotations

import argparse
import io
import json
import time
from pathlib import Path

import numpy as np
from PIL import Image

from sim.scene import random_box
from sim.vehicle import CAR_FRONT
from sim.world import FPS, World
from train.foxdata import board_input_from_rgb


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


class Runner:
    def __init__(self, world: World, policy, input_mode: str, blocked_gate: bool = False, deadband: float = 0.0):
        self.w, self.pi, self.mode = world, policy, input_mode
        self.gate, self.deadband = blocked_gate, deadband
        self.dt = 1.0 / FPS
        self.prev = (0.0, 0.0)
        self.last_hit = False

    def reset_aux(self):
        self.prev = (0.0, 0.0)

    def step(self):
        """一帧：渲染 → 模型 → 执行。返回 (steer, throttle, p_blocked)。"""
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
            if self.gate and pb > 0.5:  # 板端可选的安全规则：模型认为前方受阻时油门不超过 0
                t = min(t, 0.0)
            if abs(t) < self.deadband:  # 板端可选：油门死区，避免停车时的小油门让车往前蹭
                t = 0.0
            w.expert.idx = w.track.nearest((car.x, car.y), w.expert.idx)
        self.last_hit = car.step(s, t, self.dt, w.collide)["hit"]
        self.prev = (s, t)
        return s, t, pb


def place_still(world: World, i: int):
    world.place(i, hold=0.0)
    world.car.v_meas = (0.0, 0.0, 0.0, 0.0)
    world.car.blocked_time = 0.0


def run_lap(world: World, runner: Runner, time_limit: float):
    tr, car = world.track, world.car
    world.boxes = []
    i0 = 0
    place_still(world, i0)
    runner.reset_aux()
    prog, last_i = 0.0, i0
    lats, speeds = [], []
    departures, stopped = 0, 0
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
        if abs(lat) > tr.half_width:
            departures += 1
            place_still(world, i)
            runner.reset_aux()
    lats = np.array(lats)
    return dict(completed=bool(prog >= tr.length and departures == 0), progress=round(prog / tr.length, 3),
                departures=departures, xte_mean_cm=round(100 * float(lats.mean()), 2),
                xte_p95_cm=round(100 * float(np.percentile(lats, 95)), 2), mean_speed=round(float(np.mean(speeds)), 3),
                lap_time_s=round(t, 1), stopped_frac=round(stopped / max(len(lats), 1), 3))


def run_obstacles(world: World, runner: Runner, n_boxes: int, rng, time_limit: float):
    tr, car = world.track, world.car
    i0 = 0
    place_still(world, i0)
    runner.reset_aux()
    gap = tr.length / (n_boxes + 1)
    world.boxes = [random_box(rng, tr, (k + 1) * gap, True) for k in range(n_boxes)]
    pending = list(world.boxes)
    collisions, stops, stuck_events, passed = 0, 0, 0, 0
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
        if abs(lat) > tr.half_width:
            place_still(world, i)
            runner.reset_aux()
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
        # 停在障碍物前 2 秒 → 拿走
        front = [b for b in world.boxes if _dist_ahead(world, b) < 0.6]
        if front and abs(car.v_meas[2]) < 0.02:
            wait += runner.dt
            if wait > 2.0:
                stops += 1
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
                idle = 0.0
        else:
            idle = 0.0
    return dict(boxes=n_boxes, stopped_before=stops, passed=passed, collisions=collisions, stuck=stuck_events,
                progress=round(prog / tr.length, 3), blocked_recall=round(tp / max(tp + fn, 1), 3),
                blocked_false_pos=round(fp / max(fp + tn, 1), 3))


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
    world.boxes = []
    ok = 0
    for k in range(n):
        i = int(rng.integers(0, tr.n))
        place_still(world, i)
        runner.reset_aux()
        x0, y0 = car.x, car.y
        for _ in range(int(3.0 * FPS)):
            runner.step()
        ok += np.hypot(car.x - x0, car.y - y0) > 0.3
    return dict(trials=n, started=int(ok))


def evaluate(policy, seeds, input_mode: str, n_boxes: int = 3, n_starts: int = 8, blocked_gate: bool = False,
             deadband: float = 0.0) -> dict:
    per = []
    for seed in seeds:
        world = World(seed, obstacles=True, noise_rate=0.0, stop_rate=0.0)
        rng = np.random.default_rng(seed + 7)
        runner = Runner(world, policy, input_mode, blocked_gate, deadband)
        limit = 2.5 * world.track.length / 0.2
        r = dict(seed=seed, track_len=round(world.track.length, 2))
        r["lap"] = run_lap(world, runner, limit)
        r["obstacles"] = run_obstacles(world, runner, n_boxes, rng, limit)
        r["starts"] = run_starts(world, runner, n_starts, rng)
        per.append(r)
    lap = [p["lap"] for p in per]
    obs = [p["obstacles"] for p in per]
    st = [p["starts"] for p in per]
    summary = dict(
        laps_completed=f"{sum(l['completed'] for l in lap)}/{len(lap)}",
        departures=sum(l["departures"] for l in lap),
        xte_mean_cm=round(float(np.mean([l["xte_mean_cm"] for l in lap])), 2),
        mean_speed=round(float(np.mean([l["mean_speed"] for l in lap])), 3),
        obstacle_stops=f"{sum(o['stopped_before'] for o in obs)}/{sum(o['boxes'] for o in obs)}",
        obstacle_passed=sum(o["passed"] for o in obs),
        collisions=sum(o["collisions"] for o in obs),
        stuck=sum(o["stuck"] for o in obs),
        blocked_recall=round(float(np.mean([o["blocked_recall"] for o in obs])), 3),
        blocked_false_pos=round(float(np.mean([o["blocked_false_pos"] for o in obs])), 3),
        standstill_starts=f"{sum(s['started'] for s in st)}/{sum(s['trials'] for s in st)}",
    )
    return dict(summary=summary, tracks=per)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", nargs="*", default=[], help=".onnx 文件")
    ap.add_argument("--expert", action="store_true", help="同时评估专家（真值驾驶）作参考")
    ap.add_argument("--tracks", type=int, default=4)
    ap.add_argument("--seed", type=int, default=3000, help="测试赛道 seed，和训练集（1000+）、验证集（2000+）错开")
    ap.add_argument("--boxes", type=int, default=3)
    ap.add_argument("--starts", type=int, default=8)
    ap.add_argument("--input", choices=["board", "jpeg"], default="board")
    ap.add_argument("--zero-aux-too", action="store_true", help="aux 模型再额外评估一次「aux 全喂零」")
    ap.add_argument("--blocked-gate", action="store_true",
                    help="模拟板端安全规则：受阻概率 > 0.5 时油门不超过 0（默认关，直接用模型油门）")
    ap.add_argument("--throttle-deadband", type=float, default=0.0,
                    help="模拟板端油门死区：|油门| 小于它时当 0（默认 0，不加）")
    ap.add_argument("--out", help="结果写到这个 JSON")
    args = ap.parse_args()
    seeds = [args.seed + k for k in range(args.tracks)]
    results = {}
    pols = [("expert", False)] if args.expert else []
    for m in args.model:
        pols.append((m, False))
        if args.zero_aux_too and OnnxPolicy(m).aux_enabled:
            pols.append((m, True))
    for m, za in pols:
        t0 = time.time()
        pol = "expert" if m == "expert" else OnnxPolicy(m, za)
        name = "expert" if m == "expert" else (pol.name + ("+gate" if args.blocked_gate else "")
                                               + (f"+db{args.throttle_deadband:g}" if args.throttle_deadband else ""))
        res = evaluate(pol, seeds, args.input, args.boxes, args.starts, args.blocked_gate, args.throttle_deadband)
        res["seconds"] = round(time.time() - t0, 1)
        res["aux_enabled"] = False if m == "expert" else pol.aux_enabled
        results[name] = res
        print(json.dumps({name: res["summary"], "seconds": res["seconds"]}, ensure_ascii=False), flush=True)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(dict(seeds=seeds, input=args.input, blocked_gate=args.blocked_gate,
                                                  throttle_deadband=args.throttle_deadband,
                                                  results=results),
                                             ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

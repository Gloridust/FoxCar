"""生成仿真会话（格式见 docs/data-format.md）。

    python -m sim.generate --sessions 8 --frames 1200 --out .work/ml/datasets/sim_train --seed 1000

每个会话一条随机赛道（形状、车道宽、地板、胶带颜色、光照、相机安装误差、车辆参数都随机），
会话之间互不相同；同一个 seed 结果可复现。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import multiprocessing as mp
import os
import time
from pathlib import Path

import numpy as np

from sim.world import FPS, World
from sim.writer import JPEG_QUALITY, SessionWriter, git_rev


def run_session(args) -> dict:
    out, seed, frames, obstacles, date, git = args
    t0 = time.time()
    world = World(seed, obstacles=obstacles)
    rng = world.rng
    name = f"{date}_sim_{seed:06d}"
    notes = json.dumps({"generator": "sim.generate", "seed": seed, "track_len_m": round(world.track.length, 2),
                        "half_width_m": round(world.track.half_width, 3), "obstacles": bool(world.obstacles),
                        "style": world.floor.style, "expert": world.expert.style(),
                        "camera": {"cam_h": round(world.cam.cam_h, 3), "pitch_deg": round(world.cam.pitch_deg, 2),
                                   "cam_x": round(world.cam.cam_x, 3)}},
                       ensure_ascii=False, separators=(",", ":"))
    mono0 = int(rng.uniform(50, 5000) * 1e9)
    w = SessionWriter(out, name, FPS, world.cam.hfov_deg, world.cam.width, world.cam.height,
                      JPEG_QUALITY, notes, mono0, git)
    st = dict(blocked=0, noise=0, launch=0, stall=0, reset=0, idle=0, v=0.0)
    for i in range(frames):
        img = world.render()
        rec = world.step_expert()
        t_ns = mono0 + int(round(i * 1e9 / FPS + rng.normal(0, 3e5)))
        w.write(img, rec, t_ns)
        st["blocked"] += rec["tof_mm"] is not None and rec["tof_mm"] <= 350
        st["noise"] += rec["noise"]
        st["launch"] += abs(rec["v"]) < 0.05 and rec["throttle"] > 0.05
        st["idle"] += abs(rec["v"]) < 0.02 and rec["throttle"] < 0.02
        st["stall"] += rec["event"] == "stall"
        st["reset"] += rec["event"] == "sim_reset"
        st["v"] += rec["v"] / frames
    w.close()
    return dict(session=name, frames=frames, seconds=round(time.time() - t0, 1), **st)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sessions", type=int, required=True)
    ap.add_argument("--frames", type=int, required=True, help="每个会话的帧数（20 帧/秒）")
    ap.add_argument("--out", required=True)
    ap.add_argument("--seed", type=int, default=0, help="第 k 个会话用 seed+k")
    ap.add_argument("--workers", type=int, default=min(4, os.cpu_count() or 1))
    ap.add_argument("--obstacles", choices=["auto", "on", "off"], default="auto")
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    date = dt.date.today().isoformat()
    obstacles = {"auto": None, "on": True, "off": False}[args.obstacles]
    git = git_rev()
    jobs = [(out, args.seed + k, args.frames, obstacles, date, git) for k in range(args.sessions)]
    t0 = time.time()
    if args.workers > 1 and len(jobs) > 1:
        with mp.get_context("fork").Pool(min(args.workers, len(jobs))) as pool:
            results = list(pool.imap_unordered(run_session, jobs))
    else:
        results = [run_session(j) for j in jobs]
    for r in sorted(results, key=lambda r: r["session"]):
        print(json.dumps(r, ensure_ascii=False))
    n = sum(r["frames"] for r in results)
    print(f"{len(results)} sessions, {n} frames, {time.time() - t0:.1f}s -> {out}")


if __name__ == "__main__":
    main()

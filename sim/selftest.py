"""仿真器自检：坐标手性、投影一致性、运动学方向、专家转向符号、会话格式。

    python -m sim.selftest

手性检查很重要：如果仿真里左右弄反了，闭环评估照样能过（自洽），但模型上了真车会左右颠倒。
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import numpy as np

from sim.camera import Camera
from sim.scene import Box
from sim.vehicle import DiffDrive
from sim.world import World


def check_camera():
    cam = Camera()
    W, H = cam.width, cam.height
    left = cam.project(np.array([[1.0, 0.3, 0.0]]))[0]
    right = cam.project(np.array([[1.0, -0.3, 0.0]]))[0]
    near = cam.project(np.array([[0.4, 0.0, 0.0]]))[0]
    far = cam.project(np.array([[3.0, 0.0, 0.0]]))[0]
    assert left[0] < W / 2 < right[0], (left, right)          # 车体 y>0（左）→ 图像左半边
    assert far[1] < near[1], (near, far)                     # 远处在图像上方
    # 射线与投影互逆
    R = cam.rays()
    o = cam.origin()
    k = (H - 10) * W + 37  # 靠近底部的一个像素
    t = -o[2] / R[k, 2]
    p = o + t * R[k]
    uv = cam.project(p[None])[0]
    assert np.allclose(uv, [37 + 0.5, H - 10 + 0.5], atol=1e-6), uv
    return {"left_u": round(float(left[0]), 1), "right_u": round(float(right[0]), 1)}


def check_render_handedness():
    w = World(123, obstacles=False)
    car = w.car
    c, s = np.cos(car.yaw), np.sin(car.yaw)
    # 车前 0.8 m、偏左 0.25 m 放一个高 0.3 m 的盒子，应该出现在图像左半边
    bx, by = car.x + 0.8 * c - 0.25 * s, car.y + 0.8 * s + 0.25 * c
    base = w.renderer.render(car.x, car.y, car.yaw, [])
    img = w.renderer.render(car.x, car.y, car.yaw,
                            [Box(bx, by, 0.0, 0.08, 0.08, 0.3, np.array([255.0, 0, 255]), True, 0.0)])
    diff = np.abs(img.astype(int) - base.astype(int)).sum(-1) > 60
    cols = np.nonzero(diff.any(0))[0]
    assert len(cols) > 5, "box not visible"
    assert cols.mean() < w.cam.width / 2, cols.mean()
    return {"box_cols_mean": round(float(cols.mean()), 1)}


def check_vehicle():
    car = DiffDrive(np.random.default_rng(0))
    for _ in range(40):
        car.step(steer=0.5, throttle=0.5, dt=0.05)
    assert car.yaw > 0.5 and car.y > 0.05, (car.yaw, car.y)   # steer>0 → 左转（逆时针）
    v_l, v_r, v, w = car.v_meas
    assert v_r > v_l and w > 0
    return {"yaw_after_2s": round(car.yaw, 2)}


def check_expert_sign():
    w = World(7, obstacles=False, noise_rate=0.0, stop_rate=0.0)
    tr = w.track
    agree = n = 0
    for _ in range(600):
        rec = w.step_expert()
        i = w.expert.idx
        k = tr.kappa[(i + int(0.3 / tr.ds)) % tr.n]
        if abs(k) > 0.8 and abs(rec["steer"]) > 0.05:
            n += 1
            agree += np.sign(k) == np.sign(rec["steer"])
    assert n > 20 and agree / n > 0.9, (agree, n)
    _, lat, dh = w.frenet()
    return {"steer_sign_agree": round(agree / n, 3), "n": n}


def check_session_format():
    from sim.generate import run_session
    from train.foxdata import LOG_KEYS, load_session
    with tempfile.TemporaryDirectory() as d:
        r = run_session((Path(d), 42, 40, True, "2026-01-01", "test"))
        s = load_session(Path(d) / r["session"])
        meta = json.loads((s.path / "meta.json").read_text())
        assert list(meta) == ["schema", "session", "car_id", "sim", "created_wall", "created_mono_ns",
                              "software", "camera", "vehicle", "notes",
                              "frames", "dropped", "duration_s", "ended_wall"], list(meta)
        assert meta["sim"] is True and meta["frames"] == 40 and meta["dropped"] == 0
        assert list(meta["camera"]) == ["sensor", "width", "height", "fps", "crop", "hfov_deg", "jpeg"]
        assert list(meta["vehicle"]) == ["wheel_diameter_m", "track_width_m", "v_max", "w_max", "counts_per_rev",
                                         "encoders"]
        assert all(list(row) == LOG_KEYS for row in s.rows) and len(s.rows) == 40
        t = np.array([row["t_ns"] for row in s.rows])
        assert (np.diff(t) > 0).all()
        assert len(list((s.path / "frames").glob("*.jpg"))) == 40
    return {"frames": 40}


def check_safety_rule():
    """板端安全规则的状态机：死区、迟滞门控、连续打开超时。"""
    from sim.evaluate import Runner, SafetyRule
    r = Runner.__new__(Runner)          # 只测规则本身，不需要世界和模型
    r.rule, r.dt = SafetyRule.parse("db=0.1,on=0.8,off=0.5,t=5"), 0.05
    r.reset_rule()
    assert r._apply_rule(0.2, 0.05, 0.1) == (0.2, 0.0)          # 死区
    assert r._apply_rule(0.2, -0.3, 0.1) == (0.2, -0.3)         # 倒车不受死区影响
    assert r._apply_rule(0.2, 0.6, 0.7) == (0.2, 0.6) and not r.gate   # 0.7 < on，不开
    assert r._apply_rule(0.3, 0.6, 0.85) == (0.3, 0.0) and r.gate      # 打开：油门 ≤ 0，转向照常
    assert r._apply_rule(0.3, 0.6, 0.6) == (0.3, 0.0) and r.gate       # 迟滞：0.6 > off，保持
    assert r._apply_rule(0.3, -0.4, 0.6) == (0.3, -0.4)                # 打开时允许倒车
    assert r._apply_rule(0.3, 0.6, 0.45) == (0.3, 0.6) and not r.gate  # < off，关
    n = 0
    while not r.timeout_now:
        r._apply_rule(0.1, 0.5, 0.9)
        n += 1
        assert n < 200
    assert n == 101, n                                               # 连续打开超过 5 s（101 × 50 ms）才超时
    assert r.ended and r._apply_rule(0.5, 0.8, 0.0) == (0.0, 0.0)      # 超时后一直停车
    r.reset_rule()
    for _ in range(80):
        r._apply_rule(0.0, 0.5, 0.9)
    r._apply_rule(0.0, 0.5, 0.3)                                     # 中途关一次，计时清零
    for _ in range(100):
        r._apply_rule(0.0, 0.5, 0.9)
    assert not r.ended
    return {"ticks_to_timeout": n}


def main():
    for f in (check_camera, check_render_handedness, check_vehicle, check_expert_sign, check_session_format,
              check_safety_rule):
        print(f.__name__, "ok", f())


if __name__ == "__main__":
    main()

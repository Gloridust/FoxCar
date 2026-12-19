"""按 docs/data-format.md（v1）写会话目录：meta.json、log.jsonl、frames/000000000.jpg。

仿真里各字段的取值（sim/README.md 有完整说明）：
- mode="manual"、src="gamepad"、takeover=false：专家扮演拿手柄的人；
- steer / throttle：训练标签 = 专家在当前状态下的指令。噪声注入段里车实际执行的是加了扰动的指令，
  标签仍是专家的「纠正」指令（重标注）；
- cmd_v / cmd_w：实际执行的指令换算出的目标速度（噪声段里与 steer/throttle 不一致，其余时候一致）；
- raw：没有手柄，写 null；nn_*：没跑模型，写 null；
- tof_mm：模拟的前向单点测距；视野内没有障碍物时记量程上限 4000。训练时用它推出「受阻」标签。
- meta.camera：sensor="sim"、crop=null、jpeg="sw"（Pillow 软件编码，质量 85，与板端录制相同）。
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
from pathlib import Path

import numpy as np
from PIL import Image

from sim.vehicle import VEHICLE

JPEG_QUALITY = 85  # docs/data-format.md：录制帧 320x192、质量 85

LOG_KEYS = ["i", "t_ns", "frame", "mode", "src", "takeover", "steer", "throttle", "cmd_v", "cmd_w",
            "v_l", "v_r", "v", "w", "enc_l", "enc_r", "pwm_l", "pwm_r", "raw",
            "nn_steer", "nn_throttle", "nn_blocked", "battery_v", "tof_mm", "stall", "event"]


def git_rev() -> str | None:
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5,
                           cwd=Path(__file__).resolve().parent)
        return r.stdout.strip() or None
    except Exception:
        return None


def _r(x, n=4):
    return None if x is None else round(float(x), n)


class SessionWriter:
    def __init__(self, root: str | Path, name: str, fps: int, hfov_deg: float, width: int, height: int,
                 jpeg_quality: int, notes: str, mono0_ns: int, git: str | None = None):
        self.dir = Path(root) / name
        (self.dir / "frames").mkdir(parents=True, exist_ok=False)
        self.fps, self.q, self.mono0 = fps, int(jpeg_quality), int(mono0_ns)
        meta = {
            "schema": 1,
            "session": name,
            "car_id": "foxcar-sim",
            "sim": True,
            "created_wall": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "created_mono_ns": self.mono0,
            "software": {"foxcar": "0.1.0", "git": git},
            "camera": {"sensor": "sim", "width": width, "height": height, "fps": fps, "crop": None,
                       "hfov_deg": float(hfov_deg), "jpeg": "sw"},
            "vehicle": dict(VEHICLE, encoders=True),
            "notes": notes,
        }
        self.meta = meta
        self._write_meta()
        self.log = open(self.dir / "log.jsonl", "w")
        self.n = 0
        self.last_t = self.mono0

    def _write_meta(self):
        (self.dir / "meta.json").write_text(json.dumps(self.meta, ensure_ascii=False, indent=2) + "\n")

    def write(self, img: np.ndarray, rec: dict, t_ns: int) -> None:
        i = self.n
        frame = f"frames/{i:09d}.jpg"
        Image.fromarray(img).save(self.dir / frame, quality=self.q)
        row = {
            "i": i, "t_ns": int(t_ns), "frame": frame,
            "mode": "manual", "src": "gamepad", "takeover": False,
            "steer": _r(rec["steer"]), "throttle": _r(rec["throttle"]),
            "cmd_v": _r(rec["cmd_v"]), "cmd_w": _r(rec["cmd_w"]),
            "v_l": _r(rec["v_l"]), "v_r": _r(rec["v_r"]), "v": _r(rec["v"]), "w": _r(rec["w"]),
            "enc_l": int(rec["enc_l"]), "enc_r": int(rec["enc_r"]),
            "pwm_l": _r(rec["pwm_l"], 3), "pwm_r": _r(rec["pwm_r"], 3),
            "raw": None, "nn_steer": None, "nn_throttle": None, "nn_blocked": None,
            "battery_v": _r(rec["battery_v"], 2),
            "tof_mm": None if rec.get("tof_mm") is None else int(rec["tof_mm"]),
            "stall": bool(rec["stall"]), "event": rec.get("event"),
        }
        assert list(row) == LOG_KEYS
        self.log.write(json.dumps(row, separators=(",", ":")) + "\n")
        self.n += 1
        self.last_t = int(t_ns)

    def close(self) -> None:
        """停止录制：和板端一样在 meta.json 末尾补上 frames、dropped、duration_s、ended_wall。"""
        self.log.close()
        self.meta.update(frames=self.n, dropped=0,
                         duration_s=round((self.last_t - self.mono0) / 1e9 + 1.0 / self.fps, 2),
                         ended_wall=dt.datetime.now().astimezone().isoformat(timespec="seconds"))
        self._write_meta()

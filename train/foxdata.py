"""data-format v1 读取：会话目录 → 训练样本索引；以及与板端一致的图像预处理。

只依赖 numpy 和 Pillow，所以 PyTorch 训练环境和 RKNN 转换容器（Python 3.10）都能用。

板端模型输入的预处理（负责人 2026-12-19 给出的口径，训练必须一致）：
    相机 320x192 NV12 → Y 做 2x2 盒式平均降到 160x96，色度本来就是 160x96 直接用
    → JFIF 全范围 BT.601 转 RGB → uint8 NHWC [1,96,160,3]
训练时读录制的 JPEG（320x192），用 Pillow 解成 RGB 后 Image.reduce(2)（2x2 盒式平均），
不要用双线性或带抗混叠的缩放。见 load_frame()。

受阻标签：data-format v1 没有专门的字段，从已有字段推出来：
    - tof_mm 不为 null 且 <= blocked_mm → 1，否则 0；
    - 「stall」事件之前 stall_window 帧内（含堵转帧）→ 1；
    - tof_mm 为 null（车上没装测距）且附近没有堵转 → 未知（-1），训练时不计这一项损失。

转向 / 油门标签取哪些帧（label_policy）：只有人给的指令才是监督信号。
    - manual 且 src 是 gamepad / web：steer、throttle 都用；
    - auto / auto_steer 下人工接管（takeover=true 且 src 是 gamepad / web）：都用，这是 DAgger 纠偏，采样加权；
      但人松手后板端还保持接管约 1 s，这段摇杆在死区内的帧不是示范，不用（见 label_policy）；
      接管时只打方向、没给油门的帧（auto 下接管是人完全控制，车会减速）：转向是纠偏示范，油门不是，只用转向；
    - auto_steer 未接管：转向来自模型、油门来自人 → 只用 throttle；
    - auto 未接管：steer/throttle 就是模型自己的输出，不当标签（只在有受阻标签时留给 blocked 头）；
    - 手动时只打方向、油门为零（原地转向）的帧仍按静止帧丢掉：多半是摆车；只留转向标签的话，
      这些画面里的油门不受约束，模型可能边转边往前开。要学原地转向脱困，等录制有测距（受阻标签）再定；
    - agent：指令来自技能执行器，不用；
    - nn_steer / nn_throttle / nn_blocked 永远不当标签。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PIL import Image

IMG_H, IMG_W = 96, 160
PREPROC_VERSION = "box2-v1"
LOG_KEYS = ["i", "t_ns", "frame", "mode", "src", "takeover", "steer", "throttle", "cmd_v", "cmd_w",
            "v_l", "v_r", "v", "w", "enc_l", "enc_r", "pwm_l", "pwm_r", "raw",
            "nn_steer", "nn_throttle", "nn_blocked", "battery_v", "tof_mm", "stall", "event"]


# ---------------- 图像预处理 ----------------

def load_frame(path: str | Path) -> np.ndarray:
    """录制的 JPEG → 模型输入 uint8 [96,160,3] RGB（2x2 盒式平均）。"""
    with Image.open(path) as im:
        im = im.convert("RGB")
        if im.size == (2 * IMG_W, 2 * IMG_H):
            im = im.reduce(2)
        elif im.size != (IMG_W, IMG_H):
            im = im.resize((IMG_W, IMG_H), Image.BOX)
        return np.asarray(im, dtype=np.uint8).copy()


def rgb_to_nv12(rgb: np.ndarray):
    """RGB uint8 [H,W,3] → (Y [H,W], U [H/2,W/2], V [H/2,W/2])，JFIF 全范围 BT.601，色度 2x2 平均。"""
    f = rgb.astype(np.float32)
    r, g, b = f[..., 0], f[..., 1], f[..., 2]
    y = 0.299 * r + 0.587 * g + 0.114 * b
    u = -0.168736 * r - 0.331264 * g + 0.5 * b + 128
    v = 0.5 * r - 0.418688 * g - 0.081312 * b + 128
    def half(c):
        return 0.25 * (c[0::2, 0::2] + c[1::2, 0::2] + c[0::2, 1::2] + c[1::2, 1::2])
    q = lambda c: np.clip(np.round(c), 0, 255).astype(np.uint8)
    return q(y), q(half(u)), q(half(v))


def board_input_from_nv12(y: np.ndarray, u: np.ndarray, v: np.ndarray) -> np.ndarray:
    """板端路径：Y 2x2 盒式平均，色度原样，BT.601 全范围转 RGB。"""
    yf = y.astype(np.float32)
    yh = 0.25 * (yf[0::2, 0::2] + yf[1::2, 0::2] + yf[0::2, 1::2] + yf[1::2, 1::2])
    uf, vf = u.astype(np.float32) - 128, v.astype(np.float32) - 128
    r = yh + 1.402 * vf
    g = yh - 0.344136 * uf - 0.714136 * vf
    b = yh + 1.772 * uf
    return np.clip(np.round(np.stack([r, g, b], -1)), 0, 255).astype(np.uint8)


def board_input_from_rgb(rgb320: np.ndarray) -> np.ndarray:
    """仿真渲染的 320x192 RGB 当作相机画面，走一遍板端的 NV12 → 模型输入路径。"""
    return board_input_from_nv12(*rgb_to_nv12(rgb320))


# ---------------- 会话读取 ----------------

@dataclass
class Session:
    path: Path
    meta: dict
    rows: list

    @property
    def name(self) -> str:
        return self.meta.get("session", self.path.name)


def find_sessions(roots) -> list[Path]:
    """roots 可以是会话目录，也可以是包含多个会话的目录。"""
    out = []
    for r in roots:
        r = Path(r)
        if (r / "meta.json").exists():
            out.append(r)
        else:
            out += sorted(p.parent for p in r.glob("*/meta.json"))
    return out


def load_session(path: str | Path, check: bool = True) -> Session:
    path = Path(path)
    meta = json.loads((path / "meta.json").read_text())
    if meta.get("schema") != 1:
        raise ValueError(f"{path}: unsupported schema {meta.get('schema')}")
    rows = []
    with open(path / "log.jsonl", errors="replace") as f:
        lines = [line for line in f if line.strip()]
    for k, line in enumerate(lines):
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            if k != len(lines) - 1:
                raise ValueError(f"{path}: log.jsonl line {k} is not valid JSON") from None
            # 录制中途断电或拔 U 盘，最后一行可能只写了一半
            print(f"warning: {path}: last log line is truncated, skipped")
    if check:
        # 键的顺序不作要求（C++ 端的 JSON 库可能按字母序输出），值可以是 null；缺键才算格式错误
        need = set(LOG_KEYS)
        warned = False
        for k, r in enumerate(rows):
            miss = need - set(r)
            if miss:
                raise ValueError(f"{path}: line {k} missing keys {sorted(miss)} (data-format v1)")
            if not warned and (r["i"] != k or r["frame"] != f"frames/{k:09d}.jpg"):
                print(f"warning: {path}: frame numbering not consecutive from line {k}; using the 'frame' field")
                warned = True
    return Session(path, meta, rows)


TAIL_CHECK = 1200   # 每个会话最后这么多帧逐个核对 JPEG 是否完整（断电、拔 U 盘只会坏在末尾，60 秒内）


def _jpeg_ok(p: Path) -> bool:
    """开头是 SOI、最后 16 字节里有 EOI（硬件编码器可能在 EOI 后补几个字节）。"""
    try:
        with open(p, "rb") as f:
            if f.read(2) != b"\xff\xd8":
                return False
            f.seek(-16, 2)
            return b"\xff\xd9" in f.read()
    except OSError:
        return False


def _f(x, default=0.0) -> float:
    return default if x is None else float(x)


HUMAN_SRC = ("gamepad", "web")


def label_policy(row: dict, takeover_weight: float = 2.0, deadzone: float = 0.15) -> tuple[bool, bool, float]:
    """这一行的 steer / throttle 能不能当监督标签，以及采样权重。返回 (steer_ok, throttle_ok, weight)。

    deadzone 与板端配置 deadzone（人工接管判定阈值，默认 0.15）一致。人松手后板端还会保持 takeover=true
    一段时间（takeover_release_s，默认 1 s），这段时间执行的是人回中的摇杆（接近 0），不是示范：
    auto 下 steer、throttle 都在死区内的接管帧不当标签；auto_steer 下转向在死区内的接管帧只用油门。
    """
    mode, src, tk = row.get("mode"), row.get("src"), bool(row.get("takeover"))
    human = src in HUMAN_SRC
    if mode == "agent":
        return False, False, 1.0
    if mode in ("auto", "auto_steer") and tk and human:
        st, th = abs(_f(row.get("steer"))), abs(_f(row.get("throttle")))
        if mode == "auto" and st <= deadzone and th <= deadzone:
            return False, False, 1.0     # 接管结束前的松手尾巴
        if mode == "auto_steer" and st <= deadzone:
            return False, True, 1.0      # 松手尾巴：转向不是示范，油门一直是人给的
        return True, True, takeover_weight
    if mode == "auto_steer":
        return False, True, 1.0          # 油门来自人，转向来自模型
    if mode == "auto":
        return False, False, 1.0         # 模型自己的输出
    return human, human, 1.0             # manual（或缺失）：只认手柄 / 网页


@dataclass
class Index:
    """扁平化的样本表，每个数组长度相同。"""
    frames: list = field(default_factory=list)   # JPEG 绝对路径
    steer: np.ndarray = None
    throttle: np.ndarray = None
    blocked: np.ndarray = None   # int8：1 受阻、0 不受阻、-1 未知
    aux: np.ndarray = None       # float32 [N,4]
    v: np.ndarray = None
    session: np.ndarray = None   # int，对应 sessions 列表
    steer_ok: np.ndarray = None  # bool：这一帧的 steer 能当标签
    throttle_ok: np.ndarray = None
    weight: np.ndarray = None    # float32 采样权重（人工接管帧加权）
    sessions: list = field(default_factory=list)
    v_max: float = 0.5
    w_max: float = 3.0
    stats: dict = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.frames)


def build_index(session_dirs, label_shift: int = 0, drop_idle: bool = True, blocked_mm: float = 350,
                stall_window: int = 10, takeover_weight: float = 2.0, keep_blocked_only: bool = True,
                max_per_session: int | None = None) -> Index:
    """把若干会话转成样本表。

    label_shift=k：第 i 帧的图像配第 i+k 帧的 steer/throttle（补偿人的反应延迟）。
    aux = [v_i / v_max, w_i / w_max, steer_{i+k-1}, throttle_{i+k-1}]（板端喂的是自己上一帧的输出），裁剪到 ±1。
    没接编码器时 v、w 为 null，改用第 i+k-1 行的指令速度 cmd_v、cmd_w：板端（app.cpp）推理时喂的指令速度
    是上一帧输出驱动的结果。取第 i 行不行：手动驾驶时第 i 行的 cmd_v 已经朝本帧油门（就是标签）爬升，
    等于把标签漏进输入。起步帧的判断也用这个速度。
    drop_idle：丢掉「油门为零、前方没受阻」的帧（人为停车、松油门滑行、停着等待：画面里没有停车的理由，
    留着会教模型在空旷路面上无故输出零油门）。起步帧（油门 > 0）保留。
    """
    idx = Index(steer=[], throttle=[], blocked=[], aux=[], v=[], session=[], steer_ok=[], throttle_ok=[], weight=[])
    stats = dict(total=0, idle=0, no_label=0, steer_masked=0, throttle_masked=0, takeover=0, takeover_steer_only=0,
                 shift=0,
                 missing_jpg=0, bad_jpg=0)
    vmaxes = set()
    for si, d in enumerate(session_dirs):
        s = load_session(d)
        veh = s.meta.get("vehicle") or {}
        v_max, w_max = _f(veh.get("v_max"), 0.5), _f(veh.get("w_max"), 3.0)
        vmaxes.add((v_max, w_max))
        rows = s.rows
        n = len(rows)
        stall = np.zeros(n, bool)
        for k, r in enumerate(rows):
            if r["event"] == "stall" or r["stall"] is True:
                stall[max(0, k - stall_window):k + 1] = True
        kept = 0
        for i in range(n):
            stats["total"] += 1
            j = i + label_shift
            if j < 0 or j >= n:
                stats["shift"] += 1
                continue
            r, lab = rows[i], rows[j]
            s_ok, t_ok, wgt = label_policy(lab, takeover_weight)
            s_ok = s_ok and lab["steer"] is not None
            t_ok = t_ok and lab["throttle"] is not None
            tof = r["tof_mm"]
            b = 1 if stall[i] else (-1 if tof is None else int(tof <= blocked_mm))
            if not (s_ok or t_ok) and not (keep_blocked_only and b >= 0):
                stats["no_label"] += 1
                continue
            jpg = s.path / r["frame"]
            try:
                size = jpg.stat().st_size
            except OSError:
                size = 0
            if size == 0:
                stats["missing_jpg"] += 1      # 没有或是空文件（断电时还没写进去）
                continue
            if i >= n - TAIL_CHECK and not _jpeg_ok(jpg):
                stats["bad_jpg"] += 1          # 只写了一部分
                continue
            p = rows[j - 1] if j - 1 >= 0 else None
            # 速度：有编码器用本帧实测值（板端喂的也是推理时刻的实测值）；没有时用上一行的指令速度（见文档字符串）
            v = _f(r["v"]) if r["v"] is not None else (_f(p.get("cmd_v")) if p else 0.0)
            w = _f(r["w"]) if r["w"] is not None else (_f(p.get("cmd_w")) if p else 0.0)
            st, th = _f(lab["steer"]), _f(lab["throttle"])
            if t_ok and drop_idle and abs(th) < 0.02 and b != 1:
                if s_ok and lab.get("takeover"):
                    # 接管时只打方向、没给油门：转向是纠偏示范；油门为 0 只是人没按（车在减速），不当标签
                    t_ok = False
                    stats["takeover_steer_only"] += 1
                else:
                    stats["idle"] += 1
                    continue
            stats["steer_masked"] += not s_ok
            stats["throttle_masked"] += not t_ok
            stats["takeover"] += wgt != 1.0
            aux = [np.clip(v / v_max, -1, 1), np.clip(w / w_max, -1, 1),
                   _f(p["steer"]) if p else 0.0, _f(p["throttle"]) if p else 0.0]
            idx.frames.append(str(jpg))
            idx.steer.append(st)
            idx.throttle.append(th)
            idx.blocked.append(b)
            idx.aux.append(aux)
            idx.v.append(v)
            idx.session.append(si)
            idx.steer_ok.append(s_ok)
            idx.throttle_ok.append(t_ok)
            idx.weight.append(wgt)
            kept += 1
            if max_per_session and kept >= max_per_session:
                break
        idx.sessions.append(s.name)
    if len(vmaxes) > 1:
        print(f"warning: sessions use different v_max/w_max {sorted(vmaxes)}; aux is normalised per session")
    idx.v_max, idx.w_max = sorted(vmaxes)[0] if vmaxes else (0.5, 3.0)
    idx.steer = np.asarray(idx.steer, np.float32)
    idx.throttle = np.asarray(idx.throttle, np.float32)
    idx.blocked = np.asarray(idx.blocked, np.int8)
    idx.aux = np.asarray(idx.aux, np.float32).reshape(-1, 4)
    idx.v = np.asarray(idx.v, np.float32)
    idx.session = np.asarray(idx.session, np.int32)
    idx.steer_ok = np.asarray(idx.steer_ok, bool)
    idx.throttle_ok = np.asarray(idx.throttle_ok, bool)
    idx.weight = np.asarray(idx.weight, np.float32)
    stats["kept"] = len(idx.frames)
    idx.stats = stats
    return idx


# ---------------- 图像缓存 ----------------

def _decode_chunk(paths):
    return np.stack([load_frame(p) for p in paths])


def image_cache(index: Index, cache_dir: str | Path, workers: int = 4) -> np.ndarray:
    """把所有帧按板端口径预处理成 uint8 [N,96,160,3]，存成 .npy（内存映射读取）。"""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha1((PREPROC_VERSION + "\n" + "\n".join(index.frames)).encode()).hexdigest()[:16]
    path = cache_dir / f"frames_{h}_{len(index)}.npy"
    if path.exists():
        return np.load(path, mmap_mode="r")
    tmp = path.with_suffix(".tmp.npy")
    arr = np.lib.format.open_memmap(tmp, mode="w+", dtype=np.uint8, shape=(len(index), IMG_H, IMG_W, 3))
    chunks = [index.frames[k:k + 256] for k in range(0, len(index), 256)]
    if workers > 1:
        import multiprocessing as mp
        with mp.get_context("fork").Pool(workers) as pool:
            for k, a in enumerate(pool.imap(_decode_chunk, chunks)):
                arr[k * 256:k * 256 + len(a)] = a
    else:
        for k, c in enumerate(chunks):
            arr[k * 256:k * 256 + len(c)] = _decode_chunk(c)
    arr.flush()
    del arr
    os.replace(tmp, path)
    return np.load(path, mmap_mode="r")


def select_calibration(index: Index, n: int, seed: int = 0) -> np.ndarray:
    """量化校准帧：按转向分桶均匀抽，保证覆盖左右弯；再混入受阻帧和起步帧。"""
    rng = np.random.default_rng(seed)
    picked: list[int] = []
    special = []
    blk = np.nonzero(index.blocked == 1)[0]
    if len(blk):
        special += list(rng.choice(blk, min(len(blk), max(1, n // 10)), replace=False))
    launch = np.nonzero((np.abs(index.v) < 0.05) & (index.throttle > 0.05))[0]
    if len(launch):
        special += list(rng.choice(launch, min(len(launch), max(1, n // 20)), replace=False))
    picked += special
    rest = n - len(picked)
    edges = np.linspace(-1, 1, 11)
    bins = np.clip(np.digitize(index.steer, edges) - 1, 0, 9)
    nonempty = [b for b in range(10) if (bins == b).any()]
    for k in range(rest):
        b = nonempty[k % len(nonempty)]
        cand = np.setdiff1d(np.nonzero(bins == b)[0], picked)
        if len(cand) == 0:
            cand = np.setdiff1d(np.arange(len(index)), picked)
        picked.append(int(rng.choice(cand)))
    return np.asarray(picked[:n], np.int64)

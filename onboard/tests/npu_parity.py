#!/usr/bin/env python3
"""板端 NPU 与 PC 上 ONNX 的数值一致性检查（需要 numpy、Pillow、onnxruntime 和 adb）。

    python onboard/tests/npu_parity.py --onnx m.onnx --rknn m.rknn --dataset <会话目录的上级> [--serial XXX]

同一批图像走三条路，比较模型输出：
  A  板端：JPEG → NV12 320x192 → foxcar 的预处理 → NPU（int8）         = 车上实际跑的
  B  PC：  同一份 NV12 → 同一段预处理代码（foxcar-bench preprocess）→ ONNX（fp32）
  C  PC：  JPEG → PIL BOX 缩到 160x96 → ONNX                           = 训练时看到的
A−B 是量化和运行时误差，B−C 是部署预处理与训练预处理的差别，A−C 是总误差。
.rknn 旁边要有同名 .json 说明文件。

带 aux 输入的模型（说明文件 aux_enabled=true），aux 值有两种来源（--aux-source）：
  data    用训练加载器（train.foxdata）从会话里取帧和它真实的 aux，分布与训练、校准一致（默认）；
  random  每帧随机生成 4 个各不相同的值（--aux-lo..--aux-hi），用来看分布外的 aux 会不会让量化失真。
板端和 ONNX 喂同样的值。另外算两个参照：ONNX 喂全零、ONNX 喂倒序的 aux。板端结果和「正序」一致、
和两个参照明显不同，才说明板端按正确的顺序和量化参数写入了 aux。
板端 aux 输入是按校准数据的范围量化的（看 foxcar-bench rknn 输出的 scale/zp），超出范围的值会被截断。

--testvec <模型>.testvec：用 train.rknn.convert 留下的测试向量（帧、aux、toolkit 模拟器的输出），
额外比较板端与模拟器。模拟器给出的是量化后的模型理应输出的值，两者应相差 0.01 以内。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
import onnxruntime as ort
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
HOST_BENCH = ROOT / "onboard" / "build" / "host" / "foxcar-bench"
BOARD_DIR = "/userdata/foxcar/parity"
BOARD_BENCH = "/userdata/foxcar/bin/foxcar-bench"
W, H = 320, 192


def rgb_to_nv12(rgb: np.ndarray) -> bytes:
    """JFIF 全范围 BT.601，与 onboard/src/camera/image.cpp 的 rgb_to_nv12 同一公式。"""
    f = rgb.astype(np.float64)
    r, g, b = f[..., 0], f[..., 1], f[..., 2]
    y = np.clip(np.round(0.299 * r + 0.587 * g + 0.114 * b), 0, 255).astype(np.uint8)
    q = f.reshape(H // 2, 2, W // 2, 2, 3).mean(axis=(1, 3))
    r, g, b = q[..., 0], q[..., 1], q[..., 2]
    u = np.clip(np.round(128 - 0.168736 * r - 0.331264 * g + 0.5 * b), 0, 255).astype(np.uint8)
    v = np.clip(np.round(128 + 0.5 * r - 0.418688 * g - 0.081312 * b), 0, 255).astype(np.uint8)
    uv = np.stack([u, v], axis=-1).reshape(H // 2, W)
    return y.tobytes() + uv.tobytes()


def pick_frames(dataset: Path, n: int) -> list[Path]:
    frames = sorted(dataset.glob("*/frames/*.jpg"))
    if not frames:
        sys.exit(f"{dataset} 下面没有 */frames/*.jpg")
    idx = np.linspace(0, len(frames) - 1, num=min(n, len(frames))).round().astype(int)
    return [frames[i] for i in idx]


def onnx_run(sess: ort.InferenceSession, rgb_hwc: np.ndarray, aux: np.ndarray | None = None) -> np.ndarray:
    x = rgb_hwc.astype(np.float32).transpose(2, 0, 1)[None] / 255.0
    feeds = {sess.get_inputs()[0].name: x}
    for extra in sess.get_inputs()[1:]:
        shape = [d if isinstance(d, int) else 1 for d in extra.shape]
        feeds[extra.name] = (np.zeros(shape, np.float32) if aux is None
                             else np.asarray(aux, np.float32).reshape(shape))
    y = sess.run(None, feeds)[0].reshape(-1)[:3]
    return np.array([y[0], y[1], (y[2] + 1) / 2])  # blocked 换成概率，与板端输出一致


def adb(serial: str | None, *args: str, **kw) -> subprocess.CompletedProcess:
    cmd = ["adb"] + (["-s", serial] if serial else []) + list(args)
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw)


def stats(a: np.ndarray, b: np.ndarray) -> dict:
    out = {}
    for i, name in enumerate(["steer", "throttle", "blocked"]):
        d = np.abs(a[:, i] - b[:, i])
        corr = float(np.corrcoef(a[:, i], b[:, i])[0, 1]) if a[:, i].std() > 1e-6 and b[:, i].std() > 1e-6 else None
        out[name] = {"mae": round(float(d.mean()), 4), "p95": round(float(np.percentile(d, 95)), 4),
                     "max": round(float(d.max()), 4), "corr": None if corr is None else round(corr, 5)}
    out["blocked_decision_agree"] = round(float(((a[:, 2] > 0.5) == (b[:, 2] > 0.5)).mean()), 4)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--onnx", required=True, type=Path)
    ap.add_argument("--rknn", required=True, type=Path)
    ap.add_argument("--dataset", required=True, type=Path)
    ap.add_argument("--serial")
    ap.add_argument("--n", type=int, default=40)
    ap.add_argument("--out", type=Path, help="把结果写成 JSON")
    ap.add_argument("--aux-source", choices=["data", "random"], default="data")
    ap.add_argument("--testvec", type=Path, help="convert 留下的 <模型>.testvec 目录")
    ap.add_argument("--aux-lo", type=float, default=-0.55, help="随机 aux 的下限（带 aux 的模型）")
    ap.add_argument("--aux-hi", type=float, default=0.95, help="随机 aux 的上限")
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()
    sidecar = args.rknn.with_suffix(".json")
    if not sidecar.exists():
        sys.exit(f"缺少说明文件 {sidecar}")
    if not HOST_BENCH.exists():
        sys.exit("先编译：cd onboard && make host")

    sess = ort.InferenceSession(str(args.onnx), providers=["CPUExecutionProvider"])
    use_aux = bool(json.loads(sidecar.read_text()).get("aux_enabled")) and len(sess.get_inputs()) > 1
    sim_out = None
    if args.testvec:
        tv = json.loads((args.testvec / "expected.json").read_text())["vectors"]
        frames = [ROOT / v["source"] for v in tv]
        auxes = [np.asarray(v["aux"], np.float32) if use_aux else None for v in tv]
        sim_out = np.array([[v["rknn_sim"][0], v["rknn_sim"][1], (v["rknn_sim"][2] + 1) / 2] for v in tv])
    elif use_aux and args.aux_source == "data":
        sys.path.insert(0, str(ROOT))
        from train.foxdata import build_index, find_sessions
        idx = build_index(find_sessions([args.dataset]))
        sel = np.linspace(0, len(idx.frames) - 1, num=min(args.n, len(idx.frames))).round().astype(int)
        frames = [Path(idx.frames[i]) for i in sel]
        auxes = [np.asarray(idx.aux[i], np.float32) for i in sel]
    else:
        frames = pick_frames(args.dataset, args.n)
        rng = np.random.default_rng(args.seed)
        auxes = [rng.uniform(args.aux_lo, args.aux_hi, 4).astype(np.float32) if use_aux else None for _ in frames]
    tmp = Path(tempfile.mkdtemp(prefix="foxcar-parity-"))
    ref_b, ref_c, ref_zero, ref_rev, names = [], [], [], [], []
    for k, f in enumerate(frames):
        img = Image.open(f).convert("RGB")
        if img.size != (W, H):
            sys.exit(f"{f} 尺寸是 {img.size}，要 {W}x{H}")
        rgb = np.asarray(img)
        nv12 = tmp / f"{k:03d}.nv12"
        nv12.write_bytes(rgb_to_nv12(rgb))
        pre = tmp / f"{k:03d}.rgb"
        subprocess.run([str(HOST_BENCH), "preprocess", str(nv12), str(pre)], check=True)
        board_rgb = np.frombuffer(pre.read_bytes(), np.uint8).reshape(H // 2, W // 2, 3)
        aux = auxes[k]
        ref_b.append(onnx_run(sess, board_rgb, aux))
        ref_c.append(onnx_run(sess, np.asarray(img.resize((W // 2, H // 2), Image.BOX)), aux))
        if use_aux:
            ref_zero.append(onnx_run(sess, board_rgb, None))
            ref_rev.append(onnx_run(sess, board_rgb, aux[::-1].copy()))
        names.append(nv12.name)

    adb(args.serial, "shell", f"rm -rf {BOARD_DIR} && mkdir -p {BOARD_DIR}")
    adb(args.serial, "push", str(args.rknn), f"{BOARD_DIR}/m.rknn")
    adb(args.serial, "push", str(sidecar), f"{BOARD_DIR}/m.json")
    for n in names:
        adb(args.serial, "push", str(tmp / n), f"{BOARD_DIR}/{n}")
    parts = []
    for n, aux in zip(names, auxes):
        if aux is not None:
            parts.append("--aux " + ",".join(f"{v:.5f}" for v in aux))
        parts.append(f"{BOARD_DIR}/{n}")
    # 命令可能很长，写成脚本推上去再执行
    (tmp / "run.sh").write_text(f"LD_LIBRARY_PATH=/oem/usr/lib {BOARD_BENCH} pilot-files {BOARD_DIR}/m.rknn "
                                + " ".join(parts) + "\n")
    adb(args.serial, "push", str(tmp / "run.sh"), f"{BOARD_DIR}/run.sh")
    res = adb(args.serial, "shell", f"sh {BOARD_DIR}/run.sh")
    board = {}
    for line in res.stdout.splitlines():
        line = line.strip()
        if line.startswith("{"):
            j = json.loads(line)
            board[Path(j["file"]).name] = [j["steer"], j["throttle"], j["blocked"]]
    adb(args.serial, "shell", f"rm -rf {BOARD_DIR}")
    if len(board) != len(names):
        print(res.stdout, res.stderr)
        sys.exit(f"板端只返回了 {len(board)}/{len(names)} 个结果")

    a = np.array([board[n] for n in names])
    b, c = np.array(ref_b), np.array(ref_c)
    report = {"model": args.rknn.name, "frames": len(names),
              "board_vs_onnx_same_input": stats(a, b),
              "deploy_vs_train_preprocess_onnx": stats(b, c),
              "board_vs_onnx_train_preprocess": stats(a, c),
              "onnx_output_std": dict(zip(["steer", "throttle", "blocked"], np.round(c.std(0), 4).tolist()))}
    if sim_out is not None:
        report["board_vs_rknn_sim"] = stats(a, sim_out)
        report["onnx_vs_rknn_sim"] = stats(c, sim_out)
    if use_aux:
        z, r = np.array(ref_zero), np.array(ref_rev)
        al = np.array(auxes)
        report["aux"] = {"source": "testvec" if args.testvec else args.aux_source,
                         "min": np.round(al.min(0), 3).tolist(), "max": np.round(al.max(0), 3).tolist(),
                         "onnx_effect_of_aux_vs_zero": stats(b, z),
                         "board_vs_onnx_zero_aux": stats(a, z),
                         "board_vs_onnx_reversed_aux": stats(a, r)}
    text = json.dumps(report, ensure_ascii=False, indent=1)
    print(text)
    if args.out:
        args.out.write_text(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

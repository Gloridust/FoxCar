"""ONNX → RKNN（rv1106，int8），在 RKNN-Toolkit2 1.6.0 容器里运行（见 train/rknn/Dockerfile）。

    docker run --rm --user $(id -u):$(id -g) -v $PWD:/repo -w /repo foxcar-rknn:1.6.0 \\
        python -m train.rknn.convert --onnx .work/ml/onnx/pilot_small.onnx \\
            --calib-sessions .work/ml/datasets/sim_train --compare-sessions .work/ml/datasets/sim_val \\
            --out-dir .work/ml/models

做的事：
1. 从录制会话里按转向分桶抽校准帧（默认 100 帧，含受阻帧和起步帧），按板端口径预处理成 160x96 RGB；
2. rknn.config：mean 0 / std 255（除以 255 放进模型），target rv1106，int8 非对称量化；
   板端输入是 NHWC uint8 [1,96,160,3]；aux 变体的第二个输入 [1,4,1,1] mean 0 / std 1；
3. build + export_rknn，编译器日志存成 <名字>.build.log，从里面摘出内存和每层周期估计；
4. 用 toolkit 的模拟器（必须在同一进程里 build 之后才能用）和 onnxruntime 在留出的会话上逐帧对比输出；
5. 写说明文件 <名字>.json（docs/data-format.md 的键）、报告 <名字>.report.json（量化、内存、周期、对比）
   和上板对比用的测试向量 <名字>.testvec/。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import time
from pathlib import Path

import numpy as np
from PIL import Image

from train.foxdata import build_index, find_sessions, load_frame, select_calibration

NPU_HZ = 420e6  # rv1106.dtsi 里 ACLK_RKNN 的 assigned-clock-rates（Luckfox SDK）；板上实际频率待测


@contextlib.contextmanager
def chdir(path: Path):
    """临时切换当前目录（容器里是 Python 3.10，没有 contextlib.chdir）。"""
    prev = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(prev)


@contextlib.contextmanager
def capture_fds(path: Path):
    """toolkit 的编译器日志是 C 库直接写 fd 1/2 的，verbose_file 收不到，所以在 fd 层面重定向。"""
    sys.stdout.flush()
    sys.stderr.flush()
    f = open(path, "a")
    saved = os.dup(1), os.dup(2)
    os.dup2(f.fileno(), 1)
    os.dup2(f.fileno(), 2)
    try:
        yield
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        try:  # C 库 stdio 有缓冲，恢复 fd 之前先刷出来，否则日志尾巴（内存统计）会漏到终端
            import ctypes
            ctypes.CDLL(None).fflush(None)
        except Exception:
            pass
        os.dup2(saved[0], 1)
        os.dup2(saved[1], 2)
        os.close(saved[0])
        os.close(saved[1])
        f.close()


def parse_build_log(text: str) -> dict:
    out = {}
    m = re.search(r"Total Internal Memory Size:\s*([\d.]+)\s*KB", text)
    if m:
        out["internal_mem_kb"] = float(m.group(1))
    m = re.search(r"Total Weight Memory Size:\s*([\d.]+)\s*KB", text)
    if m:
        out["weight_mem_kb"] = float(m.group(1))
    m = re.search(r"librknnc version:\s*(.+)", text)
    if m:
        out["librknnc"] = m.group(1).strip()
    layers = []
    in_table = False
    for line in text.splitlines():
        if "Network Layer Information Table" in line:
            in_table, layers = True, []
            continue
        if in_table and "Export Mini RKNN model" in line:
            in_table = False
            continue
        if not in_table:
            continue
        body = re.sub(r"^D RKNN: \[[\d:.]+\]\s?", "", line).strip()
        cols = re.split(r"\s{2,}", body)
        if len(cols) >= 11 and cols[0].isdigit():
            layers.append(dict(id=int(cols[0]), op=cols[1], dtype=cols[2], target=cols[3], input=cols[4],
                               output=cols[5], ddr_cycles=int(cols[6]), npu_cycles=int(cols[7]),
                               max_cycles=int(cols[8]), tasks=cols[9], rw_kb=float(cols[10]),
                               name=cols[11] if len(cols) > 11 else ""))
    out["layers"] = layers
    out["ops_on_cpu"] = [l["op"] for l in layers if l["target"] == "CPU" and l["op"] not in ("InputOperator",)]
    tot = sum(l["max_cycles"] for l in layers)
    out["total_max_cycles"] = tot
    out["total_npu_cycles"] = sum(l["npu_cycles"] for l in layers)
    out["total_ddr_cycles"] = sum(l["ddr_cycles"] for l in layers)
    out["total_rw_kb"] = sum(l["rw_kb"] for l in layers)
    out["est_ms_at_420mhz"] = round(tot / NPU_HZ * 1e3, 3)
    return out


def quant_step(x: np.ndarray) -> float | None:
    """从模拟器输出（反量化后的 int8）估计量化步长：相邻不同取值之差的最小值。"""
    u = np.unique(np.round(x.astype(np.float64), 7))
    d = np.diff(u)
    d = d[d > 1e-6]
    return float(d.min()) if len(d) else None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--onnx", required=True)
    ap.add_argument("--calib-sessions", nargs="+", required=True)
    ap.add_argument("--compare-sessions", nargs="+", required=True, help="留出的会话（不参与校准）")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--name", help="默认取 ONNX 文件名")
    ap.add_argument("--calib", type=int, default=100, help="校准帧数（rknn_model_zoo 一般 20–100）")
    ap.add_argument("--compare", type=int, default=300, help="对比帧数")
    ap.add_argument("--quant-algo", default="normal", choices=["normal", "mmse", "kl_divergence"])
    ap.add_argument("--target", default="rv1106")
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()

    from rknn.api import RKNN

    onnx_path = Path(args.onnx)
    name = args.name or onnx_path.stem
    out_dir = Path(args.out_dir)
    work = out_dir / f"{name}.work"
    (work / "calib").mkdir(parents=True, exist_ok=True)
    sidecar = json.loads(onnx_path.with_suffix(".json").read_text())
    aux_enabled = bool(sidecar["aux_enabled"])

    # 1. 校准集
    cal_idx = build_index(find_sessions(args.calib_sessions))
    sel = select_calibration(cal_idx, args.calib, args.seed)
    lines = []
    for k, i in enumerate(sel):
        p = (work / "calib" / f"{k:04d}.png").resolve()
        Image.fromarray(load_frame(cal_idx.frames[i])).save(p)
        if aux_enabled:
            pa = (work / "calib" / f"{k:04d}_aux.npy").resolve()
            np.save(pa, cal_idx.aux[i].reshape(1, 4, 1, 1).astype(np.float32))
            lines.append(f"{p} {pa}")
        else:
            lines.append(str(p))
    (work / "dataset.txt").write_text("\n".join(lines) + "\n")
    cal_stats = dict(frames=len(sel), steer_min=float(cal_idx.steer[sel].min()), steer_max=float(cal_idx.steer[sel].max()),
                     blocked=int((cal_idx.blocked[sel] == 1).sum()),
                     aux_min=cal_idx.aux[sel].min(0).round(3).tolist(), aux_max=cal_idx.aux[sel].max(0).round(3).tolist())

    # 2-3. 转换
    log_path = out_dir / f"{name}.build.log"
    log_path.write_text("")
    rknn_path = out_dir / f"{name}.rknn"
    # 工具链会把 check0_base_optimize.onnx 等调试文件写到当前目录（按文档的 docker 命令就是仓库根目录）：
    # 转换期间切到这次转换的工作目录，所以先把要用的路径都转成绝对路径
    abs_onnx, abs_dataset, abs_rknn = onnx_path.resolve(), (work / "dataset.txt").resolve(), rknn_path.resolve()
    rknn = RKNN(verbose=True)
    t0 = time.time()
    with capture_fds(log_path), chdir(work):
        mean, std = [[0, 0, 0]], [[255, 255, 255]]
        if aux_enabled:
            mean.append([0, 0, 0, 0])
            std.append([1, 1, 1, 1])
        rknn.config(mean_values=mean, std_values=std, target_platform=args.target,
                    quantized_dtype="asymmetric_quantized-8", quantized_algorithm=args.quant_algo,
                    optimization_level=3)
        ret = rknn.load_onnx(model=str(abs_onnx))
        assert ret == 0, "load_onnx failed"
        ret = rknn.build(do_quantization=True, dataset=str(abs_dataset))
        assert ret == 0, f"build failed, see {log_path}"
        ret = rknn.export_rknn(str(abs_rknn))
        assert ret == 0, "export_rknn failed"
        ret = rknn.init_runtime()  # 不给 target 就是 PC 上的模拟器
        assert ret == 0, "init_runtime (simulator) failed"
    build_s = time.time() - t0
    info = parse_build_log(log_path.read_text(errors="replace"))

    # 4. 模拟器 vs onnxruntime
    import onnxruntime as ort
    sess = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
    cmp_idx = build_index(find_sessions(args.compare_sessions))
    rng = np.random.default_rng(args.seed + 1)
    ids = np.sort(rng.choice(len(cmp_idx), min(args.compare, len(cmp_idx)), replace=False))
    ref, got = [], []
    with capture_fds(work / "inference.log"):
        for i in ids:
            img = load_frame(cmp_idx.frames[i])
            aux = cmp_idx.aux[i].reshape(1, 4, 1, 1).astype(np.float32)
            feeds = {"image": (img.astype(np.float32) / 255.0).transpose(2, 0, 1)[None]}
            ins, fmt = [img[None]], ["nhwc"]
            if aux_enabled:
                feeds["aux"] = aux
                ins.append(aux)
                fmt.append("nchw")
            ref.append(sess.run(None, feeds)[0].reshape(-1))
            got.append(np.asarray(rknn.inference(inputs=ins, data_format=fmt)[0]).reshape(-1))
    rknn.release()
    ref, got = np.array(ref), np.array(got)
    # 上板对比用的测试向量：原始 RGB 字节（NHWC uint8，96x160x3）+ ONNX 浮点输出 + 模拟器 int8 输出
    tv = out_dir / f"{name}.testvec"
    tv.mkdir(exist_ok=True)
    vecs = []
    for k, i in enumerate(ids[:8]):
        img = load_frame(cmp_idx.frames[i])
        (tv / f"{k:02d}.rgb").write_bytes(img.tobytes())
        r5 = lambda a: [round(float(x), 5) for x in a]
        vecs.append(dict(file=f"{k:02d}.rgb", source=cmp_idx.frames[i], aux=r5(cmp_idx.aux[i]),
                         onnx=r5(ref[k]), rknn_sim=r5(got[k])))
    (tv / "expected.json").write_text(json.dumps(dict(
        layout="NHWC uint8 [1,96,160,3] RGB", aux_enabled=aux_enabled,
        outputs=["steer", "throttle", "blocked(tanh01)"], vectors=vecs), ensure_ascii=False, indent=1) + "\n")
    err = np.abs(ref - got)
    names = ["steer", "throttle", "blocked"]
    cmp = {}
    for k, nm in enumerate(names):
        cmp[nm] = dict(mae=round(float(err[:, k].mean()), 5), p95=round(float(np.percentile(err[:, k], 95)), 5),
                       max=round(float(err[:, k].max()), 5),
                       corr=round(float(np.corrcoef(ref[:, k], got[:, k])[0, 1]), 5) if ref[:, k].std() > 1e-6 else None,
                       onnx_std=round(float(ref[:, k].std()), 4))
    cmp["blocked_decision_agree"] = round(float(np.mean((ref[:, 2] > 0) == (got[:, 2] > 0))), 4)
    cmp["frames"] = int(len(ids))
    cmp["output_quant_step"] = quant_step(got)

    # 5. 说明文件 + 报告
    sidecar["name"] = name
    sidecar.pop("quantization", None)  # data-format.md 的说明文件没有这一项；量化信息在报告里
    (out_dir / f"{name}.json").write_text(json.dumps(sidecar, ensure_ascii=False, indent=2) + "\n")
    import rknn as rknn_pkg
    report = dict(name=name, onnx=str(onnx_path), rknn=str(rknn_path), rknn_bytes=rknn_path.stat().st_size,
                  onnx_bytes=onnx_path.stat().st_size, target=args.target,
                  toolkit=getattr(rknn_pkg, "__version__", "1.6.0"), quant_algo=args.quant_algo,
                  quantization={"dtype": "int8", "calibration_frames": int(len(sel))},
                  build_seconds=round(build_s, 1), calibration=cal_stats, compare_vs_onnx=cmp,
                  **{k: v for k, v in info.items() if k != "layers"}, layers=info.get("layers", []))
    (out_dir / f"{name}.report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    short = {k: report[k] for k in ("name", "rknn_bytes", "internal_mem_kb", "weight_mem_kb", "total_max_cycles",
                                    "est_ms_at_420mhz", "ops_on_cpu") if k in report}
    print(json.dumps(dict(short, compare=cmp), ensure_ascii=False))


if __name__ == "__main__":
    main()

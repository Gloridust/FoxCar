"""汇总模型的算力与转换报告，输出 Markdown 表格（docs/compute-nn.md 里的表就是它生成的）。

「推算板上延迟」= 编译器周期 / 420 MHz × 1.3–1.6：比例来自负责人在板上实测的三个同结构模型（见 docs/compute-nn.md）。

    python -m train.report --models-dir .work/ml/models
    python -m train.report --eval .work/ml/eval/closed_loop.json      # 闭环评估表

参数量、MACs 直接从 ONNX 图里算（只计 Conv，BN 已折叠）；内存、周期来自 train.rknn.convert 写的 *.report.json。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np


def onnx_cost(path: Path) -> dict:
    import onnx
    from onnx import numpy_helper, shape_inference

    m = shape_inference.infer_shapes(onnx.load(str(path)))
    params = sum(int(np.prod(numpy_helper.to_array(t).shape)) for t in m.graph.initializer)
    shapes = {}
    for vi in list(m.graph.value_info) + list(m.graph.output) + list(m.graph.input):
        shapes[vi.name] = [d.dim_value for d in vi.type.tensor_type.shape.dim]
    inits = {t.name: numpy_helper.to_array(t).shape for t in m.graph.initializer}
    macs = 0
    for n in m.graph.node:
        if n.op_type == "Conv":
            w = inits[n.input[1]]
            out = shapes[n.output[0]]
            macs += int(np.prod(out)) * int(w[1]) * int(w[2]) * int(w[3])  # w[1] 已是 C_in/group
    return dict(params=params, macs=macs, onnx_bytes=path.stat().st_size)


def eval_table(paths) -> None:
    """sim.evaluate 的结果 JSON → 闭环评估表。"""
    head = ["策略", "跑完一圈（无出界）", "出界", "平均横向偏差 cm", "平均速度 m/s", "停在障碍前", "绕过",
            "碰撞", "卡住", "受阻召回", "受阻误报", "静止起步"]
    print("| " + " | ".join(head) + " |")
    print("| " + " | ".join(["---"] * len(head)) + " |")
    seen = set()
    for p in paths:
        js = json.loads(Path(p).read_text())
        for name, r in js["results"].items():
            if name in seen:
                continue
            seen.add(name)
            m = r["summary"]
            print("| " + " | ".join([name, m["laps_completed"], str(m["departures"]), f"{m['xte_mean_cm']:.2f}",
                                     f"{m['mean_speed']:.2f}", m["obstacle_stops"], str(m.get("obstacle_passed", "-")),
                                     str(m["collisions"]), str(m["stuck"]), f"{m['blocked_recall']:.2f}",
                                     f"{m['blocked_false_pos']:.3f}", m["standstill_starts"]]) + " |")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models-dir")
    ap.add_argument("--onnx-dir", help="默认读报告里记录的 ONNX 路径")
    ap.add_argument("--eval", nargs="*", help="sim.evaluate 写出的 JSON，输出闭环评估表")
    args = ap.parse_args()
    if args.eval:
        eval_table(args.eval)
        if not args.models_dir:
            return
        print()
    reports = []
    for rp in sorted(Path(args.models_dir).glob("*.report.json")):
        r = json.loads(rp.read_text())
        onnx_path = Path(r["onnx"]) if not args.onnx_dir else Path(args.onnx_dir) / Path(r["onnx"]).name
        side = json.loads(rp.with_name(rp.name.replace(".report.json", ".json")).read_text())
        reports.append((r, side, onnx_cost(onnx_path)))
    cost_table(reports)
    print()
    quant_table(reports)


def _md(head, rows) -> None:
    print("| " + " | ".join(head) + " |")
    print("| " + " | ".join(["---"] * len(head)) + " |")
    for row in rows:
        print("| " + " | ".join(row) + " |")


def cost_table(reports) -> None:
    """算力、内存、编译器周期。"""
    rows = []
    for r, side, c in reports:
        est = r["est_ms_at_420mhz"]
        rows.append([r["name"], "是" if side["aux_enabled"] else "否", f"{c['params'] / 1e3:.0f}k",
                     f"{c['macs'] / 1e6:.1f}", f"{c['onnx_bytes'] / 1024:.0f}", f"{r['rknn_bytes'] / 1024:.0f}",
                     f"{r.get('weight_mem_kb', float('nan')):.0f}", f"{r.get('internal_mem_kb', float('nan')):.0f}",
                     f"{r.get('total_rw_kb', float('nan')):.0f}",
                     f"{r['total_max_cycles'] / 1e3:.0f}k", f"{est:.2f}", f"{est * 1.3:.2f}–{est * 1.6:.2f}",
                     ",".join(r.get("ops_on_cpu") or []) or "无"])
    _md(["模型", "aux", "参数", "MMACs", "ONNX KB", "RKNN KB", "权重内存 KB", "中间张量 KB", "每帧 DDR 读写 KB",
         "编译器周期", "周期/420MHz (ms)", "推算板上延迟 (ms)", "CPU 上的算子"], rows)


def quant_table(reports) -> None:
    """int8（toolkit 模拟器）与 fp32（onnxruntime）逐帧对比。随机权重的模型输出几乎是常数，不列。"""
    rows = []
    for r, side, c in reports:
        cmp = r["compare_vs_onnx"]
        st, th, bl = cmp["steer"], cmp["throttle"], cmp["blocked"]
        if not st.get("onnx_std"):
            continue
        rows.append([r["name"], str(cmp.get("frames", "-")), f"{st['mae']:.4f} / {st['p95']:.4f} / {st['max']:.4f}",
                     f"{st['onnx_std']:.3f}", f"{st['mae'] / st['onnx_std'] * 100:.1f}%", f"{st['corr']:.4f}",
                     f"{th['mae']:.4f} / {th['max']:.4f}", f"{bl['mae']:.4f}",
                     f"{cmp['blocked_decision_agree'] * 100:.0f}%",
                     f"{cmp['output_quant_step']:.4f}" if cmp.get("output_quant_step") else "-"])
    _md(["模型", "帧数", "steer 误差 均值 / p95 / 最大", "steer 输出标准差", "均值误差 / 标准差", "steer 相关系数",
         "throttle 误差 均值 / 最大", "blocked 误差 均值", "受阻判定一致", "输出量化步长"], rows)


if __name__ == "__main__":
    main()

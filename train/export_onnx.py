"""把训练好的检查点导出成静态形状 ONNX，并写说明文件（同名 .json）。

    python -m train.export_onnx --ckpt <run>/best.pt --out <dir>/pilot_small.onnx
    python -m train.export_onnx --random --size tiny --out /tmp/x.onnx     # 冒烟测试用随机权重

ONNX 约定（RKNN 转换时再把 mean=0 / std=255 和 NHWC uint8 输入做进模型）：
    输入 image [1,3,96,160] float32，取值 [0,1]
    输入 aux   [1,4,1,1]   float32（只有 aux 变体有）
    输出 out   [1,3,1,1]   float32 = tanh([steer, throttle, blocked])，blocked 概率 = (y+1)/2
用 TorchScript 导出器、opset 12（IR 7），toolkit 1.6.0 自带的 onnx 1.14.1 能直接读。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path

import numpy as np
import torch

from train.models import AUX_DIM, INPUT_H, INPUT_W, build_model, example_inputs

OPSET = 12


def sidecar(name: str, aux_enabled: bool, v_max: float, w_max: float, label_shift: int,
            sessions: list[str], frames: int, val_loss: float | None,
            blocked_trained: bool = True, blocked_labels: dict | None = None) -> dict:
    """说明文件，键与 docs/data-format.md「说明文件」一致（量化信息写在转换报告 <名字>.report.json 里）。"""
    return {
        "schema": 1,
        "name": name,
        "created": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "input": {"width": INPUT_W, "height": INPUT_H, "format": "RGB", "layout": "NHWC"},
        "aux_enabled": bool(aux_enabled),
        "outputs": ["steer", "throttle", "blocked"],
        "blocked_activation": "tanh01",
        # 受阻头是否同时见过受阻、不受阻两类标签；false 时板端的技能和受阻禁止前进不用它
        "blocked_trained": bool(blocked_trained),
        "v_max": float(v_max),
        "w_max": float(w_max),
        "label_shift_frames": int(label_shift),
        "train": {"sessions": list(sessions), "frames": int(frames),
                  "val_loss": None if val_loss is None else round(float(val_loss), 6),
                  "blocked_labels": blocked_labels},
    }


def load_checkpoint(path: str | Path):
    ck = torch.load(path, map_location="cpu", weights_only=False)
    cfg = ck["config"]
    model = build_model(cfg["size"], aux_enabled=cfg["aux_enabled"], head=cfg.get("head", "spatial"))
    model.load_state_dict(ck["model"])
    model.eval()
    return model, ck


def input_names(model) -> list[str]:
    return ["image", "aux"] if model.aux_enabled else ["image"]


def export(model: torch.nn.Module, out: Path) -> None:
    model.eval()
    out.parent.mkdir(parents=True, exist_ok=True)
    torch.onnx.export(model, example_inputs(model), str(out), dynamo=False, opset_version=OPSET,
                      input_names=input_names(model), output_names=["out"], do_constant_folding=True)


def check(model: torch.nn.Module, path: Path, n: int = 8, seed: int = 0) -> dict:
    """确认输入输出名字和静态形状，并用 onnxruntime 对比 PyTorch 输出。"""
    import onnx
    import onnxruntime as ort

    m = onnx.load(str(path))
    onnx.checker.check_model(m)
    ins = {i.name: [d.dim_value for d in i.type.tensor_type.shape.dim] for i in m.graph.input}
    outs = {o.name: [d.dim_value for d in o.type.tensor_type.shape.dim] for o in m.graph.output}
    want = {"image": [1, 3, INPUT_H, INPUT_W]}
    if model.aux_enabled:
        want["aux"] = [1, AUX_DIM, 1, 1]
    assert ins == want, ins
    assert outs == {"out": [1, 3, 1, 1]}, outs
    ops = sorted({nd.op_type for nd in m.graph.node})

    sess = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
    g = np.random.default_rng(seed)
    err = 0.0
    for _ in range(n):
        feeds = {"image": g.random((1, 3, INPUT_H, INPUT_W), dtype=np.float32)}
        if model.aux_enabled:
            feeds["aux"] = g.uniform(-1, 1, (1, AUX_DIM, 1, 1)).astype(np.float32)
        ref = model(*[torch.from_numpy(v) for v in feeds.values()]).detach().numpy()
        got = sess.run(None, feeds)[0]
        err = max(err, float(np.abs(ref - got).max()))
    return {"ir_version": m.ir_version, "opset": OPSET, "inputs": list(ins), "ops": ops,
            "max_abs_err_vs_torch": err, "size_bytes": path.stat().st_size}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ckpt", help="train.train 保存的检查点")
    ap.add_argument("--random", action="store_true", help="不加载权重，随机初始化（冒烟测试）")
    ap.add_argument("--size", default="small", help="仅 --random 时有效")
    ap.add_argument("--aux", action="store_true", help="仅 --random 时有效：带 aux 输入的变体")
    ap.add_argument("--head", default="spatial", help="仅 --random 时有效")
    ap.add_argument("--out", required=True, help="输出 .onnx 路径；说明文件写到同名 .json")
    ap.add_argument("--name", help="模型名，默认取输出文件名")
    args = ap.parse_args()

    out = Path(args.out)
    name = args.name or out.stem
    if args.random:
        torch.manual_seed(0)
        model = build_model(args.size, aux_enabled=args.aux, head=args.head).eval()
        meta = dict(aux_enabled=args.aux, v_max=0.5, w_max=3.0, label_shift=0,
                    sessions=[], frames=0, val_loss=None, blocked_trained=False)
    else:
        model, ck = load_checkpoint(args.ckpt)
        cm = ck["meta"]
        meta = dict(aux_enabled=ck["config"]["aux_enabled"], v_max=cm["v_max"], w_max=cm["w_max"],
                    label_shift=cm["label_shift"], sessions=cm["sessions"], frames=cm["frames"],
                    val_loss=cm.get("val_loss"),
                    # 旧检查点没有这两项：按以前的行为当作训练过
                    blocked_trained=cm.get("blocked_trained", True), blocked_labels=cm.get("blocked_labels"))
    export(model, out)
    info = check(model, out)
    out.with_suffix(".json").write_text(json.dumps(sidecar(name, **meta), ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"onnx": str(out), **info}, ensure_ascii=False))


if __name__ == "__main__":
    main()

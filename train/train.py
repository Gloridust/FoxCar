"""训练驾驶网络（行为克隆）。有 CUDA 就自动用 GPU（3060），否则用 CPU。

    python -m train.train --train data/ --val data_val/ --size small --out runs/small
    python -m train.train ... --aux                 # 带 aux 输入的变体（实验性）

输出目录：config.json、metrics.jsonl（每轮一行）、last.pt、best.pt（按验证集损失）。
导出 ONNX：python -m train.export_onnx --ckpt <out>/best.pt --out <dir>/<名字>.onnx
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F

from train.augment import AugConfig, augment
from train.foxdata import build_index, find_sessions, image_cache
from train.models import build_model, count_macs, count_params


def pick_device(name: str) -> torch.device:
    if name == "auto":
        return torch.device("cuda" if torch.cuda.is_available() else "cpu")
    return torch.device(name)


class Data:
    """图像缓存（uint8 memmap）+ 标签张量。"""

    def __init__(self, index, cache_dir, workers):
        self.index = index
        self.img = image_cache(index, cache_dir, workers)
        self.steer = torch.from_numpy(index.steer)
        self.throttle = torch.from_numpy(index.throttle)
        self.blocked = torch.from_numpy(index.blocked.astype(np.float32))
        self.aux = torch.from_numpy(index.aux)
        # 每帧哪些头有标签（label_policy）：mask 为 0 的头不计损失
        self.mask = torch.from_numpy(np.stack([index.steer_ok, index.throttle_ok], 1).astype(np.float32))

    def __len__(self):
        return len(self.index)

    def batch(self, ids: np.ndarray):
        ids = np.sort(ids)  # memmap 顺序读更快
        img = torch.from_numpy(np.ascontiguousarray(self.img[ids]))
        t = torch.from_numpy(ids)
        return img, self.steer[t], self.throttle[t], self.blocked[t], self.aux[t], self.mask[t]


def losses(model, img, aux, steer, thr, blocked, mask, var_s, var_t):
    z = model.forward_raw(img, aux if model.aux_enabled else None).flatten(1)
    ys, yt = torch.tanh(z[:, 0]), torch.tanh(z[:, 1])
    ms, mt = mask[:, 0], mask[:, 1]
    l_s = (ms * (ys - steer) ** 2).sum() / ms.sum().clamp(min=1) / var_s
    l_t = (mt * (yt - thr) ** 2).sum() / mt.sum().clamp(min=1) / var_t
    known = blocked >= 0
    if known.any():
        # blocked 输出 y=tanh(z)，概率 (y+1)/2 = sigmoid(2z)
        l_b = F.binary_cross_entropy_with_logits(2 * z[known, 2], blocked[known])
    else:
        l_b = z.new_zeros(())
    return l_s, l_t, l_b, z.detach()


@torch.no_grad()
def evaluate(model, data: Data, dev, var_s, var_t, w, bs=512, zero_aux=False):
    model.eval()
    n = len(data)
    acc = dict(l_s=0.0, l_t=0.0, l_b=0.0, mae_s=0.0, mae_t=0.0)
    nb = ns = nt = 0
    tp = fp = fn = tn = 0
    launch_pred, launch_n = 0.0, 0
    for k in range(0, n, bs):
        ids = np.arange(k, min(n, k + bs))
        img, st, th, bl, aux, mk = data.batch(ids)
        x = img.to(dev).permute(0, 3, 1, 2).float().div_(255.0)
        aux = aux.to(dev)
        if zero_aux:
            aux = torch.zeros_like(aux)
        st, th, bl, mk = st.to(dev), th.to(dev), bl.to(dev), mk.to(dev)
        l_s, l_t, l_b, z = losses(model, x, aux, st, th, bl, mk, var_s, var_t)
        cs, ct = int(mk[:, 0].sum()), int(mk[:, 1].sum())
        acc["l_s"] += float(l_s) * cs
        acc["l_t"] += float(l_t) * ct
        ns += cs
        nt += ct
        known = bl >= 0
        acc["l_b"] += float(l_b) * int(known.sum())
        nb += int(known.sum())
        y = torch.tanh(z)
        acc["mae_s"] += float((mk[:, 0] * (y[:, 0] - st).abs()).sum())
        acc["mae_t"] += float((mk[:, 1] * (y[:, 1] - th).abs()).sum())
        pb = y[known, 2] > 0
        tb = bl[known] > 0.5
        tp += int((pb & tb).sum()); fp += int((pb & ~tb).sum()); fn += int((~pb & tb).sum()); tn += int((~pb & ~tb).sum())
        v = torch.from_numpy(data.index.v[ids]).to(dev)
        lm = (v.abs() < 0.05) & (th > 0.05) & (mk[:, 1] > 0)
        launch_pred += float(y[lm, 1].sum())
        launch_n += int(lm.sum())
    out = dict(l_s=acc["l_s"] / max(ns, 1), l_t=acc["l_t"] / max(nt, 1), l_b=acc["l_b"] / max(nb, 1),
               mae_s=acc["mae_s"] / max(ns, 1), mae_t=acc["mae_t"] / max(nt, 1))
    out["loss"] = w[0] * out["l_s"] + w[1] * out["l_t"] + w[2] * out["l_b"]
    out["blocked_recall"] = tp / max(tp + fn, 1)
    out["blocked_precision"] = tp / max(tp + fp, 1)
    out["blocked_acc"] = (tp + tn) / max(tp + tn + fp + fn, 1)
    out["launch_throttle_pred"] = launch_pred / max(launch_n, 1)
    out["launch_frames"] = launch_n
    model.train()
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--train", nargs="+", required=True, help="会话目录或包含会话的目录")
    ap.add_argument("--val", nargs="+", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--size", default="small", choices=["tiny", "small", "medium"])
    ap.add_argument("--head", default="spatial", choices=["spatial", "gap"])
    ap.add_argument("--aux", action="store_true", help="带 aux 输入（[v/v_max, w/w_max, 上一帧 steer, throttle]）")
    ap.add_argument("--aux-drop", type=float, default=0.5, help="整条 aux 置零的概率")
    ap.add_argument("--aux-elem-drop", type=float, default=0.2)
    ap.add_argument("--aux-noise", type=float, default=0.05)
    ap.add_argument("--epochs", type=int, default=8)
    ap.add_argument("--batch", type=int, default=128)
    ap.add_argument("--lr", type=float, default=2e-3)
    ap.add_argument("--wd", type=float, default=1e-4)
    ap.add_argument("--label-shift", type=int, default=0, help="标签往后错的帧数（人的反应延迟）")
    ap.add_argument("--blocked-mm", type=float, default=350, help="tof_mm 小于等于它算受阻")
    ap.add_argument("--keep-idle", action="store_true", help="保留油门为零且未受阻的帧（默认丢掉）")
    ap.add_argument("--start-weight", type=float, default=3.0, help="起步帧（v≈0、油门>0）的采样权重")
    ap.add_argument("--blocked-weight", type=float, default=1.0)
    ap.add_argument("--w-steer", type=float, default=1.0)
    ap.add_argument("--w-throttle", type=float, default=1.0)
    ap.add_argument("--w-blocked", type=float, default=0.5)
    ap.add_argument("--takeover-weight", type=float, default=2.0, help="自动驾驶中人工接管帧（DAgger 纠偏）的采样权重")
    ap.add_argument("--max-per-session", type=int, default=None)
    ap.add_argument("--steps-per-epoch", type=int, default=None, help="默认 = 训练帧数 / batch")
    ap.add_argument("--cache-dir", default=None, help="预处理图像缓存目录，默认 <out>/../cache")
    ap.add_argument("--device", default="auto")
    ap.add_argument("--threads", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4, help="解码 JPEG 建缓存的进程数")
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()

    torch.manual_seed(args.seed)
    np.random.seed(args.seed)
    if args.threads:
        torch.set_num_threads(args.threads)
    dev = pick_device(args.device)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    cache = Path(args.cache_dir) if args.cache_dir else out.parent / "cache"

    common = dict(label_shift=args.label_shift, drop_idle=not args.keep_idle, blocked_mm=args.blocked_mm,
                  takeover_weight=args.takeover_weight, max_per_session=args.max_per_session)
    tr_idx = build_index(find_sessions(args.train), **common)
    va_idx = build_index(find_sessions(args.val), **common)
    t0 = time.time()
    tr, va = Data(tr_idx, cache, args.workers), Data(va_idx, cache, args.workers)
    print(f"data: train {len(tr)} frames / {len(tr_idx.sessions)} sessions, val {len(va)} frames; "
          f"cache {time.time() - t0:.1f}s; filter {tr_idx.stats}", flush=True)

    var_s = max(float(tr_idx.steer[tr_idx.steer_ok].var()) if tr_idx.steer_ok.any() else 1.0, 1e-3)
    var_t = max(float(tr_idx.throttle[tr_idx.throttle_ok].var()) if tr_idx.throttle_ok.any() else 1.0, 1e-3)
    # 受阻头要同时见过「受阻」和「不受阻」才算训练过。真车录制没有测距（tof_mm 为 null）时只有堵转前的几帧
    # 是「受阻」，没有「不受阻」，硬训会把它推成永远受阻。缺一类就不训练它，说明文件写 blocked_trained=false，
    # 板端的技能和受阻禁止前进就不用它。
    n_pos, n_neg = int((tr_idx.blocked == 1).sum()), int((tr_idx.blocked == 0).sum())
    blocked_trained = n_pos > 0 and n_neg > 0
    if not blocked_trained:
        print(f"warning: 受阻标签只有一类（受阻 {n_pos} 帧、不受阻 {n_neg} 帧），不训练受阻头；"
              f"说明文件会写 blocked_trained=false。要训练它，录制时需要测距（tof_mm）", flush=True)
        if n_neg == 0 and not args.keep_idle:
            print("warning: 没有测距时，人在障碍物前停车的帧会被当成静止帧丢掉，模型学不会靠油门停车"
                  "（仿真里 0/12）。可以加 --keep-idle 保留它们，但录制时只能在该停的地方停，"
                  "见 train/README.md「没有测距时」", flush=True)
    w = (args.w_steer, args.w_throttle, args.w_blocked if blocked_trained else 0.0)
    weights = tr_idx.weight.astype(np.float64)
    launch = (np.abs(tr_idx.v) < 0.05) & (tr_idx.throttle > 0.05) & tr_idx.throttle_ok
    weights[launch] *= args.start_weight
    weights[tr_idx.blocked == 1] *= args.blocked_weight
    weights /= weights.sum()

    model = build_model(args.size, aux_enabled=args.aux, head=args.head).to(dev)
    aug = AugConfig(aux_drop=args.aux_drop, aux_elem_drop=args.aux_elem_drop, aux_noise=args.aux_noise)
    params = [p for p in model.parameters() if p.requires_grad]
    opt = torch.optim.AdamW(params, lr=args.lr, weight_decay=args.wd)
    steps = args.steps_per_epoch or max(1, len(tr) // args.batch)
    total = steps * args.epochs
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, max_lr=args.lr, total_steps=total, pct_start=0.15)
    use_amp = dev.type == "cuda"
    scaler = torch.amp.GradScaler("cuda", enabled=use_amp)
    g = torch.Generator(device=dev)
    g.manual_seed(args.seed)
    rng = np.random.default_rng(args.seed)

    config = dict(size=args.size, head=args.head, aux_enabled=args.aux, params=count_params(model),
                  macs=count_macs(model), args=vars(args), aug=dataclasses.asdict(aug), device=str(dev),
                  var_steer=var_s, var_throttle=var_t,
                  blocked_labels=dict(positive=n_pos, negative=n_neg), blocked_trained=blocked_trained)
    (out / "config.json").write_text(json.dumps(config, ensure_ascii=False, indent=2))
    meta = dict(sessions=tr_idx.sessions, frames=len(tr), v_max=tr_idx.v_max, w_max=tr_idx.w_max,
                label_shift=args.label_shift, val_loss=None,
                blocked_labels=dict(positive=n_pos, negative=n_neg), blocked_trained=blocked_trained)
    print(f"model {args.size}/{args.head} aux={args.aux}: {config['params']:,} params, "
          f"{config['macs'] / 1e6:.1f} MMACs; device {dev}; {steps} steps x {args.epochs} epochs", flush=True)

    best = math.inf
    mlog = open(out / "metrics.jsonl", "w")
    t_start = time.time()
    for ep in range(args.epochs):
        model.train()
        te = time.time()
        run = dict(l_s=0.0, l_t=0.0, l_b=0.0)
        for it in range(steps):
            ids = rng.choice(len(tr), size=args.batch, p=weights)
            img, st, th, bl, aux, mk = tr.batch(ids)
            img, st, th, bl, aux, mk = (t.to(dev, non_blocking=True) for t in (img, st, th, bl, aux, mk))
            x, st, aux = augment(img, st, aux, aug, g)
            with torch.autocast(dev.type, dtype=torch.float16, enabled=use_amp):
                l_s, l_t, l_b, _ = losses(model, x, aux, st, th, bl, mk, var_s, var_t)
                loss = w[0] * l_s + w[1] * l_t + w[2] * l_b
            opt.zero_grad(set_to_none=True)
            scaler.scale(loss).backward()
            scaler.step(opt)
            scaler.update()
            sched.step()
            run["l_s"] += l_s.item() / steps
            run["l_t"] += l_t.item() / steps
            run["l_b"] += l_b.item() / steps
        val = evaluate(model, va, dev, var_s, var_t, w)
        rec = dict(epoch=ep + 1, train=run, val=val, lr=sched.get_last_lr()[0], seconds=round(time.time() - te, 1))
        if args.aux:
            rec["val_zero_aux"] = evaluate(model, va, dev, var_s, var_t, w, zero_aux=True)
        mlog.write(json.dumps(rec) + "\n")
        mlog.flush()
        ck = dict(model=model.state_dict(), config=dict(size=args.size, head=args.head, aux_enabled=args.aux),
                  meta=dict(meta, val_loss=val["loss"]), epoch=ep + 1)
        torch.save(ck, out / "last.pt")
        if val["loss"] < best:
            best = val["loss"]
            torch.save(ck, out / "best.pt")
        print(f"epoch {ep + 1}/{args.epochs} {rec['seconds']}s train {run['l_s']:.3f}/{run['l_t']:.3f}/{run['l_b']:.3f} "
              f"val loss {val['loss']:.4f} mae_s {val['mae_s']:.4f} mae_t {val['mae_t']:.4f} "
              f"blk P/R {val['blocked_precision']:.2f}/{val['blocked_recall']:.2f} "
              f"launch thr {val['launch_throttle_pred']:.2f}", flush=True)
    mlog.close()
    print(json.dumps(dict(best_val_loss=best, minutes=round((time.time() - t_start) / 60, 2), out=str(out))))


if __name__ == "__main__":
    main()

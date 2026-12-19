"""读取器和增强的测试：python -m train.test_foxdata（也能用 pytest 跑）。"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image

from train.foxdata import LOG_KEYS, build_index, label_policy, load_frame


def _row(i, mode="manual", src="gamepad", takeover=False, steer=0.1, throttle=0.4, nn=None, tof=None, **kw):
    r = {k: None for k in LOG_KEYS}
    r.update(i=i, t_ns=1000 + i * 50_000_000, frame=f"frames/{i:09d}.jpg", mode=mode, src=src, takeover=takeover,
             steer=steer, throttle=throttle, v=0.2, w=0.1, stall=False, tof_mm=tof,
             nn_steer=nn, nn_throttle=nn, nn_blocked=nn)
    r.update(kw)
    return r


def _session(root: Path, rows, sort_keys=False) -> Path:
    d = root / "s"
    (d / "frames").mkdir(parents=True)
    meta = {"schema": 1, "session": "s", "car_id": "t", "sim": False, "created_wall": "", "created_mono_ns": 0,
            "software": {"foxcar": "0", "git": None},
            "camera": {"sensor": "SC3336", "width": 320, "height": 192, "fps": 20, "crop": [72, 0, 2232, 1296],
                       "hfov_deg": None},
            "vehicle": {"wheel_diameter_m": 0.065, "track_width_m": 0.163, "v_max": 0.5, "w_max": 3.0,
                        "counts_per_rev": 211.2}, "notes": ""}
    (d / "meta.json").write_text(json.dumps(meta, sort_keys=sort_keys))
    img = Image.fromarray((np.random.default_rng(0).random((192, 320, 3)) * 255).astype(np.uint8))
    for r in rows:
        img.save(d / r["frame"], quality=90)
    (d / "log.jsonl").write_text("".join(json.dumps(r, sort_keys=sort_keys) + "\n" for r in rows))
    return d


def test_label_policy():
    cases = [
        (dict(mode="manual", src="gamepad", takeover=False), (True, True, 1.0)),
        (dict(mode="manual", src="web", takeover=False), (True, True, 1.0)),
        (dict(mode="manual", src="none", takeover=False), (False, False, 1.0)),
        (dict(mode="auto", src="nn", takeover=False), (False, False, 1.0)),
        (dict(mode="auto", src="gamepad", takeover=True, steer=0.5, throttle=0.4), (True, True, 2.0)),
        (dict(mode="auto", src="web", takeover=True, steer=0.0, throttle=0.4), (True, True, 2.0)),
        (dict(mode="auto", src="gamepad", takeover=True, steer=0.05, throttle=0.0), (False, False, 1.0)),  # 松手尾巴
        (dict(mode="auto", src="web", takeover=True, steer=0.0, throttle=0.0), (False, False, 1.0)),
        (dict(mode="auto_steer", src="gamepad", takeover=True, steer=-0.4, throttle=0.3), (True, True, 2.0)),
        (dict(mode="auto_steer", src="gamepad", takeover=True, steer=0.1, throttle=0.3), (False, True, 1.0)),
        (dict(mode="auto_steer", src="nn", takeover=False), (False, True, 1.0)),
        (dict(mode="agent", src="agent", takeover=False), (False, False, 1.0)),
        (dict(mode="agent", src="gamepad", takeover=True), (False, False, 1.0)),
    ]
    for row, want in cases:
        assert label_policy(row) == want, (row, label_policy(row), want)


def test_build_index_masks_and_nn_never_used():
    rows = []
    for i in range(10):
        rows.append(_row(len(rows), "manual", "gamepad", False, steer=0.1, throttle=0.4, nn=0.9))
    for i in range(10):   # 模型自己开、没接管、没测距 → 整帧丢掉
        rows.append(_row(len(rows), "auto", "nn", False, steer=0.9, throttle=0.9, nn=0.9))
    for i in range(5):    # 模型自己开，但测距给了受阻标签 → 只留给 blocked 头
        rows.append(_row(len(rows), "auto", "nn", False, steer=0.9, throttle=0.9, nn=0.9, tof=200))
    for i in range(10):   # 自动驾驶中人工接管 → 全部当标签，加权
        rows.append(_row(len(rows), "auto", "gamepad", True, steer=-0.3, throttle=0.5, nn=0.9))
    for i in range(10):   # auto_steer：只用油门
        rows.append(_row(len(rows), "auto_steer", "nn", False, steer=0.9, throttle=0.35, nn=0.9))
    for i in range(5):    # agent → 丢掉
        rows.append(_row(len(rows), "agent", "agent", False, steer=0.9, throttle=0.9, nn=0.9))
    with tempfile.TemporaryDirectory() as t:
        d = _session(Path(t), rows, sort_keys=True)   # C++ 端可能按字母序输出键
        idx = build_index([d])
        assert len(idx) == 10 + 5 + 10 + 10, (len(idx), idx.stats)
        assert idx.steer_ok.sum() == 20 and idx.throttle_ok.sum() == 30
        # 有标签的 steer / throttle 都不等于 nn_* 的哨兵值 0.9
        assert not np.any(np.isclose(idx.steer[idx.steer_ok], 0.9))
        assert not np.any(np.isclose(idx.throttle[idx.throttle_ok], 0.9))
        assert (idx.weight == 2.0).sum() == 10
        only_blocked = ~idx.steer_ok & ~idx.throttle_ok
        assert only_blocked.sum() == 5 and (idx.blocked[only_blocked] == 1).all()


def test_nulls_and_idle_filter():
    rows = [_row(0, throttle=0.0, v=0.0)]                       # 停着、油门 0、没受阻 → 丢
    rows.append(_row(1, throttle=0.0, v=0.0, tof=150))         # 油门 0 但受阻 → 留
    rows.append(_row(2, throttle=0.3, v=0.0))                  # 起步 → 留
    rows.append(_row(3, steer=None, throttle=0.3))             # steer 缺失 → 只用 throttle
    rows.append(_row(4, enc_l=None, battery_v=None, event=None, v=None, w=None, throttle=0.3))
    # 接管时只打方向、没给油门 → 只用转向；手动时只打方向、没给油门 → 仍算静止帧丢掉
    rows.append(_row(5, mode="auto", src="gamepad", takeover=True, steer=0.6, throttle=0.0))
    rows.append(_row(6, mode="manual", src="gamepad", steer=0.6, throttle=0.0))
    with tempfile.TemporaryDirectory() as t:
        idx = build_index([_session(Path(t), rows)])
        assert len(idx) == 5, idx.stats
        assert idx.stats["idle"] == 2 and idx.stats["takeover_steer_only"] == 1
        assert list(idx.steer_ok) == [True, True, False, True, True]
        assert list(idx.throttle_ok) == [True, True, True, True, False]
        assert idx.weight[-1] == 2.0
        assert idx.aux.shape == (5, 4) and np.isfinite(idx.aux).all()
        assert load_frame(idx.frames[0]).shape == (96, 160, 3)


def test_aux_without_encoders():
    # 没接编码器：v、w 为 null，aux 用上一行的指令速度 cmd_v、cmd_w（本行的会泄漏本帧油门），裁剪到 ±1；
    # 有编码器时用本行实测值
    rows = [_row(0, v=None, w=None, cmd_v=0.25, cmd_w=-1.5), _row(1, v=None, w=None, cmd_v=0.9, cmd_w=6.0),
            _row(2, v=None, w=None, cmd_v=0.1, cmd_w=0.1), _row(3, v=0.1, w=0.3, cmd_v=0.4, cmd_w=0.0)]
    with tempfile.TemporaryDirectory() as t:
        idx = build_index([_session(Path(t), rows)])
        assert np.allclose(idx.aux[:, :2], [[0, 0], [0.5, -0.5], [1.0, 1.0], [0.2, 0.1]]), idx.aux
        assert np.allclose(idx.v, [0, 0.25, 0.9, 0.1])


def test_label_shift_aux():
    rows = [_row(i, steer=i / 10, throttle=0.5) for i in range(6)]
    with tempfile.TemporaryDirectory() as t:
        idx = build_index([_session(Path(t), rows)], label_shift=2)
        # 第 0 帧图像配第 2 帧标签，aux 的「上一帧指令」是第 1 帧
        assert np.isclose(idx.steer[0], 0.2) and np.isclose(idx.aux[0, 2], 0.1)
        assert len(idx) == 4


def test_masked_losses():
    """被屏蔽的头不产生梯度；某个头整批都被屏蔽时损失仍有限。"""
    import torch
    from train.models import PilotNet
    from train.train import losses
    torch.manual_seed(0)
    model = PilotNet("tiny")
    x = torch.rand(4, 3, 96, 160, requires_grad=True)
    aux = torch.zeros(4, 4)
    steer = torch.tensor([0.1, -0.2, 0.9, 0.9])
    thr = torch.tensor([0.4, 0.4, 0.9, 0.3])
    blocked = torch.tensor([0.0, 1.0, -1.0, -1.0])
    mask = torch.tensor([[1, 1], [1, 1], [0, 0], [0, 1]], dtype=torch.float32)  # 第 3 帧两头都屏蔽，第 4 帧只用油门
    model.eval()  # 关掉 BN 的批统计和 dropout，样本之间互不影响
    l_s, l_t, l_b, _ = losses(model, x, aux, steer, thr, blocked, mask, 1.0, 1.0)
    (l_s + l_t + l_b).backward()
    g = x.grad.flatten(1).abs().sum(1)
    assert g[2] == 0 and g[0] > 0 and g[1] > 0 and g[3] > 0, g
    x.grad = None
    l_s, l_t, l_b, _ = losses(model, x, aux, steer, thr, blocked, mask, 1.0, 1.0)
    l_s.backward()
    g = x.grad.flatten(1).abs().sum(1)
    assert g[2] == 0 and g[3] == 0 and g[0] > 0, g   # steer 损失只来自前两帧
    none = torch.zeros(4, 2)
    l_s, l_t, l_b, _ = losses(model, x.detach(), aux, steer, thr, blocked, none, 1.0, 1.0)
    assert l_s.item() == 0 and l_t.item() == 0 and torch.isfinite(l_b.detach())


def test_flip_augment():
    import torch
    from train.augment import AugConfig, augment
    g = torch.Generator()
    g.manual_seed(0)
    img = torch.randint(0, 255, (4, 96, 160, 3), dtype=torch.uint8)
    st = torch.tensor([0.1, -0.2, 0.3, 0.0])
    aux = torch.tensor([[0.5, 0.2, 0.1, 0.4]] * 4)
    cfg = AugConfig(flip=1.0, shift=0, rotate=0, brightness=0, contrast=0, saturation=0, wb=0, noise=0,
                    aux_drop=0, aux_elem_drop=0, aux_noise=0)
    x, s2, a2 = augment(img, st, aux, cfg, g)
    assert torch.allclose(x, (img.permute(0, 3, 1, 2).float() / 255).flip(-1))
    assert torch.allclose(s2, -st)
    assert torch.allclose(a2[:, 1], -aux[:, 1]) and torch.allclose(a2[:, 2], -aux[:, 2])
    assert torch.allclose(a2[:, 0], aux[:, 0]) and torch.allclose(a2[:, 3], aux[:, 3])


def test_damaged_tail():
    """断电或拔 U 盘留下的会话：meta 没有结束字段、最后一行写了一半、末尾的图像是空的或不完整。"""
    with tempfile.TemporaryDirectory() as t:
        d = _session(Path(t), [_row(i) for i in range(10)])
        lines = (d / "log.jsonl").read_text().splitlines()
        (d / "log.jsonl").write_text("\n".join(lines[:-1]) + "\n" + lines[-1][:40])
        (d / "frames/000000008.jpg").write_bytes(b"")
        jpg = (d / "frames/000000007.jpg").read_bytes()
        (d / "frames/000000007.jpg").write_bytes(jpg[: len(jpg) // 2])
        idx = build_index([d])
        assert len(idx) == 7, len(idx)
        assert idx.stats["missing_jpg"] == 1 and idx.stats["bad_jpg"] == 1, idx.stats
        for f in idx.frames:
            load_frame(f)
        # 中间的行坏了是真问题，要报错
        (d / "log.jsonl").write_text(lines[0] + "\n{坏\n" + lines[1] + "\n")
        try:
            build_index([d])
            raise AssertionError("中间行损坏应当报错")
        except ValueError:
            pass


if __name__ == "__main__":
    for name, f in list(globals().items()):
        if name.startswith("test_") and callable(f):
            f()
            print(name, "ok")

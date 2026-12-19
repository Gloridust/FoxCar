"""批量数据增强（PyTorch，CPU / GPU 都能跑）。为了在 CPU 上够快，光度变换合并成每样本每通道一次仿射。

- 水平翻转：图像左右翻转，steer 取反；aux 里的 w（第 1 维）和上一帧 steer（第 2 维）也取反。
- 平移：整像素小幅平移，边缘复制填充（模拟相机安装误差）；少量样本再加 ±2° 旋转。不改标签，幅度要小。
- 光度：亮度、对比度、饱和度、白平衡、传感器噪声（噪声从预生成的噪声库里取，省时间）。
- aux：整条置零（dropout）、逐元素置零、给上一帧指令加噪声，防止模型只抄 aux（停着就永远不起步）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import torch
import torch.nn.functional as F


@dataclass
class AugConfig:
    flip: float = 0.5
    shift: float = 0.7
    max_dx: int = 6             # 像素（图宽 160）
    max_dy: int = 4             # 像素（图高 96）
    rotate: float = 0.15
    max_rot_deg: float = 2.0
    brightness: float = 0.3
    contrast: float = 0.3
    saturation: float = 0.4
    wb: float = 0.08
    noise: float = 0.03
    aux_drop: float = 0.5
    aux_elem_drop: float = 0.2
    aux_noise: float = 0.05


_NOISE_BANK: dict = {}


def _noise_bank(shape, device, g):
    key = (tuple(shape), str(device))
    if key not in _NOISE_BANK:
        _NOISE_BANK[key] = torch.randn((32,) + tuple(shape), generator=g, device=device)
    return _NOISE_BANK[key]


def _u(n, lo, hi, g, device):
    return torch.rand(n, generator=g, device=device) * (hi - lo) + lo


def augment(img_u8: torch.Tensor, steer: torch.Tensor, aux: torch.Tensor, cfg: AugConfig,
            g: torch.Generator | None = None):
    """img_u8: [N,H,W,3] uint8 → 返回 (img [N,3,H,W] float 0..1, steer, aux)，输入张量不被修改。"""
    dev = img_u8.device
    n, H, W, _ = img_u8.shape
    x = img_u8.permute(0, 3, 1, 2).float().div_(255.0)
    steer = steer.clone()
    aux = aux.clone()

    if cfg.flip > 0:
        f = torch.rand(n, generator=g, device=dev) < cfg.flip
        if f.any():
            x[f] = x[f].flip(-1)
            steer[f] = -steer[f]
            aux[f, 1] = -aux[f, 1]
            aux[f, 2] = -aux[f, 2]

    if cfg.shift > 0:
        sel = torch.nonzero(torch.rand(n, generator=g, device=dev) < cfg.shift).flatten().tolist()
        if sel:
            px, py = cfg.max_dx, cfg.max_dy
            p = F.pad(x[sel], (px, px, py, py), mode="replicate")
            dx = torch.randint(0, 2 * px + 1, (len(sel),), generator=g, device=dev).tolist()
            dy = torch.randint(0, 2 * py + 1, (len(sel),), generator=g, device=dev).tolist()
            for k, i in enumerate(sel):
                x[i] = p[k, :, dy[k]:dy[k] + H, dx[k]:dx[k] + W]

    if cfg.rotate > 0:
        r = torch.rand(n, generator=g, device=dev) < cfg.rotate
        if r.any():
            m = int(r.sum())
            ang = _u(m, -cfg.max_rot_deg, cfg.max_rot_deg, g, dev) * math.pi / 180
            theta = torch.zeros(m, 2, 3, device=dev)
            theta[:, 0, 0] = torch.cos(ang)
            theta[:, 0, 1] = -torch.sin(ang) * H / W
            theta[:, 1, 0] = torch.sin(ang) * W / H
            theta[:, 1, 1] = torch.cos(ang)
            grid = F.affine_grid(theta, (m, 3, H, W), align_corners=False)
            x[r] = F.grid_sample(x[r], grid, mode="bilinear", padding_mode="border", align_corners=False)

    # 光度：先调饱和度，再合并成 x * a + b（每样本每通道）
    s = _u(n, 1 - cfg.saturation, 1 + cfg.saturation, g, dev).view(n, 1, 1, 1)
    gray = 0.299 * x[:, 0:1] + 0.587 * x[:, 1:2] + 0.114 * x[:, 2:3]
    x = torch.lerp(gray.expand_as(x), x, s)
    b = _u(n, 1 - cfg.brightness, 1 + cfg.brightness, g, dev).view(n, 1, 1, 1)
    c = _u(n, 1 - cfg.contrast, 1 + cfg.contrast, g, dev).view(n, 1, 1, 1)
    wb = (1 + (torch.rand(n, 3, generator=g, device=dev) * 2 - 1) * cfg.wb).view(n, 3, 1, 1)
    a = b * wb * c
    off = b * wb * 0.5 * (1 - c)  # 对比度围绕 0.5
    x = torch.addcmul(off, x, a)
    if cfg.noise > 0:
        bank = _noise_bank((3, H, W), dev, g)
        pick = torch.randint(0, bank.shape[0], (n,), generator=g, device=dev)
        sig = _u(n, 0, cfg.noise, g, dev).view(n, 1, 1, 1) * torch.where(
            torch.rand(n, 1, 1, 1, generator=g, device=dev) < 0.5, -1.0, 1.0)
        x = torch.addcmul(x, bank[pick].flip(-1 if bool(torch.rand(1, generator=g, device=dev) < 0.5) else -2), sig)
    x = x.clamp_(0, 1)

    # aux
    if cfg.aux_noise > 0:
        aux[:, 2:4] += torch.randn(n, 2, generator=g, device=dev) * cfg.aux_noise
    if cfg.aux_elem_drop > 0:
        aux = aux * (torch.rand(aux.shape, generator=g, device=dev) >= cfg.aux_elem_drop)
    if cfg.aux_drop > 0:
        aux = aux * (torch.rand(n, 1, generator=g, device=dev) >= cfg.aux_drop)
    return x, steer, aux.clamp_(-1, 1)

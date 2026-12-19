"""驾驶网络：普通卷积 + BN + ReLU，头部全部用 1x1 卷积，张量始终 4 维，便于 RV1106 NPU 执行。

输入（PyTorch / ONNX 视角）
    image: [N, 3, 96, 160] float，RGB，取值 [0, 1]
           （RKNN 里 mean=0 / std=255 由 toolkit 放到 NPU 上做，板端喂 NHWC uint8 原始像素）
    aux:   [N, 4, 1, 1] float（只有 aux 变体有这个输入）
           = [v / v_max, w / w_max, 上一帧 steer, 上一帧 throttle]
输出
    out:   [N, 3, 1, 1]，三个通道都经过 tanh：[steer, throttle, blocked]
           blocked 的概率 = (y + 1) / 2（等价于 sigmoid(2z)，z 是 tanh 前的值），说明文件里记为 "tanh01"

设计取舍（RV1106 算子表 v1.6.0 + 板端 librknnmrt 1.6.0 只支持零拷贝 API、4 维 int8 输入输出）
- 输出按张量整体量化（per-tensor），三个输出都在 [-1, 1]，转向的量化步长约 2/255。
- Gemm / MatMul 在 RV1106 上「由 CPU 实现」，所以全连接层都写成 1x1 卷积；末尾不出现 Reshape / Flatten / Slice。
- GlobalAveragePool 的输入宽度只支持 [1,7]，所以主干下采样 32 倍到 3x5。
  默认用一个 3x5 卷积核做「空间全连接」（等价于 flatten + FC，保留车道线的位置信息）；
  也可以选 --head gap（全局平均池化）。
- 通道方向 Concat 要求除最后一个输入外通道数 8 对齐：图像特征通道数都是 16 的倍数，aux 特征放最后。
"""

from __future__ import annotations

import torch
from torch import nn

# 每个 stage：(通道数, 卷积层数)；每个 stage 的第一层 stride=2，5 个 stage 共下采样 32 倍。
SIZES: dict[str, dict] = {
    "tiny": dict(stages=[(16, 1), (32, 1), (32, 1), (64, 1), (64, 1)], feat=64, aux=16, hidden=64),
    "small": dict(stages=[(16, 1), (32, 2), (64, 2), (96, 2), (128, 2)], feat=128, aux=16, hidden=64),
    "medium": dict(stages=[(32, 2), (64, 2), (96, 2), (128, 2), (192, 2)], feat=128, aux=16, hidden=96),
}

INPUT_H, INPUT_W = 96, 160
AUX_DIM = 4


def conv_bn_relu(cin: int, cout: int, stride: int) -> nn.Sequential:
    return nn.Sequential(
        nn.Conv2d(cin, cout, 3, stride, 1, bias=False),
        nn.BatchNorm2d(cout),
        nn.ReLU(inplace=True),
    )


class PilotNet(nn.Module):
    def __init__(self, size: str = "small", aux_enabled: bool = False, head: str = "spatial",
                 dropout: float = 0.2):
        super().__init__()
        cfg = SIZES[size]
        self.size, self.aux_enabled, self.head_kind = size, bool(aux_enabled), head

        layers, cin = [], 3
        for cout, n in cfg["stages"]:
            for k in range(n):
                layers.append(conv_bn_relu(cin, cout, 2 if k == 0 else 1))
                cin = cout
        self.backbone = nn.Sequential(*layers)
        fh, fw = INPUT_H // 32, INPUT_W // 32  # 3 x 5
        if head == "spatial":
            self.pool = nn.Sequential(nn.Conv2d(cin, cfg["feat"], (fh, fw)), nn.ReLU(inplace=True))
            feat = cfg["feat"]
        elif head == "gap":
            self.pool = nn.AdaptiveAvgPool2d(1)  # 导出为 GlobalAveragePool
            feat = cin
        else:
            raise ValueError(f"unknown head {head!r}")
        if self.aux_enabled:
            self.aux_fc = nn.Sequential(nn.Conv2d(AUX_DIM, cfg["aux"], 1), nn.ReLU(inplace=True))
            feat += cfg["aux"]
        self.drop = nn.Dropout(dropout)
        self.head = nn.Sequential(
            nn.Conv2d(feat, cfg["hidden"], 1), nn.ReLU(inplace=True),
            nn.Conv2d(cfg["hidden"], 3, 1),
        )

    def forward_raw(self, image: torch.Tensor, aux: torch.Tensor | None = None) -> torch.Tensor:
        """tanh 之前的值 z，形状 [N, 3, 1, 1]。训练时 blocked 用 BCEWithLogits(2z)。"""
        h = self.pool(self.backbone(image))
        if self.aux_enabled:
            if aux is None:
                aux = image.new_zeros(image.shape[0], AUX_DIM, 1, 1)
            elif aux.dim() == 2:
                aux = aux[:, :, None, None]
            h = torch.cat([h, self.aux_fc(aux)], dim=1)
        return self.head(self.drop(h))

    def forward(self, image: torch.Tensor, aux: torch.Tensor | None = None) -> torch.Tensor:
        return torch.tanh(self.forward_raw(image, aux))


def build_model(size: str, **kw) -> PilotNet:
    if size not in SIZES:
        raise ValueError(f"unknown model size {size!r}, choose from {sorted(SIZES)}")
    return PilotNet(size, **kw)


def example_inputs(model: PilotNet, batch: int = 1) -> tuple[torch.Tensor, ...]:
    image = torch.rand(batch, 3, INPUT_H, INPUT_W)
    if model.aux_enabled:
        return image, torch.zeros(batch, AUX_DIM, 1, 1)
    return (image,)


def count_params(model: nn.Module) -> int:
    return sum(p.numel() for p in model.parameters())


def count_macs(model: PilotNet) -> int:
    """按 Conv2d 统计乘加次数（BN 会折叠进卷积；ReLU、Tanh、池化、Concat 忽略），batch=1。"""
    macs = 0

    def hook(mod, inp, out):
        nonlocal macs
        k = mod.kernel_size[0] * mod.kernel_size[1] * (mod.in_channels // mod.groups)
        macs += out.numel() * k

    hs = [m.register_forward_hook(hook) for m in model.modules() if isinstance(m, nn.Conv2d)]
    was = model.training
    model.eval()
    with torch.no_grad():
        model(*example_inputs(model))
    model.train(was)
    for h in hs:
        h.remove()
    return macs


if __name__ == "__main__":
    for name in SIZES:
        for aux in (False, True):
            m = build_model(name, aux_enabled=aux)
            print(f"{name:7s} aux={aux!s:5s} params={count_params(m):>9,d}  MACs={count_macs(m) / 1e6:7.2f}M")

"""前视针孔相机。车体系：x 向前、y 向左、z 向上（docs/architecture.md「坐标与单位」）。

相机安装在车体 (x_cam, 0, height)，向下俯仰 pitch。图像坐标 u 向右、v 向下。
所以车体系里 y>0（左边）的点投影到图像中线左侧（u < W/2），selftest 里有断言。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass
class Camera:
    width: int = 320
    height: int = 192
    hfov_deg: float = 90.0
    cam_h: float = 0.12        # 离地高度（米）
    pitch_deg: float = 20.0    # 向下为正
    cam_x: float = 0.10        # 相机在车体坐标系中的 x（相对后轴中心，米）
    roll_deg: float = 0.0
    yaw_deg: float = 0.0       # 安装偏航，左为正

    @property
    def f(self) -> float:
        return (self.width / 2) / np.tan(np.radians(self.hfov_deg) / 2)

    def rot(self) -> np.ndarray:
        """相机光学系（x 右, y 下, z 前）到车体系的旋转矩阵。"""
        base = np.array([[0, 0, 1], [-1, 0, 0], [0, -1, 0]], np.float64)  # 光学系 → 车体系（未俯仰）
        p, r, y = np.radians([self.pitch_deg, self.roll_deg, self.yaw_deg])
        Ry = np.array([[np.cos(p), 0, np.sin(p)], [0, 1, 0], [-np.sin(p), 0, np.cos(p)]])   # 绕左轴，向下俯仰
        Rx = np.array([[1, 0, 0], [0, np.cos(r), -np.sin(r)], [0, np.sin(r), np.cos(r)]])  # 绕前轴横滚
        Rz = np.array([[np.cos(y), -np.sin(y), 0], [np.sin(y), np.cos(y), 0], [0, 0, 1]])  # 绕上轴偏航
        return Rz @ Ry @ Rx @ base

    def rays(self) -> np.ndarray:
        """每个像素中心的单位射线方向（车体系），形状 [H*W, 3]，按行优先。"""
        f = self.f
        v, u = np.mgrid[0:self.height, 0:self.width].astype(np.float64)
        d = np.stack([(u + 0.5 - self.width / 2) / f, (v + 0.5 - self.height / 2) / f,
                      np.ones_like(u)], axis=-1).reshape(-1, 3)
        d = d @ self.rot().T
        return d / np.linalg.norm(d, axis=1, keepdims=True)

    def origin(self) -> np.ndarray:
        return np.array([self.cam_x, 0.0, self.cam_h])

    def project(self, p_body: np.ndarray) -> np.ndarray:
        """车体系点 [N,3] → 像素坐标 [N,2]（u, v），相机后方的点为 nan。"""
        q = (np.asarray(p_body, np.float64) - self.origin()) @ self.rot()  # 车体 → 光学系
        z = q[:, 2]
        uv = np.stack([q[:, 0] / z * self.f + self.width / 2, q[:, 1] / z * self.f + self.height / 2], 1)
        uv[z <= 1e-6] = np.nan
        return uv

"""程序化赛道：闭合环路，曲率有变化，两条胶带边线，可选虚线中线。

坐标：世界系 X、Y 水平，Z 向上（米）。赛道中心线按行驶方向排列，法向量 nrm 指向行驶方向左侧，
曲率 kappa 正值表示左转。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np


def _wrap(a):
    return (a + np.pi) % (2 * np.pi) - np.pi


@dataclass
class Track:
    pts: np.ndarray          # [N,2] 中心线点，弧长间隔 ds
    tan: np.ndarray          # [N,2] 单位切向（行驶方向）
    nrm: np.ndarray          # [N,2] 单位法向（左侧）
    kappa: np.ndarray        # [N]   曲率，左转为正
    ds: float
    half_width: float        # 车道半宽（中心线到边线胶带中心）
    style: dict = field(default_factory=dict)

    @property
    def n(self) -> int:
        return len(self.pts)

    @property
    def length(self) -> float:
        return self.n * self.ds

    def idx(self, s) -> np.ndarray:
        return np.mod(np.round(np.asarray(s) / self.ds).astype(np.int64), self.n)

    def heading(self, i) -> np.ndarray:
        t = self.tan[i]
        return np.arctan2(t[..., 1], t[..., 0])

    def nearest(self, p, hint: int | None = None, window: int = 80) -> int:
        """离点 p 最近的中心线下标。给了 hint 就只在附近窗口里找（逐帧跟踪用）。"""
        p = np.asarray(p, dtype=np.float64)
        if hint is None:
            d = np.sum((self.pts - p) ** 2, axis=1)
            return int(np.argmin(d))
        ii = np.mod(np.arange(hint - window, hint + window + 1), self.n)
        d = np.sum((self.pts[ii] - p) ** 2, axis=1)
        j = int(ii[np.argmin(d)])
        if np.sqrt(d.min()) > 0.5 * window * self.ds:  # 跟丢了，全局重找
            return self.nearest(p)
        return j

    def frenet(self, p, hint: int | None = None):
        """返回 (下标, 横向偏移[左正], 中心线朝向)。"""
        i = self.nearest(p, hint)
        lat = float(np.dot(np.asarray(p) - self.pts[i], self.nrm[i]))
        return i, lat, float(self.heading(i))

    def dense(self, spacing: float):
        """按更细的弧长间隔线性插值中心线，返回 (s, 点, 左法向)。画胶带用。"""
        s = np.arange(0, self.length, spacing)
        f = s / self.ds
        i0 = np.floor(f).astype(np.int64) % self.n
        i1 = (i0 + 1) % self.n
        a = (f - np.floor(f))[:, None]
        pts = self.pts[i0] * (1 - a) + self.pts[i1] * a
        nrm = self.nrm[i0] * (1 - a) + self.nrm[i1] * a
        nrm /= np.linalg.norm(nrm, axis=1, keepdims=True)
        return s, pts, nrm

    def point(self, s, offset=0.0) -> np.ndarray:
        i = self.idx(s)
        return self.pts[i] + np.asarray(offset)[..., None] * self.nrm[i]


def _resample_closed(xy: np.ndarray, ds: float) -> np.ndarray:
    seg = np.diff(np.vstack([xy, xy[:1]]), axis=0)
    L = np.r_[0.0, np.cumsum(np.hypot(seg[:, 0], seg[:, 1]))]
    total = L[-1]
    n = int(round(total / ds))
    s = np.arange(n) * (total / n)
    xs = np.interp(s, L, np.r_[xy[:, 0], xy[0, 0]])
    ys = np.interp(s, L, np.r_[xy[:, 1], xy[0, 1]])
    return np.stack([xs, ys], axis=1), total / n


def _smooth_closed(a: np.ndarray, k: int) -> np.ndarray:
    if k <= 1:
        return a
    ker = np.ones(k) / k
    pad = np.concatenate([a[-k:], a, a[:k]])
    return np.convolve(pad, ker, mode="same")[k:-k]


def make_track(rng: np.random.Generator, ds: float = 0.01, max_tries: int = 200) -> Track:
    """随机闭合赛道。极坐标扰动的圆再拉伸成椭圆，形状是星形的所以不会自交；
    再检查最小转弯半径和不相邻段之间的间距。"""
    for _ in range(max_tries):
        half_width = rng.uniform(0.25, 0.38)
        R0 = rng.uniform(1.3, 2.3)
        th = np.linspace(0, 2 * np.pi, 4096, endpoint=False)
        r = np.ones_like(th)
        for k in range(2, 6):
            amp = rng.uniform(0, 0.22) / (k - 0.8)
            r += amp * np.cos(k * th + rng.uniform(0, 2 * np.pi))
        if r.min() < 0.35:
            continue
        sx, sy = rng.uniform(0.8, 1.25), rng.uniform(0.8, 1.25)
        xy = np.stack([R0 * sx * r * np.cos(th), R0 * sy * r * np.sin(th)], axis=1)
        rot = rng.uniform(0, 2 * np.pi)
        c, s = np.cos(rot), np.sin(rot)
        xy = xy @ np.array([[c, s], [-s, c]])
        if rng.random() < 0.5:  # 顺时针或逆时针行驶，左右弯各占一半
            xy = xy[::-1].copy()
        pts, ds_real = _resample_closed(xy, ds)
        d1 = (np.roll(pts, -1, 0) - np.roll(pts, 1, 0)) / (2 * ds_real)
        tan = d1 / np.linalg.norm(d1, axis=1, keepdims=True)
        nrm = np.stack([-tan[:, 1], tan[:, 0]], axis=1)
        hd = np.unwrap(np.arctan2(tan[:, 1], tan[:, 0]))
        dh = _wrap(np.roll(hd, -1) - np.roll(hd, 1)) / (2 * ds_real)
        kappa = _smooth_closed(dh, max(1, int(0.08 / ds_real)))
        rmin = 1.0 / max(np.abs(kappa).max(), 1e-6)
        if rmin < half_width + 0.18:
            continue
        # 不相邻的赛道段之间至少留出两倍车道宽 + 0.3 m
        sub = pts[:: max(1, int(0.05 / ds_real))]
        m = len(sub)
        dd = np.sqrt(((sub[:, None, :] - sub[None, :, :]) ** 2).sum(-1))
        gap = np.abs(np.arange(m)[:, None] - np.arange(m)[None, :])
        gap = np.minimum(gap, m - gap) * (pts.shape[0] * ds_real / m)
        if (dd[gap > 2.0] < 2 * half_width + 0.3).any():
            continue
        return Track(pts, tan, nrm, kappa, ds_real, half_width)
    raise RuntimeError("make_track: no valid track found")

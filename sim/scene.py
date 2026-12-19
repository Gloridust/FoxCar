"""场景：地面贴图（地板纹理 + 胶带车道线 + 光照，烘焙成俯视栅格并做 mipmap）、背景全景图、方块障碍物。"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from sim.track import Track

TAPE_COLORS = {
    "white": (235, 235, 228), "yellow": (232, 196, 40), "blue": (40, 90, 200), "black": (25, 25, 28),
    "red": (200, 40, 40), "green": (40, 160, 70), "orange": (235, 120, 30),
}


def value_noise(rng: np.random.Generator, shape: tuple[int, int], cell: float, octaves: int = 3,
                persistence: float = 0.5) -> np.ndarray:
    """多倍频值噪声，范围约 [-1, 1]。cell 是最低频格子的大小（像素）。"""
    h, w = shape
    out = np.zeros(shape, np.float32)
    amp, total = 1.0, 0.0
    for _ in range(octaves):
        gh, gw = int(np.ceil(h / cell)) + 2, int(np.ceil(w / cell)) + 2
        g = rng.uniform(-1, 1, (gh, gw)).astype(np.float32)
        ys = np.arange(h, dtype=np.float32) / cell
        xs = np.arange(w, dtype=np.float32) / cell
        y0, x0 = ys.astype(np.int32), xs.astype(np.int32)
        fy, fx = ys - y0, xs - x0
        fy, fx = fy * fy * (3 - 2 * fy), fx * fx * (3 - 2 * fx)
        a = g[y0][:, x0] * (1 - fx) + g[y0][:, x0 + 1] * fx
        b = g[y0 + 1][:, x0] * (1 - fx) + g[y0 + 1][:, x0 + 1] * fx
        out += amp * (a * (1 - fy)[:, None] + b * fy[:, None])
        total += amp
        amp *= persistence
        cell = max(cell / 2, 1.0)
    return out / total


def _hsv(h, s, v):
    i = int(h * 6) % 6
    f = h * 6 - int(h * 6)
    p, q, t = v * (1 - s), v * (1 - f * s), v * (1 - (1 - f) * s)
    return np.array([(v, t, p), (q, v, p), (p, v, t), (p, q, v), (t, p, v), (v, p, q)][i], np.float32) * 255


def _luma(c):
    c = np.asarray(c, np.float32)
    return 0.299 * c[..., 0] + 0.587 * c[..., 1] + 0.114 * c[..., 2]


class Floor:
    """世界坐标 → 颜色的俯视栅格。texel 米/像素，origin 是栅格 (0,0) 像素中心对应的世界坐标。"""

    def __init__(self, track: Track, rng: np.random.Generator, texel: float = 0.005, margin: float = 1.2):
        self.texel = texel
        lo = track.pts.min(0) - margin
        hi = track.pts.max(0) + margin
        self.origin = lo
        self.w = int(np.ceil((hi[0] - lo[0]) / texel))
        self.h = int(np.ceil((hi[1] - lo[1]) / texel))
        self.style = {}
        img = self._floor_pattern(rng)
        img = self._rugs(img, rng)
        mean_floor = img.reshape(-1, 3).mean(0)
        img = self._tapes(img, track, rng, mean_floor)
        img *= self._lighting(rng)[..., None]
        self.mean_color = img.reshape(-1, 3).mean(0)
        base = np.clip(img, 0, 255).astype(np.uint8)
        self.mips = [base]
        while min(self.mips[-1].shape[:2]) > 16 and len(self.mips) < 8:
            m = self.mips[-1].astype(np.float32)
            hh, ww = (m.shape[0] // 2) * 2, (m.shape[1] // 2) * 2
            m = m[:hh, :ww]
            m = 0.25 * (m[0::2, 0::2] + m[1::2, 0::2] + m[0::2, 1::2] + m[1::2, 1::2])
            self.mips.append(m.astype(np.uint8))

    # ---- 地板 ----
    def _floor_pattern(self, rng):
        h, w, tx = self.h, self.w, self.texel
        kind = rng.choice(["wood", "tile", "carpet", "concrete", "plain"], p=[0.3, 0.25, 0.15, 0.2, 0.1])
        self.style["floor"] = str(kind)
        hue = rng.uniform(0, 1)
        if kind == "wood":
            base = _hsv(rng.uniform(0.04, 0.12), rng.uniform(0.3, 0.7), rng.uniform(0.35, 0.85))
        else:
            base = _hsv(hue, rng.uniform(0.0, 0.35), rng.uniform(0.25, 0.9))
        img = np.empty((h, w, 3), np.float32)
        img[:] = base
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        if kind == "wood":
            ang = rng.uniform(0, np.pi)
            u = (xx * np.cos(ang) + yy * np.sin(ang)) * tx
            v = (-xx * np.sin(ang) + yy * np.cos(ang)) * tx
            pw = rng.uniform(0.09, 0.2)
            plank = np.floor(v / pw)
            plen = rng.uniform(0.8, 1.8)
            off = (plank * 0.618 % 1.0) * plen
            board = np.floor((u + off) / plen)
            pid = (plank * 73856093 + board * 19349663) % 1000 / 1000.0
            img *= (0.85 + 0.3 * pid)[..., None]
            grain = value_noise(rng, (h, w), cell=max(2.0, 0.01 / tx), octaves=2)
            img *= (1 + 0.08 * grain)[..., None]
            seam = (np.minimum(v % pw, pw - v % pw) < 0.0015) | (np.minimum((u + off) % plen, plen - (u + off) % plen) < 0.0015)
            img[seam] *= 0.55
        elif kind == "tile":
            ts = rng.uniform(0.25, 0.6)
            grout_w = rng.uniform(0.002, 0.006)
            ang = rng.choice([0.0, np.pi / 4, rng.uniform(0, np.pi)])
            u = (xx * np.cos(ang) + yy * np.sin(ang)) * tx
            v = (-xx * np.sin(ang) + yy * np.cos(ang)) * tx
            tid = (np.floor(u / ts) * 92837111 + np.floor(v / ts) * 689287499) % 1000 / 1000.0
            img *= (0.94 + 0.12 * tid)[..., None]
            img *= (1 + 0.04 * value_noise(rng, (h, w), cell=max(2.0, 0.05 / tx)))[..., None]
            gu, gv = u % ts, v % ts
            grout = (np.minimum(gu, ts - gu) < grout_w / 2) | (np.minimum(gv, ts - gv) < grout_w / 2)
            img[grout] = img[grout] * 0.4 + _hsv(hue, 0.1, rng.uniform(0.2, 0.8)) * 0.6
        elif kind == "carpet":
            img *= (1 + 0.18 * rng.standard_normal((h, w)).astype(np.float32))[..., None]
            img *= (1 + 0.12 * value_noise(rng, (h, w), cell=max(2.0, 0.3 / tx)))[..., None]
        elif kind == "concrete":
            img *= (1 + 0.15 * value_noise(rng, (h, w), cell=max(2.0, 0.4 / tx), octaves=4))[..., None]
            img *= (1 + 0.05 * rng.standard_normal((h, w)).astype(np.float32))[..., None]
        else:
            img *= (1 + 0.03 * value_noise(rng, (h, w), cell=max(2.0, 0.5 / tx)))[..., None]
        return img

    def _rugs(self, img, rng):
        for _ in range(rng.integers(0, 4)):
            cx, cy = rng.uniform(0, self.w), rng.uniform(0, self.h)
            rw, rh = rng.uniform(0.4, 1.6) / self.texel, rng.uniform(0.4, 1.2) / self.texel
            x0, x1 = int(max(0, cx - rw / 2)), int(min(self.w, cx + rw / 2))
            y0, y1 = int(max(0, cy - rh / 2)), int(min(self.h, cy + rh / 2))
            if x1 <= x0 or y1 <= y0:
                continue
            col = _hsv(rng.uniform(0, 1), rng.uniform(0.1, 0.6), rng.uniform(0.2, 0.8))
            patch = col * (1 + 0.1 * rng.standard_normal((y1 - y0, x1 - x0, 1)).astype(np.float32))
            img[y0:y1, x0:x1] = patch
        return img

    # ---- 胶带 ----
    def _paint_line(self, img, xy, width, color, rng):
        """沿折线 xy（世界坐标，米）贴一条宽 width 的胶带，带抗锯齿边缘。"""
        tx = self.texel
        p = (xy - self.origin) / tx  # 像素坐标
        r = width / 2 / tx
        R = int(np.ceil(r + 1.5))
        offs = np.arange(-R, R + 1)
        oy, ox = np.meshgrid(offs, offs, indexing="ij")
        oy, ox = oy.ravel(), ox.ravel()
        cxi, cyi = np.round(p[:, 0]).astype(np.int64), np.round(p[:, 1]).astype(np.int64)
        X = cxi[:, None] + ox[None, :]
        Y = cyi[:, None] + oy[None, :]
        d = np.hypot(X - p[:, :1], Y - p[:, 1:2])
        ok = (X >= 0) & (X < self.w) & (Y >= 0) & (Y < self.h)
        flat = (Y[ok] * self.w + X[ok])
        dist = np.full(self.h * self.w, 1e9, np.float32)
        np.minimum.at(dist, flat, d[ok].astype(np.float32))
        cov = np.clip(r + 0.5 - dist, 0, 1).reshape(self.h, self.w)
        m = cov > 0
        shade = (1 + 0.06 * rng.standard_normal(int(m.sum()))).astype(np.float32)[:, None]
        img[m] = img[m] * (1 - cov[m][:, None]) + (np.asarray(color, np.float32) * shade) * cov[m][:, None]

    def _tapes(self, img, track: Track, rng, mean_floor):
        floor_l = float(_luma(mean_floor))
        names = list(TAPE_COLORS)
        # 胶带颜色要和地板有一定亮度差，否则人也看不清
        good = [k for k in names if abs(float(_luma(TAPE_COLORS[k])) - floor_l) > 45] or ["white", "black"]
        c_left = rng.choice(good)
        c_right = c_left if rng.random() < 0.7 else rng.choice(good)
        width = rng.uniform(0.018, 0.05)
        self.style.update(tape_left=str(c_left), tape_right=str(c_right), tape_width=round(float(width), 3))
        s, pts, nrm = track.dense(self.texel / 2)
        for side, cname in ((+1, c_left), (-1, c_right)):
            wob = 0.004 * np.interp(s, np.linspace(0, track.length, 40), rng.uniform(-1, 1, 40))
            keep = np.ones(len(s), bool)
            if rng.random() < 0.4:  # 偶尔有断掉的胶带
                for _ in range(rng.integers(1, 4)):
                    a = rng.uniform(0, track.length)
                    keep &= ~((s > a) & (s < a + rng.uniform(0.05, 0.15)))
            xy = pts + (side * track.half_width + wob)[:, None] * nrm
            self._paint_line(img, xy[keep], width, TAPE_COLORS[cname], rng)
        if rng.random() < 0.5:
            dash, gap = rng.uniform(0.08, 0.2), rng.uniform(0.08, 0.2)
            cc = rng.choice(good)
            keep = (s % (dash + gap)) < dash
            self._paint_line(img, pts[keep], width * rng.uniform(0.6, 1.0), TAPE_COLORS[cc], rng)
            self.style["center"] = str(cc)
        return img

    # ---- 光照 ----
    def _lighting(self, rng):
        h, w, tx = self.h, self.w, self.texel
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        light = np.full((h, w), rng.uniform(0.55, 0.9), np.float32)
        for _ in range(rng.integers(1, 5)):
            cx, cy = rng.uniform(0, w), rng.uniform(0, h)
            rad = rng.uniform(1.0, 3.5) / tx
            light += rng.uniform(0.1, 0.5) * np.exp(-((xx - cx) ** 2 + (yy - cy) ** 2) / (2 * rad * rad))
        light *= 1 + 0.1 * value_noise(rng, (h, w), cell=max(2.0, 1.0 / tx), octaves=2)
        return light / max(float(np.percentile(light, 90)), 1e-3)

    # ---- 采样 ----
    def sample(self, X, Y, level: int):
        """双线性采样第 level 层；返回颜色 [N,3] float32 和是否在栅格内。"""
        mip = self.mips[level]
        sc = self.texel * (1 << level)
        half = 0.5 * (1 - 1.0 / (1 << level))  # 第 level 层像素中心相对第 0 层的偏移
        u = (X - self.origin[0]) / sc - half
        v = (Y - self.origin[1]) / sc - half
        hh, ww = mip.shape[:2]
        inside = (u >= 0) & (u < ww - 1) & (v >= 0) & (v < hh - 1)
        u = np.clip(u, 0, ww - 1.001)
        v = np.clip(v, 0, hh - 1.001)
        u0, v0 = u.astype(np.int64), v.astype(np.int64)
        fu, fv = (u - u0).astype(np.float32)[:, None], (v - v0).astype(np.float32)[:, None]
        flat = mip.reshape(-1, 3)
        i00 = v0 * ww + u0
        c = (flat[i00] * (1 - fu) + flat[i00 + 1] * fu) * (1 - fv) + \
            (flat[i00 + ww] * (1 - fu) + flat[i00 + ww + 1] * fu) * fv
        return c, inside


class Panorama:
    """按方位角和仰角取色的背景（墙、家具），远处地面也往这里雾化。"""

    def __init__(self, rng: np.random.Generator, n_az: int = 720, el_min: float = -0.3, el_max: float = 0.45):
        self.el_min, self.el_max = el_min, el_max
        n_el = 64
        wall = _hsv(rng.uniform(0, 1), rng.uniform(0, 0.25), rng.uniform(0.45, 0.95))
        img = np.empty((n_el, n_az, 3), np.float32)
        img[:] = wall
        el = np.linspace(el_min, el_max, n_el)
        # 墙脚线和地面交界
        img[el < 0.0] *= 0.75
        base = (el > 0.0) & (el < 0.025)
        img[base] = _hsv(rng.uniform(0, 1), 0.1, rng.uniform(0.2, 0.9))
        # 随机「家具」和「窗户」色块
        for _ in range(rng.integers(4, 14)):
            a0 = rng.integers(0, n_az)
            aw = rng.integers(10, 120)
            top = rng.uniform(0.03, 0.4)
            col = _hsv(rng.uniform(0, 1), rng.uniform(0, 0.7), rng.uniform(0.1, 0.9))
            if rng.random() < 0.15:
                col = np.full(3, 250, np.float32)
                rows = (el > rng.uniform(0.1, 0.2)) & (el < top + 0.15)
            else:
                rows = (el >= 0.0) & (el < top)
            cols = np.arange(a0, a0 + aw) % n_az
            img[np.ix_(rows, cols)] = col * rng.uniform(0.85, 1.15, (rows.sum(), len(cols), 1)).astype(np.float32)
        img *= (1 + 0.04 * value_noise(rng, (n_el, n_az), cell=8))[..., None]
        self.img = np.clip(img, 0, 255).astype(np.float32)
        self.n_el, self.n_az = n_el, n_az

    def sample(self, az, el):
        a = (np.mod(az, 2 * np.pi) / (2 * np.pi) * self.n_az).astype(np.int64) % self.n_az
        e = np.clip((el - self.el_min) / (self.el_max - self.el_min) * (self.n_el - 1), 0, self.n_el - 1).astype(np.int64)
        return self.img[e, a]


@dataclass
class Box:
    x: float
    y: float
    yaw: float
    hx: float          # 半长（盒子自身 x 方向）
    hy: float          # 半宽
    hz: float          # 高
    color: np.ndarray  # [3]
    on_lane: bool      # 放在车道里（会挡路）还是车道外（干扰物）
    s: float           # 沿赛道的位置（米）
    band: float = 0.5  # 侧面一条深色胶带的高度比例

    def corners(self) -> np.ndarray:
        c, s = np.cos(self.yaw), np.sin(self.yaw)
        loc = np.array([[self.hx, self.hy], [-self.hx, self.hy], [-self.hx, -self.hy], [self.hx, -self.hy]])
        return loc @ np.array([[c, s], [-s, c]]) + np.array([self.x, self.y])


def random_box(rng: np.random.Generator, track: Track, s: float, on_lane: bool) -> Box:
    i = track.idx(s)
    hw = track.half_width
    hx, hy = rng.uniform(0.04, 0.13), rng.uniform(0.04, 0.13)
    if on_lane:
        lat = rng.uniform(-(hw - 0.1), hw - 0.1)
    else:
        lat = rng.choice([-1, 1]) * rng.uniform(hw + 0.2, hw + 0.7)
    p = track.pts[i] + lat * track.nrm[i]
    col = _hsv(rng.uniform(0, 1), rng.uniform(0.2, 0.9), rng.uniform(0.25, 0.95))
    if rng.random() < 0.35:  # 纸箱色
        col = _hsv(rng.uniform(0.07, 0.11), rng.uniform(0.35, 0.6), rng.uniform(0.5, 0.8))
    return Box(float(p[0]), float(p[1]), float(rng.uniform(0, np.pi)), hx, hy, float(rng.uniform(0.06, 0.3)),
               col, on_lane, float(s), float(rng.uniform(0.3, 0.7)))

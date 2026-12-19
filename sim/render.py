"""地面光线投射渲染器（纯 numpy）。

每个像素的射线在车体系里是固定的，所以与地面的交点（车体系坐标）、mip 层级、雾化系数、
背景方位角都预先算好；每帧只需把交点转到世界系再查贴图。方块障碍物逐像素做射线-包围盒求交。
"""

from __future__ import annotations

import numpy as np

from sim.camera import Camera
from sim.scene import Box, Floor, Panorama


class Renderer:
    def __init__(self, cam: Camera, floor: Floor, pano: Panorama, rng: np.random.Generator):
        self.cam, self.floor, self.pano = cam, floor, pano
        H, W = cam.height, cam.width
        R = cam.rays()                       # [N,3] 车体系
        self.R = R.astype(np.float32)
        o = cam.origin()
        self.o = o
        dz = R[:, 2]
        self.ground = dz < -1e-4
        t = np.where(self.ground, -o[2] / np.where(self.ground, dz, -1), np.inf)
        gx = o[0] + t * R[:, 0]
        gy = t * R[:, 1]
        self.gidx = np.nonzero(self.ground)[0]
        self.gx = gx[self.gidx]
        self.gy = gy[self.gidx]
        dist = np.hypot(gx - o[0], gy)
        # 每个像素在地面上的覆盖范围 → mip 层级
        G = np.stack([np.where(self.ground, gx, np.nan), np.where(self.ground, gy, np.nan)], -1).reshape(H, W, 2)
        du = np.linalg.norm(np.diff(G, axis=1), axis=-1)
        dv = np.linalg.norm(np.diff(G, axis=0), axis=-1)
        du = np.concatenate([du, du[:, -1:]], axis=1)
        dv = np.concatenate([dv, dv[-1:, :]], axis=0)
        fp = np.sqrt(np.nan_to_num(du, nan=1.0) * np.nan_to_num(dv, nan=1.0)).reshape(-1)[self.gidx]
        lvl = np.clip(np.round(np.log2(np.maximum(fp, 1e-6) / floor.texel) - 0.25), 0, len(floor.mips) - 1).astype(int)
        self.levels = [(lv, np.nonzero(lvl == lv)[0]) for lv in range(len(floor.mips)) if (lvl == lv).any()]
        # 雾化（房间远处）与背景
        d0 = rng.uniform(2.5, 4.0)
        d1 = d0 + rng.uniform(2.0, 4.0)
        self.fog = np.clip((dist[self.gidx] - d0) / (d1 - d0), 0, 1).astype(np.float32)[:, None]
        self.az = np.arctan2(R[:, 1], R[:, 0])
        self.el = np.arcsin(np.clip(R[:, 2], -1, 1))
        # 成像参数（整段会话固定）
        yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
        r2 = ((xx - W / 2) ** 2 + (yy - H / 2) ** 2) / ((W / 2) ** 2 + (H / 2) ** 2)
        self.vignette = (1 - rng.uniform(0.1, 0.35) * r2)[..., None]
        self.gain = rng.uniform(0.8, 1.15)
        self.wb = rng.uniform(0.9, 1.1, 3).astype(np.float32)
        self.noise = rng.uniform(1.0, 4.0)
        self.blur = rng.random() < 0.5
        self.light = np.array([rng.uniform(-0.5, 0.5), rng.uniform(-0.5, 0.5), 1.0])
        self.light /= np.linalg.norm(self.light)
        self.shadow_k = rng.uniform(0.25, 0.55)
        self.rng = rng

    def render(self, x: float, y: float, yaw: float, boxes: list[Box], exposure: float = 1.0) -> np.ndarray:
        cam, fl = self.cam, self.floor
        H, W = cam.height, cam.width
        c, s = np.cos(yaw), np.sin(yaw)
        out = np.empty((H * W, 3), np.float32)
        # 背景
        bg = ~self.ground
        out[bg] = self.pano.sample(self.az[bg] + yaw, self.el[bg])
        # 地面
        X = x + c * self.gx - s * self.gy
        Y = y + s * self.gx + c * self.gy
        col = np.empty((len(self.gidx), 3), np.float32)
        inside = np.empty(len(self.gidx), bool)
        for lv, ii in self.levels:
            col[ii], inside[ii] = fl.sample(X[ii], Y[ii], lv)
        # 障碍物阴影
        near = [b for b in boxes if (b.x - x) ** 2 + (b.y - y) ** 2 < 25.0]
        for b in near:
            cb, sb = np.cos(b.yaw), np.sin(b.yaw)
            lx = cb * (X - b.x) + sb * (Y - b.y)
            ly = -sb * (X - b.x) + cb * (Y - b.y)
            d = np.hypot(np.maximum(np.abs(lx) - b.hx, 0), np.maximum(np.abs(ly) - b.hy, 0))
            soft = 0.01 + 0.25 * b.hz
            col *= (1 - self.shadow_k * np.exp(-d / soft))[:, None].astype(np.float32)
        fogc = self.pano.sample(self.az[self.gidx] + yaw, self.el[self.gidx])
        f = np.where(inside[:, None], self.fog, 1.0)
        out[self.gidx] = col * (1 - f) + fogc * f
        # 方块
        if near:
            self._boxes(out, x, y, yaw, near)
        img = out.reshape(H, W, 3)
        img *= self.vignette * (self.gain * exposure) * self.wb
        if self.blur:
            p = np.pad(img, ((1, 1), (1, 1), (0, 0)), mode="edge")
            img = (p[:-2] + 2 * p[1:-1] + p[2:]) / 4
            img = (img[:, :-2] + 2 * img[:, 1:-1] + img[:, 2:]) / 4
        img += self.rng.normal(0, self.noise, img.shape).astype(np.float32)
        return np.clip(img, 0, 255).astype(np.uint8)

    def _screen_rect(self, b: Box, x, y, yaw):
        """盒子 8 个角投影到图像上的外接矩形里的像素下标；角点在相机后方时退回全图。"""
        cam = self.cam
        c, s = np.cos(yaw), np.sin(yaw)
        cw = b.corners()
        rel = cw - np.array([x, y])
        bx = c * rel[:, 0] + s * rel[:, 1]
        by = -s * rel[:, 0] + c * rel[:, 1]
        pts = np.concatenate([np.stack([bx, by, np.zeros(4)], 1), np.stack([bx, by, np.full(4, b.hz)], 1)])
        uv = cam.project(pts)
        if np.isnan(uv).any():
            return None
        u0, v0 = np.floor(uv.min(0)).astype(int) - 1
        u1, v1 = np.ceil(uv.max(0)).astype(int) + 1
        u0, u1 = max(u0, 0), min(u1, cam.width)
        v0, v1 = max(v0, 0), min(v1, cam.height)
        if u0 >= u1 or v0 >= v1:
            return np.zeros(0, np.int64)
        vv, uu = np.mgrid[v0:v1, u0:u1]
        return (vv * cam.width + uu).ravel()

    def _boxes(self, out, x, y, yaw, boxes):
        o = self.o
        c, s = np.cos(yaw), np.sin(yaw)
        ow = np.array([x + c * o[0], y + s * o[0]])
        best = np.full(len(self.R), np.inf, np.float32)
        for b in boxes:
            sel = self._screen_rect(b, x, y, yaw)
            if sel is None:
                sel = np.arange(len(self.R))
            if len(sel) == 0:
                continue
            R = self.R[sel]
            ang = yaw - b.yaw
            ca, sa = np.cos(ang), np.sin(ang)
            dx = ca * R[:, 0] - sa * R[:, 1]
            dy = sa * R[:, 0] + ca * R[:, 1]
            dz = R[:, 2]
            cb, sb = np.cos(b.yaw), np.sin(b.yaw)
            ox = cb * (ow[0] - b.x) + sb * (ow[1] - b.y)
            oy = -sb * (ow[0] - b.x) + cb * (ow[1] - b.y)
            oz = o[2]
            with np.errstate(divide="ignore", invalid="ignore"):
                tx1, tx2 = (-b.hx - ox) / dx, (b.hx - ox) / dx
                ty1, ty2 = (-b.hy - oy) / dy, (b.hy - oy) / dy
                tz1, tz2 = (0.0 - oz) / dz, (b.hz - oz) / dz
            tmin = np.stack([np.minimum(tx1, tx2), np.minimum(ty1, ty2), np.minimum(tz1, tz2)], 1)
            tmax = np.stack([np.maximum(tx1, tx2), np.maximum(ty1, ty2), np.maximum(tz1, tz2)], 1)
            tmin = np.nan_to_num(tmin, nan=-np.inf)
            tmax = np.nan_to_num(tmax, nan=np.inf)
            tn = tmin.max(1)
            tf = tmax.min(1)
            hit = (tn <= tf) & (tn > 0) & (tn < best[sel])
            if not hit.any():
                continue
            jj = np.nonzero(hit)[0]   # sel 内的下标
            ii = sel[jj]              # 全图像素下标
            best[ii] = tn[jj]
            tn, tmin, dx, dy, dz = tn[jj], tmin[jj], dx[jj], dy[jj], dz[jj]
            ax = tmin.argmax(1)
            # 面法向（盒子系）→ 世界系，用于朝向光源的明暗
            nb = np.zeros((len(ii), 3))
            sgn = np.stack([-np.sign(dx), -np.sign(dy), -np.sign(dz)], 1)
            nb[np.arange(len(ii)), ax] = sgn[np.arange(len(ii)), ax]
            nw = np.stack([cb * nb[:, 0] - sb * nb[:, 1], sb * nb[:, 0] + cb * nb[:, 1], nb[:, 2]], 1)
            shade = 0.55 + 0.45 * np.clip(nw @ self.light, 0, 1)
            hz = oz + tn * dz
            band = (ax != 2) & (np.abs(hz - b.band * b.hz) < 0.012)
            colr = np.asarray(b.color, np.float32)[None, :] * shade[:, None].astype(np.float32)
            colr[band] *= 0.45
            out[ii] = colr

"""Camera geometry for the numbered direction arrows.

Car frame (docs/architecture.md): x forward, y left, z up. Bearings are in
degrees, positive to the left, matching the ``turn`` skill's ``angle_deg``.

Camera model: ideal pinhole with square pixels, principal point at the image
centre, mounted ``height_m`` above the floor and tilted down by ``pitch_deg``.
Camera axes: X right, Y down, Z along the optical axis.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

TURN_AROUND_INDEX = 0


@dataclass(frozen=True)
class CameraModel:
    hfov_deg: float
    pitch_deg: float
    height_m: float
    image_w: int
    image_h: int

    @property
    def fx(self) -> float:
        return (self.image_w / 2.0) / math.tan(math.radians(self.hfov_deg) / 2.0)

    @property
    def fy(self) -> float:
        return self.fx

    @property
    def cx(self) -> float:
        return self.image_w / 2.0

    @property
    def cy(self) -> float:
        return self.image_h / 2.0

    @property
    def _pitch(self) -> float:
        return math.radians(self.pitch_deg)

    def project(self, forward: float, left: float, up: float) -> tuple[float, float, float] | None:
        """Project a point given relative to the lens (metres) to ``(x, y, depth)``.

        Returns ``None`` for points behind the camera.
        """
        th = self._pitch
        xc = -left
        yc = -forward * math.sin(th) - up * math.cos(th)
        zc = forward * math.cos(th) - up * math.sin(th)
        if zc <= 1e-6:
            return None
        return (self.cx + self.fx * xc / zc, self.cy + self.fy * yc / zc, zc)

    def project_ground(self, forward: float, left: float) -> tuple[float, float] | None:
        """Pixel of a floor point given relative to the point under the lens."""
        p = self.project(forward, left, -self.height_m)
        return None if p is None else (p[0], p[1])

    def ground_from_pixel(self, x: float, y: float) -> tuple[float, float] | None:
        """Floor point ``(forward, left)`` seen at pixel ``(x, y)``; ``None`` above the horizon."""
        th = self._pitch
        xd = (x - self.cx) / self.fx
        yd = (y - self.cy) / self.fy
        f_d = -yd * math.sin(th) + math.cos(th)
        u_d = -yd * math.cos(th) - math.sin(th)
        l_d = -xd
        if u_d >= -1e-9:
            return None
        t = -self.height_m / u_d
        return (t * f_d, t * l_d)

    def bearing_of_pixel(self, x: float, y: float) -> float | None:
        g = self.ground_from_pixel(x, y)
        if g is None:
            return None
        return math.degrees(math.atan2(g[1], g[0]))

    def horizon_y(self) -> float:
        return self.cy - self.fy * math.tan(self._pitch)

    def max_bearing_deg(self) -> float:
        """Largest |bearing| whose floor ray stays inside the image horizontally.

        A floor ray's image is a segment that approaches its vanishing point on
        the horizon at ``x = cx - fx * tan(b) / cos(pitch)``; keeping that point
        inside the frame keeps the whole visible ray inside.
        """
        return math.degrees(math.atan(math.tan(math.radians(self.hfov_deg) / 2.0) * math.cos(self._pitch)))

    def nearest_ground_m(self) -> float | None:
        """Forward distance of the floor seen at the bottom-centre pixel."""
        g = self.ground_from_pixel(self.cx, self.image_h - 0.5)
        return None if g is None else g[0]


@dataclass(frozen=True)
class Arrow:
    index: int  # 1..N, left to right
    bearing_deg: float  # + = left
    start: tuple[float, float]  # pixel, bottom centre
    end: tuple[float, float]  # pixel of the floor point at tip_distance_m
    tip_distance_m: float
    blocked: bool = False
    free_m: float | None = None  # ToF free distance if this arrow is inside the ToF cone

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "bearing_deg": self.bearing_deg,
            "start": [round(self.start[0], 1), round(self.start[1], 1)],
            "end": [round(self.end[0], 1), round(self.end[1], 1)],
            "tip_distance_m": self.tip_distance_m,
            "blocked": self.blocked,
            "free_m": self.free_m,
        }


def arrow_bearings(count: int, max_bearing_deg: float, margin: float) -> list[float]:
    """Evenly spaced bearings from left (+) to right (-), rounded to 0.1 degree."""
    if not 5 <= count <= 9:
        raise ValueError(f"arrow count must be 5..9, got {count}")
    span = max_bearing_deg * margin
    step = 2.0 * span / (count - 1)
    return [round(span - i * step, 1) + 0.0 for i in range(count)]


def make_arrows(
    cam: CameraModel,
    count: int,
    length_m: float,
    margin: float,
    *,
    tof_mm: float | None = None,
    tof_cone_deg: float = 12.5,
    blocked_m: float = 0.25,
) -> list[Arrow]:
    """Arrows from the bottom centre to the projected floor point of each bearing."""
    bearings = arrow_bearings(count, cam.max_bearing_deg(), margin)
    start = (cam.image_w / 2.0, cam.image_h - 1.0)
    near = cam.nearest_ground_m() or 0.0
    pad = 2.0
    arrows: list[Arrow] = []
    for i, bearing in enumerate(bearings, start=1):
        rad = math.radians(bearing)
        # Tip must be visible: at least a bit beyond the nearest visible floor.
        dist = max(length_m, 1.3 * near / max(math.cos(rad), 0.2))
        end = cam.project_ground(dist * math.cos(rad), dist * math.sin(rad))
        if end is None:  # pathological pitch; fall back to the image centre line
            end = (cam.cx, cam.cy)
        end = (
            min(max(end[0], pad), cam.image_w - 1 - pad),
            min(max(end[1], pad), cam.image_h - 1 - pad),
        )
        free_m = None
        blocked = False
        if tof_mm is not None and abs(bearing) <= tof_cone_deg:
            free_m = round(float(tof_mm) / 1000.0, 3)
            blocked = free_m < blocked_m
        arrows.append(Arrow(i, bearing, start, end, round(dist, 2), blocked, free_m))
    return arrows

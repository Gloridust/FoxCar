"""Draw the numbered direction arrows and the numeric state onto a camera frame.

Layout: a dark banner *above* the frame (so the scene is never covered) with
ASCII status lines, yellow arrows from the bottom centre with numbered discs,
a "0 = turn around" box in the bottom-left corner and floor distance ticks on
the left. No red is used, so red objects in the scene stay unambiguous.
"""

from __future__ import annotations

import io
import math
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageFont

from .config import ArrowConfig, CameraConfig
from .geometry import Arrow, CameraModel, make_arrows

ARROW_COLOR = (255, 214, 0)
BLOCKED_COLOR = (150, 150, 150)
OUTLINE = (0, 0, 0)
WHITE = (255, 255, 255)
BANNER_BG = (18, 18, 18)
TICK_DISTANCES_M = (0.5, 1.0, 2.0, 3.0)


@dataclass
class AnnotatedFrame:
    jpeg: bytes
    arrows: list[Arrow]
    scene_w: int
    scene_h: int
    banner_h: int


def _font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    try:
        return ImageFont.load_default(size=size)
    except (TypeError, OSError):  # Pillow without FreeType
        return ImageFont.load_default()


def _text_outlined(draw: ImageDraw.ImageDraw, xy: tuple[float, float], text: str, font, anchor: str = "la") -> None:
    draw.text(xy, text, fill=WHITE, font=font, anchor=anchor, stroke_width=2, stroke_fill=OUTLINE)


def _arrow(draw: ImageDraw.ImageDraw, a: Arrow, dy: float, width: int, head: float, color: tuple) -> None:
    x0, y0 = a.start[0], a.start[1] + dy
    x1, y1 = a.end[0], a.end[1] + dy
    draw.line([(x0, y0), (x1, y1)], fill=OUTLINE, width=width + 4)
    draw.line([(x0, y0), (x1, y1)], fill=color, width=width)
    ang = math.atan2(y1 - y0, x1 - x0)
    wings = []
    for side in (-1, 1):
        wa = ang + math.pi + side * math.radians(28)
        wings.append((x1 + head * math.cos(wa), y1 + head * math.sin(wa)))
    tri = [(x1, y1), wings[0], wings[1]]
    draw.polygon(tri, fill=color, outline=OUTLINE)


def annotate_frame(
    jpeg: bytes,
    camera: CameraConfig,
    arrow_cfg: ArrowConfig,
    banner: list[str],
    *,
    tof_mm: float | None = None,
    out_width: int = 640,
    quality: int = 85,
) -> AnnotatedFrame:
    src = Image.open(io.BytesIO(jpeg)).convert("RGB")
    scale = out_width / src.width
    scene_h = max(1, round(src.height * scale))
    scene = src.resize((out_width, scene_h), Image.Resampling.BICUBIC) if scale != 1 else src
    cam = CameraModel(camera.hfov_deg, camera.pitch_deg, camera.height_m, out_width, scene_h)
    arrows = make_arrows(
        cam,
        arrow_cfg.count,
        arrow_cfg.length_m,
        arrow_cfg.fov_margin,
        tof_mm=tof_mm,
        tof_cone_deg=arrow_cfg.tof_cone_deg,
        blocked_m=arrow_cfg.blocked_m,
    )

    fs = max(11, out_width // 40)
    font = _font(fs)
    small = _font(max(9, fs - 3))
    line_h = fs + 6
    banner_h = 6 + line_h * len(banner)
    canvas = Image.new("RGB", (out_width, scene_h + banner_h), BANNER_BG)
    canvas.paste(scene, (0, banner_h))
    draw = ImageDraw.Draw(canvas)
    for i, line in enumerate(banner):
        draw.text((6, 4 + i * line_h), line, fill=WHITE, font=font)

    # floor distance ticks along the left edge
    tick_w = max(10, out_width // 24)
    last_y = None
    for d in TICK_DISTANCES_M:
        p = cam.project_ground(d, 0.0)
        if p is None or not (fs < p[1] < scene_h - 2):
            continue
        if last_y is not None and last_y - p[1] < fs + 2:
            continue  # too close to the previous tick to label legibly
        last_y = p[1]
        y = p[1] + banner_h
        draw.line([(0, y), (tick_w, y)], fill=OUTLINE, width=4)
        draw.line([(0, y), (tick_w, y)], fill=WHITE, width=2)
        _text_outlined(draw, (tick_w + 3, y), f"{d:g}m", small, anchor="lm")

    width = max(2, out_width // 160)
    head = max(8.0, out_width / 45)
    radius = max(8, round(fs * 0.85))
    for a in arrows:
        _arrow(draw, a, banner_h, width, head, BLOCKED_COLOR if a.blocked else ARROW_COLOR)
    for a in arrows:  # discs on top of every shaft
        cx = min(max(a.end[0], radius + 1), out_width - radius - 2)
        cy = min(max(a.end[1] + banner_h, banner_h + radius + 1), banner_h + scene_h - radius - 2)
        fill = BLOCKED_COLOR if a.blocked else WHITE
        draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], fill=fill, outline=OUTLINE, width=2)
        draw.text((cx, cy), str(a.index), fill=OUTLINE, font=font, anchor="mm")
        if a.blocked:
            r = radius * 0.7
            draw.line([(cx - r, cy - r), (cx + r, cy + r)], fill=OUTLINE, width=2)
            draw.line([(cx - r, cy + r), (cx + r, cy - r)], fill=OUTLINE, width=2)

    label = "0 = turn around"
    box = draw.textbbox((0, 0), label, font=small)
    bw, bh = box[2] - box[0] + 10, box[3] - box[1] + 8
    bx, by = 4, banner_h + scene_h - bh - 4
    draw.rectangle([bx, by, bx + bw, by + bh], fill=BANNER_BG, outline=WHITE)
    draw.text((bx + 5, by + bh / 2), label, fill=WHITE, font=small, anchor="lm")

    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=quality)
    return AnnotatedFrame(buf.getvalue(), arrows, out_width, scene_h, banner_h)

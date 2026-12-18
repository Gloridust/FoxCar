import io

from PIL import Image

from foxcar_agent.annotate import annotate_frame
from foxcar_agent.config import ArrowConfig, CameraConfig
from foxcar_agent.mock.fake_car import FakeCarSim
from foxcar_agent.prompts import arrows_text, banner_lines, observation_text


def grey_jpeg(w: int = 320, h: int = 192) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (128, 128, 128)).save(buf, format="JPEG")
    return buf.getvalue()


def test_annotated_frame_layout_on_recording_resolution() -> None:
    banner = ["obs 3  step 4/20", "v=0.00m/s  tof=0.45m", "last: head_to #4 succeeded"]
    frame = annotate_frame(grey_jpeg(), CameraConfig(), ArrowConfig(count=7), banner, tof_mm=450, out_width=640)
    img = Image.open(io.BytesIO(frame.jpeg))
    assert img.size == (640, frame.banner_h + 384) and frame.scene_h == 384
    assert frame.banner_h >= 3 * 16
    assert [a.index for a in frame.arrows] == list(range(1, 8))
    # The overlay never uses red, so a red object in the scene stays unambiguous.
    raw = img.convert("RGB").tobytes()
    reds = [p for p in zip(raw[0::3], raw[1::3], raw[2::3]) if p[0] > 150 and p[1] < 90 and p[2] < 90]
    assert reds == []
    # banner area is dark, scene area keeps the frame
    assert sum(img.getpixel((630, 5))) < 100


def test_blocked_arrows_follow_tof() -> None:
    frame = annotate_frame(grey_jpeg(), CameraConfig(), ArrowConfig(count=5), ["x"], tof_mm=120)
    blocked = [a.index for a in frame.arrows if a.blocked]
    assert blocked == [3]  # only the straight-ahead arrow is inside the 12.5 degree ToF cone
    assert "3=+0°（正前，受阻）" in arrows_text(frame.arrows)


def test_snapshot_size_is_preserved_in_aspect() -> None:
    frame = annotate_frame(grey_jpeg(1280, 720), CameraConfig(), ArrowConfig(), ["x"], out_width=640)
    assert (frame.scene_w, frame.scene_h) == (640, 360)


def test_prompt_text_handles_missing_telemetry() -> None:
    frame = annotate_frame(grey_jpeg(), CameraConfig(), ArrowConfig(), ["x"])
    text = observation_text(
        obs_no=0, next_step=1, max_steps=20, elapsed_s=0.0, timeout_s=300.0, distance_m=0.0,
        max_distance_m=8.0, telemetry={}, arrows=frame.arrows, detail="low", last_action=None,
    )
    assert "电池 未知" in text and "前方测距 未知" in text and "0=原地掉头" in text
    lines = banner_lines(obs_no=0, next_step=1, max_steps=20, elapsed_s=0, distance_m=0, max_distance_m=8,
                         telemetry={"battery_v": 11.83, "tof_mm": 455}, last_short="turn 失败")
    assert lines[1].startswith("v=unknown  bat=11.8V  tof=0.46m")
    assert all(line.isascii() for line in lines)


def test_fake_car_renders_the_target_where_geometry_says() -> None:
    sim = FakeCarSim()
    bearing, _ = sim.target_bearing_distance("red_cup")
    img = Image.open(io.BytesIO(sim.render_jpeg())).convert("RGB")
    red = [(x, y) for x in range(img.width) for y in range(img.height)
           if (lambda p: p[0] > 150 and p[1] < 80 and p[2] < 80)(img.getpixel((x, y)))]
    assert red, "the red cup should be visible from the start pose"
    from foxcar_agent.geometry import CameraModel
    c = sim.camera
    cam = CameraModel(c.hfov_deg, c.pitch_deg, c.height_m, img.width, img.height)
    xs = [x for x, _ in red]
    centre_x = (min(xs) + max(xs)) / 2
    bottom_y = max(y for _, y in red)  # where the cup stands on the floor
    # the cup's base pixel maps back to its bearing within a couple of degrees
    seen = cam.bearing_of_pixel(centre_x, bottom_y)
    assert seen is not None and abs(seen - bearing) < 3.0

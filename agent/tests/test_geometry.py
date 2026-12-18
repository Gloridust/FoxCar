import math

import pytest

from foxcar_agent.geometry import CameraModel, arrow_bearings, make_arrows

CAMERAS = [
    CameraModel(70.0, 10.0, 0.10, 640, 384),
    CameraModel(90.0, 20.0, 0.15, 320, 192),
    CameraModel(60.0, 0.0, 0.08, 640, 480),
    CameraModel(120.0, 30.0, 0.20, 1024, 576),
]


@pytest.mark.parametrize("cam", CAMERAS)
def test_straight_ahead_projects_to_centre_column(cam: CameraModel) -> None:
    for d in (0.5, 1.0, 3.0):
        x, y = cam.project_ground(d, 0.0)
        assert x == pytest.approx(cam.cx)
        assert cam.horizon_y() < y  # floor is below the horizon


@pytest.mark.parametrize("cam", CAMERAS)
def test_left_is_left_in_the_image(cam: CameraModel) -> None:
    x_left, _ = cam.project_ground(1.0, 0.3)
    x_right, _ = cam.project_ground(1.0, -0.3)
    assert x_left < cam.cx < x_right


@pytest.mark.parametrize("cam", CAMERAS)
def test_pixel_ground_round_trip(cam: CameraModel) -> None:
    for f, l in [(0.6, 0.0), (1.0, 0.4), (2.5, -0.7), (0.9, -0.2)]:
        px = cam.project_ground(f, l)
        assert px is not None
        g = cam.ground_from_pixel(*px)
        assert g == pytest.approx((f, l), abs=1e-9)
        assert cam.bearing_of_pixel(*px) == pytest.approx(math.degrees(math.atan2(l, f)))


@pytest.mark.parametrize("cam", CAMERAS)
def test_above_horizon_has_no_floor_point(cam: CameraModel) -> None:
    assert cam.ground_from_pixel(cam.cx, cam.horizon_y() - 5) is None


@pytest.mark.parametrize("cam", CAMERAS)
def test_far_points_approach_horizon_and_vanishing_point(cam: CameraModel) -> None:
    b = math.radians(15.0)
    x, y = cam.project_ground(1e5 * math.cos(b), 1e5 * math.sin(b))
    assert y == pytest.approx(cam.horizon_y(), abs=0.05)
    vanishing_x = cam.cx - cam.fx * math.tan(b) / math.cos(math.radians(cam.pitch_deg))
    assert x == pytest.approx(vanishing_x, abs=0.05)


@pytest.mark.parametrize("cam", CAMERAS)
def test_max_bearing_keeps_vanishing_point_inside(cam: CameraModel) -> None:
    b = math.radians(cam.max_bearing_deg())
    vx = cam.cx - cam.fx * math.tan(b) / math.cos(math.radians(cam.pitch_deg))
    assert vx == pytest.approx(0.0, abs=1e-6)
    assert cam.max_bearing_deg() <= cam.hfov_deg / 2


@pytest.mark.parametrize("count", [5, 6, 7, 8, 9])
def test_bearings_symmetric_and_left_to_right(count: int) -> None:
    bearings = arrow_bearings(count, 30.0, 0.85)
    assert len(bearings) == count
    assert bearings == sorted(bearings, reverse=True)  # arrow 1 is leftmost (largest + bearing)
    assert bearings[0] == pytest.approx(25.5)
    assert bearings[-1] == pytest.approx(-25.5)
    for a, b in zip(bearings, reversed(bearings)):
        assert a == pytest.approx(-b)
    if count % 2:
        assert bearings[count // 2] == 0.0
        assert str(bearings[count // 2]) == "0.0"  # never "-0.0"


@pytest.mark.parametrize("count", [3, 4, 10])
def test_arrow_count_outside_5_to_9_rejected(count: int) -> None:
    with pytest.raises(ValueError):
        arrow_bearings(count, 30.0, 0.85)


@pytest.mark.parametrize("cam", CAMERAS)
@pytest.mark.parametrize("count", [5, 7, 9])
def test_arrows_inside_image_and_ordered(cam: CameraModel, count: int) -> None:
    arrows = make_arrows(cam, count, 1.0, 0.85)
    assert [a.index for a in arrows] == list(range(1, count + 1))
    xs = [a.end[0] for a in arrows]
    assert xs == sorted(xs)  # numbered left to right
    for a in arrows:
        assert a.start == (cam.image_w / 2, cam.image_h - 1)
        assert 0 <= a.end[0] < cam.image_w and 0 <= a.end[1] < cam.image_h
        assert a.end[1] < a.start[1]  # tips point up into the scene
        assert not a.blocked and a.free_m is None
        # the tip is where that bearing really is on the floor
        if 2.0 < a.end[0] < cam.image_w - 3:
            assert cam.bearing_of_pixel(*a.end) == pytest.approx(a.bearing_deg, abs=0.05)


def test_short_arrows_pushed_beyond_the_nearest_visible_floor() -> None:
    cam = CameraModel(70.0, 5.0, 0.20, 640, 384)
    near = cam.nearest_ground_m()
    assert near is not None and near > 0.3
    arrows = make_arrows(cam, 7, 0.3, 0.85)
    for a in arrows:
        assert a.tip_distance_m >= near
        assert a.end[1] < cam.image_h - 2


def test_tof_marks_only_arrows_in_the_cone() -> None:
    cam = CameraModel(70.0, 10.0, 0.10, 640, 384)
    arrows = make_arrows(cam, 7, 1.0, 0.85, tof_mm=180, tof_cone_deg=12.5, blocked_m=0.25)
    in_cone = [a for a in arrows if abs(a.bearing_deg) <= 12.5]
    assert {a.index for a in in_cone} == {3, 4, 5}
    assert all(a.blocked and a.free_m == pytest.approx(0.18) for a in in_cone)
    assert not any(a.blocked or a.free_m is not None for a in arrows if a not in in_cone)

    clear = make_arrows(cam, 7, 1.0, 0.85, tof_mm=1200, tof_cone_deg=12.5, blocked_m=0.25)
    assert not any(a.blocked for a in clear)
    assert clear[3].free_m == pytest.approx(1.2)

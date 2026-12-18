#!/usr/bin/env python3
"""FoxCar 3D-print checks.

1. Every print STL is a single watertight, consistently wound body, sits flat on
   z = 0 and fits a 180 x 180 x 180 mm bed.
2. Assembly interference: every printed part (assembly pose) against every other
   part and every mock component (kit, battery, boards, plugs, camera, screws ...).
   Overlap volume above --tol mm^3 fails. Clearances under --tight mm are listed.
3. Camera view: the front (and rear) view frustum must not touch anything except
   its own camera. Also reports how far (in degrees) the nearest vertex sits outside
   the frustum.

Needs numpy, trimesh, manifold3d. Exit code 1 if any check fails.
"""
import argparse
import itertools
import math
import pathlib
import sys

import numpy as np
import trimesh
import manifold3d as m3d

BED = (180.0, 180.0, 180.0)
PLA_DENSITY = 1.24  # g/cm^3, solid; printed parts weigh roughly 40-60 % of this

PRINTED = ["base_deck", "top_deck", "camera_mount", "camera_mount_rear", "caster_adapter",
           "caster_skid", "front_skid", "tof_mount", "switch_plate"]
# pairs that are allowed to overlap (alternatives, or a mock and its own swept path)
EXCLUDE = {frozenset(p) for p in [
    ("battery", "battery_sweep"),
    ("caster_adapter", "caster_skid"),   # alternatives, never installed together
    ("caster_skid", "caster"),
    ("battery_sweep", "fov_front"),      # the removal path is not a solid; it only
    ("battery_sweep", "fov_rear"),       # passes through the view while swapping packs
]}
# pairs that must actually touch (designed contact); reported if they do NOT
MUST_TOUCH = [("base_deck", "kit"), ("base_deck", "battery"), ("base_deck", "top_deck"),
              ("top_deck", "boards"), ("camera_mount", "camera_front"), ("top_deck", "camera_mount"),
              ("caster_adapter", "caster"), ("base_deck", "caster_adapter"), ("base_deck", "front_skid"),
              ("base_deck", "tof_mount"), ("top_deck", "switch_plate")]


def load_trimesh(path):
    return trimesh.load(str(path), force="mesh", process=True)


def to_manifold(tm, name):
    mesh = m3d.Mesh(vert_properties=np.asarray(tm.vertices, dtype=np.float32),
                    tri_verts=np.asarray(tm.faces, dtype=np.uint32))
    man = m3d.Manifold(mesh)
    if man.status() != m3d.Error.NoError:
        raise RuntimeError(f"{name}: manifold3d rejected mesh ({man.status()})")
    return man


def check_print_stls(stl_dir, failures):
    print("\n== Print STLs (print orientation) ==")
    hdr = f"{'part':<16}{'X':>8}{'Y':>8}{'Z':>8}{'vol cm3':>9}{'~g PLA':>8}{'bed cm2':>8}{'tris':>8}  status"
    print(hdr)
    print("-" * len(hdr))
    for path in sorted(stl_dir.glob("*.stl")):
        tm = load_trimesh(path)
        ext = tm.bounds[1] - tm.bounds[0]
        bodies = len(tm.split(only_watertight=False))
        # area of downward faces lying on z = 0 (first layer contact)
        down = (tm.face_normals[:, 2] < -0.99) & (np.abs(tm.triangles_center[:, 2] - tm.bounds[0][2]) < 1e-3)
        bed_area = tm.area_faces[down].sum() / 100.0
        problems = []
        if not tm.is_watertight:
            problems.append("not watertight")
        if not tm.is_winding_consistent:
            problems.append("winding")
        if bodies != 1:
            problems.append(f"{bodies} bodies")
        if tm.volume <= 0:
            problems.append("negative volume")
        if ext[0] > BED[0] or ext[1] > BED[1] or ext[2] > BED[2]:
            problems.append("exceeds 180 bed")
        if abs(tm.bounds[0][2]) > 1e-3:
            problems.append(f"min z {tm.bounds[0][2]:.3f} != 0")
        if bed_area < 1.0:
            problems.append("no flat face on bed")
        try:
            to_manifold(tm, path.stem)
        except RuntimeError as exc:
            problems.append(str(exc))
        status = "OK" if not problems else "FAIL: " + ", ".join(problems)
        if problems:
            failures.append(f"{path.stem}: {status}")
        vol = tm.volume / 1000.0
        print(f"{path.stem:<16}{ext[0]:8.1f}{ext[1]:8.1f}{ext[2]:8.1f}{vol:9.1f}{vol * PLA_DENSITY * 0.5:8.0f}"
              f"{bed_area:8.1f}{len(tm.faces):8d}  {status}")


def frustum_from_mesh(tm):
    """Rebuild apex, axis and half-angle tangents from the 5-vertex pyramid mesh."""
    v = np.unique(np.round(tm.vertices, 4), axis=0)
    if len(v) != 5:
        raise RuntimeError(f"frustum mesh should have 5 vertices, has {len(v)}")
    # the apex is the vertex whose four companions (the far face) are coplanar
    def planarity(i):
        others = np.delete(v, i, axis=0)
        return np.linalg.svd(others - others.mean(axis=0), compute_uv=False)[-1]
    i_apex = min(range(5), key=planarity)
    apex = v[i_apex]
    corners = np.delete(v, i_apex, axis=0)
    centre = corners.mean(axis=0)
    axis = (centre - apex) / np.linalg.norm(centre - apex)
    L = np.dot(centre - apex, axis)
    rel = corners - centre
    right = np.cross(axis, [0, 0, 1.0])
    right /= np.linalg.norm(right)
    up = np.cross(right, axis)
    th = np.max(np.abs(rel @ right)) / L
    tv = np.max(np.abs(rel @ up)) / L
    return apex, axis, right, up, th, tv


def fov_margin(frustum, tm):
    """Smallest angular distance (deg) of any vertex outside the frustum; negative = inside."""
    apex, axis, right, up, th, tv = frustum
    d = tm.vertices - apex
    depth = d @ axis
    h = d @ right
    v = d @ up
    with np.errstate(divide="ignore", invalid="ignore"):
        ah = np.degrees(np.arctan2(np.abs(h), depth))
        av = np.degrees(np.arctan2(np.abs(v), depth))
    mh = ah - math.degrees(math.atan(th))
    mv = av - math.degrees(math.atan(tv))
    margin = np.maximum(mh, mv)
    margin[depth <= 0] = 90.0
    i = int(np.argmin(margin))
    return float(margin[i]), tm.vertices[i]


def interference(asm_dir, mock_dir, tol, tight, failures):
    objs = {}
    for path in sorted(asm_dir.glob("*.stl")):
        objs[path.stem] = load_trimesh(path)
    for path in sorted(mock_dir.glob("*.stl")):
        objs[path.stem] = load_trimesh(path)
    mans = {k: to_manifold(v, k) for k, v in objs.items()}
    names = sorted(mans)
    printed = [n for n in names if n in PRINTED]
    print(f"\n== Interference: {len(printed)} printed parts, {len(names) - len(printed)} mocks ==")
    bad, close, touch = [], [], {}
    for a, b in itertools.combinations(names, 2):
        if frozenset((a, b)) in EXCLUDE:
            continue
        if a not in PRINTED and b not in PRINTED and not (a.startswith("fov") or b.startswith("fov")
                                                          or "screws" in (a, b) or "plugs" in (a, b)
                                                          or "battery_sweep" in (a, b)):
            continue  # mock vs mock only for frustums, screws, plugs and the battery path
        if a.startswith("fov") and b.startswith("fov"):
            continue
        if {a, b} in ({"fov_front", "camera_front"}, {"fov_rear", "camera_rear"}):
            continue
        ba, bb = objs[a].bounds, objs[b].bounds
        if np.any(ba[0] > bb[1] + tight) or np.any(bb[0] > ba[1] + tight):
            continue
        vol = (mans[a] ^ mans[b]).volume()
        if vol > tol:
            bad.append((a, b, vol))
            continue
        gap = mans[a].min_gap(mans[b], tight)
        touch[frozenset((a, b))] = gap
        if gap < tight:
            close.append((a, b, vol, gap))
    for a, b, vol in bad:
        failures.append(f"overlap {a} x {b}: {vol:.2f} mm3")
        print(f"  FAIL overlap {a:<18} x {b:<18} {vol:10.2f} mm3")
    if not bad:
        print(f"  no overlaps above {tol} mm3")
    print(f"  clearances under {tight} mm (0.00 = designed contact):")
    for a, b, vol, gap in sorted(close, key=lambda t: t[3]):
        print(f"    {a:<18} x {b:<18} gap {gap:5.2f} mm   overlap {vol:7.3f} mm3")
    for a, b in MUST_TOUCH:
        if a in mans and b in mans:
            g = touch.get(frozenset((a, b)))
            if g is None or g > 0.05:
                failures.append(f"{a} should rest on {b} but gap is {g}")
                print(f"  FAIL {a} should touch {b} (gap {g})")
    return objs


def fov_report(objs, failures):
    print("\n== Camera view frustums ==")
    for cam, own in (("fov_front", ("camera_front", "camera_mount")), ("fov_rear", ("camera_rear", "camera_mount_rear"))):
        if cam not in objs:
            continue
        fr = frustum_from_mesh(objs[cam])
        apex, axis = fr[0], fr[1]
        tilt = math.degrees(math.asin(-axis[2]))
        print(f"  {cam}: apex x={apex[0]:.1f} y={apex[1]:.1f} z={apex[2]:.1f} "
              f"(lens front {apex[2] - objs['kit'].bounds[0][2]:.1f} mm above ground), axis tilt {tilt:.1f} deg down, "
              f"half-FOV h {math.degrees(math.atan(fr[4])):.1f} v {math.degrees(math.atan(fr[5])):.1f} deg")
        rows = []
        for name, tm in objs.items():
            if name in own or name.startswith("fov") or name == "battery_sweep" or name == "plugs":
                continue
            m, p = fov_margin(fr, tm)
            rows.append((m, name, p))
        rows.sort()
        for m, name, p in rows[:5]:
            print(f"    nearest vertex of {name:<18} {m:6.1f} deg outside  at ({p[0]:.0f}, {p[1]:.0f}, {p[2]:.0f})")
        if rows and rows[0][0] <= 0:
            failures.append(f"{cam}: {rows[0][1]} is inside the camera view")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stl", type=pathlib.Path, help="print-pose STL directory")
    ap.add_argument("--asm", type=pathlib.Path, required=True, help="assembly-pose part STLs")
    ap.add_argument("--mock", type=pathlib.Path, required=True, help="mock component STLs")
    ap.add_argument("--tol", type=float, default=0.5, help="overlap volume tolerance, mm^3")
    ap.add_argument("--tight", type=float, default=1.0, help="report clearances under this, mm")
    args = ap.parse_args()
    failures = []
    if args.stl:
        check_print_stls(args.stl, failures)
    objs = interference(args.asm, args.mock, args.tol, args.tight, failures)
    fov_report(objs, failures)
    print("\n== Result ==")
    if failures:
        for f in failures:
            print("  FAIL", f)
        sys.exit(1)
    print("  all checks passed")


if __name__ == "__main__":
    main()

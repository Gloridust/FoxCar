// ============================================================================
// Preview driver used by build.sh: renders previews from already exported STLs
// (fast and free of OpenCSG artefacts on the hole grid).
//   -D 'asm_dir="…/asm"'   full assembly from assembly-pose part STLs + mocks
//   -D 'stl_file="…/x.stl"' one part
// ============================================================================
include <params.scad>
include <parts.scad>
include <mocks.scad>

asm_dir  = "";
stl_file = "";
show_fov = true;

c_deck  = [1.00, 0.55, 0.15];
c_small = [0.98, 0.70, 0.30];

if (stl_file != "") color(c_deck) import(stl_file);

if (asm_dir != "") {
    for (p = ["base_deck", "top_deck"]) color(c_deck) import(str(asm_dir, "/", p, ".stl"));
    for (p = ["camera_mount", "camera_mount_rear", "caster_adapter", "front_skid", "tof_mount", "switch_plate"])
        color(c_small) import(str(asm_dir, "/", p, ".stl"));
    mock_kit();
    color([0.25, 0.35, 0.85]) mock_battery();
    mock_boards();
    mock_camera_front();
    mock_camera_rear();
    color("silver") mock_caster();
    mock_electronics();
    if (show_fov) color([1.0, 0.85, 0.1, 0.22]) intersection() {
        mock_fov_front();
        translate([-200, -300, ground_z]) cube([450, 600, 300]);
    }
    color([0.55, 0.55, 0.55, 0.35]) translate([-220, -150, ground_z - 1]) cube([500, 300, 1]);
}

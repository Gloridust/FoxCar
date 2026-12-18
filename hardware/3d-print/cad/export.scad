// ============================================================================
// Export driver. Pick one part or mock from the command line, e.g.
//   openscad -D 'part="base_deck"' -o ../stl/base_deck.stl export.scad          (print pose)
//   openscad -D 'part="base_deck"' -D 'pose="assembly"' -o asm.stl export.scad  (car frame)
//   openscad -D 'mock="kit"' -o kit.stl export.scad
// build.sh drives this file; see ../README.md.
// ============================================================================
include <params.scad>
include <parts.scad>
include <mocks.scad>

part = "";
pose = "print";   // "print" | "assembly"
mock = "";
src  = "";        // optional: STL of the part already rendered in assembly pose (fast print export)

if (part != "") {
    if (pose == "assembly") part_asm(part);
    else if (src != "") print_pose(part) asm_to_local(part) import(src);
    else print_pose(part) part_local(part);
}
if (mock != "") mock_asm(mock);

// Inverse of the assembly placement, so a part rendered once in assembly pose can be
// re-oriented for printing without a second CGAL render.
module asm_to_local(name) {
    if (name == "base_deck" || name == "top_deck" || name == "fit_test") {
        if (name == "fit_test") translate([0, 0, -200]) children(); else children();
    }
    else if (name == "camera_mount")
        translate(-[cam_socket_xy[0][0], cam_socket_xy[0][1], td_top]) children();
    else if (name == "camera_mount_rear")
        rotate([0, 0, -180]) translate(-[cam_socket_xy[1][0], cam_socket_xy[1][1], td_top]) children();
    else if (name == "caster_adapter" || name == "caster_skid") translate([-caster_x, 0, 0]) children();
    else if (name == "front_skid") translate([-tab_hole_x, 0, 0]) children();
    else if (name == "tof_mount") translate([-tab_hole_x, 0, -bd_top]) children();
    else if (name == "switch_plate")
        rotate([0, 0, 90]) translate(-[sw_pos_x, -td_w / 2, td_top]) children();
    else assert(false, str("unknown part ", name));
}

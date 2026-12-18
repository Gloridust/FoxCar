// ============================================================================
// Mock (non-printed) components for the assembly and the fit checks.
// Include params.scad and parts.scad before this file. All in the car frame.
// Dimensions are approximate except where noted; they exist to catch collisions.
// ============================================================================

// ---------------------------------------------------------------------------
// Kit: metal plate, gear motors, L brackets, wheels
// ---------------------------------------------------------------------------
module mock_kit_plate() {
    translate([0, 0, -kit_plate_t]) linear_extrude(kit_plate_t) difference() {
        rrect([kit_plate_x, kit_plate_y], kit_plate_r);
        for (p = kit_hole_pts) translate(p) circle(d = kit_hole_d);
        rrect([9.6, 22.8], 4.7);                                   // central cable oblong
        for (s = [-1, 1]) translate([s * 26.8, 0]) rrect([4, 22.8], 1.9); // edge slots
    }
}

module mock_motor_one() {        // +y side; mirrored for -y
    gear_face_y = wheel_track / 2 - wheel_w / 2 - 6;              // gearbox output face
    translate([0, 0, axle_z]) rotate([-90, 0, 0]) {
        translate([0, 0, motor_end_y + 4]) cylinder(d = 24.4, h = gear_face_y - motor_end_y - 4 - 21);  // motor + encoder
        translate([0, 0, gear_face_y - 21]) cylinder(d = motor_d, h = 21);                              // gearbox
        translate([0, 0, gear_face_y]) cylinder(d = 4, h = wheel_track / 2 - gear_face_y);             // shaft
        translate([-7.25, -3, motor_end_y]) cube([14.5, 6, 4 + eps]);                                   // PH2.0 6P socket
    }
}

module mock_bracket_one() {      // +y side L bracket under the plate
    gear_face_y = wheel_track / 2 - wheel_w / 2 - 6;
    translate([-17, gear_face_y - 30, -kit_plate_t - 2.5]) cube([34, 32.5, 2.5]);                // foot
    translate([-17, gear_face_y, axle_z - 15]) cube([34, 2.5, -kit_plate_t - 2.5 - (axle_z - 15) + eps]); // leg
}

module mock_wheel_one() {
    translate([0, wheel_track / 2, axle_z]) rotate([90, 0, 0]) cylinder(d = wheel_d, h = wheel_w, center = true);
}

module mock_kit() {
    assert(axle_z + motor_d / 2 < -kit_plate_t - 1,
           "plate_top_height too small: the gear motors would poke through the kit plate");
    color("silver") mock_kit_plate();
    for (m = [0, 1]) mirror([0, m, 0]) {
        color("lightgray") mock_motor_one();
        color("dimgray") mock_bracket_one();
        color([0.15, 0.15, 0.15]) mock_wheel_one();
    }
}

// ---------------------------------------------------------------------------
// Battery and its removal path (slides out backwards)
// ---------------------------------------------------------------------------
module mock_battery() {
    translate([batt_cx - batt_size[0] / 2, -batt_size[1] / 2, bd_top]) cube(batt_size);
}

module mock_battery_sweep() {
    x1 = batt_cx + batt_size[0] / 2;
    translate([-400, -batt_size[1] / 2, bd_top]) cube([x1 + 400, batt_size[1], batt_size[2]]);
}

// ---------------------------------------------------------------------------
// Luckfox Pico Ultra W (local: board centre, PCB bottom at z = 0, USB-C edge at +y).
// Layout from the Luckfox pin diagram: USB-C mid +y edge; RJ45 and vertical USB-A on
// the -y edge (RJ45 towards -x); 2x13 headers along both x edges.
// ---------------------------------------------------------------------------
pico_rj45 = [[-19.5, -2.5], 21, 13.5, 3.5];  // x range, depth, height, overhang past -y edge
pico_usba = [[-1.5, 5.5], 17, 15, 3.0];

module mock_board() {
    color("forestgreen") linear_extrude(board_pcb_t) difference() {
        rrect([board_size, board_size], board_r);
        for (p = board_hole_pts([0, 0])) translate(p) circle(d = 2.2);
    }
    color("silver") translate([-4.5, board_size / 2 - 7.5 + 0.5, board_pcb_t]) cube([9, 7.5, 3.3]);  // USB-C
    color("silver") translate([pico_rj45[0][0], -board_size / 2 - pico_rj45[3], board_pcb_t])
        cube([pico_rj45[0][1] - pico_rj45[0][0], pico_rj45[1], pico_rj45[2]]);                      // RJ45
    color("silver") translate([pico_usba[0][0], -board_size / 2 - pico_usba[3], board_pcb_t])
        cube([pico_usba[0][1] - pico_usba[0][0], pico_usba[1], pico_usba[2]]);                      // USB-A
    for (s = [-1, 1]) color("black")
        translate([s * 22.3 - 2.55, -12.8, board_pcb_t]) cube([5.1, 33.6, 8.5]);                    // headers
    color("silver") translate([6, -12, board_pcb_t]) cube([13, 17, 2.6]);                           // Wi-Fi can
}

module mock_plug_keepout() {     // RJ45 plug + boot and USB-C plug, straight out
    translate([pico_rj45[0][0] + 0.5, -board_size / 2 - pico_rj45[3] - 35, board_pcb_t + 1])
        cube([pico_rj45[0][1] - pico_rj45[0][0] - 1, 35, 12]);
    translate([-6.25, board_size / 2 + 0.5, 0]) cube([12.5, 30, 6.5]);  // centred on the receptacle
}

module place_board(c) translate([c[0], c[1], td_top + board_standoff_h]) children();

module mock_boards()    { for (c = board_pos) place_board(c) mock_board(); }
module mock_plugs()     { for (c = board_pos) place_board(c) mock_plug_keepout(); }

// ---------------------------------------------------------------------------
// SC3336 camera in the camera frame (u along X, w along Y, v along Z)
// ---------------------------------------------------------------------------
module mock_camera_local() {
    color("darkgreen") difference() {
        translate([0, -cam_pcb[0] / 2, cam_v_bot_edge]) cube([cam_pcb[2], cam_pcb[0], cam_pcb[1]]);
        for (w = [-1, 1], v = cam_hole_vs) translate([-1, w * cam_hole_dx / 2, v]) rotate([0, 90, 0])
            cylinder(d = 2.2, h = 4, $fn = 24);
    }
    color("black") translate([cam_pcb[2], 0, 0]) rotate([0, 90, 0]) {
        translate([-7.1, -7.1, 0]) cube([14.2, 14.2, 6]);              // lens holder base
        cylinder(d = cam_lens_d, h = cam_lens_len);                     // lens barrel
    }
    color("white") translate([cam_pcb[2], -9, cam_v_top_edge - 3.5]) cube([2.5, 18, 3.5]);   // FPC connector
    color("gray") translate([-cam_back_parts, -8, cam_v_bot_edge + 0.5]) cube([cam_back_parts, 16, cam_pcb[1] - 1]); // back parts
}

module mock_camera_front() place_cam_front() cam_frame() mock_camera_local();
module mock_camera_rear()  place_cam_rear()  cam_frame() mock_camera_local();

// Rectangular view frustum from the lens front, 16:9, diagonal cam_fov_diag (+margin)
module fov_pyramid_local(L = 400, margin = 0) {
    td = tan(cam_fov_diag / 2 + margin);
    n = norm(cam_aspect);
    th = td * cam_aspect[0] / n;
    tv = td * cam_aspect[1] / n;
    translate([cam_lens_tip, 0, 0]) polyhedron(
        points = [[0, 0, 0], [L, L * th, L * tv], [L, -L * th, L * tv], [L, -L * th, -L * tv], [L, L * th, -L * tv]],
        faces = [[0, 1, 2], [0, 2, 3], [0, 3, 4], [0, 4, 1], [1, 4, 3, 2]]);
}
module mock_fov_front(margin = 0) place_cam_front() cam_frame() fov_pyramid_local(margin = margin);
module mock_fov_rear(margin = 0)  place_cam_rear()  cam_frame() fov_pyramid_local(margin = margin);

// ---------------------------------------------------------------------------
// Ball caster (generic, 2-hole flange 32 mm pitch) under caster_adapter
// ---------------------------------------------------------------------------
module mock_caster() {
    H = caster_spacer_h;
    translate([caster_x, 0, -H]) {
        translate([0, 0, -2.5]) linear_extrude(2.5) hull() {
            for (x = [-16, 16]) translate([x, 0]) circle(d = 8);
            circle(d = 22);
        }
        translate([0, 0, -caster_h + 7.5]) cylinder(d = 20, h = caster_h - 7.5 - 2.5 + eps);
        translate([0, 0, -caster_h + 7.5]) sphere(d = 15);
    }
}

// ---------------------------------------------------------------------------
// Small electronics: TB6612 (left pad), UBEC (right pad), rocker switch, ToF board
// ---------------------------------------------------------------------------
module mock_electronics() {
    color("purple") translate([pad_c[0] - 13, pad_c[1] - 11, bd_top + pad_h]) cube([26, 22, 10]);      // TB6612
    color("blue") translate([pad_c[0] - 21, -pad_c[1] - 12, bd_top + pad_h]) cube([42, 24, 11]);       // UBEC
    place_switch() {                                                                                  // rocker
        color("black") translate([-18, -sw_cut[0] / 2 + 0.1, sw_cut_z - sw_cut[1] / 2 + 0.1])
            cube([18 + sw_panel_t + eps, sw_cut[0] - 0.2, sw_cut[1] - 0.2]);
        color("red") translate([sw_panel_t, -10.5, sw_cut_z - 7.5]) cube([3, 21, 15]);
    }
    place_tof() {                                                                                     // ToF breakout
        pt = tof_plate[2]; fx = fskid_t / 2;
        color("navy") translate([fx - pt - 1.6, -12.5, tof_win_z - 6.5]) cube([1.6, 25, 13]);
    }
}

// ---------------------------------------------------------------------------
// Screws (shank only). Threaded parts use the pilot diameter minus 0.1, clearance
// parts use the nominal diameter, so any misaligned hole shows up as an overlap.
// ---------------------------------------------------------------------------
module screw_z(p, z0, z1, d) translate([p[0], p[1], z0]) cylinder(d = d, h = z1 - z0, $fn = 16);

module mock_screws() {
    // kit plate corner screws: through the deck slot and the kit plate hole
    for (p = kit_hole_pts) screw_z(p, -kit_plate_t - 3, bd_top, 3.0);
    // top deck -> pillars
    for (p = pillar_pts) screw_z(p, td_z0 - 10, td_top, pillar_hole_d - 0.1);
    // Pico boards: M2 through the PCB into the standoff
    for (c = board_pos, p = board_hole_pts(c))
        screw_z(p, td_top + board_standoff_h - 6, td_top + board_standoff_h + board_pcb_t, m2_pilot_d - 0.1);
    // camera: M2 through the camera PCB into the bosses
    for (pl = [0, 1]) {
        if (pl == 0) place_cam_front() cam_frame() cam_screws_local();
        else place_cam_rear() cam_frame() cam_screws_local();
    }
    // tenon screws from below the top deck
    for (c = cam_socket_xy) screw_z(c, td_z0 - 3, td_z0 + 8, m3_pilot_d - 0.1);
    // front tab: down through tof_mount + deck into front_skid
    for (s = [-1, 1]) screw_z([tab_hole_x, s * tab_hole_y], -12, bd_top + 3, m3_pilot_d - 0.1);
    // caster adapter: down through the deck into the walls
    for (s = [-1, 1]) screw_z([caster_x, s * caster_screw_y], -12, bd_top, m3_pilot_d - 0.1);
}

module cam_screws_local() {
    for (w = [-1, 1], v = cam_hole_vs)
        translate([-5, w * cam_hole_dx / 2, v]) rotate([0, 90, 0]) cylinder(d = m2_pilot_d - 0.1, h = 5 + cam_pcb[2], $fn = 16);
}

// ---------------------------------------------------------------------------
// Dispatcher used by export.scad / check
// ---------------------------------------------------------------------------
mock_names = ["kit", "battery", "battery_sweep", "boards", "plugs", "camera_front", "camera_rear",
              "caster", "electronics", "screws", "fov_front", "fov_rear"];

module mock_asm(name) {
    if (name == "kit") mock_kit();
    else if (name == "battery") mock_battery();
    else if (name == "battery_sweep") mock_battery_sweep();
    else if (name == "boards") mock_boards();
    else if (name == "plugs") mock_plugs();
    else if (name == "camera_front") mock_camera_front();
    else if (name == "camera_rear") mock_camera_rear();
    else if (name == "caster") mock_caster();
    else if (name == "electronics") mock_electronics();
    else if (name == "screws") mock_screws();
    else if (name == "fov_front") mock_fov_front();
    else if (name == "fov_rear") mock_fov_rear();
    else assert(false, str("unknown mock ", name));
}

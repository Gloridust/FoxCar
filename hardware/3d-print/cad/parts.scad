// ============================================================================
// FoxCar printable parts (modules only). Include params.scad before this file.
// Every part module builds the part in its own local frame; place_*() puts it
// into the car frame (assembly pose) and print_*() lays it flat for printing.
// ============================================================================

// ---------------------------------------------------------------------------
// 2D helpers
// ---------------------------------------------------------------------------
module rrect(size, r) {            // centred rounded rectangle
    rr = min(r, min(size[0], size[1]) / 2 - eps);
    offset(r = rr) square([size[0] - 2 * rr, size[1] - 2 * rr], center = true);
}

module slot2d(p1, p2, d) {         // stadium slot between two centres
    hull() { translate(p1) circle(d = d); translate(p2) circle(d = d); }
}

// ---------------------------------------------------------------------------
// 1. base_deck  (local frame = car frame; bottom face at z = 0 sits on the kit plate)
// ---------------------------------------------------------------------------
module bd_outline2d() {
    difference() {
        union() {
            translate([bd_cx, 0]) rrect([bd_len, bd_w], bd_r);
            // front tab for front_skid + tof_mount
            hull() {
                translate([bd_x_front - 8, -bd_tab_w / 2]) square([1, bd_tab_w]);
                for (s = [-1, 1]) translate([bd_tab_x - 4, s * (bd_tab_w / 2 - 4)]) circle(r = 4);
            }
        }
        // V notches on both side edges mark the axle line (x = 0)
        for (s = [-1, 1]) translate([0, s * bd_w / 2]) rotate(45) square(3, center = true);
    }
}

module cradle_walls2d() {
    difference() {
        translate([cradle_rear_x, -cradle_in[1] / 2 - cradle_wall_t])
            square([cradle_in[0] + cradle_wall_t, cradle_in[1] + 2 * cradle_wall_t]);
        translate([cradle_rear_x - 1, -cradle_in[1] / 2])
            square([cradle_in[0] + 1, cradle_in[1]]);   // open at the rear
    }
}

module bd_cuts2d() {
    // kit plate corner holes -> slots along x (accept 53..63 hole pitch)
    for (p = kit_hole_pts)
        slot2d([p[0] - kit_slot_travel, p[1]], [p[0] + kit_slot_travel, p[1]], m3_clear_d + 0.2);
    // hook-and-loop strap slots on the cradle wall lines
    for (x = strap_x, s = [-1, 1])
        translate([x, s * (cradle_in[1] / 2 + strap_slot[1] / 2 - 1.5)])
            square(strap_slot, center = true);
    // zip-tie slot pairs on both side pads (tie wraps across y)
    for (s = [-1, 1], dx = [-pad_zip_dx, pad_zip_dx], dy = [-1, 1])
        translate([pad_c[0] + dx, s * (pad_c[1] + dy * (pad_size[1] / 2 - 2.5))])
            square([ziptie_len, ziptie_wid], center = true);
    // fuse holder zip-tie pair (left side)
    for (y = [fuse_zip[1], fuse_zip[2]])
        translate([fuse_zip[0], y]) square([ziptie_len, ziptie_wid], center = true);
    // motor cable pass-throughs, just behind the kit plate
    for (s = [-1, 1]) translate([wire_pass[0], s * wire_pass[1]]) rrect([wire_pass[2], wire_pass[3]], 3);
    // caster adapter / skid screws (M3 from above)
    for (s = [-1, 1]) translate([caster_x, s * caster_screw_y]) circle(d = m3_clear_d);
    // front tab screws (front_skid below, tof_mount above)
    for (s = [-1, 1]) translate([tab_hole_x, s * tab_hole_y]) circle(d = m3_clear_d);
}

module bd_pillar() {
    cylinder(d = pillar_d, h = pillar_h + eps);
    cylinder(d1 = pillar_d + 4, d2 = pillar_d, h = 2);      // small base fillet
}

module base_deck() {
    difference() {
        union() {
            linear_extrude(bd_t) bd_outline2d();
            translate([0, 0, bd_top - eps]) linear_extrude(cradle_wall_h + eps) cradle_walls2d();
            for (s = [-1, 1])
                translate([pad_c[0], s * pad_c[1], bd_top - eps]) linear_extrude(pad_h + eps) rrect(pad_size, 3);
            for (p = pillar_pts) translate([p[0], p[1], bd_top - eps]) bd_pillar();
        }
        translate([0, 0, -1]) linear_extrude(bd_t + pad_h + 2) bd_cuts2d();
        // strap notches through the cradle walls
        for (x = strap_x)
            translate([x - strap_slot[0] / 2, -cradle_in[1] / 2 - cradle_wall_t - 1, bd_top])
                cube([strap_slot[0], cradle_in[1] + 2 * cradle_wall_t + 2, cradle_wall_h + 1]);
        // battery lead notch in the front stop (also a finger hole to push the pack out)
        translate([cradle_front_x - 1, -lead_notch_w / 2, bd_top + lead_notch_z])
            cube([cradle_wall_t + 2, lead_notch_w, cradle_wall_h]);
        // shallow reliefs under the suspected bracket screw heads (10 mm bridges, print fine)
        for (p = bracket_screw_pts) translate([p[0], p[1], -1]) cylinder(d = relief_d, h = relief_depth + 1);
        // pillar pilot holes (self-tapping M3, or heat-set inserts with pillar_hole_d = m3_insert_d)
        for (p = pillar_pts)
            translate([p[0], p[1], bd_top + pillar_h - pillar_hole_depth])
                cylinder(d = pillar_hole_d, h = pillar_hole_depth + 1);
    }
}

// ---------------------------------------------------------------------------
// 2. top_deck  (local frame = car frame)
// ---------------------------------------------------------------------------
function board_hole_pts(c) = [for (sx = [-1, 1], sy = [-1, 1]) [c[0] + sx * board_hole / 2, c[1] + sy * board_hole / 2]];

function in_box(p, c, half) = abs(p[0] - c[0]) < half[0] && abs(p[1] - c[1]) < half[1];

function grid_ok(p) =
    p[0] > td_x[0] + grid_margin && p[0] < td_x[1] - grid_margin && abs(p[1]) < td_w / 2 - grid_margin
    && len([for (c = board_pos) if (in_box(p, c, [board_size / 2 + 3, board_size / 2 + 3])) 1]) == 0
    && len([for (c = pillar_pts) if (norm(p - c) < 8) 1]) == 0
    && len([for (c = cam_socket_xy) if (in_box(p, c, [socket_boss[0] / 2 + 3, socket_boss[1] / 2 + 3])) 1]) == 0
    && len([for (c = fpc_slots) if (in_box(p, c, [fpc_slot[0] / 2 + 3.5, fpc_slot[1] / 2 + 3.5])) 1]) == 0
    && !in_box(p, [wire_slot[0], wire_slot[1]], [wire_slot[2] / 2 + 3.5, wire_slot[3] / 2 + 3.5]);

grid_pts = [for (x = [ceil(td_x[0] / grid_pitch) * grid_pitch : grid_pitch : td_x[1]],
                 y = [-td_w / 2 + grid_pitch / 2 : grid_pitch : td_w / 2])
            let(p = [x, y]) if (grid_ok(p)) p];

module td_cuts2d() {
    for (p = pillar_pts) translate(p) circle(d = m3_clear_d);
    for (c = cam_socket_xy) translate(c) square(socket_hole, center = true);
    for (c = fpc_slots) translate(c) rrect(fpc_slot, 1.2);
    translate([wire_slot[0], wire_slot[1]]) rrect([wire_slot[2], wire_slot[3]], 3.5);
    for (p = grid_pts) translate(p) rotate(22.5) circle(d = grid_hole_d, $fn = grid_fn);
}

module top_deck() {
    translate([0, 0, td_z0]) difference() {
        union() {
            linear_extrude(td_t) difference() {
                translate([td_cx, 0]) rrect([td_len, td_w], td_r);
                td_cuts2d();
            }
            // camera mast sockets
            for (c = cam_socket_xy)
                translate([c[0], c[1], td_t - eps]) linear_extrude(socket_boss_h + eps) difference() {
                    rrect(socket_boss, 2);
                    square(socket_hole, center = true);
                }
            // Pico standoffs
            for (c = board_pos, p = board_hole_pts(c))
                translate([p[0], p[1], td_t - eps]) cylinder(d = board_standoff_d, h = board_standoff_h + eps);
        }
        for (c = board_pos, p = board_hole_pts(c))
            translate([p[0], p[1], -1]) cylinder(d = m2_pilot_d, h = td_t + board_standoff_h + 2, $fn = 24);
    }
}

// ---------------------------------------------------------------------------
// 3. camera_mount  (local frame: origin at the socket centre on the top-deck top
//    surface, camera looking along +x and tilted down by cam_tilt)
//    Camera frame: u = optical axis, v = PCB "up", w = y. Origin O = PCB back face
//    at the lens centre.
// ---------------------------------------------------------------------------
cam_u = [cos(cam_tilt), -sin(cam_tilt)];       // (x, z)
cam_v = [sin(cam_tilt),  cos(cam_tilt)];       // (x, z)
cam_lens_tip = cam_pcb[2] + cam_lens_len;      // u of the lens front (FOV apex)
cam_u_back = -(cam_boss_h + cam_plate_t);      // u of the plate back face
cam_apex_z = ground_z + lens_height - td_top;  // apex height in the mount frame
cam_O = [cam_plate_back_x - cam_u_back * cam_u[0] - cam_v_bot_edge * cam_v[0],
         cam_apex_z - cam_lens_tip * cam_u[1]];
function cam_pt(u, v) = cam_O + u * cam_u + v * cam_v;
cam_joint_z = cam_pt(cam_u_back, cam_v_bot_edge)[1];   // top of the straight mast
cam_apex = cam_pt(cam_lens_tip, 0);

assert(cam_joint_z > socket_boss_h + 3, "lens_height too low for this mast; lower cam_plate or raise lens_height");

module cam_frame() {                            // place children in the camera frame
    translate([cam_O[0], 0, cam_O[1]]) rotate([0, cam_tilt, 0]) children();
}

module cam_mount_profile2d() {                  // x-z profile, extruded along y
    // tenon, 0.5 mm short of the deck underside so the screw + large washer clamps the deck
    translate([-mast_tenon[0] / 2, -td_t + 0.5]) square([mast_tenon[0], td_t - 0.5 + socket_boss_h + eps]);
    // mast
    translate([-mast_x / 2, socket_boss_h]) square([mast_x, cam_joint_z - socket_boss_h]);
    // joint wedge + camera plate
    hull() {
        translate([-mast_x / 2, cam_joint_z - 1]) square([mast_x, 1]);
        polygon([cam_pt(cam_u_back, cam_v_bot_edge), cam_pt(-cam_boss_h, cam_v_bot_edge),
                 cam_pt(-cam_boss_h, cam_v_top_edge), cam_pt(cam_u_back, cam_v_top_edge)]);
    }
}

module camera_mount() {
    difference() {
        union() {
            rotate([90, 0, 0]) linear_extrude(mast_tenon[1], center = true) cam_mount_profile2d();
            cam_frame() for (w = [-1, 1], v = cam_hole_vs)
                translate([-cam_boss_h - eps, w * cam_hole_dx / 2, v]) rotate([0, 90, 0])
                    cylinder(d = cam_boss_d, h = cam_boss_h + eps);
        }
        cam_frame() for (w = [-1, 1], v = cam_hole_vs)
            translate([cam_u_back - 1, w * cam_hole_dx / 2, v]) rotate([0, 90, 0])
                cylinder(d = m2_pilot_d, h = -cam_u_back + 2, $fn = 24);
        // M3 from below the deck into the tenon
        translate([0, 0, -td_t - 1]) cylinder(d = m3_pilot_d, h = td_t + socket_boss_h + 1);
        // lead-in chamfer on the tenon bottom edges is not needed: 0.2 mm clearance
    }
}

// ---------------------------------------------------------------------------
// 4a. caster_adapter  (local frame: origin on the deck underside above the caster centre)
// ---------------------------------------------------------------------------
module caster_slots2d() {
    for (a = caster_slot_ang) rotate(a) slot2d([caster_slot_r[0], 0], [caster_slot_r[1], 0], m3_clear_d);
}

module caster_adapter() {
    H = caster_spacer_h;
    py = caster_screw_y + ca_wall_t / 2;
    assert(H >= ca_plate_t + 8, "caster_spacer_h too small: use a shorter spacer design or caster_skid");
    difference() {
        union() {
            translate([0, 0, -H]) linear_extrude(ca_plate_t) difference() {
                rrect([ca_plate_x, 2 * py], 6);
                caster_slots2d();
            }
            for (s = [-1, 1])
                translate([-ca_wall_l / 2, s * caster_screw_y - ca_wall_t / 2, -H + ca_plate_t - eps])
                    cube([ca_wall_l, ca_wall_t, H - ca_plate_t + eps]);
        }
        for (s = [-1, 1]) translate([0, s * caster_screw_y, -14]) cylinder(d = m3_pilot_d, h = 15);
    }
}

// ---------------------------------------------------------------------------
// 4b. caster_skid  (same frame and screws as caster_adapter; dome touches the ground)
// ---------------------------------------------------------------------------
module dome_clip(H, R) {                        // keeps everything above z=-H, rounds the tip
    union() {
        translate([0, 0, -H + R]) sphere(r = R);
        translate([-100, -100, -H + R]) cube([200, 200, H + 10]);
    }
}

module caster_skid() {
    H = plate_top_height;                       // deck underside -> ground
    bar = min(16, H / 3);
    difference() {
        intersection() {
            rotate([90, 0, 90]) linear_extrude(cs_t, center = true) hull() {
                translate([-(caster_screw_y + 5), -bar]) square([2 * (caster_screw_y + 5), bar]);
                translate([-8, -H]) square([16, 4]);
            }
            dome_clip(H, cs_dome_r);
        }
        for (s = [-1, 1]) translate([0, s * caster_screw_y, -14]) cylinder(d = m3_pilot_d, h = 15);
    }
}

// ---------------------------------------------------------------------------
// 5. front_skid  (local frame: origin on the deck underside at the front tab hole line)
// ---------------------------------------------------------------------------
module front_skid() {
    H = plate_top_height - fskid_clear;         // deck underside -> skid bottom
    difference() {
        intersection() {
            rotate([90, 0, 90]) linear_extrude(fskid_t, center = true) hull() {
                translate([-(tab_hole_y + 5), -6]) square([2 * (tab_hole_y + 5), 6]);
                translate([-6, -H]) square([12, 4]);
            }
            dome_clip(H, fskid_dome_r);
        }
        for (s = [-1, 1]) translate([0, s * tab_hole_y, -14]) cylinder(d = m3_pilot_d, h = 15);
    }
}

// ---------------------------------------------------------------------------
// 6a. tof_mount  (local frame: origin on the deck top at the front tab hole line)
// ---------------------------------------------------------------------------
module tof_cuts2d() {                           // drawn in (y, z)
    translate([0, tof_win_z]) rrect(tof_window, 1.5);
    for (z = tof_slot_rows, s = [-1, 1])
        slot2d([s * (z == tof_win_z ? tof_window[0] / 2 + 2.5 : tof_slot_y[0]), z], [s * tof_slot_y[1], z], m2_clear_d);
}

module tof_mount() {
    pt = tof_plate[2];
    fx = fskid_t / 2;
    difference() {
        union() {
            translate([-fx, -tof_plate[0] / 2, 0]) cube([2 * fx, tof_plate[0], 3]);
            translate([fx - pt, -tof_plate[0] / 2, 0]) cube([pt, tof_plate[0], tof_plate[1]]);
            for (s = [-1, 1]) translate([0, s * (tof_plate[0] / 2 - 1), 0]) rotate([90, 0, 0])
                linear_extrude(2, center = true) polygon([[-fx, 3 - eps], [fx - pt + eps, 3 - eps], [fx - pt + eps, 14]]);
        }
        for (s = [-1, 1]) translate([0, s * tab_hole_y, -1]) cylinder(d = m3_clear_d, h = 5);
        translate([fx - pt - 1, 0, 0]) rotate([90, 0, 90]) linear_extrude(pt + 2) tof_cuts2d();
    }
}

// ---------------------------------------------------------------------------
// 6b. switch_plate  (local frame: panel inner face at x = 0, panel faces +x,
//     flange on the deck surface z = 0 pointing to -x)
// ---------------------------------------------------------------------------
module switch_plate() {
    pt = sw_panel_t;
    difference() {
        union() {
            translate([-sw_flange, -sw_panel[0] / 2, 0]) cube([sw_flange + pt, sw_panel[0], 3]);
            translate([0, -sw_panel[0] / 2, 0]) cube([pt, sw_panel[0], sw_panel[1]]);
            for (s = [-1, 1]) translate([0, s * (sw_panel[0] / 2 - 1), 0]) rotate([90, 0, 0])
                linear_extrude(2, center = true) polygon([[-sw_flange, 3 - eps], [eps, 3 - eps], [eps, 16]]);
        }
        translate([pt / 2, 0, sw_cut_z]) cube([pt + 2, sw_cut[0], sw_cut[1]], center = true);
        // slots along y: two M3 screws into grid holes 20 mm apart (±2 mm)
        for (s = [-1, 1]) translate([-sw_slot_x, 0, -1]) linear_extrude(5)
            slot2d([0, s * (grid_pitch - 2)], [0, s * (grid_pitch + 2)], m3_clear_d);
    }
}

// ---------------------------------------------------------------------------
// 7. fit_test coupon
// ---------------------------------------------------------------------------
module fit_test() {
    t = fit_size[2];
    difference() {
        union() {
            linear_extrude(t) rrect([fit_size[0], fit_size[1]], 4);
            for (p = board_hole_pts([0, 0]))
                translate([p[0], p[1], t - eps]) cylinder(d = board_standoff_d, h = board_standoff_h + eps);
            for (w = [-1, 1], v = cam_hole_vs)
                translate([w * cam_hole_dx / 2, v, t - eps]) cylinder(d = cam_boss_d, h = cam_boss_h + eps);
        }
        for (p = board_hole_pts([0, 0])) translate([p[0], p[1], -1]) cylinder(d = m2_pilot_d, h = 20, $fn = 24);
        for (w = [-1, 1], v = cam_hole_vs) translate([w * cam_hole_dx / 2, v, -1]) cylinder(d = m2_pilot_d, h = 20, $fn = 24);
        translate([0, 0, -1]) cylinder(d = cam_lens_d + 0.6, h = t + 2);
        translate([0, -fit_size[1] / 2 + 4.5, -1]) linear_extrude(t + 2)
            slot2d([-kit_slot_travel, 0], [kit_slot_travel, 0], m3_clear_d + 0.2);
    }
}

// ---------------------------------------------------------------------------
// Placement: local frame -> car frame (assembly pose)
// ---------------------------------------------------------------------------
module place_cam_front() translate([cam_socket_xy[0][0], cam_socket_xy[0][1], td_top]) children();
module place_cam_rear()  translate([cam_socket_xy[1][0], cam_socket_xy[1][1], td_top]) rotate([0, 0, 180]) children();
module place_caster()    translate([caster_x, 0, 0]) children();
module place_front_skid() translate([tab_hole_x, 0, 0]) children();
module place_tof()       translate([tab_hole_x, 0, bd_top]) children();
module place_switch()    translate([sw_pos_x, -td_w / 2, td_top]) rotate([0, 0, -90]) children();

part_names = ["base_deck", "top_deck", "camera_mount", "caster_adapter", "caster_skid",
              "front_skid", "tof_mount", "switch_plate", "fit_test"];

module part_local(name) {
    if (name == "base_deck") base_deck();
    else if (name == "top_deck") top_deck();
    else if (name == "camera_mount" || name == "camera_mount_rear") camera_mount();
    else if (name == "caster_adapter") caster_adapter();
    else if (name == "caster_skid") caster_skid();
    else if (name == "front_skid") front_skid();
    else if (name == "tof_mount") tof_mount();
    else if (name == "switch_plate") switch_plate();
    else if (name == "fit_test") fit_test();
    else assert(false, str("unknown part ", name));
}

module part_asm(name) {
    if (name == "base_deck" || name == "top_deck") part_local(name);
    else if (name == "camera_mount") place_cam_front() camera_mount();
    else if (name == "camera_mount_rear") place_cam_rear() camera_mount();
    else if (name == "caster_adapter" || name == "caster_skid") place_caster() part_local(name);
    else if (name == "front_skid") place_front_skid() front_skid();
    else if (name == "tof_mount") place_tof() tof_mount();
    else if (name == "switch_plate") place_switch() switch_plate();
    else if (name == "fit_test") translate([0, 0, 200]) fit_test();
    else assert(false, str("unknown part ", name));
}

// Print pose: flat face on the bed at z = 0, roughly centred on the origin.
module print_pose(name) {
    if (name == "base_deck") translate([-bd_cx, 0, 0]) children();
    else if (name == "top_deck") translate([-td_cx, 0, -td_z0]) children();
    else if (name == "camera_mount" || name == "camera_mount_rear")
        translate([0, 0, mast_tenon[1] / 2]) rotate([90, 0, 0]) children();      // on its side
    else if (name == "caster_adapter") translate([0, 0, caster_spacer_h]) children(); // as used
    else if (name == "caster_skid") translate([0, 0, cs_t / 2]) rotate([0, -90, 0]) children(); // on its side
    else if (name == "front_skid") translate([0, 0, fskid_t / 2]) rotate([0, -90, 0]) children();
    else if (name == "tof_mount") translate([0, 0, fskid_t / 2]) rotate([0, 90, 0]) children(); // front face down
    else if (name == "switch_plate") translate([0, 0, sw_panel_t]) rotate([0, 90, 0]) children(); // panel face down
    else if (name == "fit_test") children();
    else assert(false, str("unknown part ", name));
}

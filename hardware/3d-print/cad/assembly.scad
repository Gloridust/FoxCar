// ============================================================================
// FoxCar assembly: printed parts (orange) + mock components (kit, battery,
// boards, camera, caster, electronics) + front camera view frustum (yellow).
// Open in OpenSCAD and press F5. Toggles below can be overridden with -D.
// ============================================================================
include <params.scad>
include <parts.scad>
include <mocks.scad>

show_fov         = true;   // front camera view frustum, clipped at the ground
show_rear_camera = true;   // optional second camera on board B
use_caster_skid  = false;  // printed dome skid instead of a ball caster
show_ground      = true;
show_keepouts    = false;  // RJ45 / USB-C plug keep-outs and battery removal path
explode          = 0;      // e.g. 30 to pull the decks apart

c_deck  = [1.00, 0.55, 0.15];
c_small = [0.98, 0.70, 0.30];

color(c_deck) base_deck();
translate([0, 0, explode]) {
    color(c_deck) top_deck();
    color(c_small) place_cam_front() camera_mount();
    mock_camera_front();
    mock_boards();
    color(c_small) place_switch() switch_plate();
    if (show_rear_camera) {
        color(c_small) place_cam_rear() camera_mount();
        mock_camera_rear();
    }
    if (show_keepouts) color([1, 0, 0, 0.3]) mock_plugs();
}
translate([0, 0, -explode]) {
    if (use_caster_skid) color(c_small) place_caster() caster_skid();
    else { color(c_small) place_caster() caster_adapter(); color("silver") mock_caster(); }
    color(c_small) place_front_skid() front_skid();
}
color(c_small) place_tof() tof_mount();
mock_kit();
color([0.25, 0.35, 0.85]) mock_battery();
mock_electronics();
if (show_keepouts) color([1, 0, 0, 0.15]) mock_battery_sweep();
if (show_fov) color([1.0, 0.85, 0.1, 0.22]) intersection() {
    mock_fov_front();
    translate([-200, -300, ground_z]) cube([450, 600, 300]);
}
if (show_ground) color([0.55, 0.55, 0.55, 0.35]) translate([-220, -150, ground_z - 1]) cube([500, 300, 1]);

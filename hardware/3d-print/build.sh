#!/usr/bin/env bash
# FoxCar 3D 打印件：导出 STL、渲染预览图、跑装配检查。
#
#   ./build.sh            全部（STL + 预览 + 检查）
#   ./build.sh stl        只导出 STL
#   ./build.sh preview    只渲染预览图（需要先导出过 STL）
#   ./build.sh check      只跑检查（需要先导出过 STL）
#   ./build.sh variants   换几组参数（底板高度、俯角）重跑干涉与视场检查
#
# 依赖：OpenSCAD 2021.01+；检查脚本需要 Python + numpy trimesh manifold3d。
# 环境变量：OPENSCAD（openscad 路径）、FOXCAR_CAD_PY（Python 解释器）、
#           FOXCAR_CAD_WORK（中间文件目录）、JOBS（并行数，默认 4）。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CAD="$HERE/cad"
STL="$HERE/stl"
PREVIEW="$HERE/preview"
REPO="$(cd "$HERE/../.." && pwd)"
WORK="${FOXCAR_CAD_WORK:-$REPO/.work/cad/build}"
OPENSCAD="${OPENSCAD:-openscad}"
PY="${FOXCAR_CAD_PY:-$REPO/.work/cad/venv/bin/python}"
JOBS="${JOBS:-4}"

# 打印件（每个一个 STL）；装配里额外有一份后摄像头支架 camera_mount_rear（同一个 STL 打两个）
PARTS="base_deck top_deck camera_mount caster_adapter caster_skid front_skid tof_mount switch_plate fit_test"
ASM_PARTS="base_deck top_deck camera_mount camera_mount_rear caster_adapter caster_skid front_skid tof_mount switch_plate"
MOCKS="kit battery battery_sweep boards plugs camera_front camera_rear caster electronics screws fov_front fov_rear"

log() { printf '\033[1m==> %s\033[0m\n' "$*"; }

# one OpenSCAD export; fails if OpenSCAD errors or writes nothing
# run_scad OUT KIND NAME [extra openscad args...]   KIND = part | mock
run_scad() {
    local out="$1" kind="$2" name="$3"; shift 3
    local args=(-D "$kind=\"$name\"")
    [ "$kind" = part ] && args+=(-D 'pose="assembly"')
    rm -f "$out"
    if ! "$OPENSCAD" -q -o "$out" "${args[@]}" "$@" "$CAD/export.scad" 2> "$out.log" || [ ! -s "$out" ]; then
        echo "FAILED $kind $name:"; cat "$out.log"; return 1
    fi
    if grep -qiE 'error|warning' "$out.log"; then echo "-- $kind $name:"; cat "$out.log"; fi
    rm -f "$out.log"
}
export -f run_scad
export OPENSCAD CAD

# export_set DIR KIND "NAMES" [extra openscad args...]   (parallel; assembly pose)
export_set() {
    local dir="$1" kind="$2" names="$3"; shift 3
    mkdir -p "$dir"
    printf '%s\n' $names | xargs -P "$JOBS" -I{} bash -c 'run_scad "$0/{}.stl" "$1" {} "${@:2}"' "$dir" "$kind" "$@"
}
export_asm()   { local dir="$1" parts="$2"; shift 2; export_set "$dir" part "$parts" "$@"; }
export_mocks() { local dir="$1"; shift; export_set "$dir" mock "$MOCKS" "$@"; }

do_stl() {
    log "export parts in assembly pose -> $WORK/asm"
    export_asm "$WORK/asm" "$ASM_PARTS"
    log "re-orient for printing -> stl/"
    mkdir -p "$STL"
    for p in $PARTS; do
        if [ "$p" = fit_test ]; then
            "$OPENSCAD" -q -o "$STL/$p.stl" -D "part=\"$p\"" "$CAD/export.scad"
        else
            "$OPENSCAD" -q -o "$STL/$p.stl" -D "part=\"$p\"" -D "src=\"$WORK/asm/$p.stl\"" "$CAD/export.scad"
        fi
    done
    log "export mock components -> $WORK/mock"
    export_mocks "$WORK/mock"
}

render_png() {  # out camera [extra args]
    local out="$1" cam="$2"; shift 2
    "$OPENSCAD" -q --preview -o "$out" --imgsize=1600,1100 --colorscheme=Tomorrow --camera="$cam" "$@"
}

do_preview() {
    log "render previews -> preview/"
    mkdir -p "$PREVIEW"
    local a=(-D "asm_dir=\"$WORK/asm\"" "$CAD/preview.scad")
    # camera = translate x,y,z, rotate x,y,z, distance (gimbal)
    render_png "$PREVIEW/assembly_iso.png"   "-30,0,5,62,0,140,560" --projection=p "${a[@]}"
    render_png "$PREVIEW/assembly_side.png"  "-45,0,25,90,0,0,520" --projection=o "${a[@]}"
    render_png "$PREVIEW/assembly_top.png"   "-45,0,0,0,0,0,470"   --projection=o -D show_fov=false "${a[@]}"
    render_png "$PREVIEW/assembly_rear.png"  "-40,0,10,58,0,-50,560" --projection=p -D show_fov=false "${a[@]}"
    for p in $PARTS; do
        "$OPENSCAD" -q --preview -o "$PREVIEW/$p.png" --imgsize=900,700 --colorscheme=Tomorrow \
            --autocenter --viewall --camera=0,0,0,55,0,25,0 -D "stl_file=\"$STL/$p.stl\"" "$CAD/preview.scad"
    done
}

do_check() {
    log "check meshes, print bed fit, interference and camera view"
    "$PY" "$CAD/check.py" --stl "$STL" --asm "$WORK/asm" --mock "$WORK/mock"
}

# 参数变体：只重导出受影响的零件，其余链接到主目录
do_variants() {
    local status=0
    for v in "plate_top_height=49" "plate_top_height=58" "cam_tilt=30" "cam_tilt=10"; do
        local d="$WORK/var_${v//=/_}"
        log "variant $v"
        rm -rf "$d"; mkdir -p "$d/asm"
        for p in base_deck top_deck tof_mount switch_plate; do ln -s "$WORK/asm/$p.stl" "$d/asm/$p.stl"; done
        export_asm "$d/asm" "camera_mount camera_mount_rear caster_adapter caster_skid front_skid" -D "$v"
        export_mocks "$d/mock" -D "$v"
        "$PY" "$CAD/check.py" --asm "$d/asm" --mock "$d/mock" || status=1
    done
    return $status
}

case "${1:-all}" in
    all)      do_stl; do_preview; do_check ;;
    stl)      do_stl ;;
    preview)  do_preview ;;
    check)    do_check ;;
    variants) do_variants ;;
    *) echo "usage: $0 [all|stl|preview|check|variants]"; exit 2 ;;
esac

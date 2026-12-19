#!/bin/sh
# 把 FoxCar 的改动应用到一份 luckfox-pico SDK，用来编译自己的完整镜像（Ultra W，eMMC，Buildroot）。
# 可以重复执行：已经做过的改动会跳过。只改文件，不编译。
#
# 用法：firmware/apply-sdk.sh <SDK 目录> [--board BoardConfig 文件名] [--dry-run]
#   不指定 --board 时自动找 project/cfg/BoardConfig_IPC/ 下 Ultra W（或新版合并后的 Ultra）的
#   EMMC Buildroot 配置。不要用 .work/sdk（那份只读，只用于提取出厂源码）。
#
# 改动：
#   1. 内核配置片段 firmware/kernel/foxcar.config -> arch/arm/configs/foxcar.config，
#      BoardConfig 的 RK_KERNEL_DEFCONFIG_FRAGMENT 加上 foxcar.config（HID/UHID/HIDP/AF_ALG 等内置）
#   2. 内核补丁 firmware/kernel/patches/*.patch（L2CAP 未知选项时退回基本模式，主线 98d2c3e17310，
#      Xbox 手柄不再需要 disable_ertm）
#   3. 设备树 firmware/dts/foxcar-board.dtsi -> arch/arm/boot/dts/，在板级 dts（RK_KERNEL_DTS）末尾
#      #include：打开 PWM8_M1/PWM9_M1，关闭 RGB 屏接口和面板
#   4. Buildroot：RK_BUILDROOT_DEFCONFIG 指向的 defconfig 追加 firmware/buildroot/foxcar.config
#      （bluetoothd 带 input/hog 插件，btmon）
#   5. 根文件系统覆盖层 project/cfg/BoardConfig_IPC/overlay/overlay-foxcar/：firmware/overlay 的全部内容，
#      onboard/build/dist 存在时再放入 foxcar、foxcar-bench、网页、/etc/foxcar.conf；
#      BoardConfig 的 RK_POST_OVERLAY 加上 overlay-foxcar
# 之后在 SDK 里：./build.sh lunch（选这块板）→ ./build.sh，烧录 output/image。
set -eu

FW_DIR=$(cd "$(dirname "$0")" && pwd)
REPO_DIR=$(dirname "$FW_DIR")
SDK=
BOARD=
DRY=0
while [ $# -gt 0 ]; do
	case "$1" in
	--board) BOARD=$2; shift ;;
	--dry-run) DRY=1 ;;
	-h | --help) sed -n '2,26p' "$0"; exit 0 ;;
	-*) echo "未知参数：$1" >&2; exit 2 ;;
	*) SDK=$1 ;;
	esac
	shift
done
[ -n "$SDK" ] || { sed -n '5,8p' "$0"; exit 2; }
SDK=$(cd "$SDK" && pwd)
case "$SDK" in
"$REPO_DIR/.work/sdk") echo "不要改 .work/sdk（只读）；先复制一份完整 SDK" >&2; exit 2 ;;
esac
KERNEL=$SDK/sysdrv/source/kernel
CFGDIR=$SDK/project/cfg/BoardConfig_IPC
[ -d "$KERNEL/arch/arm" ] || { echo "$SDK 不像 luckfox-pico SDK（没有 sysdrv/source/kernel）" >&2; exit 1; }

if [ -z "$BOARD" ]; then
	for c in BoardConfig-EMMC-Buildroot-RV1106_Luckfox_Pico_Ultra_W-IPC.mk \
		BoardConfig-EMMC-Buildroot-RV1106_Luckfox_Pico_Ultra-IPC.mk; do
		[ -f "$CFGDIR/$c" ] && { BOARD=$c; break; }
	done
fi
MK=$CFGDIR/$BOARD
[ -n "$BOARD" ] && [ -f "$MK" ] || { echo "找不到 BoardConfig（用 --board 指定）" >&2; exit 1; }

changed=0
say() { echo "$*"; }
did() {
	changed=$((changed + 1))
	if [ "$DRY" = 1 ]; then echo "  [预演] $*"; else echo "  $*"; fi
}
mkval() { # BoardConfig 里 export VAR=... 的值（去掉引号）
	sed -n "s/^export $1=//p" "$MK" | tail -n 1 | tr -d '"'
}
# 在 BoardConfig 的空格分隔列表变量里加一项
mk_add_word() { # 变量 词
	local cur
	cur=$(mkval "$1")
	case " $cur " in
	*" $2 "*) say "  $1 已包含 $2" ;;
	*)
		did "$1=\"$cur${cur:+ }$2\""
		if [ "$DRY" = 0 ]; then
			if grep -q "^export $1=" "$MK"; then
				sed -i "s|^export $1=.*|export $1=\"$cur${cur:+ }$2\"|" "$MK"
			else
				echo "export $1=\"$2\"" >>"$MK"
			fi
		fi
		;;
	esac
}
copy() { # 源 目标
	if [ -f "$2" ] && cmp -s "$1" "$2"; then
		say "  已是最新：${2#"$SDK"/}"
	else
		did "复制 ${1#"$REPO_DIR"/} -> ${2#"$SDK"/}"
		[ "$DRY" = 1 ] || { mkdir -p "$(dirname "$2")"; cp "$1" "$2"; }
	fi
}

say "SDK：$SDK"
say "板级配置：$BOARD"

say "1. 内核配置片段"
copy "$FW_DIR/kernel/foxcar.config" "$KERNEL/arch/arm/configs/foxcar.config"
mk_add_word RK_KERNEL_DEFCONFIG_FRAGMENT foxcar.config

say "2. 内核补丁"
for p in "$FW_DIR"/kernel/patches/*.patch; do
	if patch -d "$KERNEL" -p1 -R --dry-run -s -f <"$p" >/dev/null 2>&1; then
		say "  已打过：${p##*/}"
	elif patch -d "$KERNEL" -p1 --dry-run -s -f <"$p" >/dev/null 2>&1; then
		did "打补丁 ${p##*/}"
		[ "$DRY" = 1 ] || patch -d "$KERNEL" -p1 -s <"$p"
	else
		echo "  补丁打不上：${p##*/}（内核源码和预期不同，请手动处理）" >&2
		exit 1
	fi
done

say "3. 设备树"
dts=$(mkval RK_KERNEL_DTS)
[ -f "$KERNEL/arch/arm/boot/dts/$dts" ] || { echo "找不到 $dts" >&2; exit 1; }
copy "$FW_DIR/dts/foxcar-board.dtsi" "$KERNEL/arch/arm/boot/dts/foxcar-board.dtsi"
if grep -q '^#include "foxcar-board.dtsi"' "$KERNEL/arch/arm/boot/dts/$dts"; then
	say "  $dts 已包含 foxcar-board.dtsi"
else
	did "$dts 末尾加 #include \"foxcar-board.dtsi\""
	[ "$DRY" = 1 ] || printf '\n/* FoxCar：电机 PWM、关闭 RGB，见 firmware/dts/ */\n#include "foxcar-board.dtsi"\n' \
		>>"$KERNEL/arch/arm/boot/dts/$dts"
fi

say "4. Buildroot"
brdef=$SDK/sysdrv/tools/board/buildroot/$(mkval RK_BUILDROOT_DEFCONFIG)
[ -f "$brdef" ] || { echo "找不到 $brdef" >&2; exit 1; }
br_lines=$(grep '^BR2_' "$FW_DIR/buildroot/foxcar.config")
while IFS= read -r line; do
	sym=${line%%=*}
	if grep -qx "$line" "$brdef"; then
		say "  已有 $line"
	else
		did "${brdef#"$SDK"/}：$line"
		if [ "$DRY" = 0 ]; then
			sed -i "/^$sym=/d; /^# $sym is not set/d" "$brdef"
			echo "$line" >>"$brdef"
		fi
	fi
done <<EOF
$br_lines
EOF

say "5. 根文件系统覆盖层"
ov=$CFGDIR/overlay/overlay-foxcar
did "重新生成 ${ov#"$SDK"/}"
if [ "$DRY" = 0 ]; then
	rm -rf "$ov"
	mkdir -p "$ov"
	cp -a "$FW_DIR/overlay/." "$ov/"
	mkdir -p "$ov/opt/foxcar/data"
	# 完整镜像里设备树已经改好，不需要动态覆盖层；模块也已内置，S35foxcar-modules 只会关 ERTM
	dist=$REPO_DIR/onboard/build/dist
	if [ -x "$dist/bin/foxcar" ]; then
		install -D -m 755 "$dist/bin/foxcar" "$ov/usr/bin/foxcar"
		[ -f "$dist/bin/foxcar-bench" ] && install -D -m 755 "$dist/bin/foxcar-bench" "$ov/usr/bin/foxcar-bench"
		mkdir -p "$ov/usr/share/foxcar/web"
		cp -a "$dist/web/." "$ov/usr/share/foxcar/web/"
		install -D -m 644 "$dist/foxcar.conf.example" "$ov/etc/foxcar.conf.example"
		install -D -m 644 "$dist/foxcar.conf.example" "$ov/etc/foxcar.conf"
		echo "  已放入 onboard/build/dist 的程序和网页"
	else
		echo "  没有 onboard/build/dist（先在 onboard/ 执行 make dist），只放了脚本和配置"
	fi
fi
mk_add_word RK_POST_OVERLAY overlay-foxcar

if [ "$DRY" = 1 ]; then
	say "预演：$changed 处需要改动（没有写任何文件）"
else
	say "完成：$changed 处改动。接着在 $SDK 里 ./build.sh lunch → ./build.sh"
fi

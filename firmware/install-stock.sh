#!/bin/sh
# 把 FoxCar 安装到出厂镜像的板子上（Luckfox_Pico_Ultra_W_EMMC_250607，内核 5.10.160 #13），通过 adb。
#
# 默认只打印要执行的命令（dry run），完全不连接板子；--check 只做只读检查；--apply 先检查再执行。
# 不重启、不刷机、不写 boot 分区（只往 /mnt/cfg/dtbo/ 放动态覆盖层，不碰 /mnt/cfg/fdt_overlay/）。
#
# 检查（--check 和 --apply 都做，全部只读）：
#   内核  板上内核必须和编模块用的参考内核（prebuilt/5.10.160/kernel.expect）一致：
#         /proc/kallsyms 里 _stext、crypto_alloc_shash、input_register_device、hci_register_dev、
#         _etext 五个地址，全部内核代码符号的个数和 sha256，以及 /proc/iomem 里 Kernel code、
#         Kernel data 的大小。任何一项不同就拒绝安装（退出码 1），什么都不改。
#   RGB   出厂默认打开的 RGB 屏占着小车的引脚 GPIO1_C0–C7、GPIO1_D0–D3。查到 RGB 开着就打印
#         用 luckfox-config 关掉它的步骤（脚本自己不改；不影响安装，但关掉并重启前电机不能用）。
#
# 用法：firmware/install-stock.sh [--check | --apply] [-s 序列号] [--skip 部分,...]
#   部分：modules bluez scripts init config dtbo daemon
#   例：firmware/install-stock.sh --apply --skip bluez,daemon
#
# 安装内容：
#   modules  firmware/prebuilt/5.10.160/*.ko、kernel.expect -> /oem/usr/ko/foxcar/（S35foxcar-modules 开机核对内核后加载）
#   bluez    firmware/prebuilt/bluez-5.65/        -> /usr/libexec/bluetooth/bluetoothd（原文件备份为 bluetoothd.stock）、/usr/bin/btmon
#   scripts  overlay/usr/bin/foxcar-wifi、foxcar-bt、foxcar-udisk -> /usr/bin/
#   init     overlay/etc/init.d/S35foxcar-modules、S98foxcar-net、S99foxcar -> /etc/init.d/
#   config   overlay/etc/bluetooth/{main,input}.conf -> /etc/bluetooth/（已有的备份为 .orig）；
#            overlay/etc/default/foxcar -> /etc/default/foxcar（已存在则不覆盖）；
#            overlay/etc/udev/rules.d/61-foxcar-udisk.rules -> /etc/udev/rules.d/（U 盘自动挂到 /mnt/udisk）
#   dtbo     dts/foxcar-pins.dts -> /mnt/cfg/dtbo/（开机由 S99luckfoxcustomoverlay 编译加载）
#   daemon   onboard/build/dist/（先在 onboard/ 执行 make dist）：bin/foxcar、bin/foxcar-bench -> /usr/bin/，
#            web/ -> /usr/share/foxcar/web/，foxcar.conf.example -> /etc/（/etc/foxcar.conf 不存在时用它生成）
#   另外建 /opt/foxcar/data（录制数据）和 /userdata/foxcar。
set -eu

FW_DIR=$(cd "$(dirname "$0")" && pwd)
REPO_DIR=$(dirname "$FW_DIR")
APPLY=0
CHECK=0
SERIAL=
SKIP=,
while [ $# -gt 0 ]; do
	case "$1" in
	--apply) APPLY=1 CHECK=1 ;;
	--check) CHECK=1 ;;
	-s) SERIAL=$2; shift ;;
	--skip) SKIP=",$2,"; shift ;;
	-h | --help) sed -n '2,29p' "$0"; exit 0 ;;
	*) echo "未知参数：$1" >&2; exit 2 ;;
	esac
	shift
done

KO_SRC=$FW_DIR/prebuilt/5.10.160
BZ_SRC=$FW_DIR/prebuilt/bluez-5.65
DIST=$REPO_DIR/onboard/build/dist
KO_DST=/oem/usr/ko/foxcar
EXPECT_KREL=5.10.160
EXPECT_KVER="#13 Mon Jun 9 17:15:47 CST 2025"
# 由 kernel/build-modules.sh 生成：参考内核的五个关键地址、代码符号个数和 sha256、段大小
EXPECT_FILE=$KO_SRC/kernel.expect
KEY_SYMS="_stext crypto_alloc_shash input_register_device hci_register_dev _etext"
RGB_NODE=/proc/device-tree/syscon@ff000000/rgb/status

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
trap 'exit 130' INT TERM

adb_() {
	if [ -n "$SERIAL" ]; then adb -s "$SERIAL" "$@"; else adb "$@"; fi
}

want() { # 是否安装某部分
	case "$SKIP" in *",$1,"*) return 1 ;; esac
	return 0
}

step() {
	echo
	echo "## $*"
}

# 打印并（--apply 时）执行 adb push
push() {
	echo "adb push $1 $2"
	[ "$APPLY" = 1 ] || return 0
	adb_ push "$1" "$2" >/dev/null || { echo "  失败：adb push $1 $2" >&2; exit 1; }
}

# 打印并（--apply 时）在板上执行；检查退出码（老 adbd 不传回退出码，所以在命令后面打印）
bsh() {
	echo "adb shell '$1'"
	[ "$APPLY" = 1 ] || return 0
	out=$(adb_ shell "$1; echo __rc=\$?" 2>&1) || true
	printf '%s\n' "$out" | grep -v '^__rc=' | sed 's/^/  | /'
	case "$out" in
	*"__rc=0"*) return 0 ;;
	*) echo "  失败：$1" >&2; exit 1 ;;
	esac
}

# 只读查询（只在 --check/--apply 时调用）
query() {
	adb_ shell "$1" 2>/dev/null | tr -d '\r'
}

expect_val() {
	awk -v k="$1" '$1 == k { print $2; exit }' "$EXPECT_FILE"
}

sha256_of() {
	if command -v sha256sum >/dev/null 2>&1; then
		sha256sum "$1" | cut -d' ' -f1
	else
		shasum -a 256 "$1" | cut -d' ' -f1
	fi
}

# 板上内核的代码段必须和编模块用的参考内核逐个符号一致。模块是照参考内核的配置和
# 结构体布局编出来的；内核不一样时 insmod 可能直接把内核搞崩，所以不一致就拒绝安装。
check_kernel() {
	echo "# 核对 /proc/kallsyms 和 ${EXPECT_FILE#"$REPO_DIR"/}（编模块用的参考内核）"
	if [ ! -f "$EXPECT_FILE" ]; then
		echo "错误：缺少 $EXPECT_FILE，先运行 firmware/kernel/build-modules.sh" >&2
		return 1
	fi
	adb_ shell 'cat /proc/kallsyms' 2>/dev/null | tr -d '\r' >"$TMP/kallsyms" || true
	_stext=$(awk 'NF == 3 && $3 == "_stext" { print $1; exit }' "$TMP/kallsyms")
	if [ -z "$_stext" ]; then
		echo "错误：读不到 /proc/kallsyms（拿到 $(wc -l <"$TMP/kallsyms" | tr -d ' ') 行）" >&2
		return 1
	fi
	case "$_stext" in
	*[!0]*) ;;
	*)
		echo "错误：/proc/kallsyms 的地址全是 0（被 kptr_restrict 隐藏了）。" >&2
		echo "      要用 root 读，并且 adb shell 'cat /proc/sys/kernel/kptr_restrict' 应该是 0" >&2
		return 1
		;;
	esac
	if ! awk -f "$FW_DIR/kernel/kallsyms-norm.awk" "$TMP/kallsyms" | LC_ALL=C sort >"$TMP/kallsyms.norm"; then
		echo "错误：/proc/kallsyms 不完整" >&2
		return 1
	fi
	_ok=1
	for _s in $KEY_SYMS; do
		_want=$(expect_val "$_s")
		_got=$(awk -v n="$_s" '$3 == n { print $1; exit }' "$TMP/kallsyms.norm")
		if [ -n "$_want" ] && [ "$_want" = "$_got" ]; then
			_r=一致
		else
			_r=不同
			_ok=0
		fi
		printf '  %-22s 期望 %-8s 板上 %-8s %s\n' "$_s" "${_want:-?}" "${_got:-无}" "$_r"
	done
	_n=$(wc -l <"$TMP/kallsyms.norm" | tr -d ' ')
	_h=$(sha256_of "$TMP/kallsyms.norm")
	if [ "$_n" = "$(expect_val symbols)" ] && [ "$_h" = "$(expect_val sha256)" ]; then
		echo "  全部 $_n 个内核代码符号的地址、类型、名字都和参考内核一致"
	else
		echo "  全表不一致：板上 $_n 个内核代码符号（期望 $(expect_val symbols)），"
		echo "    sha256 $_h"
		echo "    期望   $(expect_val sha256)"
		_ok=0
	fi
	if ! check_iomem; then
		if [ "$_ok" = 1 ]; then
			echo "  代码段完全一致，只有 /proc/iomem 的段大小不同：数据段可能不同，也可能是期望值算错了。"
			echo "  请把 adb shell cat /proc/iomem 的输出交给维护 firmware/ 的人，不要自己绕过这一项。"
		fi
		_ok=0
	fi
	if [ "$_ok" != 1 ] && mkdir -p "$REPO_DIR/.work" 2>/dev/null &&
		cp "$TMP/kallsyms" "$REPO_DIR/.work/kallsyms-mismatch.txt" 2>/dev/null; then
		echo "  板上的 /proc/kallsyms 存到了 .work/kallsyms-mismatch.txt，可以用"
		echo "  firmware/kernel/compare-kallsyms.sh 和编译出的 System.map 逐个比较"
	fi
	[ "$_ok" = 1 ]
}

# kallsyms 只有代码符号；/proc/iomem 的 Kernel code（_text 到 __init_begin，代码 + 只读数据）
# 和 Kernel data（_sdata 到 _end，数据 + bss）的大小补上数据段的核对。
# 读不到（不是 root 时地址全是 0）只警告；读到了就必须一致。
check_iomem() {
	query 'cat /proc/iomem' >"$TMP/iomem"
	_iok=0
	for _k in code data; do
		_want=$(expect_val "${_k}_size")
		_range=$(awk -v k="$_k" '$(NF-1) == "Kernel" && $NF == k { print $1; exit }' "$TMP/iomem")
		_lo=${_range%-*}
		_hi=${_range#*-}
		case "$_range" in
		*[!0-9a-fA-F-]* | "" | *-*-* | -* | *-) _got= ;;
		*) _got=$(printf '0x%x' $((0x$_hi - 0x$_lo + 1))) ;;
		esac
		if [ -z "$_want" ]; then
			echo "  Kernel $_k 大小：${EXPECT_FILE##*/} 里没有期望值" >&2
			_iok=1
		elif [ -z "$_got" ] || [ "$_got" = 0x1 ]; then
			echo "  警告：/proc/iomem 读不到 Kernel $_k（要用 root 读），这一项没核对" >&2
		elif [ "$_got" = "$_want" ]; then
			printf '  %-22s 期望 %-8s 板上 %-8s %s\n' "Kernel $_k 大小" "$_want" "$_got" 一致
		else
			printf '  %-22s 期望 %-8s 板上 %-8s %s\n' "Kernel $_k 大小" "$_want" "$_got" 不同
			_iok=1
		fi
	done
	[ "$_iok" = 0 ]
}

# 小车的 AIN1/AIN2/BIN1/BIN2、PWMA/PWMB、STBY、编码器在 GPIO1_C0–C7、GPIO1_D0–D3
# （pinctrl 编号 48–59）上，出厂时 RGB 屏（/syscon@ff000000/rgb，lcd-pins）占着这些脚：
# PWM 的 pinctrl 申请不到引脚，电机转不起来。
RGB_ON=0
check_rgb() {
	echo "# RGB 屏是否占着小车的引脚"
	_st=$(adb_ shell "cat $RGB_NODE 2>/dev/null" 2>/dev/null | tr -d '\000\r')
	# debugfs 已经挂着的话顺便列出引脚归属（不替你挂 debugfs）；$f 在板上展开
	# shellcheck disable=SC2016
	_pins=$(query 'for f in /sys/kernel/debug/pinctrl/*/pinmux-pins; do [ -f "$f" ] && grep -E "^pin (4[89]|5[0-9]) " "$f"; done 2>/dev/null')
	case "$_st" in
	okay | ok)
		RGB_ON=1
		echo "  ${RGB_NODE#/proc/device-tree}: $_st —— RGB 开着，占着 GPIO1_C0–C7、GPIO1_D0–D3"
		;;
	"")
		echo "  没有 ${RGB_NODE%/status} 节点，RGB 不占引脚"
		;;
	*)
		echo "  ${RGB_NODE#/proc/device-tree}: $_st —— RGB 已关闭"
		;;
	esac
	if [ -n "$_pins" ]; then
		echo "  引脚归属（debugfs pinmux-pins）："
		printf '%s\n' "$_pins" | sed 's/^/    /'
		if printf '%s\n' "$_pins" | grep -Eq 'rgb|lcd'; then
			RGB_ON=1
		fi
	fi
	[ "$RGB_ON" = 0 ] || rgb_steps
}

rgb_steps() {
	cat <<EOF
  需要手动关掉 RGB（本脚本不改；luckfox-config 会直接改写 boot 分区里的设备树）：
    1. adb shell                 进入板子的交互 shell（luckfox-config 是 dialog 菜单，要有终端）
    2. luckfox-config
    3. 依次选 1 Advanced Options → 7 RGB → 0 disable，在 "RGB Effective after restart" 上按 OK
    4. 按 Cancel 回到主菜单，再按 Cancel 退出 luckfox-config
    5. reboot
    6. 重启后再运行 firmware/install-stock.sh --check，这一项应显示 "RGB 已关闭"
  它把 rgb、panel、reserved-memory/linux,cma 三个节点设成 disabled，并在 /etc/luckfox.cfg 写
  RGB_ENABLE=0。以后要用屏幕，在同一个菜单选 1 enable 再重启。
EOF
}

have_dev=0
if [ "$CHECK" = 1 ]; then
	command -v adb >/dev/null 2>&1 || { echo "找不到 adb" >&2; exit 1; }
	[ "$(adb_ get-state 2>/dev/null)" = device ] || { echo "没有找到 adb 设备（adb devices）" >&2; exit 1; }
	have_dev=1
fi
if [ "$APPLY" = 1 ]; then
	echo "# 执行模式：会修改板子上的文件"
elif [ "$CHECK" = 1 ]; then
	echo "# 检查模式：只读检查板子，然后打印将要执行的命令"
else
	echo "# 预演模式：只打印命令，不连接板子；--check 只读检查，--apply 执行"
fi

step "检查板子（只读）"
if [ "$have_dev" = 1 ]; then
	refuse=0
	krel=$(query 'uname -r')
	kver=$(query 'cat /proc/version')
	echo "uname -r: $krel"
	echo "/proc/version: $kver"
	if [ "$krel" != "$EXPECT_KREL" ]; then
		echo "错误：内核版本不是 $EXPECT_KREL，预编译模块不能用（见 firmware/README.md 的自编镜像路线）" >&2
		refuse=1
	fi
	case "$kver" in
	*"$EXPECT_KVER"*) echo "内核构建号和时间与出厂镜像一致" ;;
	*) echo "警告：内核构建号和时间与出厂镜像（$EXPECT_KVER）不同" >&2 ;;
	esac
	check_kernel || refuse=1
	check_rgb
	if [ "$refuse" = 1 ]; then
		echo
		echo "拒绝安装：板上内核和编模块用的参考内核不一致，什么都没改。" >&2
		echo "把上面的输出和 .work/kallsyms-mismatch.txt 交给维护 firmware/ 的人。" >&2
		exit 1
	fi
	if [ "$RGB_ON" = 1 ]; then
		echo "检查结果：可以安装；但 RGB 还开着，装完后按上面的步骤关掉 RGB 并重启，电机才能用"
	else
		echo "检查结果：可以安装"
	fi
else
	echo "（预演模式不连接板子。--check/--apply 会先核对板上 /proc/kallsyms，期望："
	if [ -f "$EXPECT_FILE" ]; then
		for s in $KEY_SYMS symbols; do
			printf '   %-22s %s\n' "$s" "$(expect_val "$s")"
		done
	else
		echo "   缺少 $EXPECT_FILE，先运行 firmware/kernel/build-modules.sh"
	fi
	echo " 不一致就拒绝安装；还会检查 RGB 屏是否占着小车的引脚。）"
fi

if want modules; then
	step "内核模块 -> $KO_DST"
	ls "$KO_SRC"/*.ko >/dev/null 2>&1 || { echo "缺少 $KO_SRC/*.ko，先运行 firmware/kernel/build-modules.sh" >&2; exit 1; }
	bsh "mkdir -p $KO_DST"
	# kernel.expect 给 S35foxcar-modules 开机加载前核对内核用
	for f in "$KO_SRC"/*.ko "$KO_SRC/SHA256SUMS" "$EXPECT_FILE"; do
		push "$f" "$KO_DST/"
	done
	echo "# 核对板上文件的 sha256"
	if [ "$APPLY" = 1 ]; then
		remote=$(adb_ shell "cd $KO_DST && sha256sum *.ko" | tr -d '\r' | sort -k2)
		if [ "$remote" = "$(sort -k2 "$KO_SRC/SHA256SUMS")" ]; then
			echo "  sha256 一致"
		else
			echo "  sha256 不一致" >&2
			exit 1
		fi
	else
		echo "adb shell 'cd $KO_DST && sha256sum *.ko'   # 和 $KO_SRC/SHA256SUMS 比较"
	fi
fi

if want bluez; then
	step "bluetoothd（带 input/hog 插件）"
	if [ -f "$BZ_SRC/bluetoothd" ]; then
		# 新 bluetoothd 依赖的库必须在板上都有
		libs=$(sed -n 's/^bluetoothd NEEDED: //p' "$BZ_SRC/BUILDINFO.txt")
		echo "# 依赖：$libs"
		if [ "$have_dev" = 1 ]; then
			for l in $libs; do
				if [ -z "$(query "ls /lib/$l /usr/lib/$l 2>/dev/null")" ]; then
					echo "错误：板上没有 $l，不能替换 bluetoothd" >&2
					[ "$APPLY" = 1 ] && exit 1
				fi
			done
		fi
		bsh "[ -f /usr/libexec/bluetooth/bluetoothd.stock ] || cp -a /usr/libexec/bluetooth/bluetoothd /usr/libexec/bluetooth/bluetoothd.stock"
		push "$BZ_SRC/bluetoothd" /usr/libexec/bluetooth/bluetoothd.foxcar
		bsh "chmod 755 /usr/libexec/bluetooth/bluetoothd.foxcar && mv -f /usr/libexec/bluetooth/bluetoothd.foxcar /usr/libexec/bluetooth/bluetoothd"
		[ -f "$BZ_SRC/btmon" ] && push "$BZ_SRC/btmon" /usr/bin/btmon && bsh "chmod 755 /usr/bin/btmon"
		echo "# 还原：adb shell 'cp -a /usr/libexec/bluetooth/bluetoothd.stock /usr/libexec/bluetooth/bluetoothd'"
	else
		echo "（没有 $BZ_SRC/bluetoothd，跳过；先运行 firmware/buildroot/build-bluez.sh）"
	fi
fi

if want scripts; then
	step "板端脚本 -> /usr/bin"
	for f in foxcar-wifi foxcar-bt foxcar-udisk; do
		push "$FW_DIR/overlay/usr/bin/$f" "/usr/bin/$f"
	done
	bsh "chmod 755 /usr/bin/foxcar-wifi /usr/bin/foxcar-bt /usr/bin/foxcar-udisk"
fi

if want init; then
	step "启动脚本 -> /etc/init.d"
	for f in S35foxcar-modules S98foxcar-net S99foxcar; do
		push "$FW_DIR/overlay/etc/init.d/$f" "/etc/init.d/$f"
	done
	bsh "chmod 755 /etc/init.d/S35foxcar-modules /etc/init.d/S98foxcar-net /etc/init.d/S99foxcar"
fi

if want config; then
	step "配置文件"
	bsh "mkdir -p /etc/bluetooth /etc/default"
	for f in main.conf input.conf; do
		bsh "[ ! -f /etc/bluetooth/$f ] || [ -f /etc/bluetooth/$f.orig ] || cp -a /etc/bluetooth/$f /etc/bluetooth/$f.orig"
		push "$FW_DIR/overlay/etc/bluetooth/$f" "/etc/bluetooth/$f"
	done
	push "$FW_DIR/overlay/etc/default/foxcar" /tmp/foxcar.default
	bsh "[ -f /etc/default/foxcar ] || cp /tmp/foxcar.default /etc/default/foxcar; rm -f /tmp/foxcar.default"
	bsh "mkdir -p /etc/udev/rules.d /mnt/udisk"
	push "$FW_DIR/overlay/etc/udev/rules.d/61-foxcar-udisk.rules" /etc/udev/rules.d/61-foxcar-udisk.rules
	bsh "udevadm control --reload-rules 2>/dev/null || true"
fi

if want dtbo; then
	step "设备树覆盖层（动态加载，不改 boot 分区）"
	bsh "mkdir -p /mnt/cfg/dtbo"
	push "$FW_DIR/dts/foxcar-pins.dts" /mnt/cfg/dtbo/foxcar-pins.dts
fi

if want daemon; then
	step "守护进程和网页"
	if [ -x "$DIST/bin/foxcar" ]; then
		push "$DIST/bin/foxcar" /usr/bin/foxcar.new
		bsh "chmod 755 /usr/bin/foxcar.new && mv -f /usr/bin/foxcar.new /usr/bin/foxcar"
		if [ -f "$DIST/bin/foxcar-bench" ]; then
			push "$DIST/bin/foxcar-bench" /usr/bin/foxcar-bench
			bsh "chmod 755 /usr/bin/foxcar-bench"
		fi
		bsh "rm -rf /usr/share/foxcar/web && mkdir -p /usr/share/foxcar/web"
		for f in "$DIST"/web/*; do
			push "$f" /usr/share/foxcar/web/
		done
		push "$DIST/foxcar.conf.example" /etc/foxcar.conf.example
		bsh "[ -f /etc/foxcar.conf ] || cp /etc/foxcar.conf.example /etc/foxcar.conf"
	else
		echo "（没有 $DIST/bin/foxcar，跳过；先在 onboard/ 执行 make dist）"
	fi
fi

step "数据目录"
bsh "mkdir -p /opt/foxcar/data /userdata/foxcar"
bsh "sync"

step "完成。没有重启。下一步（建议先手动验证再重启）："
if [ "$RGB_ON" = 1 ]; then
	echo "  先关掉 RGB（否则 PWM 申请不到引脚）："
	rgb_steps
	echo "  关掉 RGB 并重启之后："
fi
cat <<EOF
  adb shell '/etc/init.d/S35foxcar-modules start; /etc/init.d/S35foxcar-modules status; ls -l /dev/uhid'
  adb shell '/etc/init.d/S40bluetoothd restart'
  adb shell 'mkdir -p /sys/kernel/config/device-tree/overlays/foxcar-pins && dtc -I dts -O dtb /mnt/cfg/dtbo/foxcar-pins.dts > /sys/kernel/config/device-tree/overlays/foxcar-pins/dtbo && cat /sys/kernel/config/device-tree/overlays/foxcar-pins/status'
  adb shell 'ls -l /sys/class/pwm/'
  adb shell '/etc/init.d/S99foxcar start; sleep 3; tail -20 /var/log/foxcar.log'
  确认无误后自己重启：adb shell reboot
EOF

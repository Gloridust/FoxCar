#!/bin/sh
# 用 SDK 自带的 Buildroot 2023.02.6 和出厂镜像同一份 luckfox_pico_w_defconfig，
# 加上 buildroot/foxcar.config，只编 bluez5_utils（BlueZ 5.65）及其依赖，
# 得到带 input/hog 插件的 bluetoothd 和 btmon，放到 firmware/prebuilt/bluez-5.65/。
#
# 出厂镜像（不重刷系统）直接替换 /usr/libexec/bluetooth/bluetoothd 即可，
# 依赖的 libglib-2.0、libdbus-1 等动态库和出厂的是同一份配置编出来的。
#
# 用法：firmware/buildroot/build-bluez.sh      （首次约 20–40 分钟，主要花在下载和 host-python3、glib 上）
# 下载缓存在 $WORK_DIR/br-dl，编译目录 $WORK_DIR/br-out。
set -eu

if [ "${1:-}" = "--inner" ]; then
	# ---------------- 以下在容器内运行 ----------------
	jobs=$2
	br=/work/buildroot/buildroot-2023.02.6
	out=/work/br-out
	export BR2_DL_DIR=/work/br-dl
	mkdir -p "$BR2_DL_DIR"
	make -C "$br" O="$out" BR2_DEFCONFIG="$out/foxcar_w_defconfig" defconfig >"$out/defconfig.log" 2>&1 ||
		{ cat "$out/defconfig.log"; exit 1; }
	for sym in BR2_PACKAGE_BLUEZ5_UTILS_PLUGINS_HID BR2_PACKAGE_BLUEZ5_UTILS_PLUGINS_HOG BR2_PACKAGE_BLUEZ5_UTILS_MONITOR; do
		grep -q "^$sym=y" "$out/.config" || { echo "错误：$sym 没有生效" >&2; exit 1; }
	done
	echo "==> make bluez5_utils（日志 $out/build.log）"
	make -C "$br" O="$out" BR2_JLEVEL="$jobs" bluez5_utils >"$out/build.log" 2>&1 ||
		{ tail -60 "$out/build.log"; exit 1; }
	grep -q -- "--enable-hid" "$out/build/bluez5_utils-5.65/config.log" ||
		{ echo "错误：bluez 没有用 --enable-hid 配置" >&2; exit 1; }
	pre=$out/foxcar-prebuilt
	rm -rf "$pre" && mkdir -p "$pre"
	cp "$out/target/usr/libexec/bluetooth/bluetoothd" "$out/target/usr/bin/btmon" "$pre/"
	cd "$pre"
	# 内置插件列表（strip 前从符号表取）；input、hog 必须在
	plugins=$(nm bluetoothd | sed -n 's/.* __bluetooth_builtin_//p' | sort | tr '\n' ' ')
	case " $plugins " in
	*" input "*" hog "* | *" hog "*" input "*) ;;
	*) echo "错误：bluetoothd 里没有 input/hog 插件：$plugins" >&2; exit 1 ;;
	esac
	# 只编了单个包，Buildroot 的 target-finalize 没跑，这里按它的方式 strip
	for f in bluetoothd btmon; do
		arm-rockchip830-linux-uclibcgnueabihf-strip --remove-section=.comment --remove-section=.note "$f"
	done
	sha256sum bluetoothd btmon >SHA256SUMS
	{
		echo "source: buildroot-2023.02.6（luckfox-pico SDK $3 sysdrv/tools/board/buildroot）"
		echo "defconfig: luckfox_pico_w_defconfig + firmware/buildroot/foxcar.config"
		echo "bluez configure: $(grep -o -- '--enable-hid\|--enable-hog\|--enable-monitor' "$out/build/bluez5_utils-5.65/config.log" | sort -u | tr '\n' ' ')"
		echo "bluetoothd builtin plugins: $plugins"
		for f in bluetoothd btmon; do
			echo "$f NEEDED: $(readelf -d "$f" | sed -n 's/.*(NEEDED).*\[\(.*\)\]/\1/p' | tr '\n' ' ')"
			echo "$f interpreter: $(readelf -l "$f" | sed -n 's/.*interpreter: \(.*\)]/\1/p')"
		done
		# 这些库在出厂镜像上必须存在（install-stock.sh 会在板上逐个检查）
		echo "target libs built alongside: $(cd "$out/target" && find lib usr/lib -maxdepth 1 -name '*.so.*' 2>/dev/null | sort | tr '\n' ' ')"
	} >BUILDINFO.txt
	exit 0
fi

# ---------------- 以下在 PC 上运行 ----------------
. "$(dirname "$0")/../docker/env.sh"
fw_docker_image
c=$STOCK_SDK_COMMIT
git -C "$SDK_DIR" cat-file -e "$c^{commit}" 2>/dev/null ||
	fw_die "SDK 里没有提交 $c，先执行：git -C $SDK_DIR fetch --shallow-since=2025-05-01 origin main"
brd=sysdrv/tools/board/buildroot
br=$WORK_DIR/buildroot/buildroot-2023.02.6
out=$WORK_DIR/br-out
if [ ! -f "$br/Makefile" ]; then
	fw_log "解压 SDK 自带的 buildroot-2023.02.6"
	mkdir -p "$WORK_DIR/buildroot"
	git -C "$SDK_DIR" show "$c:$brd/buildroot-2023.02.6.tar.gz" | tar -xz -C "$WORK_DIR/buildroot"
fi
# 和 SDK 的 sysdrv/Makefile（buildroot_create）一样放入 Luckfox 的配置和补丁，取出厂镜像那个提交的版本
git -C "$SDK_DIR" show "$c:$brd/luckfox_pico_w_defconfig" >"$br/configs/luckfox_pico_w_defconfig"
git -C "$SDK_DIR" show "$c:$brd/busybox.config" >"$br/package/busybox/busybox.config"
for sub in hcitool_patch:bluez5_utils mpv_patch:mpv busybox_patch:busybox; do
	src=${sub%%:*}
	pkg=${sub#*:}
	git -C "$SDK_DIR" ls-tree --name-only "$c" "$brd/$src/" | while read -r p; do
		git -C "$SDK_DIR" show "$c:$p" >"$br/package/$pkg/$(basename "$p")"
	done
done
mkdir -p "$out"
{
	cat "$br/configs/luckfox_pico_w_defconfig"
	echo
	cat "$FW_DIR/buildroot/foxcar.config"
	echo
	echo '# 工具链在容器里挂在 /opt/toolchain（SDK 原配置是相对路径）'
	echo 'BR2_TOOLCHAIN_EXTERNAL_PATH="/opt/toolchain"'
} >"$out/foxcar_w_defconfig"

# shellcheck disable=SC2153 # JOBS 在 env.sh 里定义
fw_docker_run sh /fw/buildroot/build-bluez.sh --inner "$JOBS" "$(git -C "$SDK_DIR" rev-parse "$c")"

dest=$FW_DIR/prebuilt/bluez-5.65
mkdir -p "$dest"
cp "$out/foxcar-prebuilt/bluetoothd" "$out/foxcar-prebuilt/btmon" \
	"$out/foxcar-prebuilt/SHA256SUMS" "$out/foxcar-prebuilt/BUILDINFO.txt" "$dest/"
fw_log "输出在 $dest"
cat "$dest/BUILDINFO.txt"

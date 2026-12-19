#!/bin/sh
# 在 Docker 里编译并验证设备树改动：
#   1. 出厂镜像：foxcar-pins.dts（和板上一样只用 dtc，不经过预处理器）编成 .dtbo，
#      用 fdtoverlay 合并到出厂配置编出的 rv1106g-luckfox-pico-ultra-w.dtb（build-modules.sh 的参考树），
#      确认两个 PWM 已启用、引脚正确，并列出小车引脚的占用情况；再叠加 foxcar-rgb-off.dts 确认没有冲突。
#   2. 自编镜像：SDK 当前版本的 rv1106g-luckfox-pico-ultra.dts 末尾 #include foxcar-board.dtsi，
#      按内核的方式预处理后编译，做同样的检查。
# 编好的 foxcar-pins.dtbo 放到 firmware/prebuilt/dtbo/（手动通过 configfs 加载时用）。
#
# 用法：firmware/dts/check-dtbo.sh   （先跑过 firmware/kernel/build-modules.sh）
set -eu

if [ "${1:-}" = "--inner" ]; then
	# ---------------- 以下在容器内运行 ----------------
	out=/work/dts
	mkdir -p "$out"
	cd "$out"
	echo "==> 出厂镜像：动态覆盖层"
	base=/work/kbuild/stock/arch/arm/boot/dts/rv1106g-luckfox-pico-ultra-w.dtb
	[ -f "$base" ] || { echo "缺少 $base，先运行 firmware/kernel/build-modules.sh" >&2; exit 1; }
	if fdtget -l "$base" / | grep -qx __symbols__; then
		echo "  出厂 DTB 带 __symbols__"
	else
		echo "  出厂 DTB 不带 __symbols__（覆盖层必须用 &{/路径}）"
	fi
	dtc -q -I dts -O dtb -o foxcar-pins.dtbo /fw/dts/foxcar-pins.dts
	dtc -q -I dts -O dtb -o foxcar-rgb-off.dtbo /fw/dts/foxcar-rgb-off.dts
	cp foxcar-pins.dtbo /dest/foxcar-pins.dtbo
	fdtoverlay -i "$base" -o stock+pins.dtb foxcar-pins.dtbo
	for n in /pwm@ff490000 /pwm@ff490010; do
		echo "  $n status: $(fdtget stock+pins.dtb "$n" status)"
	done
	dtc -q -I dtb -O dts -o stock+pins.dts stock+pins.dtb
	python3 /fw/dts/pins.py stock+pins.dts --expect-pwm
	echo "==> 出厂镜像：再关闭 RGB 后"
	fdtoverlay -i "$base" -o stock+pins+rgboff.dtb foxcar-pins.dtbo foxcar-rgb-off.dtbo
	dtc -q -I dtb -O dts -o stock+pins+rgboff.dts stock+pins+rgboff.dtb
	python3 /fw/dts/pins.py stock+pins+rgboff.dts --expect-pwm --expect-rgb-off

	echo "==> 自编镜像：rv1106g-luckfox-pico-ultra.dts + foxcar-board.dtsi"
	k=/ksrc
	{
		echo '#include "rv1106g-luckfox-pico-ultra.dts"'
		echo '#include "/fw/dts/foxcar-board.dtsi"'
	} >custom.dts
	cpp -nostdinc -undef -D__DTS__ -x assembler-with-cpp \
		-I "$k/arch/arm/boot/dts" -I "$k/scripts/dtc/include-prefixes" -I "$k/include" \
		-o custom.pp.dts custom.dts
	dtc -q -@ -I dts -O dtb -i "$k/arch/arm/boot/dts" -o custom.dtb custom.pp.dts
	dtc -q -I dtb -O dts -o custom.out.dts custom.dtb
	python3 /fw/dts/pins.py custom.out.dts --expect-pwm --expect-rgb-off
	exit 0
fi

# ---------------- 以下在 PC 上运行 ----------------
. "$(dirname "$0")/../docker/env.sh"
fw_docker_image
dest=$FW_DIR/prebuilt/dtbo
mkdir -p "$dest"
FW_DOCKER_ARGS="-v $SDK_DIR/sysdrv/source/kernel:/ksrc:ro -v $dest:/dest" \
	fw_docker_run sh /fw/dts/check-dtbo.sh --inner
fw_log "foxcar-pins.dtbo 在 $dest"

#!/bin/sh
# 给出厂镜像（Luckfox_Pico_Ultra_W_EMMC_250607，内核 5.10.160）编译补充模块，
# 结果放到 firmware/prebuilt/5.10.160/。全部在 Docker 里完成。
#
# 做法（为什么这样做见 firmware/prebuilt/5.10.160/README.md）：
#   1. 从 SDK 导出出厂镜像对应提交（$STOCK_SDK_COMMIT）的内核源码。
#   2. 参考树：出厂配置 = defconfig + rv1106-bt.config + kernel/stock-board.config，
#      完整编译 vmlinux 和模块。stock-board.config 去掉了出厂内核编译之后才加进
#      defconfig 的 SND_USB_AUDIO，这样参考树的代码段和板上 /proc/kallsyms 完全一致。
#   3. 模块树：再合并 kernel/foxcar-modules.config（只多出 =m），完整编译 vmlinux 和模块。
#   4. 两棵树的 System.map、vmlinux.symvers、modules.builtin 必须逐字节相同，
#      证明加模块没有改动内核本体；然后核对每个新模块的未定义符号都能由
#      出厂内核或同批模块提供。
#   5. 新增的模块 strip --strip-debug 后复制到 prebuilt，并生成 vermagic、依赖、sha256 清单，
#      以及出厂内核指纹 kernel.expect（install-stock.sh --check 拿它和板子比较）。
#   6. 设置了 BOARD_KALLSYMS（板上 cat /proc/kallsyms 的输出）时，逐个符号核对参考树
#      和板子的代码段布局，不一致就失败。
#
# 用法：firmware/kernel/build-modules.sh        增量编译（首次约 15–20 分钟）
#       CLEAN=1 firmware/kernel/build-modules.sh 删掉两棵编译树重来
#       BOARD_KALLSYMS=kallsyms.txt firmware/kernel/build-modules.sh  顺便和板子核对
set -eu

# 两棵树都用固定的构建信息，保证可复现、可逐字节比较
KB_ARGS="LOCALVERSION= KBUILD_BUILD_VERSION=13 KBUILD_BUILD_USER=foxcar KBUILD_BUILD_HOST=foxcar"
KB_TIMESTAMP="Mon Jun 9 17:15:47 CST 2025"

if [ "${1:-}" = "--inner" ]; then
	# ---------------- 以下在容器内运行 ----------------
	jobs=$2
	cross=arm-rockchip830-linux-uclibcgnueabihf-
	stock=/work/kbuild/stock
	mods=/work/kbuild/foxcar-modules
	dest=/dest
	kmake() {
		_o=$1
		shift
		# shellcheck disable=SC2086
		make -C /ksrc O="$_o" ARCH=arm CROSS_COMPILE=$cross $KB_ARGS \
			KBUILD_BUILD_TIMESTAMP="$KB_TIMESTAMP" "$@"
	}
	die() {
		echo "错误：$*" >&2
		exit 1
	}

	# 生成 .config：defconfig，再用 merge_config.sh 合并 rv1106-bt.config 和给出的片段
	# （SDK 编内核也是 defconfig + 片段），olddefconfig 之后逐项核对片段原样生效
	mkconfig() {
		_o=$1
		shift
		mkdir -p "$_o"
		kmake "$_o" -s luckfox_rv1106_linux_defconfig >/dev/null
		# merge_config.sh 在当前目录建临时文件，先切到可写的输出目录
		(cd "$_o" && ARCH=arm CROSS_COMPILE=$cross /ksrc/scripts/kconfig/merge_config.sh -m -O "$_o" \
			"$_o/.config" /ksrc/arch/arm/configs/rv1106-bt.config "$@" >"$_o.merge.log" 2>&1) ||
			{ cat "$_o.merge.log"; die "merge_config 失败"; }
		kmake "$_o" -s olddefconfig >/dev/null
		for _f in "$@"; do
			sed -n -e 's/^\(CONFIG_[A-Za-z0-9_]*\)=\(.*\)$/\1 \2/p' \
				-e 's/^# \(CONFIG_[A-Za-z0-9_]*\) is not set$/\1 n/p' "$_f" >/tmp/wanted
			while read -r sym want; do
				got=$(sed -n "s/^$sym=//p" "$_o/.config")
				[ -n "$got" ] || got=n
				[ "$got" = "$want" ] || die "$(basename "$_f")：$sym 期望 $want，实际 $got"
			done </tmp/wanted
		done
	}

	echo "==> 参考树（出厂配置：defconfig + rv1106-bt.config + stock-board.config）"
	mkconfig "$stock" /fw/kernel/stock-board.config
	kmake "$stock" -j"$jobs" vmlinux modules rv1106g-luckfox-pico-ultra-w.dtb >"$stock.log" 2>&1 ||
		{ tail -40 "$stock.log"; die "参考树编译失败，日志 $stock.log"; }

	echo "==> 模块树（出厂配置 + foxcar-modules.config）"
	mkconfig "$mods" /fw/kernel/stock-board.config /fw/kernel/foxcar-modules.config
	kmake "$mods" -j"$jobs" vmlinux modules >"$mods.log" 2>&1 ||
		{ tail -40 "$mods.log"; die "模块树编译失败，日志 $mods.log"; }

	echo "==> 核对内核本体没有变化"
	for f in System.map vmlinux.symvers modules.builtin; do
		cmp -s "$stock/$f" "$mods/$f" || die "$f 不一致：加模块改动了内核本体"
		echo "  一致：$f（sha256 $(sha256sum <"$stock/$f" | cut -c1-16)…）"
	done
	grep '^CONFIG_' "$stock/.config" | sort >/tmp/stock.cfg
	grep '^CONFIG_' "$mods/.config" | sort >/tmp/mods.cfg
	[ -z "$(comm -23 /tmp/stock.cfg /tmp/mods.cfg)" ] || die "出厂配置里有选项被改掉"

	echo "==> 出厂内核指纹"
	awk -f /fw/kernel/kallsyms-norm.awk "$stock/System.map" | LC_ALL=C sort >/tmp/text.norm
	mapaddr() { awk -v n="$1" '$3 == n { print $1; exit }' "$stock/System.map"; }
	{
		echo "# 出厂内核指纹：install-stock.sh --check 拿它和板子比较，任何一项不同就拒绝安装。"
		echo "# 由 firmware/kernel/build-modules.sh 从参考树的 System.map 生成，不要手改。"
		echo "#   五个符号地址、symbols、sha256：和 /proc/kallsyms 比（规整方法见 kernel/kallsyms-norm.awk，"
		echo "#     symbols 是规整后的内核代码符号个数，sha256 是规整并 LC_ALL=C 排序后的全表）"
		echo "#   code_size = __init_begin - _text（代码 + 只读数据）：/proc/iomem 里 Kernel code 的大小"
		echo "#   data_size = _end - _sdata（数据 + bss）：/proc/iomem 里 Kernel data 的大小"
		for sym in _stext crypto_alloc_shash input_register_device hci_register_dev _etext; do
			a=$(awk -v n="$sym" '$3 == n { print $1; exit }' /tmp/text.norm)
			[ -n "$a" ] || die "参考树 System.map 里没有 $sym"
			echo "$sym $a"
		done
		echo "symbols $(wc -l </tmp/text.norm)"
		echo "sha256 $(sha256sum </tmp/text.norm | cut -d' ' -f1)"
		printf 'code_size 0x%x\n' $((0x$(mapaddr __init_begin) - 0x$(mapaddr _text)))
		printf 'data_size 0x%x\n' $((0x$(mapaddr _end) - 0x$(mapaddr _sdata)))
	} >/tmp/kernel.expect
	sed 's/^/  /' /tmp/kernel.expect
	if [ -f /board-kallsyms ]; then
		echo "==> 和板上 /proc/kallsyms 逐个符号核对"
		sh /fw/kernel/compare-kallsyms.sh "$stock/System.map" /board-kallsyms ||
			die "参考树和板上 /proc/kallsyms 不一致，不能拿它编模块"
	fi

	echo "==> 收集新增模块"
	# 新增模块 = 模块树的 modules.order 减去参考树的
	sort "$stock/modules.order" >/tmp/stock.order
	sort "$mods/modules.order" >/tmp/mods.order
	comm -13 /tmp/stock.order /tmp/mods.order >/tmp/new.order
	[ -s /tmp/new.order ] || die "没有新增模块"
	rm -f "$dest"/*.ko
	: >/tmp/new.ko
	while read -r o; do
		# 5.10 的 modules.order 每行是 dir/name.ko，旧内核是 dir/name.o，都兼容
		ko=${o%.o}
		ko=${ko%.ko}.ko
		ko=${ko#kernel/}
		name=$(basename "$ko")
		"${cross}strip" --strip-debug -o "$dest/$name" "$mods/$ko"
		echo "$name" >>/tmp/new.ko
	done </tmp/new.order

	echo "==> 核对未定义符号"
	# 出厂内核导出的符号 + 同批新模块导出的符号
	awk '{print $2}' "$stock/vmlinux.symvers" >/tmp/provided
	while read -r o; do
		mpath=${o%.o}
		mpath=${mpath%.ko}
		mpath=${mpath#kernel/}
		awk -v m="$mpath" '$3 == m {print $2}' "$mods/Module.symvers"
	done </tmp/new.order >>/tmp/provided
	sort -u /tmp/provided -o /tmp/provided
	missing=0
	while read -r name; do
		"${cross}nm" -u "$dest/$name" | awk '{print $2}' | sort -u >/tmp/undef
		comm -23 /tmp/undef /tmp/provided >/tmp/miss
		if [ -s /tmp/miss ]; then
			echo "  $name 缺符号：$(tr '\n' ' ' </tmp/miss)"
			missing=1
		fi
	done </tmp/new.ko
	[ "$missing" -eq 0 ] || die "有模块引用了出厂内核没有导出的符号"
	echo "  全部未定义符号都由出厂内核或同批模块提供"

	echo "==> 生成清单"
	(
		cd "$dest"
		# shellcheck disable=SC2046 # 文件名里没有空格
		sha256sum $(cat /tmp/new.ko) >SHA256SUMS
		{
			printf '%-20s %-8s %-34s %s\n' "模块" "大小" "vermagic" "depends"
			while read -r name; do
				printf '%-20s %-8s %-34s %s\n' "$name" "$(wc -c <"$name")" \
					"$(modinfo -F vermagic "$name")" "$(modinfo -F depends "$name")"
			done </tmp/new.ko
		} >MODULES.txt
		cp "$mods/.config" config-5.10.160-foxcar-modules
		cp /tmp/kernel.expect kernel.expect
		comm -13 /tmp/stock.cfg /tmp/mods.cfg >config.diff
		# 参考树（出厂配置）会编出的模块清单：和板上 ls /oem/usr/ko 对比，确认配置一致
		sed -e 's,.*/,,' -e 's,\.o$,.ko,' "$stock/modules.order" | sort >stock-modules.txt
		{
			echo "source: luckfox-pico SDK $(cat /tmp/commit) sysdrv/source/kernel"
			echo "config: luckfox_rv1106_linux_defconfig + rv1106-bt.config + firmware/kernel/stock-board.config + firmware/kernel/foxcar-modules.config"
			echo "toolchain: $("${cross}gcc" --version | head -1)"
			echo "kernel: $(cat "$mods/include/config/kernel.release")"
			echo "vermagic: $(modinfo -F vermagic "$(head -1 /tmp/new.ko)")"
			echo "CONFIG_MODVERSIONS: $(grep -q '^CONFIG_MODVERSIONS=y' "$mods/.config" && echo y || echo n)"
			echo "System.map sha256 (stock == foxcar-modules): $(sha256sum <"$stock/System.map" | cut -d' ' -f1)"
			echo "vmlinux.symvers sha256 (stock == foxcar-modules): $(sha256sum <"$stock/vmlinux.symvers" | cut -d' ' -f1)"
			echo "kernel fingerprint (kernel.expect): $(grep -v '^#' /tmp/kernel.expect | tr '\n' ' ')"
			if [ -f /board-kallsyms ]; then
				echo "board /proc/kallsyms: identical ($(awk -f /fw/kernel/kallsyms-norm.awk /board-kallsyms | wc -l) symbols)"
			fi
		} >BUILDINFO.txt
	)
	cp "$stock/System.map" /work/kbuild/System.map-stock
	echo "==> 完成：$(wc -l </tmp/new.ko) 个模块"
	cat "$dest/MODULES.txt"
	exit 0
fi

# ---------------- 以下在 PC 上运行 ----------------
. "$(dirname "$0")/../docker/env.sh"
fw_docker_image
ksrc=$(fw_kernel_src "$STOCK_SDK_COMMIT")
dest=$FW_DIR/prebuilt/5.10.160
mkdir -p "$dest" "$WORK_DIR/kbuild"
if [ "${CLEAN:-0}" = 1 ]; then
	rm -rf "$WORK_DIR/kbuild/stock" "$WORK_DIR/kbuild/foxcar-modules"
fi
full=$(git -C "$SDK_DIR" rev-parse "$STOCK_SDK_COMMIT" 2>/dev/null || echo "$STOCK_SDK_COMMIT")
echo "$full" >"$WORK_DIR/kbuild/commit"
board=
if [ -n "${BOARD_KALLSYMS:-}" ]; then
	[ -f "$BOARD_KALLSYMS" ] || fw_die "找不到 BOARD_KALLSYMS=$BOARD_KALLSYMS"
	board="-v $(cd "$(dirname "$BOARD_KALLSYMS")" && pwd)/$(basename "$BOARD_KALLSYMS"):/board-kallsyms:ro"
fi
# shellcheck disable=SC2153 # JOBS 在 env.sh 里定义
FW_DOCKER_ARGS="-v $ksrc:/ksrc:ro -v $dest:/dest -v $WORK_DIR/kbuild/commit:/tmp/commit:ro $board" \
	fw_docker_run sh /fw/kernel/build-modules.sh --inner "$JOBS"
fw_log "模块在 $dest"

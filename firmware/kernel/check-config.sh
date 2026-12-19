#!/bin/sh
# 核对内核配置片段：在 Docker 里按 SDK 的方式合并
#   luckfox_rv1106_linux_defconfig + rv1106-bt.config [+ stock-board.config] + <片段>
# （merge_config.sh -m，再 make olddefconfig），然后逐项检查片段里的每个符号是否原样保留。
#
# 用法：
#   firmware/kernel/check-config.sh
#       两项都查：
#       1) foxcar.config         对 SDK 当前检出的内核（$SDK_DIR，自定义固件用）
#       2) foxcar-modules.config 对出厂镜像对应提交的内核（$STOCK_SDK_COMMIT，出厂镜像加模块用），
#          出厂配置 = defconfig + rv1106-bt.config + stock-board.config（和 build-modules.sh 一致）；
#          并额外检查：和出厂配置相比，除了片段允许的 bool 以外没有新增或改动任何 =y 选项
#   firmware/kernel/check-config.sh <片段文件> <内核源码目录>
#
# 合并后的完整 .config 留在 $WORK_DIR/kcheck/<名字>/.config，方便查看。
set -eu

if [ "${1:-}" = "--inner" ]; then
	# ---------------- 以下在容器内运行 ----------------
	shift
	# basefrag：出厂配置的修正片段（stock-board.config），没有就是空
	name=$1 frag=$2 stockcmp=$3 basefrag=${4:-}
	out=/work/kcheck/$name
	cross=arm-rockchip830-linux-uclibcgnueabihf-
	# 生成 defconfig + rv1106-bt.config + 片段 的 .config 到目录 $1
	mkcfg() {
		_o=$1
		shift
		rm -rf "$_o"
		mkdir -p "$_o"
		make -s -C /ksrc O="$_o" ARCH=arm CROSS_COMPILE=$cross luckfox_rv1106_linux_defconfig >/dev/null
		# merge_config.sh 在当前目录建临时文件，先切到可写的输出目录
		(cd "$_o" && ARCH=arm CROSS_COMPILE=$cross /ksrc/scripts/kconfig/merge_config.sh -m -O "$_o" \
			"$_o/.config" /ksrc/arch/arm/configs/rv1106-bt.config "$@" >"$_o/merge.log" 2>&1) ||
			{ cat "$_o/merge.log"; exit 1; }
		make -s -C /ksrc O="$_o" ARCH=arm CROSS_COMPILE=$cross olddefconfig >/dev/null
	}
	# shellcheck disable=SC2086 # basefrag 为空时不传
	mkcfg "$out" $basefrag "$frag"
	cfg=$out/.config
	fail=0
	pass=0
	# 片段（和出厂修正片段）里的每一行 CONFIG_X=V 或 "# CONFIG_X is not set"
	# shellcheck disable=SC2086
	sed -n -e 's/^\(CONFIG_[A-Za-z0-9_]*\)=\(.*\)$/\1 \2/p' \
		-e 's/^# \(CONFIG_[A-Za-z0-9_]*\) is not set$/\1 n/p' $basefrag "$frag" >"$out/wanted.txt"
	while read -r sym want; do
		got=$(sed -n "s/^$sym=//p" "$cfg")
		[ -n "$got" ] || got=n
		if [ "$got" = "$want" ]; then
			pass=$((pass + 1))
			printf '  OK    %-36s %s\n' "$sym" "$got"
		else
			fail=$((fail + 1))
			printf '  FAIL  %-36s 期望 %s，实际 %s\n' "$sym" "$want" "$got"
		fi
	done <"$out/wanted.txt"
	echo "  $name：$pass 项通过，$fail 项失败"

	if [ "$stockcmp" = yes ]; then
		# 和出厂配置（不加片段）比较：不允许出现新的或改动的 =y
		base=/work/kcheck/$name-stock
		# shellcheck disable=SC2086
		mkcfg "$base" $basefrag
		grep '^CONFIG_' "$base/.config" | sort >"$out/stock.sorted"
		grep '^CONFIG_' "$cfg" | sort >"$out/merged.sorted"
		comm -13 "$out/stock.sorted" "$out/merged.sorted" >"$out/added.txt"
		comm -23 "$out/stock.sorted" "$out/merged.sorted" >"$out/removed.txt"
		# 片段里明确写成 =y 的 bool 只编进模块，允许
		allowed=$(sed -n 's/^\(CONFIG_[A-Za-z0-9_]*\)=y$/\1/p' "$frag" | tr '\n' ' ')
		bad=0
		while IFS= read -r line; do
			sym=${line%%=*}
			val=${line#*=}
			case "$val" in
			m) ;;
			*)
				case " $allowed " in
				*" $sym "*) ;;
				*)
					echo "  FAIL  内核本体被改动：$line"
					bad=$((bad + 1))
					;;
				esac
				;;
			esac
		done <"$out/added.txt"
		if [ -s "$out/removed.txt" ]; then
			echo "  FAIL  出厂配置里有这些选项被改掉了："
			sed 's/^/        /' "$out/removed.txt"
			bad=$((bad + 1))
		fi
		echo "  和出厂配置相比新增 $(wc -l <"$out/added.txt") 行（见 $out/added.txt）："
		sed 's/^/        /' "$out/added.txt"
		[ "$bad" -eq 0 ] && echo "  没有改动内核本体（新增的只有 =m 和片段里允许的 bool）"
		fail=$((fail + bad))
	fi
	[ "$fail" -eq 0 ]
	exit $?
fi

# ---------------- 以下在 PC 上运行 ----------------
. "$(dirname "$0")/../docker/env.sh"
fw_docker_image

run_check() { # 名字 片段 内核源码 是否和出厂比较 [出厂修正片段（容器内路径）]
	_name=$1 _frag=$2 _ksrc=$3 _cmp=$4 _base=${5:-}
	[ -f "$_frag" ] || fw_die "找不到片段 $_frag"
	[ -f "$_ksrc/Makefile" ] || fw_die "找不到内核源码 $_ksrc"
	_fragdir=$(cd "$(dirname "$_frag")" && pwd)
	fw_log "检查 $(basename "$_frag")${_base:+（出厂配置含 $(basename "$_base")）}，内核源码 $_ksrc"
	FW_DOCKER_ARGS="-v $_ksrc:/ksrc:ro -v $_fragdir:/frag:ro" \
		fw_docker_run sh /fw/kernel/check-config.sh --inner "$_name" "/frag/$(basename "$_frag")" "$_cmp" "$_base"
}

if [ $# -ge 2 ]; then
	run_check custom "$1" "$2" no
	exit 0
fi

rc=0
run_check custom "$FW_DIR/kernel/foxcar.config" "$SDK_DIR/sysdrv/source/kernel" no || rc=1
stock_src=$(fw_kernel_src "$STOCK_SDK_COMMIT")
run_check modules "$FW_DIR/kernel/foxcar-modules.config" "$stock_src" yes /fw/kernel/stock-board.config || rc=1
if [ $rc -eq 0 ]; then
	fw_log "全部通过"
else
	fw_log "有检查失败"
fi
exit $rc

#!/bin/sh
# install-stock.sh 的测试（firmware/test/run.sh 在容器里调用；在 PC 上直接运行也行）。
# 用假的 adb（只记录调用，按环境变量模拟板子的回答，不连接任何设备）检查：
#   - 预演模式完全不调用 adb；
#   - 内核指纹（/proc/kallsyms 的五个地址、全表个数和 sha256，/proc/iomem 的段大小）全部一致
#     才允许安装；任何一项不同都拒绝（退出码 1），而且拒绝时没有执行任何 push 或修改命令；
#   - RGB 开着时打印 luckfox-config 步骤，但不影响安装。
# 符号表是合成的：System.map 里故意带上 /proc/kallsyms 不会列出的符号（_text、数据段、
# 和 _etext 同地址的别名），kernel.expect 按 build-modules.sh 的方法从它生成，
# 以此检查 System.map 和 /proc/kallsyms 规整后能对上。
# 设置 BOARD_KALLSYMS（板上 cat /proc/kallsyms 的输出）时再加一项：用真的 prebuilt/5.10.160/kernel.expect
# 和这份板子符号表走一遍 --check，确认真板子能通过检查。
#
# 用法：firmware/test/install-stock-test.sh       VERBOSE=1 时每个用例都打印 install-stock.sh 的输出
#       BOARD_KALLSYMS=.work/board-snapshot/kallsyms.txt firmware/test/install-stock-test.sh
set -u

FW=$(cd "$(dirname "$0")/.." && pwd)
W=$(mktemp -d)
trap 'rm -rf "$W"' EXIT
fails=0
total=0

pass() {
	total=$((total + 1))
	echo "PASS  $*"
	[ "${VERBOSE:-0}" != 1 ] || sed 's/^/      | /' "$W/out.txt"
}
fail() {
	total=$((total + 1))
	fails=$((fails + 1))
	echo "FAIL  $*"
	sed 's/^/      | /' "$W/out.txt" | tail -30
}

# ---- 被测的 firmware/ 副本（install-stock.sh 按自己的位置找文件）----
R=$W/repo/firmware
mkdir -p "$R/prebuilt/5.10.160" "$W/bin"
cp -R "$FW/install-stock.sh" "$FW/kernel" "$FW/overlay" "$FW/dts" "$R/"
for m in hid uhid hidp; do
	echo "fake $m" >"$R/prebuilt/5.10.160/$m.ko"
done
(cd "$R/prebuilt/5.10.160" && sha256sum ./*.ko | sed 's,  \./,  ,' >SHA256SUMS)

# ---- 合成的参考内核 System.map 和板上 /proc/kallsyms ----
cat >"$W/System.map" <<'EOF'
b0008000 T _text
b0008000 T stext
b0008088 t __create_page_tables
b00081c0 T _stext
b00081c0 T __turn_mmu_on
b0100000 T crypto_alloc_shash
b0200000 T input_register_device
b0300000 T hci_register_dev
b0300100 t hci_static_helper
b03f06f0 T _etext
b03f06f0 T __kprobes_text_end
b03f1000 R __start_rodata
b0500000 r some_table
b0603000 T __init_begin
b0603460 T _sinittext
b0603470 t foo_init
b061b96c T _einittext
b061b96c T __init_marker
b0636000 D _sdata
b0640000 d some_data
b06bd8a0 B _end
EOF
# 板上的样子：只有代码段符号，CRLF 行尾（adb 的 pty），后面跟着模块符号
{
	grep -E ' (_stext|__turn_mmu_on|crypto_alloc_shash|input_register_device|hci_register_dev|hci_static_helper|_etext|_sinittext|foo_init|_einittext)$' "$W/System.map"
	printf 'af800000 t rk_dvbm_probe\t[rk_dvbm]\n'
	printf 'af800100 T rk_dvbm_link\t[rk_dvbm]\n'
} | sed 's/$/\r/' >"$W/kallsyms.good"
sed 's/^b0300000 T hci_register_dev/b0300004 T hci_register_dev/' "$W/kallsyms.good" >"$W/kallsyms.addr"
sed 's/^b0300100 t hci_static_helper/b0300104 t hci_static_helper/' "$W/kallsyms.good" >"$W/kallsyms.table"
sed 's/^[0-9a-f]\{8\}/00000000/' "$W/kallsyms.good" >"$W/kallsyms.zero"

# kernel.expect：和 build-modules.sh 同样的生成方法
awk -f "$FW/kernel/kallsyms-norm.awk" "$W/System.map" | LC_ALL=C sort >"$W/text.norm"
{
	echo "# 测试用"
	for s in _stext crypto_alloc_shash input_register_device hci_register_dev _etext; do
		echo "$s $(awk -v n="$s" '$3 == n { print $1; exit }' "$W/text.norm")"
	done
	echo "symbols $(wc -l <"$W/text.norm")"
	echo "sha256 $(sha256sum <"$W/text.norm" | cut -d' ' -f1)"
	echo "code_size 0x5fb000"
	echo "data_size 0x878a0"
} >"$R/prebuilt/5.10.160/kernel.expect"
cp "$W/text.norm" "$W/out.txt"
if [ "$(wc -l <"$W/text.norm")" -eq 10 ]; then
	pass "System.map 规整后剩 10 个符号（去掉 _text、数据段、_etext/_einittext 的别名）"
else
	fail "System.map 规整结果不对"
fi

printf '00000000-0fffffff : System RAM\n  00008000-00602fff : Kernel code\n  00636000-006bd89f : Kernel data\n' >"$W/iomem.good"
printf '00000000-0fffffff : System RAM\n  00008000-00602fff : Kernel code\n  00636000-006bd8ff : Kernel data\n' >"$W/iomem.bad"
printf '00000000-00000000 : System RAM\n  00000000-00000000 : Kernel code\n  00000000-00000000 : Kernel data\n' >"$W/iomem.zero"
printf 'pin 48 (gpio1-16): ff000000.syscon:rgb (GPIO UNCLAIMED) function lcd group lcd-pins\n' >"$W/pinmux.rgb"

# ---- 假的 adb ----
cat >"$W/bin/adb" <<'EOF'
#!/bin/sh
echo "adb $*" >>"$FAKE_ADB_LOG"
[ "$1" = "-s" ] && shift 2
case "$1" in
get-state) echo device ;;
push) ;;
shell)
	case "$2" in
	"uname -r") printf '%s\r\n' "${FAKE_KREL:-5.10.160}" ;;
	"cat /proc/version") printf 'Linux version 5.10.160 (hxj@luckfox) (gcc 8.3.0) #13 Mon Jun 9 17:15:47 CST 2025\r\n' ;;
	"cat /proc/kallsyms") cat "$FAKE_KALLSYMS" ;;
	"cat /proc/iomem") cat "$FAKE_IOMEM" ;;
	"cat /proc/device-tree/syscon@ff000000/rgb/status 2>/dev/null")
		[ -z "${FAKE_RGB:-}" ] || printf '%s\000' "$FAKE_RGB" ;;
	*pinmux-pins*) [ -z "${FAKE_PINMUX:-}" ] || cat "$FAKE_PINMUX" ;;
	"cd /oem/usr/ko/foxcar && sha256sum *.ko") cat "$FAKE_SUMS" ;;
	*"echo __rc="*) echo "__rc=0" ;;
	esac
	;;
esac
exit 0
EOF
chmod +x "$W/bin/adb"
export PATH="$W/bin:$PATH"
# 万一 PATH 没生效，--apply 用例会碰到真的板子：确认 adb 是替身再往下走
if [ "$(command -v adb)" != "$W/bin/adb" ]; then
	echo "adb 不是测试替身（$(command -v adb)），停止" >&2
	exit 1
fi
export FAKE_ADB_LOG="$W/adb.log"
export FAKE_SUMS="$R/prebuilt/5.10.160/SHA256SUMS"

# 用例：名字 期望退出码 [环境变量...] -- install-stock.sh 参数...
# 默认环境：符号表、iomem 都一致，RGB 已关闭
run() {
	_name=$1 _want=$2
	shift 2
	: >"$FAKE_ADB_LOG"
	rm -rf "$W/repo/.work"
	env FAKE_KALLSYMS="$W/kallsyms.good" FAKE_IOMEM="$W/iomem.good" FAKE_RGB=disabled \
		FAKE_PINMUX= FAKE_KREL=5.10.160 "$@" >"$W/out.txt" 2>&1
	_rc=$?
	if [ "$_rc" -ne "$_want" ]; then
		fail "$_name：退出码 $_rc，期望 $_want"
		return 1
	fi
	return 0
}
has() { grep -qF -- "$1" "$W/out.txt"; }
no_changes() { ! grep -qE '^adb (-s [^ ]+ )?(push|shell .*__rc=)' "$FAKE_ADB_LOG"; }

IS=$R/install-stock.sh

if run "预演" 0 sh "$IS" && [ ! -s "$FAKE_ADB_LOG" ] && has "hci_register_dev       b0300000"; then
	pass "预演模式不调用 adb，打印期望的地址"
else
	fail "预演模式"
fi

if run "检查通过" 0 sh "$IS" --check && has "全部 10 个内核代码符号" && has "检查结果：可以安装" &&
	! has "不同" && has "Kernel data 大小" && has "RGB 已关闭" && no_changes; then
	pass "--check：内核一致、RGB 已关闭 -> 可以安装，只做了只读查询"
else
	fail "--check 一致的情况"
fi

if run "RGB 开着" 0 env FAKE_RGB=okay sh "$IS" --check && has "RGB 开着" && has "7 RGB → 0 disable" &&
	has "RGB 还开着" && no_changes; then
	pass "--check：RGB 开着 -> 打印 luckfox-config 步骤，不拒绝"
else
	fail "--check RGB 开着"
fi

if run "debugfs 显示 rgb 占着脚" 0 env FAKE_PINMUX="$W/pinmux.rgb" sh "$IS" --check &&
	has "ff000000.syscon:rgb" && has "7 RGB → 0 disable"; then
	pass "--check：设备树说关了但 debugfs 显示 rgb 占着引脚 -> 也提示关 RGB"
else
	fail "--check debugfs pinmux"
fi

if run "没有 rgb 节点" 0 env FAKE_RGB= sh "$IS" --check && has "RGB 不占引脚" && ! has "luckfox-config"; then
	pass "--check：没有 rgb 节点 -> 不提示"
else
	fail "--check 没有 rgb 节点"
fi

if run "地址不同" 1 env FAKE_KALLSYMS="$W/kallsyms.addr" sh "$IS" --apply && has "拒绝安装" &&
	grep -q 'hci_register_dev .*b0300000 .*b0300004 .*不同' "$W/out.txt" && no_changes &&
	[ -s "$W/repo/.work/kallsyms-mismatch.txt" ]; then
	pass "--apply：hci_register_dev 地址不同 -> 拒绝，没有改板子，板上符号表留在 .work/"
else
	fail "--apply 地址不同"
fi

if run "全表不同" 1 env FAKE_KALLSYMS="$W/kallsyms.table" sh "$IS" --apply && has "拒绝安装" &&
	has "全表不一致" && ! grep -q '^  _etext.*不同' "$W/out.txt" && no_changes; then
	pass "--apply：五个地址都对但别的符号不同 -> 拒绝"
else
	fail "--apply 全表不同"
fi

if run "地址全 0" 1 env FAKE_KALLSYMS="$W/kallsyms.zero" sh "$IS" --check && has "地址全是 0" && no_changes; then
	pass "--check：kptr_restrict 把地址隐藏了 -> 拒绝"
else
	fail "--check 地址全 0"
fi

if run "Kernel data 大小不同" 1 env FAKE_IOMEM="$W/iomem.bad" sh "$IS" --apply && has "拒绝安装" &&
	grep -q 'Kernel data 大小 .*不同' "$W/out.txt" && no_changes; then
	pass "--apply：/proc/iomem 的 Kernel data 大小不同 -> 拒绝"
else
	fail "--apply iomem 不同"
fi

if run "iomem 读不到" 0 env FAKE_IOMEM="$W/iomem.zero" sh "$IS" --check && has "读不到 Kernel code" &&
	has "检查结果：可以安装"; then
	pass "--check：/proc/iomem 地址全 0 -> 只警告"
else
	fail "--check iomem 读不到"
fi

if run "内核版本不同" 1 env FAKE_KREL=5.10.110 sh "$IS" --apply && has "拒绝安装" && no_changes; then
	pass "--apply：uname -r 不是 5.10.160 -> 拒绝"
else
	fail "--apply 内核版本不同"
fi

if run "安装" 0 env FAKE_RGB=okay sh "$IS" --apply --skip bluez,daemon && has "sha256 一致" &&
	grep -q '^adb push .*/hid.ko /oem/usr/ko/foxcar/' "$FAKE_ADB_LOG" &&
	[ "$(grep -n 'adb shell reboot' "$W/out.txt" | cut -d: -f1)" -gt "$(grep -n '先关掉 RGB' "$W/out.txt" | cut -d: -f1)" ]; then
	pass "--apply：一致时安装（推送模块并核对 sha256），RGB 开着时最后先提示关 RGB"
else
	fail "--apply 一致时安装"
fi

# 真板子的符号表 + 真的 kernel.expect（只在设置了 BOARD_KALLSYMS 时）
if [ -n "${BOARD_KALLSYMS:-}" ]; then
	if [ ! -f "$BOARD_KALLSYMS" ] || [ ! -f "$FW/prebuilt/5.10.160/kernel.expect" ]; then
		total=$((total + 1))
		fails=$((fails + 1))
		echo "FAIL  找不到 $BOARD_KALLSYMS 或 prebuilt/5.10.160/kernel.expect"
	else
		cp "$FW/prebuilt/5.10.160/kernel.expect" "$R/prebuilt/5.10.160/kernel.expect"
		n=$(awk '$1 == "symbols" { print $2 }' "$R/prebuilt/5.10.160/kernel.expect")
		# iomem 用和 kernel.expect 大小一致的那份（板上的 /proc/iomem 还没取过）
		if run "真板子符号表" 0 env FAKE_KALLSYMS="$BOARD_KALLSYMS" FAKE_RGB=okay sh "$IS" --check &&
			[ "$(grep -c '^  [_a-z]* *期望 [0-9a-f]\{8\} 板上 [0-9a-f]\{8\} 一致$' "$W/out.txt")" -eq 5 ] &&
			has "全部 $n 个内核代码符号" && has "检查结果：可以安装" && no_changes; then
			pass "--check：板子的 /proc/kallsyms（$BOARD_KALLSYMS）和真的 kernel.expect 一致，$n 个符号"
		else
			fail "--check 真板子符号表"
		fi
	fi
fi

echo "install-stock.sh：$((total - fails))/$total 通过"
[ "$fails" -eq 0 ]

#!/bin/sh
# 在容器里跑板端脚本的测试（由 firmware/test/run.sh 调用，不要直接运行）。
# - busybox 是用板上 busybox.config 编的（run.sh 准备），只把它启用的 applet 放进 PATH，
#   再加上 wpa_cli、hostapd、bluetoothctl 等测试替身；
# - 被测脚本和替身都改成用 busybox sh 解释（和板上一样是 ash）；
# - 每条子命令的输出交给 check_json.py 检查，结果汇总到 /work/test/results.txt。
set -u

FW=/fw
OUT=/work/test
T=/work/test/fxt
rm -rf "$T" && mkdir -p "$T/bin" "$T/usr/bin" "$T/stubs" "$OUT"
RESULTS=$OUT/results.txt
: >"$RESULTS"
BB=/work/test/busybox-board
PY=/usr/bin/python3

# ---- 1. 板上有的 busybox applet ----
n=0
for a in $($BB --list); do
	case "$a" in
	sh | ash) sym=ASH ;;
	"[" | "[[") sym=TEST ;;
	*) sym=$(echo "$a" | tr 'a-z-' 'A-Z_') ;;
	esac
	if grep -q "^CONFIG_$sym=y" /work/test/busybox.config; then
		ln -s $BB "$T/bin/$a"
		n=$((n + 1))
	fi
done
ln -sf $BB "$T/bin/sh"
echo "busybox $($BB | head -1 | cut -d' ' -f2)，板上启用的 applet $n 个" | tee -a "$RESULTS"
for a in timeout pgrep pkill stat flock nc; do
	[ -e "$T/bin/$a" ] && echo "注意：$a 在板上也有" | tee -a "$RESULTS"
done

# ---- 2. 被测脚本和替身，解释器换成 busybox sh ----
for f in "$FW"/overlay/usr/bin/* "$FW"/overlay/etc/init.d/*; do
	sed "1s|^#!.*|#!$T/bin/sh|" "$f" >"$T/usr/bin/${f##*/}"
	chmod +x "$T/usr/bin/${f##*/}"
done
for f in "$FW"/test/stubs/*; do
	sed "1s|^#!.*|#!$T/bin/sh|" "$f" >"$T/stubs/${f##*/}"
	chmod +x "$T/stubs/${f##*/}"
done

export PATH="$T/stubs:$T/bin"
export FIXTURES="$FW/test/fixtures"
export FOXCAR_DEFAULTS=/nonexistent
fails=0
total=0

# run 用例名 子命令描述 期望ok 命令...
run() {
	local name=$1 sub=$2 expect=$3 code t0 t1
	shift 3
	t0=$(date +%s)
	"$@" >"$OUT/out.txt" 2>"$OUT/err.txt"
	code=$?
	t1=$(date +%s)
	total=$((total + 1))
	if ! $PY "$FW/test/check_json.py" "$name" "$sub" "$code" "$OUT/out.txt" "$expect" >>"$RESULTS"; then
		fails=$((fails + 1))
		sed 's/^/     stderr: /' "$OUT/err.txt" | head -5 >>"$RESULTS"
	fi
	echo "     （$((t1 - t0)) 秒）" >>"$RESULTS"
}

# assert 说明 条件命令...
assert() {
	local what=$1
	shift
	total=$((total + 1))
	if "$@"; then
		echo "PASS $what" >>"$RESULTS"
	else
		echo "FAIL $what" >>"$RESULTS"
		fails=$((fails + 1))
	fi
}

# 取最近一次输出里的字段（Python 解析）
field() {
	$PY -c 'import json,sys; j=json.loads(open(sys.argv[1]).read()); print(json.dumps(eval(sys.argv[2], {"j": j}), ensure_ascii=False))' "$OUT/out.txt" "$1"
}

# =================================================================== foxcar-wifi
echo "== foxcar-wifi" >>"$RESULTS"
W=$T/w
export STUB=$W/stub
mkdir -p "$STUB" "$W/sys/class/net/wlan0" "$W/proc" "$W/data" "$W/run" "$W/log"
echo "aa:bb:cc:dd:1a:2b" >"$W/sys/class/net/wlan0/address"
echo "/dev/mmcblk0p6 /userdata ext4 rw,relatime 0 0" >"$W/proc/mounts"
# 出厂的 /data/wpa_supplicant.conf：只有 SDK 的占位网络
cat >"$W/data/wpa_supplicant.conf" <<'EOF'
ctrl_interface=/var/run/wpa_supplicant
ap_scan=1
update_config=1

network={
	ssid="Your wifi ssid"
	psk="Your wifi password"
	key_mgmt=WPA-PSK
}
EOF
export FOXCAR_RUN_DIR=$W/run FOXCAR_SYS_NET=$W/sys/class/net FOXCAR_PROC=$W/proc
export FOXCAR_WPA_CONF=$W/data/wpa_supplicant.conf FOXCAR_WPA_CTRL=$W/run/wpa_supplicant
export FOXCAR_AP_CONF=$W/userdata/foxcar/ap.conf FOXCAR_NET_LOG=$W/log/foxcar-net.log
export FOXCAR_WIFI_TIMEOUT=3 FOXCAR_WIFI_AP_OFF_TIMEOUT=2
WIFI=$T/usr/bin/foxcar-wifi

run "wifi status（什么都没起）" "wifi status" true "$WIFI" status
assert "status 未启动时 mode=off" [ "$(field 'j["mode"]')" = '"off"' ]
run "wifi scan（wpa 未运行，走 iw）" "wifi scan" true "$WIFI" scan
assert "iw 扫描：中文、\\x5c、末尾空格、隐藏网络" [ "$(field '[n["ssid"] for n in j["networks"]]')" = '["你好", "Home", "Cafe Free", "back\\slash "]' ]
run "wifi ap on" "wifi ap on" true "$WIFI" ap on
assert "热点 SSID FoxCar-1A2B" [ "$(field 'j["ssid"]')" = '"FoxCar-1A2B"' ]
assert "hostapd.conf：ssid2 十六进制、WPA2、默认密码" sh -c "grep -qx 'ssid2=466f784361722d31413242' $STUB/hostapd.conf.used && grep -qx 'wpa_passphrase=foxcar123' $STUB/hostapd.conf.used && grep -qx 'rsn_pairwise=CCMP' $STUB/hostapd.conf.used"
assert "dnsmasq：所有域名解析到 192.168.4.1、DHCP 池" sh -c "grep -qx 'address=/#/192.168.4.1' $STUB/dnsmasq.conf.used && grep -q '^dhcp-range=192.168.4.10,192.168.4.100' $STUB/dnsmasq.conf.used"
assert "首次开热点生成 ap.conf（默认密码 foxcar123）" grep -qx 'AP_PSK=foxcar123' "$FOXCAR_AP_CONF"
assert "wlan0 地址 192.168.4.1/24" grep -qx '192.168.4.1/24' "$STUB/ip"
run "wifi status（热点）" "wifi status" true "$WIFI" status
assert "status 热点模式 clients=2" [ "$(field '[j["mode"], j["clients"], j["ip"]]')" = '["ap", 2, "192.168.4.1"]' ]
run "wifi scan（热点模式，iw ap-force）" "wifi scan" true "$WIFI" scan
touch "$STUB/iw_scan_fail"
run "wifi scan（热点模式扫描失败，返回缓存）" "wifi scan" true "$WIFI" scan
assert "扫描失败时 cached=true" [ "$(field 'j["cached"]')" = 'true' ]
rm -f "$STUB/iw_scan_fail"
run "wifi ap off（没有保存的网络）" "wifi ap" false "$WIFI" ap off
assert "ap off 被拒后热点还在" [ -s "$W/run/hostapd.pid" ]
echo '"rightpass1"' >"$STUB/connect_ok"
run "wifi connect 密码错误（3 秒超时后回热点）" "wifi connect" false "$WIFI" connect "你好" "wrongpass1"
assert "连接失败后回到热点" sh -c "[ \"\$(cat $W/run/wifi.mode)\" = ap ] && grep -qx '192.168.4.1/24' $STUB/ip"
run "wifi connect 中文 SSID" "wifi connect" true "$WIFI" connect "你好" "rightpass1"
assert "connect 返回 ssid 和 ip" [ "$(field '[j["ssid"], j["ip"]]')" = '["你好", "192.168.1.50"]' ]
assert "set_network ssid 用十六进制" grep -q "set_network 1 ssid e4bda0e5a5bd" "$STUB/calls.log"
assert "connect 后热点已关" sh -c "! [ -s $W/run/hostapd.pid ]"
run "wifi status（客户端）" "wifi status" true "$WIFI" status
assert "status 客户端模式" [ "$(field '[j["mode"], j["ssid"], j["ip"], j["rssi"]]')" = '["sta", "你好", "192.168.1.50", -52]' ]
run "wifi scan（客户端，wpa_cli）" "wifi scan" true "$WIFI" scan
assert "wpa_cli 扫描：排序、去重、转义还原、非法 UTF-8 换成 U+FFFD、隐藏网络跳过" \
	[ "$(field '[(n["ssid"], n["rssi"], n["secure"]) for n in j["networks"]]')" = \
	'[["你好", -48, true], ["Home", -52, true], ["smile😀", -58, true], ["Cafe Free", -61, false], ["Tab\tName", -75, true], ["Quote\"Back\\slash", -80, true], ["bad��utf8", -90, true]]' ]
run "wifi connect 密码太短" "wifi connect" false "$WIFI" connect "Home" "short"
run "wifi connect SSID 超过 32 字节" "wifi connect" false "$WIFI" connect "0123456789012345678901234567890123" "password1"
run "wifi connect 参数个数不对" "wifi connect" false "$WIFI" connect "Home"
run "wifi ap 参数不对" "wifi ap" false "$WIFI" ap maybe
run "wifi 未知子命令" "wifi" false "$WIFI" frobnicate
run "wifi ap on（从客户端切回热点）" "wifi ap on" true "$WIFI" ap on
assert "已保存刚连上的网络" grep -q "ssid=e4bda0e5a5bd" "$FOXCAR_WPA_CONF"
printf 'e4bda0e5a5bd' >"$STUB/autoconnect"
run "wifi ap off（有保存的网络）" "wifi ap" true "$WIFI" ap off
assert "ap off 后是客户端模式" [ "$(field 'j["mode"]')" = '"sta"' ]
"$WIFI" stop >/dev/null 2>&1

# 开机流程：没有保存的网络 -> 热点
cat >"$W/data/wpa_supplicant.conf" <<'EOF'
ctrl_interface=/var/run/wpa_supplicant
update_config=1
network={
	ssid="Your wifi ssid"
	psk="Your wifi password"
}
EOF
rm -f "$STUB/autoconnect"
run "wifi boot（没有保存的网络）" "wifi" true sh -c "$WIFI boot && echo '{\"ok\":true}'"
assert "boot 后是热点模式，看门进程在运行" sh -c "[ \"\$(cat $W/run/wifi.mode)\" = ap ] && kill -0 \$(cat $W/run/wifi-guard.pid)"
"$WIFI" stop >/dev/null 2>&1
assert "stop 后看门进程退出" sh -c "sleep 1; ! kill -0 \$(cat $W/run/wifi-guard.pid 2>/dev/null) 2>/dev/null"
printf '\nnetwork={\n\tssid="Home"\n\tpsk="password1"\n}\n' >>"$W/data/wpa_supplicant.conf"
printf '486f6d65' >"$STUB/autoconnect"
run "wifi boot（有保存的网络）" "wifi" true sh -c "$WIFI boot && echo '{\"ok\":true}'"
assert "boot 后是客户端模式" sh -c "[ \"\$(cat $W/run/wifi.mode)\" = sta ] && grep -qx '192.168.1.50/24' $STUB/ip"
"$WIFI" stop >/dev/null 2>&1

# =================================================================== foxcar-bt
echo "== foxcar-bt" >>"$RESULTS"
B=$T/b
export STUB=$B/stub
mkdir -p "$STUB/bt" "$B/run" "$B/log"
export FOXCAR_RUN_DIR=$B/run FOXCAR_BT_LOG=$B/log/foxcar-bt.log
dev() { # MAC 文件=内容...
	local d=$STUB/bt/$1
	shift
	mkdir -p "$d"
	for kv in "$@"; do
		printf '%s\n' "${kv#*=}" >"$d/${kv%%=*}"
	done
}
HID="$(printf '\tUUID: Human Interface Device... (00001124-0000-1000-8000-00805f9b34fb)')"
HOG="$(printf '\tUUID: Human Interface Device    (00001812-0000-1000-8000-00805f9b34fb)')"
dev 11:22:33:44:55:66 known=1 paired=1 trusted=1 connected=1 "name=Xbox Wireless Controller" icon=input-gaming "uuids=$HOG"
dev E4:17:D8:00:00:01 discover=1 "name=8BitDo Pro 2" icon=input-gaming "uuids=$HID" rssi=-48 rssi_change=-45
dev E4:17:D8:00:00:02 discover=1 'name=Pad "测试" \ 手柄' rssi=-70
dev C0:FF:EE:00:00:01 discover=1 rssi=-88
dev 98:B6:E9:00:00:01 known=1 reseen=1 "name=Pro Controller" rssi=-60
dev 00:11:22:33:44:55 known=1 "name=Old Speaker"
dev E4:17:D8:00:00:03 discover=1 pair_fail=1 "name=Broken Pad"
BT=$T/usr/bin/foxcar-bt

run "bt devices" "bt devices" true "$BT" devices
assert "devices 只有已配对的手柄，hid=le" [ "$(field '[(d["mac"], d["name"], d["paired"], d["connected"], d["hid"]) for d in j["devices"]]')" = '[["11:22:33:44:55:66", "Xbox Wireless Controller", true, true, "le"]]' ]
run "bt scan 2" "bt scan" true "$BT" scan 2
assert "scan：新发现的和重新收到广播的，按 RSSI 排序，没扫到的旧设备不出现" \
	[ "$(field '[(d["mac"], d["name"], d["rssi"]) for d in j["devices"]]')" = \
	'[["E4:17:D8:00:00:01", "8BitDo Pro 2", -45], ["98:B6:E9:00:00:01", "Pro Controller", -60], ["C0:FF:EE:00:00:01", null, null], ["E4:17:D8:00:00:02", "Pad \"测试\" \\ 手柄", null], ["E4:17:D8:00:00:03", "Broken Pad", null]]' ]
run "bt pair（小写 MAC）" "bt pair" true "$BT" pair e4:17:d8:00:00:01
assert "pair 后已信任、已配对、已连接" sh -c "[ -f $STUB/bt/E4:17:D8:00:00:01/trusted ] && [ -f $STUB/bt/E4:17:D8:00:00:01/paired ] && [ -f $STUB/bt/E4:17:D8:00:00:01/connected ]"
assert "先 trust 再 pair" sh -c "grep -n 'bluetoothctl trust E4:17:D8:00:00:01\|bluetoothctl pair E4:17:D8:00:00:01' $STUB/calls.log | head -2 | tr '\n' ' ' | grep -q 'trust.*pair'"
run "bt pair 失败" "bt pair" false "$BT" pair E4:17:D8:00:00:03
assert "pair 失败后删除设备" [ ! -d "$STUB/bt/E4:17:D8:00:00:03" ]
run "bt pair 扫不到的设备（预算 28 秒，约 3 秒放弃）" "bt pair" false env FOXCAR_BT_PAIR_BUDGET=28 "$BT" pair 66:66:66:66:66:66
run "bt pair MAC 格式不对" "bt pair" false "$BT" pair zz:zz
run "bt remove" "bt remove" true "$BT" remove E4:17:D8:00:00:01
run "bt remove 不存在的设备" "bt remove" false "$BT" remove 66:66:66:66:66:66
run "bt scan 0 秒" "bt scan" false "$BT" scan 0
run "bt scan 非数字" "bt scan" false "$BT" scan abc
run "bt 未知子命令" "bt" false "$BT" frobnicate
touch "$STUB/bt_down"
run "bt devices（bluetoothd 没运行，4 秒超时）" "bt devices" false "$BT" devices
rm -f "$STUB/bt_down"

# =================================================================== S99foxcar 看护进程
echo "== S99foxcar" >>"$RESULTS"
F=$T/f
mkdir -p "$F/run" "$F/log"
cat >"$F/foxcar" <<EOF
#!$T/bin/sh
# 假的守护进程：正常启动 1 秒后崩溃；--safe-stop 只记一笔
if [ "\$1" = "--safe-stop" ]; then echo "safe-stop \$*" >>$F/calls; exit 0; fi
echo "start LD_LIBRARY_PATH=\$LD_LIBRARY_PATH args=\$*" >>$F/calls
trap 'echo term >>$F/calls; exit 0' TERM
sleep 1 &
wait \$!
exit 3
EOF
chmod +x "$F/foxcar"
cat >"$F/defaults" <<EOF
DAEMON=$F/foxcar
CONF=$F/foxcar.conf
RUN=$F/run
FOXCAR_LOG=$F/log/foxcar.log
FOXCAR_WAIT_PATHS=
FOXCAR_WAIT_SECS=2
FOXCAR_STOP_RKIPC=0
FOXCAR_DATA_DIR=$F/data
EOF
S99=$T/usr/bin/S99foxcar
FOXCAR_DEFAULTS=$F/defaults "$S99" start >"$OUT/s99.txt" 2>&1
sleep 6
FOXCAR_DEFAULTS=$F/defaults "$S99" stop >>"$OUT/s99.txt" 2>&1
sleep 1
starts=$(grep -c '^start' "$F/calls")
stops=$(grep -c '^safe-stop' "$F/calls")
echo "     S99foxcar 6 秒内启动 $starts 次、safe-stop $stops 次；输出：$(tr '\n' ' ' <"$OUT/s99.txt")" >>"$RESULTS"
assert "崩溃后自动重启（至少 2 次启动）" [ "$starts" -ge 2 ]
assert "每次退出后都执行 --safe-stop，stop 时再执行一次" [ "$stops" -ge $((starts + 1)) ]
assert "--safe-stop 带 --config" grep -q "safe-stop --safe-stop --config $F/foxcar.conf" "$F/calls"
assert "LD_LIBRARY_PATH 以 /oem/usr/lib 开头" grep -q "^start LD_LIBRARY_PATH=/oem/usr/lib args=--config $F/foxcar.conf" "$F/calls"
assert "stop 后看护进程和守护进程都已退出" sh -c "[ ! -f $F/run/supervise.pid ] && [ ! -f $F/run/foxcar.pid ]"
assert "录制目录已创建" [ -d "$F/data" ]
assert "日志里有重启记录" grep -q "秒后重启" "$F/log/foxcar.log"

# =================================================================== S35foxcar-modules 内核核对
echo "== S35foxcar-modules" >>"$RESULTS"
K=$T/k
mkdir -p "$K/ko/foxcar" "$K/bin"
for m in af_alg algif_hash algif_skcipher ff-memless hid hid-generic uhid hidp hid-microsoft hid-nintendo; do
	echo "fake" >"$K/ko/foxcar/$m.ko"
done
echo "fake" >"$K/ko/aes_generic.ko"
cat >"$K/ko/foxcar/kernel.expect" <<'EOF'
# 测试用
_stext b00081c0
crypto_alloc_shash b014d128
input_register_device b02c41bc
hci_register_dev b03a897c
_etext b03f06f0
symbols 5
EOF
# 板上的样子：模块符号带 [模块名]（同名的放在前面，确认不会被当成内核符号）
printf 'af800000 t hci_register_dev\t[fake]\nb00081c0 T _stext\nb014d128 T crypto_alloc_shash\nb02c41bc T input_register_device\nb03a897c T hci_register_dev\nb03f06f0 T _etext\n' >"$K/kallsyms.good"
sed 's/^b03a897c T hci_register_dev/b03bb13c T hci_register_dev/' "$K/kallsyms.good" >"$K/kallsyms.bad"
sed 's/^[0-9a-f]\{8\}/00000000/' "$K/kallsyms.good" >"$K/kallsyms.zero"
# 假的 insmod：记录调用，并把模块写进假的 /proc/modules
cat >"$K/bin/insmod" <<EOF
#!$T/bin/sh
echo "insmod \$*" >>$K/insmod.log
n=\$(basename "\$1" .ko | tr - _)
echo "\$n 1 0 - Live 0x00000000" >>$K/modules
EOF
chmod +x "$K/bin/insmod"
s35() { # kallsyms 文件 子命令
	cat >"$K/defaults" <<EOF
KO_DIR=$K/ko/foxcar
STOCK_KO_DIR=$K/ko
KALLSYMS=$1
PROC_MODULES=$K/modules
FOXCAR_DISABLE_ERTM=0
EOF
	: >"$K/modules"
	: >"$K/insmod.log"
	rm -f "$K/ko/foxcar/.loading"
	PATH="$K/bin:$PATH" FOXCAR_DEFAULTS=$K/defaults "$T/usr/bin/S35foxcar-modules" "$2" >"$OUT/s35.txt" 2>&1
	s35rc=$?
}
s35 "$K/kallsyms.good" check
assert "S35 check：五个地址一致（模块符号不干扰）" sh -c "[ $s35rc -eq 0 ] && grep -q 'kernel.expect 一致' $OUT/s35.txt"
s35 "$K/kallsyms.bad" check
assert "S35 check：hci_register_dev 不同 -> 退出码非 0 并指出哪一项" sh -c "[ $s35rc -ne 0 ] &&
	grep -q 'hci_register_dev 期望 b03a897c，实际 b03bb13c' $OUT/s35.txt"
s35 "$K/kallsyms.zero" check
assert "S35 check：地址被隐藏（全 0）-> 不一致" sh -c "[ $s35rc -ne 0 ] && grep -q '开机时不会加载模块' $OUT/s35.txt"
s35 "$K/kallsyms.good" start
assert "S35 start：内核一致 -> 按顺序加载 11 个模块" sh -c "[ \"\$(sed 's,.*/,,' $K/insmod.log | tr '\n' ' ')\" = \
	'aes_generic.ko af_alg.ko algif_hash.ko algif_skcipher.ko ff-memless.ko hid.ko hid-generic.ko uhid.ko hidp.ko hid-microsoft.ko hid-nintendo.ko ' ]"
assert "S35 start：加载完删除 .loading" [ ! -f "$K/ko/foxcar/.loading" ]
s35 "$K/kallsyms.bad" start
assert "S35 start：内核不一致 -> 不加载 foxcar 的模块" sh -c "! grep -q foxcar/ $K/insmod.log"
assert "S35 start：内核不一致 -> 输出 FAIL" grep -q "FAIL" "$OUT/s35.txt"
mv "$K/ko/foxcar/kernel.expect" "$K/kernel.expect.bak"
s35 "$K/kallsyms.good" start
assert "S35 start：缺少 kernel.expect -> 不加载 foxcar 的模块" sh -c "! grep -q foxcar/ $K/insmod.log"
mv "$K/kernel.expect.bak" "$K/ko/foxcar/kernel.expect"

echo "== 共 $total 项，失败 $fails 项" >>"$RESULTS"
cat "$RESULTS"
[ "$fails" -eq 0 ]

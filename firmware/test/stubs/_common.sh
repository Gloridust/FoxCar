# 测试替身的公共部分。状态都放在 $STUB 目录里，由 firmware/test/inner.sh 准备。
# 后台“守护进程”用 sleep 代替，pid 写进调用方要求的 pid 文件，脚本据此判断进程是否活着。
S=${STUB:?}
echo "$(basename "$0") $*" >>"$S/calls.log"

# 启动一个假守护进程：spawn pid文件
spawn() {
	sleep 100000 </dev/null >/dev/null 2>&1 &
	[ -n "$1" ] && echo $! >"$1"
	echo $!
}

# 十六进制 -> wpa_cli 打印 SSID 的转义格式（printf_encode）
hex_to_wpa() {
	printf '%s' "$1" | awk '{
		for (i = 1; i < length($0); i += 2) {
			c = 0
			for (j = 0; j < 2; j++) c = c * 16 + index("0123456789abcdef", tolower(substr($0, i + j, 1))) - 1
			if (c == 34) printf "\\\""
			else if (c == 92) printf "\\\\"
			else if (c >= 32 && c < 127) printf "%c", c
			else printf "\\x%02x", c
		}
	}'
}

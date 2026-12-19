# 把 System.map 或 /proc/kallsyms 的内容规整成"内核代码符号表"，用来核对两个内核的
# 代码段布局是否完全一致（出厂镜像加模块前必须先确认这一点）。
#
# 输出每行 "地址 类型 名字"，只保留 CONFIG_KALLSYMS_ALL 关闭时 /proc/kallsyms 会列出的
# 内核本体符号，规则照抄内核 scripts/kallsyms.c 的 symbol_valid() 和 is_ignored_symbol()：
#   - 只要 [_stext, _etext] 和 [_sinittext, _einittext] 两段里的符号；
#   - 地址等于 _etext / _einittext 的其他符号丢掉；
#   - 丢掉类型 U u N n A a，名字以 $ 或 __crc_ 开头、以 _from_arm / _from_thumb / _veneer 结尾的。
# /proc/kallsyms 里带 [模块名] 的行（模块符号）丢掉；行尾的 \r（adb 可能带上）去掉。
# 输出不排序，调用方自己 LC_ALL=C sort。地址统一转成小写，按等宽十六进制字符串比较。
#
# 用法：awk -f kallsyms-norm.awk System.map | LC_ALL=C sort
#       adb shell cat /proc/kallsyms | awk -f kallsyms-norm.awk | LC_ALL=C sort
{
	sub(/\r$/, "")
	if (NF != 3)
		next
	cnt++
	A[cnt] = tolower($1)
	T[cnt] = $2
	N[cnt] = $3
	if ($3 == "_stext")
		s1 = A[cnt]
	else if ($3 == "_etext")
		e1 = A[cnt]
	else if ($3 == "_sinittext")
		s2 = A[cnt]
	else if ($3 == "_einittext")
		e2 = A[cnt]
}

END {
	if (s1 == "" || e1 == "" || s2 == "" || e2 == "") {
		print "kallsyms-norm.awk：输入里找不到 _stext/_etext/_sinittext/_einittext" >"/dev/stderr"
		exit 2
	}
	for (i = 1; i <= cnt; i++) {
		a = A[i]
		t = T[i]
		n = N[i]
		if (!((a >= s1 && a <= e1) || (a >= s2 && a <= e2)))
			continue
		if ((a == e1 && n != "_etext") || (a == e2 && n != "_einittext"))
			continue
		if (t ~ /^[UuNnAa]$/)
			continue
		if (n ~ /^\$/ || n ~ /^__crc_/ || n ~ /(_from_arm|_from_thumb|_veneer)$/)
			continue
		print a, t, n
	}
}

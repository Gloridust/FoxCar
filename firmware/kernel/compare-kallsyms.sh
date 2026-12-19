#!/bin/sh
# 比较两份内核符号表的代码段布局：System.map（编译产物）或 /proc/kallsyms（板上
# cat 出来的，带 [模块名] 的模块符号行会被忽略），两两都行。
# 先用 kallsyms-norm.awk 规整成 /proc/kallsyms 会列出的内核本体符号，再逐行比较
# 地址、类型、名字。完全一致退出 0；不一致列出前几处差异并退出 1。
#
# 用法：firmware/kernel/compare-kallsyms.sh <System.map 或 kallsyms> <System.map 或 kallsyms>
# 例：  adb shell cat /proc/kallsyms >kallsyms.txt
#       firmware/kernel/compare-kallsyms.sh .work/firmware/kbuild/System.map-stock kallsyms.txt
set -eu

[ $# -eq 2 ] || {
	echo "用法：$0 <System.map 或 kallsyms> <System.map 或 kallsyms>" >&2
	exit 2
}
here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
trap 'exit 130' INT TERM

awk -f "$here/kallsyms-norm.awk" "$1" | LC_ALL=C sort >"$tmp/a" || exit 2
awk -f "$here/kallsyms-norm.awk" "$2" | LC_ALL=C sort >"$tmp/b" || exit 2

printf '%-24s %-10s %s\n' "符号" "$(basename "$1")" "$(basename "$2")"
for sym in _stext crypto_alloc_shash input_register_device hci_register_dev _etext _sinittext _einittext; do
	x=$(awk -v n="$sym" '$3 == n { print $1; exit }' "$tmp/a")
	y=$(awk -v n="$sym" '$3 == n { print $1; exit }' "$tmp/b")
	mark=一致
	[ "$x" = "$y" ] || mark=不同
	printf '%-24s %-10s %-10s %s\n' "$sym" "${x:--}" "${y:--}" "$mark"
done
printf '%-24s %-10s %s\n' "符号总数" "$(wc -l <"$tmp/a")" "$(wc -l <"$tmp/b")"

if cmp -s "$tmp/a" "$tmp/b"; then
	echo "代码段布局完全一致（$(wc -l <"$tmp/a") 个符号的地址、类型、名字逐个相同）"
	exit 0
fi
# 只在一边出现的符号名，最能说明是哪个配置不同
awk '{ print $3 }' "$tmp/a" | LC_ALL=C sort -u >"$tmp/na"
awk '{ print $3 }' "$tmp/b" | LC_ALL=C sort -u >"$tmp/nb"
only_a=$(LC_ALL=C comm -23 "$tmp/na" "$tmp/nb" | wc -l)
only_b=$(LC_ALL=C comm -13 "$tmp/na" "$tmp/nb" | wc -l)
echo "不一致：只在 $(basename "$1") 里的符号名 $only_a 个，只在 $(basename "$2") 里的 $only_b 个，各列前 20 个："
LC_ALL=C comm -23 "$tmp/na" "$tmp/nb" | head -20 | sed "s/^/  只在 $(basename "$1")：/"
LC_ALL=C comm -13 "$tmp/na" "$tmp/nb" | head -20 | sed "s/^/  只在 $(basename "$2")：/"
echo "地址最低的 10 处差异（< $(basename "$1")，> $(basename "$2")）："
diff "$tmp/a" "$tmp/b" | grep '^[<>]' | LC_ALL=C sort -k2,2 | head -10 | sed 's/^/  /'
exit 1

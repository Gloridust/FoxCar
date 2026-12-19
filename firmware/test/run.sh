#!/bin/sh
# 板端脚本测试：在 Docker 里用和板上同一份 busybox.config 编出的 busybox 1.36.1（ash、awk 等
# 和板上一致；不带 SH_STANDALONE，命令按 PATH 查找）运行 foxcar-wifi、foxcar-bt 和 S99foxcar 的
# 看护进程，wpa_cli、hostapd、dnsmasq、udhcpc、ip、iw、bluetoothctl 都换成测试替身
# （firmware/test/stubs/），检查每条子命令输出的 JSON。
# 再用假的 adb 测 install-stock.sh 的检查和拒绝逻辑（test/install-stock-test.sh）。
# 然后用 koalaman/shellcheck 镜像做静态检查（拉不到镜像就跳过）。
# busybox 源码包从 sources.buildroot.net 下载一次（按 Buildroot 的 busybox.hash 校验）。
#
# 用法：firmware/test/run.sh        结果在 $WORK_DIR/test/results.txt
set -eu
. "$(dirname "$0")/../docker/env.sh"
fw_docker_image
mkdir -p "$WORK_DIR/test"
git -C "$SDK_DIR" show "$STOCK_SDK_COMMIT:sysdrv/tools/board/buildroot/busybox.config" >"$WORK_DIR/test/busybox.config" ||
	fw_die "取不到出厂 busybox.config（SDK 提交 $STOCK_SDK_COMMIT）"
bbtar=$WORK_DIR/br-dl/busybox/busybox-1.36.1.tar.bz2
if [ ! -f "$bbtar" ]; then
	mkdir -p "$(dirname "$bbtar")"
	if ! wget -q -O "$bbtar.tmp" http://sources.buildroot.net/busybox/busybox-1.36.1.tar.bz2; then
		fw_die "下载 busybox-1.36.1.tar.bz2 失败"
	fi
	mv "$bbtar.tmp" "$bbtar"
fi
echo "b8cc24c9574d809e7279c3be349795c5d5ceb6fdf19ca709f80cde50e47de314  $bbtar" | sha256sum -c - >/dev/null ||
	fw_die "busybox 源码包校验失败"
if [ ! -x "$WORK_DIR/test/busybox-board" ] || [ "$WORK_DIR/test/busybox.config" -nt "$WORK_DIR/test/busybox-board" ]; then
	echo "==> 用板上的 busybox.config 编译 busybox（宿主机架构，只用来跑测试）"
	fw_docker_run sh -c 'set -e; cd /work/test; rm -rf bb-src; mkdir bb-src
		tar -xjf /work/br-dl/busybox/busybox-1.36.1.tar.bz2 -C bb-src --strip-components=1
		cp busybox.config bb-src/.config; cd bb-src
		yes "" | make oldconfig >/dev/null
		make -j"$(nproc)" busybox >../busybox-build.log 2>&1 || { tail -30 ../busybox-build.log; exit 1; }
		cp busybox ../busybox-board' || fw_die "busybox 编译失败，见 $WORK_DIR/test/busybox-build.log"
fi
rc=0
FW_DOCKER_ARGS="--network none" fw_docker_run sh /fw/test/inner.sh || rc=$?

echo "==> install-stock.sh（假 adb）"
FW_DOCKER_ARGS="--network none" fw_docker_run sh /fw/test/install-stock-test.sh || rc=1

echo "==> shellcheck"
files="overlay/usr/bin/foxcar-wifi overlay/usr/bin/foxcar-bt overlay/usr/bin/foxcar-udisk overlay/etc/init.d/S35foxcar-modules
overlay/etc/init.d/S98foxcar-net overlay/etc/init.d/S99foxcar install-stock.sh apply-sdk.sh
kernel/build-modules.sh kernel/check-config.sh kernel/compare-kallsyms.sh buildroot/build-bluez.sh
dts/check-dtbo.sh docker/env.sh test/run.sh test/inner.sh test/install-stock-test.sh"
existing=
for f in $files; do
	[ -f "$FW_DIR/$f" ] && existing="$existing $f"
done
if docker image inspect koalaman/shellcheck:stable >/dev/null 2>&1 ||
	docker pull -q koalaman/shellcheck:stable >/dev/null 2>&1; then
	# SC3043：busybox ash 支持 local；SC1091：被 source 的文件在运行时才有
	# shellcheck disable=SC2086
	if docker run --rm -v "$FW_DIR:/mnt:ro" -w /mnt koalaman/shellcheck:stable \
		-s dash -e SC3043,SC1091 $existing; then
		echo "shellcheck：通过"
	else
		echo "shellcheck：有警告（见上）"
		rc=1
	fi
else
	echo "shellcheck：拉不到 koalaman/shellcheck 镜像，跳过"
fi
exit "$rc"

# firmware/ 下各 PC 端脚本共用的环境（POSIX sh，被 source）。
#
# 可用环境变量覆盖：
#   SDK_DIR   Luckfox SDK（luckfox-pico）检出目录，只读使用。默认 <仓库>/.work/sdk
#   WORK_DIR  构建输出目录（已被 .gitignore 忽略）。默认 <仓库>/.work/firmware
#   JOBS      并行编译数。默认 CPU 核数

FW_DIR=$(cd "$(dirname "$0")/.." && pwd)
case "$FW_DIR" in
	*/firmware) ;;
	*) FW_DIR=$(cd "$(dirname "$0")" && pwd) ;;
esac
REPO_DIR=$(cd "$FW_DIR/.." && pwd)
SDK_DIR=${SDK_DIR:-$REPO_DIR/.work/sdk}
WORK_DIR=${WORK_DIR:-$REPO_DIR/.work/firmware}
JOBS=${JOBS:-$(nproc 2>/dev/null || echo 4)}
FW_IMAGE=foxcar-fw-build:1
TOOLCHAIN_REL=tools/linux/toolchain/arm-rockchip830-linux-uclibcgnueabihf
TOOLCHAIN_DIR=$SDK_DIR/$TOOLCHAIN_REL
CROSS=arm-rockchip830-linux-uclibcgnueabihf-
# 出厂镜像 Luckfox_Pico_Ultra_W_EMMC_250607 对应的 SDK 提交（板上 luckfox-config、
# insmod_wifi.sh 与该提交逐字节一致，详见 firmware/README.md）。出厂内核比这个提交早两天编译，
# 内核配置的差别由 kernel/stock-board.config 修正。
STOCK_SDK_COMMIT=${STOCK_SDK_COMMIT:-e2b0ffa22}

fw_die() {
	echo "错误：$*" >&2
	exit 1
}

fw_log() {
	echo "==> $*" >&2
}

# 构建（或复用缓存的）Docker 镜像
fw_docker_image() {
	command -v docker >/dev/null 2>&1 || fw_die "需要 docker"
	mkdir -p "$WORK_DIR"
	docker build -q -t "$FW_IMAGE" "$FW_DIR/docker" >"$WORK_DIR/docker-build.log" 2>&1 ||
		{ cat "$WORK_DIR/docker-build.log" >&2; fw_die "docker build 失败"; }
}

# 在容器里以当前用户身份运行命令。
# /opt/toolchain = SDK 工具链（只读），/fw = firmware/（只读），/work = WORK_DIR。
# 额外的 -v 参数放在 FW_DOCKER_ARGS 里。
fw_docker_run() {
	[ -x "$TOOLCHAIN_DIR/bin/${CROSS}gcc" ] || fw_die "找不到工具链 $TOOLCHAIN_DIR"
	mkdir -p "$WORK_DIR"
	# shellcheck disable=SC2086
	docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -e LC_ALL=C \
		-e PATH=/opt/toolchain/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
		-v "$TOOLCHAIN_DIR:/opt/toolchain:ro" \
		-v "$FW_DIR:/fw:ro" \
		-v "$WORK_DIR:/work" \
		${FW_DOCKER_ARGS:-} \
		"$FW_IMAGE" "$@"
}

# 把 SDK 某个提交的内核源码导出到 $WORK_DIR/linux-<提交>，打印该目录。
# SDK 是 blobless 浅克隆时，git archive 会按需下载缺的文件。
fw_kernel_src() {
	_commit=$1
	_dst=$WORK_DIR/linux-$_commit
	if [ ! -f "$_dst/Makefile" ]; then
		git -C "$SDK_DIR" cat-file -e "$_commit^{commit}" 2>/dev/null ||
			fw_die "SDK 里没有提交 $_commit，先执行：git -C $SDK_DIR fetch --shallow-since=2025-05-01 origin main"
		fw_log "导出内核源码 $_commit -> $_dst"
		rm -rf "$_dst.tmp" && mkdir -p "$_dst.tmp"
		git -C "$SDK_DIR" archive --format=tar "$_commit" sysdrv/source/kernel |
			tar -x -C "$_dst.tmp" --strip-components=3 || fw_die "git archive 失败"
		mv "$_dst.tmp" "$_dst"
	fi
	echo "$_dst"
}

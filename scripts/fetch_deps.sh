#!/bin/sh
# 下载交叉编译板端程序需要的依赖到 .work/（不入库）：
#   .work/sdk            Luckfox SDK 稀疏克隆，只检出工具链（约 230MB）
#   .work/rkmpi_example  Luckfox RKMPI 示例：rockit、rkaiq、rga、mpp、rknn 的头文件和 uclibc 库（约 220MB）
# 版本固定在 2026-12-19 验证过的提交上。已经存在的克隆只补检出路径，不会删掉别人加的路径。
#
#   scripts/fetch_deps.sh
#   cd onboard && make target
set -eu

ROOT=$(cd "$(dirname "$0")/.." && pwd)
WORK=${WORK:-$ROOT/.work}
SDK_URL=https://github.com/LuckfoxTECH/luckfox-pico.git
SDK_COMMIT=824b817f889c2cbff1d48fcdb18ab494a68f69d1
RKMPI_URL=https://github.com/LuckfoxTECH/luckfox_pico_rkmpi_example.git
RKMPI_COMMIT=55178250c05542b156ac94c8c08cecef46589abf
TOOLCHAIN=tools/linux/toolchain/arm-rockchip830-linux-uclibcgnueabihf

mkdir -p "$WORK"

if [ ! -d "$WORK/sdk/.git" ]; then
    echo "== 克隆 Luckfox SDK（稀疏，只要工具链）"
    git clone --filter=blob:none --no-checkout --sparse "$SDK_URL" "$WORK/sdk"
fi
git -C "$WORK/sdk" sparse-checkout add "$TOOLCHAIN"
git -C "$WORK/sdk" -c advice.detachedHead=false checkout "$SDK_COMMIT"

if [ ! -d "$WORK/rkmpi_example/.git" ]; then
    echo "== 克隆 RKMPI 示例"
    git clone "$RKMPI_URL" "$WORK/rkmpi_example"
fi
git -C "$WORK/rkmpi_example" -c advice.detachedHead=false checkout "$RKMPI_COMMIT"

CC="$WORK/sdk/$TOOLCHAIN/bin/arm-rockchip830-linux-uclibcgnueabihf-g++"
if [ -x "$CC" ]; then
    echo "== 完成：$("$CC" --version | head -n 1)"
else
    echo "找不到交叉编译器：$CC" >&2
    exit 1
fi

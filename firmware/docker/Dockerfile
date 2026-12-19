# FoxCar 固件构建环境：编译内核模块、合并内核配置、编译设备树覆盖层、
# 用 SDK 自带的 Buildroot 重编 BlueZ、跑板端脚本的测试。
# SDK 自带的交叉工具链（x86_64 动态链接）以只读卷挂进容器，这里只装宿主机侧工具。
# Rockchip 内核用 scripts/gcc-wrapper.py 包装 CC，需要名为 python 的解释器。
# Buildroot 的依赖检查要求 git；busybox-static 用来在 busybox ash/awk 下测试板端脚本。
FROM debian:bookworm-slim

RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      bc bison build-essential busybox-static bzip2 ca-certificates cpio device-tree-compiler file \
      flex git kmod libelf-dev libssl-dev patch perl python3 python-is-python3 rsync unzip wget \
      xz-utils \
 && rm -rf /var/lib/apt/lists/*

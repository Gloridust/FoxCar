# RKNN-Toolkit2 1.6.0 转换环境（x86_64）。
#
# 版本钉死在 1.6.0：板端官方镜像（2025-06-07）里的运行时是
# librknnmrt 1.6.0 (2de554906@2024-01-17)，更新的 toolkit 生成的模型它可能拒绝加载。
# 1.6.0 的 wheel 只有 cp36–cp311，不在 PyPI 上，从 airockchip/rknn-toolkit2 的 v1.6.0 标签下载并校验 md5。
#
# 构建（不需要上下文目录）：
#   docker build -t foxcar-rknn:1.6.0 - < train/rknn/Dockerfile
# 使用见 train/README.md。
# bookworm（glibc 2.36）：trixie 的 glibc 2.41 拒绝加载需要可执行栈的 .so，onnxruntime 1.16.0 会导入失败
FROM python:3.10-slim-bookworm

ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends libgomp1 libglib2.0-0 curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# toolkit 1.6.0 的 requirements_cp310 里写的版本；torch / tensorflow 只在加载对应框架的模型时才用，ONNX 路线不装。
RUN pip install \
      "numpy==1.26.4" "protobuf==3.20.3" "onnx==1.14.1" "onnxoptimizer==0.3.8" "onnxruntime==1.16.0" \
      "psutil>=5.9.0" "ruamel.yaml>=0.17.21" "scipy>=1.9.3,<1.14" "tqdm>=4.64.1" "fast-histogram>=0.11" \
      "opencv-python-headless==4.8.1.78" "Pillow>=10.0.1"

ARG RKNN_WHL=rknn_toolkit2-1.6.0+81f21f4d-cp310-cp310-linux_x86_64.whl
ARG RKNN_MD5=37948acb86bfe95d4aef1a891e756827
RUN curl -fsSL -o "/tmp/${RKNN_WHL}" \
      "https://github.com/airockchip/rknn-toolkit2/raw/v1.6.0/rknn-toolkit2/packages/$(echo ${RKNN_WHL} | sed 's/+/%2B/')" \
 && echo "${RKNN_MD5}  /tmp/${RKNN_WHL}" | md5sum -c - \
 && pip install --no-deps "/tmp/${RKNN_WHL}" \
 && rm -f "/tmp/${RKNN_WHL}" \
 && python -c "from rknn.api import RKNN; print('rknn-toolkit2 import ok')"

# 以宿主机用户运行（docker run --user），工具包会往 HOME 写缓存
ENV HOME=/tmp
WORKDIR /repo

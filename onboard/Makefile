# FoxCar 板端运行时
#
#   make host      在 PC 上构建（仿真模式可用），产物在 build/host/
#   make test      构建并运行单元测试
#   make target    交叉编译开发板版本，产物在 build/target/
#   make dist      打包开发板部署目录 build/dist/（程序、网页、配置）
#
# 交叉编译依赖两个外部目录，默认在仓库的 .work/ 下（运行 ../scripts/fetch_deps.sh 获取）：
#   SDK    Luckfox SDK（只用其中的工具链）
#   RKMPI  luckfox_pico_rkmpi_example（rockit、rkaiq、rga、mpp、rknn 的头文件与 uclibc 库）

ROOT      := $(abspath ..)
WORK      ?= $(ROOT)/.work
SDK       ?= $(WORK)/sdk
RKMPI     ?= $(WORK)/rkmpi_example
CROSS     ?= $(SDK)/tools/linux/toolchain/arm-rockchip830-linux-uclibcgnueabihf/bin/arm-rockchip830-linux-uclibcgnueabihf-
VERSION   := 0.1.0
GIT_REV   := $(shell git -C $(ROOT) rev-parse --short HEAD 2>/dev/null || echo unknown)

COMMON_SRCS := \
	src/common/log.cpp src/common/util.cpp src/common/config.cpp \
	src/net/crypto.cpp src/net/http.cpp src/net/tar.cpp \
	src/car/controller.cpp src/car/skills.cpp \
	src/hal/linux_io.cpp src/hal/tb6612.cpp src/hal/encoder.cpp src/hal/battery.cpp src/hal/board.cpp src/hal/sim.cpp \
	src/input/gamepad.cpp src/record/recorder.cpp src/camera/image.cpp src/camera/camera_sim.cpp \
	src/app/app.cpp src/app/system.cpp

HOST_SRCS   := $(COMMON_SRCS) src/nn/pilot_none.cpp
TARGET_SRCS := $(COMMON_SRCS) src/nn/pilot_rknn.cpp src/camera/camera_rkmpi.cpp

BASE_FLAGS := -std=c++17 -O2 -Wall -Wextra -Wno-unused-parameter -Isrc -Ithird_party -MMD -MP \
	-DFOXCAR_VERSION=\"$(VERSION)\" -DFOXCAR_GIT=\"$(GIT_REV)\"

HOST_CXX   ?= g++
HOST_FLAGS := $(BASE_FLAGS) -g
HOST_LIBS  := -pthread

TARGET_CXX   := $(CROSS)g++
TARGET_STRIP := $(CROSS)strip
RKAIQ_INC    := $(addprefix -I$(RKMPI)/include/rkaiq,/ /uAPI2 /common /xcore /algos /iq_parser /iq_parser_v2 /smartIr)
TARGET_FLAGS := $(BASE_FLAGS) -DFOXCAR_TARGET -march=armv7-a -mfpu=neon -mfloat-abi=hard \
	-DRV1106_1103 -DISP_HW_V30 -DRKPLATFORM=ON -DARCH64=OFF -DUAPI2 \
	-I$(RKMPI)/include -I$(RKMPI)/include/rknn -I$(RKMPI)/include/librga $(RKAIQ_INC)
TARGET_LIBS  := -L$(RKMPI)/lib/uclibc -Wl,-rpath-link,$(RKMPI)/lib/uclibc \
	-lrknnmrt -lsample_comm -lrockit -lrockchip_mpp -lrkaiq -lrga -lpthread -ldl

HOST_OBJS   := $(HOST_SRCS:%.cpp=build/host/%.o)
TARGET_OBJS := $(TARGET_SRCS:%.cpp=build/target/%.o)
# 各可执行文件自己的 main 所在的目标文件；它们的 .d 也要包含，否则改了头文件不会重编，
# 新旧对象布局不一致（例如 App 多了字段），会在栈上写出界
HOST_MAIN_OBJS   := build/host/src/main.o build/host/tests/tests.o build/host/bench/bench.o
TARGET_MAIN_OBJS := build/target/src/main.o build/target/bench/bench.o

.PHONY: all host target test dist clean
all: host

host: build/host/foxcar build/host/foxcar-tests build/host/foxcar-bench

build/host/%.o: %.cpp
	@mkdir -p $(dir $@)
	$(HOST_CXX) $(HOST_FLAGS) -c $< -o $@

build/target/%.o: %.cpp
	@mkdir -p $(dir $@)
	$(TARGET_CXX) $(TARGET_FLAGS) -c $< -o $@

build/host/foxcar: $(HOST_OBJS) build/host/src/main.o
	$(HOST_CXX) -o $@ $^ $(HOST_LIBS)

build/host/foxcar-tests: $(HOST_OBJS) build/host/tests/tests.o
	$(HOST_CXX) -o $@ $^ $(HOST_LIBS)

build/host/foxcar-bench: $(HOST_OBJS) build/host/bench/bench.o
	$(HOST_CXX) -o $@ $^ $(HOST_LIBS)

test: build/host/foxcar-tests
	./build/host/foxcar-tests

target: build/target/foxcar build/target/foxcar-bench

build/target/foxcar: $(TARGET_OBJS) build/target/src/main.o
	$(TARGET_CXX) -o $@ $^ $(TARGET_LIBS)
	$(TARGET_STRIP) -o $@.stripped $@

build/target/foxcar-bench: $(TARGET_OBJS) build/target/bench/bench.o
	$(TARGET_CXX) -o $@ $^ $(TARGET_LIBS)
	$(TARGET_STRIP) -o $@.stripped $@

dist: target
	rm -rf build/dist && mkdir -p build/dist/bin build/dist/web
	cp build/target/foxcar.stripped build/dist/bin/foxcar
	cp build/target/foxcar-bench.stripped build/dist/bin/foxcar-bench
	cd ../web && cp index.html app.js style.css manifest.webmanifest icon.svg icon-192.png $(CURDIR)/build/dist/web/
	cp foxcar.conf.example build/dist/foxcar.conf.example

clean:
	rm -rf build

-include $(HOST_OBJS:.o=.d) $(TARGET_OBJS:.o=.d) $(HOST_MAIN_OBJS:.o=.d) $(TARGET_MAIN_OBJS:.o=.d)

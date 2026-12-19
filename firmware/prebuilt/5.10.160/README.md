# 出厂内核 5.10.160 的补充模块

给出厂镜像 `Luckfox_Pico_Ultra_W_EMMC_250607`（`uname -r` 5.10.160，`#13 Mon Jun 9 17:15:47 CST 2025`）
用的内核模块，补上蓝牙手柄需要、出厂内核没有的功能。由 `firmware/kernel/build-modules.sh` 生成，
不要手改；改配置后重新运行它。

## 来源

- 源码：luckfox-pico SDK 提交 `e2b0ffa22eb7cf158988d241b967a5583942d2ce` 的 `sysdrv/source/kernel`
  （板上的 luckfox-config、insmod_wifi.sh 和这个提交逐字节相同，见 firmware/README.md）
- 出厂配置：`luckfox_rv1106_linux_defconfig` + `rv1106-bt.config` + `firmware/kernel/stock-board.config`
  （关掉 `SND_USB_AUDIO`：出厂内核编译于 2025-06-09，这一项是两天后的 e2b0ffa22 才加进 defconfig 的）
- 模块配置：出厂配置 + `firmware/kernel/foxcar-modules.config`（只新增 =m 选项和 HIDRAW、INPUT_JOYSTICK、
  JOYSTICK_XPAD_FF 三个只影响模块的布尔项），完整配置见 `config-5.10.160-foxcar-modules`，
  相对出厂配置的差异见 `config.diff`
- 工具链：SDK 自带 `arm-rockchip830-linux-uclibcgnueabihf-gcc (crosstool-NG 1.24.0) 8.3.0`
- 构建参数：`LOCALVERSION=`、`KBUILD_BUILD_VERSION=13`、`KBUILD_BUILD_TIMESTAMP="Mon Jun 9 17:15:47 CST 2025"`，
  `strip --strip-debug`（和 SDK 的 `INSTALL_MOD_STRIP=1` 相同）

## 和出厂内核的匹配程度

- vermagic：`5.10.160 mod_unload ARMv7 thumb2 p2v8 `（没有 SMP、没有抢占、没有 MODVERSIONS）
- **CONFIG_MODVERSIONS 没开**：insmod 只比较 vermagic 字符串，不逐个核对符号 CRC。
  如果板上内核的配置和这里重建的不一样，结构体布局可能不同，insmod 不会拒绝，而是运行时出错。
- 编译时验证过：同一份源码分别按出厂配置和“出厂配置 + 本片段”编译，`System.map`、`vmlinux.symvers`、
  `modules.builtin` 逐字节相同（加模块没有改动内核本体）；每个模块的未定义符号都由出厂内核导出或同批模块提供。
- 重建的出厂内核和板上的 `/proc/kallsyms`（lead 从板子取的 `.work/board-snapshot/kallsyms.txt`）逐个核对过：
  36703 个内核代码符号（`_stext`–`_etext` 和 `_sinittext`–`_einittext`）的地址、类型、名字全部相同
  （`BOARD_KALLSYMS=... firmware/kernel/build-modules.sh`，用 `firmware/kernel/compare-kallsyms.sh` 比较）。
- `kernel.expect` 是这个参考内核的指纹，`install-stock.sh --check/--apply` 自动拿它和板子比较，
  任何一项不同就拒绝安装：

  ```
  b00081c0 T _stext
  b014d128 T crypto_alloc_shash
  b02c41bc T input_register_device
  b03a897c T hci_register_dev
  b03f06f0 T _etext
  36703 个代码符号，规整后全表 sha256 6c36a77a2576941a08d4ff3850a03582f13924bbe523794357172a2d9f4b0b87
  /proc/iomem：Kernel code 大小 0x5fb000（_text 到 __init_begin），Kernel data 大小 0x878a0（_sdata 到 _end）
  ```

  kallsyms 只有代码符号，数据段只能靠 `/proc/iomem` 的两个大小粗略核对（板上还没看过 `/proc/iomem`）。
- 上一版按 e2b0ffa22 原样的 defconfig 重建，带着 `SND_USB_AUDIO=y`（以及它选上的 `SND_HWDEP`、
  `SND_RAWMIDI`）。sound/ 在链接顺序里位于 drivers/ 和 net/ 之间，所以 `input_register_device`
  及之前的地址都对，之后整体多出约 74 KB（当时给出的 `hci_register_dev` b03bb13c、`_etext` b0403058 是错的）。
  修正配置后重新编出的 13 个 .ko 和以前逐字节相同（这些模块的源码不引用那几个声卡选项），
  `SHA256SUMS` 没有变化；变的是参考内核，现在它和板上内核完全一致。
- `stock-modules.txt` 是重建的出厂配置在内核树里会编出的模块，应该都能在板上 `/oem/usr/ko/` 找到
  （那里还有 aic8800、rockit 等树外模块）。出厂配置里 CRYPTO_CMAC 被 BT=y 选成内置，如果板上有 cmac.ko，
  要么是残留文件，要么配置不同——以 `kernel.expect` 的核对为准。

## 文件

| 模块 | 作用 | depends |
| --- | --- | --- |
| af_alg.ko | AF_ALG 套接字（bluetoothd 5.65 用它做 ecb(aes)、cmac(aes)） | |
| algif_hash.ko | AF_ALG 哈希（cmac） | af_alg |
| algif_skcipher.ko | AF_ALG 分组密码（ecb） | af_alg |
| ff-memless.ko | 手柄震动的通用实现 | |
| hid.ko | HID 核心（含 hidraw） | |
| hid-generic.ko | 通用 HID 驱动 | hid |
| uhid.ko | /dev/uhid，BLE 手柄（HOG）走它 | hid |
| hidp.ko | 经典蓝牙 HID（内核 HIDP） | hid |
| hid-microsoft.ko | Xbox One S / Series 蓝牙手柄（045E:02E0/02FD 必须由它驱动） | hid, ff-memless |
| hid-nintendo.ko | Switch Pro 手柄 | hid |
| usbhid.ko、xpad.ko | USB 手柄（Ultra W 的 USB 默认是从机模式，用不上，备用） | hid / ff-memless |
| joydev.ko | /dev/input/js*（守护进程用 event 设备，不需要） | |

`SHA256SUMS` 是校验和，`MODULES.txt` 是 modinfo 摘要，`BUILDINFO.txt` 是构建信息，`kernel.expect` 是参考内核指纹。
出厂已有 `aes_generic.ko`（CRYPTO_AES=m），ecb、cmac 内置，所以这里没有。

## 安装和加载

`firmware/install-stock.sh --apply` 先核对板上内核和 `kernel.expect` 一致，再把模块和 `kernel.expect`
放到 `/oem/usr/ko/foxcar/`。`/etc/init.d/S35foxcar-modules` 开机时（S40bluetoothd 之前）先用
`kernel.expect` 核对 `/proc/kallsyms` 的五个地址（不一致或缺文件就不加载，`S35foxcar-modules check`
手动核对），再按依赖顺序 insmod：

```
/oem/usr/ko/aes_generic.ko（出厂）
af_alg → algif_hash → algif_skcipher
ff-memless → hid → hid-generic → uhid → hidp → hid-microsoft → hid-nintendo（FOXCAR_MODULES_EXTRA，可改）
```

板上没有 udev/mdev，modprobe 也不认识 `/oem/usr/ko`，所以不会自动加载。
手动测试（先不重启）：

```sh
adb shell 'insmod /oem/usr/ko/aes_generic.ko; cd /oem/usr/ko/foxcar && for m in af_alg algif_hash algif_skcipher ff-memless hid hid-generic uhid hidp hid-microsoft hid-nintendo; do insmod ./$m.ko || echo "FAIL $m"; done; lsmod; ls -l /dev/uhid; dmesg | tail -20'
```

期望：没有 FAIL，dmesg 没有 `Invalid module format`、`Unknown symbol`、oops；`/dev/uhid` 存在（misc 10:239）。
S35 加载前写 `.loading` 标记、加载完删除，开机时发现残留标记会跳过加载，防止坏模块让板子每次开机都卡死。

所有 HID 专用驱动出问题时的兜底：在 `/etc/default/foxcar` 写 `FOXCAR_HID_IGNORE_SPECIAL=1`，
hid.ko 带 `ignore_special_drivers=1` 加载，所有手柄都交给 hid-generic。

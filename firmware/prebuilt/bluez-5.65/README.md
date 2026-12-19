# 带 input/hog 插件的 bluetoothd（BlueZ 5.65）

出厂镜像的 `/usr/libexec/bluetooth/bluetoothd`（5.65）编译时没开 HID/HOG，连不了手柄。
这里是用出厂镜像同一份 Buildroot 配置重编、只多开了这两个插件的版本，可以直接替换。
由 `firmware/buildroot/build-bluez.sh` 生成，不要手改。

## 来源

- Buildroot：SDK 提交 `e2b0ffa22` 自带的 `sysdrv/tools/board/buildroot/buildroot-2023.02.6.tar.gz`，
  按 SDK 的 `sysdrv/Makefile` 放入同一提交的 `luckfox_pico_w_defconfig`、`busybox.config` 和 Luckfox 补丁
  （`hcitool_patch` 等）
- 配置：`luckfox_pico_w_defconfig` + `firmware/buildroot/foxcar.config`
  （`BR2_PACKAGE_BLUEZ5_UTILS_PLUGINS_HID=y`、`..._PLUGINS_HOG=y`、`..._MONITOR=y`），
  工具链同 SDK（uClibc-ng，`arm-rockchip830-linux-uclibcgnueabihf` gcc 8.3.0）
- configure 里和插件相关的：`--enable-hid --enable-hog --enable-monitor`，其余（a2dp、avrcp、network、
  deprecated、experimental、client、tools）和出厂配置相同
- 内置插件（strip 前从符号表读出）：a2dp autopair avrcp battery deviceinfo gap **hog** hostname **input**
  network policy scanparam wiimote
- 只编了 bluez5_utils 一个包，Buildroot 的 target-finalize 没跑，脚本按它的方式 strip
  （`--remove-section=.comment --remove-section=.note`）

## 文件

| 文件 | 安装位置 | NEEDED | sha256 |
| --- | --- | --- | --- |
| bluetoothd | /usr/libexec/bluetooth/bluetoothd | libglib-2.0.so.0 libdbus-1.so.3 libc.so.0 ld-uClibc.so.1 | 0c4ebc271e4ca757ca0d1142408cc3691c2ef8c89fc16b709c05bbaca48d0269 |
| btmon | /usr/bin/btmon（出厂没有，抓蓝牙包排查用） | libglib-2.0.so.0 libc.so.0 ld-uClibc.so.1 | 6b1848a86f902e78c889a9d812da3f15644548e6dde94232f7b95050c7033e1a |

解释器都是 `/lib/ld-uClibc.so.0`。依赖的 glib（2.72.3）和 dbus（1.12.28）与出厂 bluetoothd 本来就要用的
是同一份 Buildroot 配置编出的，板上一定有；`install-stock.sh --check` 会在板上逐个确认这些库存在。
`BUILDINFO.txt` 里有完整的构建信息和同时编出的库列表。

## 安装、还原

`firmware/install-stock.sh --apply` 第一次替换前把原文件备份为 `/usr/libexec/bluetooth/bluetoothd.stock`
（已有备份就不再覆盖），然后放入新文件。还原：

```sh
adb shell 'cp -a /usr/libexec/bluetooth/bluetoothd.stock /usr/libexec/bluetooth/bluetoothd; /etc/init.d/S40bluetoothd restart'
```

## 板上确认插件加载

```sh
adb shell '/etc/init.d/S40bluetoothd stop; (/usr/libexec/bluetooth/bluetoothd -n -d >/tmp/btd.log 2>&1 &); sleep 3; killall bluetoothd; grep -iE "plugin|input|hog|crypto|alg" /tmp/btd.log | head -20; /etc/init.d/S40bluetoothd start'
```

期望看到 input、hog 插件加载，没有 AF_ALG 相关的错误（需要先由 S35foxcar-modules 加载 af_alg、algif_*、aes_generic）。
input 插件读 `/etc/bluetooth/input.conf`，经典蓝牙手柄需要 hidp.ko，BLE 手柄需要 uhid.ko（`/dev/uhid`）。

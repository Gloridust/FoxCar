# 固件

官方 Ultra W 镜像缺少蓝牙手柄支持（内核没有 HID/UHID/HIDP，bluetoothd 没有 input/hog 插件），
WiFi 也只有客户端模式。这里放两条路线需要的全部改动，只放改动和小体积的编译产物，不放 SDK 本体。

| 路线 | 适合 | 做法 |
| --- | --- | --- |
| A. 出厂镜像 + 补丁 | 不想重刷系统 | 预编译内核模块、重编的 bluetoothd、板端脚本、启动脚本、动态设备树覆盖层，`install-stock.sh` 通过 adb 安装 |
| B. 自编完整镜像 | 长期使用、多台车 | `apply-sdk.sh` 把内核配置片段、补丁、设备树、Buildroot 片段、覆盖层应用到 SDK，再按 SDK 方法编译烧录 |

原因和取舍见 [docs/feasibility.md](../docs/feasibility.md) 第 3 节，脚本接口见 [docs/protocol.md](../docs/protocol.md)。

## 目录

```
firmware/
├── install-stock.sh            路线 A：adb 安装（默认预演，--check 只读检查，--apply 执行；不重启不刷机）
├── apply-sdk.sh                路线 B：把改动应用到一份 SDK（可重复执行，--dry-run 预演）
├── docker/                     构建环境（Debian bookworm + SDK 工具链只读挂载），env.sh 是公共函数
├── kernel/
│   ├── foxcar.config           路线 B 内核配置片段（HID、UHID、HIDP、AF_ALG 等内置）
│   ├── foxcar-modules.config   路线 A 模块配置（全部 =m，不改内核本体）
│   ├── stock-board.config      路线 A 出厂配置的修正（关 SND_USB_AUDIO，和板上内核逐符号一致）
│   ├── check-config.sh         在 Docker 里验证片段合并后每个选项都生效
│   ├── build-modules.sh        路线 A：按出厂配置编译内核并编出新增模块、生成内核指纹
│   ├── kallsyms-norm.awk       把 System.map / /proc/kallsyms 规整成可比较的代码符号表
│   ├── compare-kallsyms.sh     逐个符号比较两份符号表（System.map 对板上 kallsyms）
│   └── patches/                L2CAP ERTM 补丁（主线 98d2c3e17310）
├── buildroot/
│   ├── foxcar.config           Buildroot 片段：BlueZ input/hog 插件、btmon
│   └── build-bluez.sh          用 SDK 自带 Buildroot 只编 bluez5_utils，得到可直接替换的 bluetoothd
├── dts/
│   ├── foxcar-pins.dts         路线 A 动态覆盖层：打开 PWM8_M1 / PWM9_M1
│   ├── foxcar-rgb-off.dts      关闭 RGB 屏接口（对照用，不要动态加载）
│   ├── foxcar-board.dtsi       路线 B 设备树补充
│   ├── check-dtbo.sh、pins.py  编译并检查合并结果、列出小车引脚被谁占用
│   └── README.md               引脚冲突说明
├── overlay/                    根文件系统覆盖层（两条路线共用）
│   ├── usr/bin/foxcar-wifi     WiFi：status | scan | connect <ssid> <psk> | ap on|off
│   ├── usr/bin/foxcar-bt       蓝牙：devices | scan <秒> | pair <mac> | remove <mac>
│   ├── usr/bin/foxcar-udisk    U 盘挂载：add|remove <设备名>（由下面的 udev 规则调用）
│   ├── etc/udev/rules.d/61-foxcar-udisk.rules  U 盘插上挂到 /mnt/udisk，拔掉卸载
│   ├── etc/init.d/S35foxcar-modules  按顺序加载模块、关 ERTM（在 S40bluetoothd 之前）
│   ├── etc/init.d/S98foxcar-net      开机配网：有保存的 WiFi 就连，30 秒连不上或没有就开热点
│   ├── etc/init.d/S99foxcar          启动 foxcar 守护进程：重启退避、safe-stop、日志轮转
│   ├── etc/bluetooth/main.conf、input.conf
│   └── etc/default/foxcar      所有可调项（默认值，全部注释掉）
├── prebuilt/
│   ├── 5.10.160/               路线 A 的 13 个内核模块、清单和参考内核指纹 kernel.expect（见其中 README.md）
│   ├── bluez-5.65/             路线 A 的 bluetoothd、btmon（build-bluez.sh 生成）
│   └── dtbo/foxcar-pins.dtbo   覆盖层编译结果（手动 configfs 加载时用）
└── test/                       板端脚本测试（busybox + 测试替身 + JSON 检查）、install-stock.sh 测试（假 adb）、shellcheck
```

所有构建都在 Docker 里做（不需要 sudo），输出和缓存放在 `.work/firmware/`。
SDK 的稀疏克隆在 `.work/sdk`（只读，只从里面提取文件）。

## 出厂镜像是怎么对上的

板上：`Luckfox_Pico_Ultra_W_EMMC_250607`，`uname -r` 5.10.160，`/proc/version` 结尾
`#13 Mon Jun 9 17:15:47 CST 2025`，没有 `/proc/config.gz`。

SDK 提交 `e2b0ffa22`（2025-06-11，"Pullrequest fix backlight (#291)"）里的 `luckfox-config`、
`insmod_wifi.sh` 和板上的 sha256 一致，`insmod_ko.sh`、`S99hciinit`、`RkLunch.sh` 也相同，
所以用这个提交的内核源码重建出厂内核。但出厂内核编译于 2025-06-09，比这个提交早两天：
e2b0ffa22 往 defconfig 里加的四项（BACKLIGHT_PWM 改成 =m、USB_SERIAL_CH343、RTL8723BS、SND_USB_AUDIO）
里，前三项出厂内核已经有了，`SND_USB_AUDIO` 还没有。所以出厂配置是
`luckfox_rv1106_linux_defconfig + rv1106-bt.config + kernel/stock-board.config`（最后一个只关掉
SND_USB_AUDIO）。按这个配置重建的内核和板上 `/proc/kallsyms` 逐个核对过：36703 个内核代码符号的
地址、类型、名字全部相同。

这份配置：没有 SMP、PREEMPT_NONE、MODULE_UNLOAD、**没有 MODVERSIONS**、没有模块签名、THUMB2，
所以模块的 vermagic 是 `5.10.160 mod_unload ARMv7 thumb2 p2v8 `（和板上内核一致才能 insmod）。
没有 MODVERSIONS 意味着内核不会逐个核对符号的 CRC，结构体布局如果不同不会被 insmod 拦住，
所以 `install-stock.sh` 在安装前自动核对板上内核和参考内核的指纹（`prebuilt/5.10.160/kernel.expect`），
不一致就拒绝安装。

上一版没有 stock-board.config，参考内核多编了 USB 声卡驱动（连同它选上的 SND_HWDEP、SND_RAWMIDI）。
sound/ 在链接顺序里位于 drivers/ 和 net/ 之间，所以 `_stext`、`crypto_alloc_shash`、
`input_register_device` 对得上，`hci_register_dev`、`_etext` 往后错了约 74 KB——lead 在板上核对时发现的。
修正后重编的 13 个模块和上一版逐字节相同（`SHA256SUMS` 不变），这些模块本来就不受那几个声卡选项影响；
现在能确定的是它们对应的参考内核和板上内核完全一致。

## 路线 A：出厂镜像 + 补丁

### 1. 在 PC 上构建（已构建好的产物已经在 prebuilt/ 里，改了配置才需要重跑）

```sh
firmware/kernel/check-config.sh     # 验证两份内核片段（约 1 分钟）
firmware/kernel/build-modules.sh    # 出厂配置内核 + 新增模块 + kernel.expect，首次约 15 分钟（8 线程）
BOARD_KALLSYMS=.work/board-snapshot/kallsyms.txt firmware/kernel/build-modules.sh
                                    # 同上，并和板上 cat /proc/kallsyms 的结果逐个符号核对，不一致就失败
firmware/buildroot/build-bluez.sh   # bluetoothd，首次约 40 分钟（下载源码 + host-python3 + glib）
firmware/dts/check-dtbo.sh          # 覆盖层编译和合并检查（需要先跑 build-modules.sh）
firmware/test/run.sh                # 板端脚本测试 + shellcheck
(cd onboard && make dist)           # 守护进程和网页
```

### 2. 安装

```sh
firmware/install-stock.sh            # 预演：打印所有 adb 命令，不连接板子
firmware/install-stock.sh --check    # 只读检查板子，然后打印将要执行的命令
firmware/install-stock.sh --apply    # 先做同样的检查，通过了才执行；不会重启
```

`--check` 和 `--apply` 的检查（全部只读）：

- 内核指纹：从板上读 `/proc/kallsyms` 和 `/proc/iomem`，和 `prebuilt/5.10.160/kernel.expect` 比较——
  `_stext` b00081c0、`crypto_alloc_shash` b014d128、`input_register_device` b02c41bc、
  `hci_register_dev` b03a897c、`_etext` b03f06f0 五个地址，规整后全部 36703 个代码符号的个数和 sha256，
  `Kernel code` 大小 0x5fb000、`Kernel data` 大小 0x878a0。**任何一项不同就拒绝安装**（退出码 1，板上什么都不改），
  板上的 kallsyms 存到 `.work/kallsyms-mismatch.txt`，可以用 `kernel/compare-kallsyms.sh` 找出差在哪。
  地址全是 0（kptr_restrict）也拒绝；`/proc/iomem` 读不到只警告。`uname -r` 不是 5.10.160 也拒绝。
- RGB：读 `/proc/device-tree/syscon@ff000000/rgb/status`（debugfs 已挂载时顺便列出 pin 48–59 的归属），
  RGB 开着就打印下面第 3 节的 luckfox-config 步骤。这一项不拒绝安装，但关掉 RGB 并重启之前电机不能用。
- 新 bluetoothd 依赖的库在板上都有。

装到板上的位置：模块 `/oem/usr/ko/foxcar/`，bluetoothd 替换 `/usr/libexec/bluetooth/bluetoothd`
（原文件留在 `bluetoothd.stock`），脚本 `/usr/bin/foxcar-wifi`、`/usr/bin/foxcar-bt`、`/usr/bin/foxcar-udisk`，
启动脚本 `/etc/init.d/S35foxcar-modules`、`S98foxcar-net`、`S99foxcar`，
`/etc/bluetooth/{main,input}.conf`，`/etc/default/foxcar`（已有则不覆盖），`/etc/udev/rules.d/61-foxcar-udisk.rules`，
覆盖层 `/mnt/cfg/dtbo/foxcar-pins.dts`，守护进程 `/usr/bin/foxcar`、网页 `/usr/share/foxcar/web/`、
`/etc/foxcar.conf`（不存在时从样例生成），目录 `/opt/foxcar/data`、`/userdata/foxcar`。

### 3. RGB 屏接口占用了小车的引脚（板上已确认，必须手动关掉）

出厂设备树里 `rgb` 节点的 `lcd-pins` 包含 GPIO1_C0–C7、GPIO1_D0–D3，也就是小车的全部引脚
（`check-dtbo.sh` 的输出列出了每个引脚被谁占用）。lead 在板上用 debugfs 确认过：pin 48–59
（gpio1-16..27）全部是 `ff000000.syscon:rgb (GPIO UNCLAIMED) function lcd group lcd-pins`。
GPIO 不受影响（瑞芯微的 pinctrl 不严格，GPIO 申请会把引脚切回 GPIO 功能），但 PWM 打开输出时要申请
pwm8m1/pwm9m1 引脚组，rgb 占着时 `echo 1 > enable` 会失败，dmesg 里有 `already requested by ...rgb`。
另外显示子系统重新点亮屏幕时会把引脚切回屏幕功能。

`install-stock.sh --check` 会检查并打印这些步骤；脚本自己不改（luckfox-config 直接改写 boot 分区里的设备树）：

1. `adb shell` 进入板子的交互 shell（luckfox-config 是 dialog 菜单，要有终端）
2. 运行 `luckfox-config`
3. 依次选 `1 Advanced Options` → `7 RGB` → `0 disable`，在 “RGB Effective after restart” 上按 OK
4. 按 Cancel 回到主菜单，再按 Cancel 退出
5. `reboot`
6. 重启后 `firmware/install-stock.sh --check` 应显示 “RGB 已关闭”

它把 `rgb`、`panel`、`reserved-memory/linux,cma` 设成 disabled（fdtoverlay 后 dd 回 boot 分区，并更新
FIT 头里的哈希），在 `/etc/luckfox.cfg` 写 `RGB_ENABLE=0`。要恢复屏幕，同一菜单选 `1 enable` 再重启。
详见 [dts/README.md](dts/README.md)。

### 4. 板上验证（lead 执行）

2026-12-19 已在出厂镜像的板子上做过 1)–3)，没有安装（文件推到 `/tmp`，内存盘）：`--check` 全部一致；13 个模块按 S35
的顺序加载全部成功，`/dev/uhid` 是 `crw------- 10, 239`，内核日志只有 usbhid 注册的两行；新 bluetoothd 前台运行时
加载了 input、hog 插件，没有报错。之后又按相反顺序卸载了 HID 相关模块，恢复出厂 bluetoothd。4) 以后还没做。

```sh
# 1) 自动核对内核指纹和 RGB（只读）；内核不一致会以退出码 1 拒绝
firmware/install-stock.sh --check
#   期望：五个地址、全表、Kernel code/data 大小全部“一致”，最后“检查结果：可以安装”
#   手动看的话：adb shell 'grep -E " (_stext|crypto_alloc_shash|input_register_device|hci_register_dev|_etext)$" /proc/kallsyms'
#   期望：b00081c0 T _stext / b014d128 T crypto_alloc_shash / b02c41bc T input_register_device
#         b03a897c T hci_register_dev / b03f06f0 T _etext
#   adb shell 'cat /proc/iomem'：Kernel code 0x00008000-0x00602fff、Kernel data 0x00636000-0x006bd89f
#   （假设内存从物理地址 0 开始；脚本只比较大小）
adb shell 'ls /oem/usr/ko/'          # 和 prebuilt/5.10.160/stock-modules.txt 对比（pwm_bl.ko、r8723bs.ko 应该在）
firmware/install-stock.sh --apply    # 检查通过才会安装

# 2) 手动加载模块（先不重启）
adb shell '/etc/init.d/S35foxcar-modules check'   # 期望：内核和 /oem/usr/ko/foxcar/kernel.expect 一致
adb shell 'insmod /oem/usr/ko/aes_generic.ko; cd /oem/usr/ko/foxcar && for m in af_alg algif_hash algif_skcipher ff-memless hid hid-generic uhid hidp hid-microsoft hid-nintendo; do insmod ./$m.ko || echo "FAIL $m"; done; lsmod; ls -l /dev/uhid; dmesg | tail -20'
#   期望：没有 FAIL、没有 "Invalid module format" / "Unknown symbol"；/dev/uhid 是 crw------- 10, 239
adb shell '/etc/init.d/S35foxcar-modules status'
adb shell 'echo Y > /sys/module/bluetooth/parameters/disable_ertm; cat /sys/module/bluetooth/parameters/disable_ertm'

# 3) bluetoothd 插件
adb shell '/etc/init.d/S40bluetoothd stop; (/usr/libexec/bluetooth/bluetoothd -n -d >/tmp/btd.log 2>&1 &); sleep 3; killall bluetoothd; grep -iE "plugin|input|hog" /tmp/btd.log | head; /etc/init.d/S40bluetoothd start'
#   期望：Loading input plugin、Loading hog plugin，没有 AF_ALG/crypto 相关错误

# 4) PWM 覆盖层（先按第 3 节关掉 RGB 并重启）
adb shell 'mount -t debugfs none /sys/kernel/debug 2>/dev/null; grep -E "gpio1-(1[6-9]|2[0-7]) " /sys/kernel/debug/pinctrl/*/pinmux-pins'
#   关掉 RGB 后 GPIO1_C0..D3（gpio1-16..27）不应再是 "function lcd group lcd-pins"
adb shell 'mkdir -p /sys/kernel/config/device-tree/overlays/foxcar-pins && dtc -I dts -O dtb /mnt/cfg/dtbo/foxcar-pins.dts > /sys/kernel/config/device-tree/overlays/foxcar-pins/dtbo; cat /sys/kernel/config/device-tree/overlays/foxcar-pins/status; for c in /sys/class/pwm/pwmchip*; do echo $c $(readlink $c/device); done'
#   期望：status applied；多出两个 pwmchip，device 指向 ff490000.pwm、ff490010.pwm
adb shell 'c=$(for c in /sys/class/pwm/pwmchip*; do readlink $c/device | grep -q ff490000 && echo $c; done); echo 0 > $c/export; echo 50000 > $c/pwm0/period; echo 10000 > $c/pwm0/duty_cycle; echo 1 > $c/pwm0/enable && echo PWM8 OK; echo 0 > $c/pwm0/enable'
#   enable 失败并且 dmesg 有 "already requested by" 就是 RGB 占用，按上面第 3 节关闭 RGB

# 5) 手柄
adb shell 'foxcar-bt scan 10'                 # 手柄先进入配对模式
adb shell 'foxcar-bt pair XX:XX:XX:XX:XX:XX'
adb shell 'foxcar-bt devices; cat /proc/bus/input/devices; ls /dev/input'

# 6) WiFi（会断开当前 WiFi；接串口或网线操作更稳）
adb shell 'foxcar-wifi status; foxcar-wifi scan'
adb shell 'foxcar-wifi ap on'                 # 手机连 FoxCar-XXXX，密码 foxcar123，应自动弹出遥控页
adb shell 'foxcar-wifi connect "家里WiFi" "密码"'

# 7) 守护进程看护
adb shell '/etc/init.d/S99foxcar start; sleep 5; tail /var/log/foxcar.log; kill -9 $(cat /var/run/foxcar/foxcar.pid); sleep 3; tail /var/log/foxcar.log'
#   期望：日志里有“foxcar 退出（状态 137…）”，之后有 safe-stop 和重新启动；两个 PWM 的 duty_cycle 为 0
```

都没问题后再重启（`adb shell reboot`，脚本不会自己重启），确认开机后：模块已加载（S35）、
覆盖层已加载（S99luckfoxcustomoverlay）、WiFi 按预期进入客户端或热点（`/var/log/foxcar-net.log`）、
foxcar 在运行（`/var/log/foxcar.log`）。

## U 盘

插着 U 盘时录制优先存到 U 盘，规则见 [docs/data-format.md](../docs/data-format.md)。硬件上有三个前提，缺一个就认不到 U 盘：

1. **插在 USB-A 口，USB-C 不供电。** Ultra W 的 USB-A 和 USB-C 共用一个 USB 控制器，中间有切换芯片：USB-C 有电时接通 USB-C，没电时才接通 USB-A（[Luckfox wiki 的 USB 页](https://wiki.luckfox.com/Luckfox-Pico-Ultra/USB)）。所以车上要用排针 5V 供电（UBEC）。排针供电还没在板上确认，见 [docs/hardware.md](../docs/hardware.md)。
2. **USB 切到主机模式。** 出厂是设备模式，给电脑提供 adb 和 USB 网卡。切换方法：在板上运行 `luckfox-config`，选 Advanced Options → USB → host，重启生效。用 `cat /sys/devices/platform/ff3e0000.usb2-phy/otg_mode` 查看，应显示 `host`。切过去以后 USB 线连电脑就没有 adb 了，要通过 WiFi 用 ssh 登录（或接串口）。切回来同样在 luckfox-config 里选 peripheral。
3. **文件系统是 ext4、exFAT 或 FAT32。** 出厂系统没有 NTFS 驱动。只在 Linux 上读的话用 ext4：最快、不分段、有日志，适合直接断电的车。要在 Windows 上读就用 exFAT。不要用 FAT32：它最慢，CPU 占用是 exFAT 的两倍（实测数据见 data-format.md）。

装好后（install-stock.sh 的 scripts 和 config 两部分），插上 U 盘会自动挂到 `/mnt/udisk`，拔掉自动卸载，日志在 syslog（标签 `foxcar-udisk`）。手动挂到 `/mnt/udisk` 也会被用上。

建议的顺序：先在设备模式下（有 adb）`--apply`，把车调通，确认排针供电和 WiFi 都没问题；再切主机模式，插 U 盘采数据。

注意：

- **拔 U 盘前先停止录制。** 录制中拔盘会停止录制，网页报错。已经写进去的帧和日志可用，那一段的 `meta.json` 不完整。
- **关电前先停止录制。** 车是直接断电关机的，FAT/exFAT 没有日志。录 U 盘时守护进程每 5 秒落盘一次，断电最多丢最后几秒。
- **挂载不能加 `flush`。** vfat 的 flush 选项让每关闭一个文件就等最多 100ms，板上实测每秒只能写 2–3 个文件，而录制每秒要写 20 个。
- **FAT32/exFAT 上每 1800 帧（约 90 秒）分一段。** 原因、实测数据和 CPU 占用见 data-format.md。
- **停止录制不等写盘。** 停止后剩下的帧写完、落盘，才发出 `record_stop` 事件。U 盘慢的时候收尾要好几秒，这样手柄和网页的控制指令不会被卡住。

板上验证过（2026-12-19，用回环设备挂的 FAT32 和 exFAT 镜像代替 U 盘）：

- `foxcar-udisk`：能挂 vfat 和 exfat；已经挂着一个盘时不重复挂；拔出时只卸载自己挂的；拒绝非法设备名。
- 守护进程（仿真模式）录到 FAT32：
  - 按 200 帧一段分段，没有丢帧，`continued_from` 正确，tar 下载完整。注意仿真模式在板上靠 CPU 画画面，只有约 4 帧/秒，所以这里不能说明 20 帧/秒不丢帧；速度看上面的文件创建实测。
  - 录制中卸载：发出 `record_stopped`，守护进程继续运行，挂载点底下的目录没有被写入。
  - 卸载后再录存到车上；重新挂上后录回 U 盘，编号连续。

没验证：真 U 盘。udev 规则本身、USB-A 供电、主机模式切换都没测，因为切主机模式会断开 adb。

## 路线 B：自编完整镜像

```sh
cp -a 完整的luckfox-pico ~/luckfox-pico-foxcar      # 需要完整 SDK，不要用 .work/sdk
firmware/apply-sdk.sh ~/luckfox-pico-foxcar --dry-run
firmware/apply-sdk.sh ~/luckfox-pico-foxcar
cd ~/luckfox-pico-foxcar && ./build.sh lunch && ./build.sh
```

改动：`RK_KERNEL_DEFCONFIG_FRAGMENT` 加 `foxcar.config`（HID、HIDP、UHID、HID_MICROSOFT、
HID_NINTENDO=m、AF_ALG、IKCONFIG 等，`check-config.sh` 验证过在 SDK 当前内核上全部生效）；
打 ERTM 补丁（不再需要 `disable_ertm`）；板级 dts 末尾 `#include "foxcar-board.dtsi"`
（PWM8/9 打开、RGB 和面板关闭）；`luckfox_pico_w_defconfig` 加 BlueZ input/hog 插件和 btmon；
覆盖层 `overlay-foxcar` 加入 `RK_POST_OVERLAY`。完整镜像里没有 `/oem/usr/ko/foxcar/`，
S35foxcar-modules 只会关 ERTM（补丁打过后也无害）。没有实际编译过整个镜像。

## 板端脚本

都在 busybox ash 下运行，只用出厂镜像已有的工具（busybox 1.36 的 applet、wpa_supplicant/wpa_cli 2.6、
hostapd 2.6、dnsmasq 2.85、iw、bluetoothctl 5.65）。输出一行 JSON，成功退出码 0，失败
`{"ok":false,"error":"..."}` 且退出码非 0。字段在 docs/protocol.md 的基础上有补充：

- `foxcar-wifi status`：`{"ok":true,"mode":"sta","ssid":"Home","ip":"192.168.1.50","rssi":-52,"state":"COMPLETED"}`；
  热点模式 `{"ok":true,"ssid":"FoxCar-1A2B","ip":"192.168.4.1","rssi":null,"mode":"ap","clients":2}`；
  都没开 `{"ok":true,"mode":"off","ssid":null,"ip":null,"rssi":null}`
- `foxcar-wifi scan`：`networks` 按信号排序、同名合并、跳过隐藏网络；多一个 `cached`（热点模式下网卡不能扫描时返回切换前的缓存）
- `foxcar-wifi connect`：成功时多 `mode`、`ssid`、`ip`
- `foxcar-wifi ap off`：成功时 `{"ok":true,"mode":"sta","ip":"..."}`
- `foxcar-bt devices|scan`：每个设备多 `trusted`、`rssi`、`icon`（手柄是 `input-gaming`）、`hid`（`classic`/`le`/null）
- `foxcar-bt pair`：成功时多 `mac`、`name`、`paired`、`connected`

要点：

- WiFi 只有一块网卡，热点和客户端不能同时开。手机连着热点调用 `connect` / `ap off` 时热点会先关掉，
  这次请求的响应送不回手机；连接失败约 40 秒内热点自动恢复。网页要把“请求断开”当成“正在切换”处理。
- 厂商的 `rkwifi_server`（insmod_wifi.sh 启动）在断线时清地址、DHCP 慢时 `killall udhcpc`、
  连上后禁用其他已保存网络，开机后由 `foxcar-wifi boot` 停掉，自己管 wpa_supplicant 和 udhcpc。
  `S99hciinit` 会在 wlan0 上再起一个 `udhcpc`，热点模式下会清掉 192.168.4.1，常驻的
  `foxcar-wifi guard` 每 3–10 秒清理并补回地址。
- 热点：hostapd WPA2-PSK（CCMP），SSID `FoxCar-<wlan0 MAC 后四位>`，密码在 `/userdata/foxcar/ap.conf`
  （首次开热点时生成，默认 `foxcar123`，请改掉），dnsmasq 发 192.168.4.10–100，所有域名解析到
  192.168.4.1（强制门户由 foxcar 在 80 端口跳转）。
- `connect` 把网络写进 `/data/wpa_supplicant.conf`（只在连上后 `save_config`，连不上的不保存），
  SSID 用十六进制传给 wpa_cli，任何字符都行；30 秒内没关联上或没拿到地址就回热点。
- 蓝牙：bluetoothctl 非交互模式不注册配对代理，bluetoothd 于是按 NoInputNoOutput 发起配对，
  Just Works 由内核自动确认，效果等同于 NoInputNoOutput 代理。没有代理时“授权服务”请求会被拒，
  所以先 `trust` 再 `pair`，手柄配对后自己回连不需要授权。重新配对由 main.conf 的
  `JustWorksRepairing = always` 放行（代价：附近设备可以冒充已配对手柄重新配对）。
- 耗时都在守护进程的超时内：wifi status 8 秒、scan 25 秒、connect 60 秒（实际最多约 45 秒）、
  ap 30 秒（ap off 最多约 28 秒）；bt devices 8 秒、scan 40 秒（秒数建议 5–20）、pair 45 秒（实际最多 40 秒）。

## 开机顺序

```
S21appinit   RkLunch.sh：后台加载摄像头/NPU/rockit 驱动，insmod_wifi.sh（WiFi 驱动、aes_generic、rkwifi_server），最后启动 rkipc
S35foxcar-modules  核对内核（kernel.expect 的五个地址）→ aes_generic → af_alg → algif_hash → algif_skcipher → ff-memless → hid → hid-generic → uhid → hidp → hid-microsoft → hid-nintendo；disable_ertm=Y
S40bluetoothd      读 /etc/bluetooth/main.conf、input.conf
S98foxcar-net      后台：foxcar-wifi boot（等 wlan0 和 insmod_wifi.sh，停 rkwifi_server，连 WiFi 或开热点，留下 guard）
S99foxcar          后台看护进程：等 RkLunch.sh 跑完、等两个 PWM 出现（最多 60 秒），只结束 rkipc，启动 foxcar
S99hciinit         hciattach、hci0 up（以及一个多余的 udhcpc，由 guard 处理）
S99luckfoxcustomoverlay  加载 /mnt/cfg/dtbo/foxcar-pins.dts
```

S99foxcar：`LD_LIBRARY_PATH=/oem/usr/lib`（librknnmrt、librockit、librockchip_mpp、librkaiq、librga），
foxcar 不管因为什么退出（包括 kill -9、OOM）都先执行 `foxcar --safe-stop --config /etc/foxcar.conf`
把 PWM 占空比清零、STBY 拉低，再按 1、2、4…60 秒退避重启；`stop` 发 SIGTERM，最多等 10 秒，最后再 safe-stop 一次。
日志 `/var/log/foxcar.log` 超过 512KB 转存为 `.1`。不调用 `RkLunch-stop.sh`（它会 `killall udhcpc`）。

S35foxcar-modules 每次加载前用 `/oem/usr/ko/foxcar/kernel.expect`（install-stock.sh 和模块一起装上）
核对 `/proc/kallsyms` 里的五个地址，不一致（比如以后换过内核）或缺少这个文件就不加载，
`/etc/init.d/S35foxcar-modules check` 可以手动核对。还有防死循环保护：加载前写
`/oem/usr/ko/foxcar/.loading`，加载完删除；开机发现上次留下的标记就跳过加载（说明上次加载途中死机），
排查后删掉这个文件即可。

## 已验证（PC 上，没有板子）

| 命令 | 结果 |
| --- | --- |
| `firmware/kernel/check-config.sh` | foxcar.config 在 SDK 当前内核上 23/23 生效；foxcar-modules.config 在 e2b0ffa22 + stock-board.config 上 17/17 生效（含 SND_USB_AUDIO=n），和出厂配置相比只多出 =m 和三个允许的布尔项，内核本体选项没有变化 |
| `CLEAN=1 BOARD_KALLSYMS=.work/board-snapshot/kallsyms.txt firmware/kernel/build-modules.sh` | 从零编译：参考树（出厂配置）和板上 `/proc/kallsyms` 的 36703 个内核代码符号地址、类型、名字逐个相同（`_stext` b00081c0 … `_etext` b03f06f0，`_sinittext` b0603460，`_einittext` b061b96c）；出厂配置树和模块树的 System.map、vmlinux.symvers、modules.builtin 逐字节相同；13 个模块的未定义符号全部由出厂内核导出或同批模块提供；vermagic 全部是 `5.10.160 mod_unload ARMv7 thumb2 p2v8 `；CONFIG_MODVERSIONS 未开 |
| `firmware/dts/check-dtbo.sh` | 出厂 DTB 不带 `__symbols__`；覆盖层合并后 pwm@ff490000/ff490010 为 okay，分别占用 GPIO1_C4/C5（功能 3）；rgb 仍占用全部小车引脚；叠加关闭 RGB 后除两个 PWM 外没有占用；自编镜像 dts + foxcar-board.dtsi 预处理编译通过，检查同样通过 |
| `firmware/test/run.sh` | 用板上 busybox.config 编出的 busybox 1.36.1 跑 73 项：每条子命令输出合法 JSON、退出码和 ok 一致；中文/emoji/引号/反斜杠/制表符 SSID、非法 UTF-8、全零隐藏 SSID；热点配置内容；连接失败回热点；开机两种流程；蓝牙扫描过滤和排序、先 trust 再 pair、配对失败清理、bluetoothd 不在时 4 秒超时；S99foxcar 崩溃重启、每次退出都 safe-stop、LD_LIBRARY_PATH；S35foxcar-modules 内核一致才按顺序加载、地址不同/全 0/缺 kernel.expect 都不加载 foxcar 模块。再跑 install-stock-test.sh（13 项）。shellcheck（-s dash）无警告 |
| `firmware/apply-sdk.sh` | 在从 SDK 当前版本取出的最小目录上执行：10 处改动全部正确，第二次执行全部跳过（覆盖层重新生成除外） |
| `firmware/test/install-stock-test.sh` | 假 adb（先确认 PATH 里的 adb 是替身）、合成符号表，13 项：预演不调用 adb；指纹一致才安装；`hci_register_dev` 地址不同、五个地址对但别的符号不同、地址全 0、`Kernel data` 大小不同、`uname -r` 不同都拒绝，且拒绝时没有任何 push 或修改命令；RGB 开着（设备树或 debugfs）打印 luckfox-config 步骤但不拒绝；`/proc/iomem` 读不到只警告。`BOARD_KALLSYMS=.work/board-snapshot/kallsyms.txt` 时再加 1 项：板子真实的 `/proc/kallsyms`（CRLF、带模块符号）配真的 `kernel.expect` 走 `--check`，五个地址和 36703 个符号全部一致、可以安装（iomem 用的是按 kernel.expect 编的假数据） |
| `firmware/buildroot/build-bluez.sh` | 用 SDK 自带 Buildroot 2023.02.6 + 出厂 defconfig + 片段编出 bluez5_utils 5.65（约 35 分钟）：configure 带 `--enable-hid --enable-hog --enable-monitor`，符号表里有 input、hog 内置插件；bluetoothd 依赖 libglib-2.0.so.0、libdbus-1.so.3、libc.so.0、ld-uClibc.so.1，详见 prebuilt/bluez-5.65/README.md |

## 还需要在板上验证

1. `install-stock.sh --check` 全部一致（代码段已用板子的 kallsyms.txt 在 PC 上核对过；`/proc/iomem` 的两个大小还没在板上看过），模块能加载、`/dev/uhid` 出现
2. 新 bluetoothd 在板上能启动、加载 input/hog 插件，依赖库齐全（`install-stock.sh --check` 会查）
3. 经典蓝牙手柄（走 hidp）和 BLE 手柄（走 uhid）能配对、出现 `/dev/input/event*`；Xbox 手柄在 `disable_ertm=Y` 下能连
4. 用 luckfox-config 关掉 RGB 并重启后，小车引脚不再被 lcd-pins 占用；动态覆盖层能加载，两个 PWM 能输出
5. hostapd 在 AIC8800 上能起热点（hw_mode g、信道 6、802.11n），手机能弹出遥控页；热点模式下 `iw scan ap-force` 是否支持
6. `connect` 后 wpa_supplicant 正常保存配置，重启后自动连回；`rkwifi_server` 被停掉后没有副作用
7. S99foxcar 的启动等待时间是否合适（RkLunch.sh 后台部分实际要跑多久）
8. 切到 USB 主机模式、排针供电后，USB-A 口上的 U 盘能被 udev 规则自动挂到 `/mnt/udisk`，拔出能自动卸载；真 U 盘上 20 帧/秒录制不丢帧

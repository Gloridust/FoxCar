# 设备树改动

小车引脚（docs/hardware.md）：GPIO1_C0–C3 电机方向（AIN1/AIN2/BIN1/BIN2），GPIO1_C4 = PWM8_M1（PWMA），
GPIO1_C5 = PWM9_M1（PWMB），GPIO1_C6 STBY，GPIO1_D0–D3 编码器，SARADC 电池电压。
方向、STBY、编码器由守护进程通过 GPIO 字符设备操作，不需要设备树节点；需要改的只有两个 PWM。

## 出厂镜像：动态覆盖层 foxcar-pins.dts

`pwm@ff490000`（pwm8）和 `pwm@ff490010`（pwm9）在出厂设备树里是 disabled，pinctrl-0 已经指向
m1 引脚组。`foxcar-pins.dts` 只把两者改成 okay。

- 放到板上 `/mnt/cfg/dtbo/foxcar-pins.dts`，开机时 `S99luckfoxcustomoverlay start` 用板上 dtc 编译，
  通过 configfs 加载到 `/sys/kernel/config/device-tree/overlays/foxcar-pins`，不改 boot 分区。
- 板上 dtc 不走 C 预处理器，所以文件里没有 `#include`；出厂 DTB 没有 `__symbols__`（`check-dtbo.sh` 验证过），
  所以用 `&{/pwm@ff490000}` 路径引用。
- 不要往 `/mnt/cfg/fdt_overlay/` 放东西：`S99luckfoxcustomoverlay stop` 每次关机都会把那里的覆盖层
  写进 boot 分区。
- 手动加载/卸载（测试用）：

  ```sh
  mkdir /sys/kernel/config/device-tree/overlays/foxcar-pins
  dtc -I dts -O dtb /mnt/cfg/dtbo/foxcar-pins.dts > /sys/kernel/config/device-tree/overlays/foxcar-pins/dtbo
  cat /sys/kernel/config/device-tree/overlays/foxcar-pins/status      # applied
  rmdir /sys/kernel/config/device-tree/overlays/foxcar-pins           # 卸载
  ```

  也可以用编好的 `firmware/prebuilt/dtbo/foxcar-pins.dtbo`。守护进程按控制器地址
  （`/sys/class/pwm/pwmchip*/device` 指向 `ff490000.pwm`、`ff490010.pwm`）找 PWM，不依赖 pwmchip 编号。

## RGB 屏接口的引脚冲突

出厂设备树里 `/syscon@ff000000/rgb` 是 okay，它的 `lcd-pins` 包含 GPIO1_C0–C7、GPIO1_D0–D3、GPIO2_A0–B1，
覆盖了小车的全部引脚。`check-dtbo.sh` 的输出：

```
GPIO1_C0 AIN1      /syscon@ff000000/rgb（功能 1，lcd-pins）
...
GPIO1_C4 PWMA      /syscon@ff000000/rgb（功能 1，lcd-pins）、/pwm@ff490000（功能 3，pwm8m1-pins）
```

影响：

- GPIO：瑞芯微 pinctrl 不严格，GPIO 申请成功并把引脚切回 GPIO 功能，可以用。但显示子系统重新点亮屏幕
  （`rockchip_rgb_encoder_enable` 会重新选择 default 引脚状态）时会把这些引脚切回屏幕功能。
- PWM：PWM 驱动在 `enable` 时申请 pwm8m1/pwm9m1 引脚组，rgb 已占用时失败，sysfs 写 `enable` 报错，
  dmesg 有 `pin gpio1-20 already requested by ...rgb; cannot claim for ff490000.pwm`。

板上已确认（lead 用 debugfs 看过）：gpio 层面 GPIO1_C0–C3、C6、D0–D3 未被申请，但 pinmux 层面
pin 48–59（gpio1-16..27 = C0..D3）全部是 `ff000000.syscon:rgb (GPIO UNCLAIMED) function lcd group lcd-pins`。
自己看：

```sh
mount -t debugfs none /sys/kernel/debug
grep -E "gpio1-(1[6-9]|2[0-7]) " /sys/kernel/debug/pinctrl/*/pinmux-pins   # gpio1-16..27 = C0..D3
ls -l /sys/bus/platform/drivers/rockchip-rgb/ 2>/dev/null                  # 有 ...rgb 链接说明 rgb 驱动已绑定
cat /proc/device-tree/syscon@ff000000/rgb/status                           # okay = RGB 开着
```

`firmware/install-stock.sh --check` 会读最后这个 status（debugfs 已挂载时也看 pinmux-pins），RGB 开着就打印
关闭步骤。关闭方法：`adb shell` 里运行 `luckfox-config`，依次选 `1 Advanced Options` → `7 RGB` → `0 disable`，
OK 后按 Cancel 退出，然后 `reboot`。它把 `rgb`、`panel` 设为 disabled（还会关掉 CMA 预留
`reserved-memory/linux,cma`）写进 boot 分区里的设备树，在 `/etc/luckfox.cfg` 写 `RGB_ENABLE=0`，重启生效。
`foxcar-rgb-off.dts` 是同样内容（不含 CMA），只用于 `check-dtbo.sh` 验证；不要把它放进 `/mnt/cfg/dtbo/`
动态加载——rgb 是 DRM 组件，运行中解绑会拆掉整个显示子系统，厂商没有测试过。

## I2C 的 "config" 引脚状态

i2c3、i2c4 节点有 `pinctrl-names = "default", "config"`，config 状态列出了其他复用选项（i2c3m1 在 GPIO1_D2/D3，
i2c4m1 在 GPIO1_C2/C3）。内核不会应用名为 config 的状态（只有 luckfox-config 读它），所以不算占用；
实际使用的是 i2c3m2（触摸屏）和 i2c4m2（摄像头）。

## 自编镜像：foxcar-board.dtsi

`firmware/apply-sdk.sh` 把它复制到内核的 `arch/arm/boot/dts/`，在板级 dts 末尾 `#include`：

- SDK 当前版本：Ultra 和 Ultra W 合并为 `rv1106g-luckfox-pico-ultra.dts`（`BoardConfig-EMMC-Buildroot-RV1106_Luckfox_Pico_Ultra-IPC.mk`）
- 出厂镜像那个提交（e2b0ffa22）：`rv1106g-luckfox-pico-ultra-w.dts`（`...Ultra_W-IPC.mk`）

内容：`&pwm8`、`&pwm9` 打开，`&rgb`、`&panel` 关闭。`check-dtbo.sh` 用内核的预处理方式编译
“当前版本 dts + foxcar-board.dtsi”，确认两个 PWM 占用 C4/C5、其他小车引脚没有占用。

## 验证

```sh
firmware/dts/check-dtbo.sh     # 先跑过 firmware/kernel/build-modules.sh（要用它编出的出厂 DTB）
```

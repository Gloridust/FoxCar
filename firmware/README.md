# 自定义固件

官方 Ultra W 固件缺少蓝牙手柄支持和热点工具，这里存放基于 [Luckfox SDK](https://github.com/LuckfoxTECH/luckfox-pico) 的配置改动。只放改动，不放 SDK 本体。

## 计划的改动

- 内核配置片段：`HID`、`HID_GENERIC`、`UHID`、`BT_HIDP`、`HID_MICROSOFT`，可选 `HID_NINTENDO`、`INPUT_JOYDEV`
- Buildroot：BlueZ 的 HID、HOG 输入插件，hostapd，dnsmasq 或 busybox udhcpd
- 文件系统覆盖层：开机配网脚本、板端服务的自启动

原因和取舍见 [docs/feasibility.md](../docs/feasibility.md) 第 3 节。

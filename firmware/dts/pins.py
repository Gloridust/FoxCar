#!/usr/bin/env python3
"""检查设备树里谁占用了小车的引脚。

输入是 dtc 反编译出的 dts 文本（dtc -I dtb -O dts）。对每个启用的节点（status 为 okay
或没写 status），把 pinctrl-N 引用的引脚组展开成 (bank, pin, 复用功能)，和小车用到的引脚对比。
pinctrl-names 里名为 "config" 的状态内核不会应用（瑞芯微设备树用它列出 I2C 等的其他复用选项，
只有 luckfox-config 读），单独列出、不算占用。

用法：pins.py merged.dts [--expect-pwm] [--expect-rgb-off]
  --expect-pwm      要求 pwm@ff490000 / pwm@ff490010 已启用且分别占用 GPIO1_C4 / GPIO1_C5（功能 3）
  --expect-rgb-off  要求 rgb 节点已关闭，小车引脚上除两个 PWM 外没有任何占用
退出码：满足要求为 0，否则 1。
"""
import re
import sys

# 小车引脚：GPIO1_C0..C3 方向，C4/C5 PWM，C6 STBY，D0..D3 编码器。bank 1 内的编号 = 段*8 + 位
CAR_PINS = {
    (1, 16): "GPIO1_C0 AIN1", (1, 17): "GPIO1_C1 AIN2", (1, 18): "GPIO1_C2 BIN1",
    (1, 19): "GPIO1_C3 BIN2", (1, 20): "GPIO1_C4 PWMA", (1, 21): "GPIO1_C5 PWMB",
    (1, 22): "GPIO1_C6 STBY", (1, 24): "GPIO1_D0 编码器", (1, 25): "GPIO1_D1 编码器",
    (1, 26): "GPIO1_D2 编码器", (1, 27): "GPIO1_D3 编码器",
}
PWM_EXPECT = {"/pwm@ff490000": (1, 20), "/pwm@ff490010": (1, 21)}


def parse(text):
    """把 dts 文本解析成 {路径: {属性名: 原始值}}。只处理 dtc 输出的规整格式。"""
    nodes = {}
    stack = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("/dts-v1/") or line.startswith("/memreserve/"):
            continue
        m = re.match(r"^([^\s=]+)\s*\{$", line)
        if m:
            name = m.group(1)
            if not stack:
                path = "/"
            elif stack[-1] == "/":
                path = "/" + name
            else:
                path = stack[-1] + "/" + name
            stack.append(path)
            nodes.setdefault(path, {})
            continue
        if line == "};":
            stack.pop()
            continue
        m = re.match(r"^([^\s=]+)\s*=\s*(.*);$", line)
        if m and stack:
            nodes[stack[-1]][m.group(1)] = m.group(2)
        elif line.endswith(";") and stack:
            nodes[stack[-1]][line[:-1]] = ""
    return nodes


def cells(value):
    out = []
    for grp in re.findall(r"<([^>]*)>", value):
        out += [int(c, 0) for c in grp.split()]
    return out


# 内核不会主动应用的 pinctrl 状态名
INERT_STATES = {"config"}


def names(value):
    return value.strip().strip('"').split('\\0') if value else []


def enabled(props):
    st = props.get("status", '"okay"').strip('"')
    return st in ("okay", "ok")


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 2
    text = open(args[0], encoding="utf-8", errors="replace").read()
    expect_pwm = "--expect-pwm" in args
    expect_rgb_off = "--expect-rgb-off" in args
    nodes = parse(text)
    by_phandle = {}
    for path, props in nodes.items():
        if "phandle" in props:
            by_phandle[cells(props["phandle"])[0]] = path

    claims = {}  # (bank, pin) -> [(节点, 功能, 引脚组)]
    inert = {}
    for path, props in nodes.items():
        if not enabled(props):
            continue
        state_names = names(props.get("pinctrl-names", ""))
        for key, val in props.items():
            m = re.match(r"^pinctrl-(\d+)$", key)
            if not m:
                continue
            idx = int(m.group(1))
            state = state_names[idx] if idx < len(state_names) else "?"
            target = inert if state in INERT_STATES else claims
            for ph in cells(val):
                grp = by_phandle.get(ph)
                if not grp or "rockchip,pins" not in nodes[grp]:
                    continue
                c = cells(nodes[grp]["rockchip,pins"])
                for i in range(0, len(c) - 3, 4):
                    pin = (c[i], c[i + 1])
                    if pin in CAR_PINS:
                        target.setdefault(pin, []).append((path, c[i + 2], grp.rsplit("/", 1)[-1]))

    ok = True
    print("小车引脚占用情况（只看启用的节点）：")
    for pin in sorted(CAR_PINS):
        who = claims.get(pin, [])
        desc = "、".join("%s（功能 %d，%s）" % w for w in who) if who else "无"
        print("  %-18s %s" % (CAR_PINS[pin], desc))
    for pin in sorted(inert):
        print("  （不算占用）%s 出现在 config 状态：%s" % (
            CAR_PINS[pin], "、".join("%s（%s）" % (w[0], w[2]) for w in inert[pin])))

    for path, pin in PWM_EXPECT.items():
        props = nodes.get(path)
        if props is None:
            print("没有节点 %s" % path)
            ok = False
            continue
        on = enabled(props)
        mine = [w for w in claims.get(pin, []) if w[0] == path and w[1] == 3]
        print("%s：%s，%s" % (path, "已启用" if on else "未启用",
                             "占用 %s（功能 3）" % CAR_PINS[pin] if mine else "没有占用 %s" % CAR_PINS[pin]))
        if expect_pwm and not (on and mine):
            ok = False

    rgb = [p for p in nodes if p.endswith("/rgb")]
    for p in rgb:
        print("%s：%s" % (p, "已启用" if enabled(nodes[p]) else "已关闭"))
        if expect_rgb_off and enabled(nodes[p]):
            ok = False
    if expect_rgb_off:
        for pin, who in claims.items():
            others = [w for w in who if w[0] not in PWM_EXPECT]
            if others:
                print("冲突：%s 被 %s 占用" % (CAR_PINS[pin], others))
                ok = False
    print("结果：%s" % ("通过" if ok else "不通过"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

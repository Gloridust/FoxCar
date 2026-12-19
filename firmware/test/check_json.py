#!/usr/bin/env python3
"""检查板端脚本的输出是否符合 docs/protocol.md 的约定。

用法：check_json.py 用例名 子命令 退出码 输出文件 [期望 ok:true|false]
  - 输出必须恰好一行，能被 json.loads 解析，是对象，带布尔 ok；
  - ok 为 true 时退出码必须是 0，否则必须非 0，且 error 是非空字符串；
  - 按子命令检查字段类型（多出的字段允许）。
通过时打印“PASS 用例名: 输出”，否则打印 FAIL 和原因，退出码 1。
"""
import json
import re
import sys

MAC = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")


def typ(v, *kinds):
    for k in kinds:
        if k is None and v is None:
            return True
        if k is bool and isinstance(v, bool):
            return True
        if k is int and isinstance(v, int) and not isinstance(v, bool):
            return True
        if k is str and isinstance(v, str):
            return True
    return False


def check_ok(sub, j):
    errs = []

    def need(key, *kinds):
        if key not in j:
            errs.append("缺少字段 %s" % key)
        elif kinds and not typ(j[key], *kinds):
            errs.append("%s 类型不对：%r" % (key, j[key]))

    for key in ("networks", "devices"):
        if key in j and not isinstance(j[key], list):
            errs.append("%s 应为数组" % key)

    if sub == "wifi status":
        need("mode", str)
        if j.get("mode") not in ("sta", "ap", "off"):
            errs.append("mode 取值不对")
        need("ssid", str, None)
        need("ip", str, None)
        need("rssi", int, None)
    elif sub == "wifi scan":
        need("networks")
        for n in j.get("networks", []):
            if not (typ(n.get("ssid"), str) and typ(n.get("rssi"), int) and typ(n.get("secure"), bool)):
                errs.append("networks 元素不对：%r" % n)
    elif sub in ("wifi ap on",):
        need("ssid", str)
        need("ip", str)
        if j.get("ip") != "192.168.4.1":
            errs.append("ip 应为 192.168.4.1")
    elif sub in ("bt devices", "bt scan"):
        need("devices")
        for d in j.get("devices", []):
            if not (typ(d.get("mac"), str) and MAC.match(d["mac"]) and typ(d.get("name"), str, None)
                    and typ(d.get("paired"), bool) and typ(d.get("connected"), bool)):
                errs.append("devices 元素不对：%r" % d)
    return errs


def main():
    name, sub, code, path = sys.argv[1:5]
    expect = sys.argv[5] if len(sys.argv) > 5 else None
    raw = open(path, "rb").read()
    text = raw.decode("utf-8")  # 非法 UTF-8 直接报错
    lines = [l for l in text.split("\n") if l.strip()]
    errs = []
    j = None
    if len(lines) != 1:
        errs.append("输出应为 1 行，实际 %d 行" % len(lines))
    else:
        try:
            j = json.loads(lines[0])
        except ValueError as e:
            errs.append("不是合法 JSON：%s" % e)
    if j is not None:
        if not isinstance(j, dict) or not isinstance(j.get("ok"), bool):
            errs.append("缺少布尔字段 ok")
        else:
            if j["ok"] != (code == "0"):
                errs.append("ok=%s 但退出码 %s" % (j["ok"], code))
            if not j["ok"] and not (isinstance(j.get("error"), str) and j["error"]):
                errs.append("失败时 error 必须是非空字符串")
            if expect is not None and str(j["ok"]).lower() != expect:
                errs.append("期望 ok=%s" % expect)
            if j["ok"]:
                errs += check_ok(sub, j)
    if errs:
        print("FAIL %s: %s\n     输出：%s" % (name, "；".join(errs), text.strip()))
        return 1
    print("PASS %s: %s" % (name, lines[0]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

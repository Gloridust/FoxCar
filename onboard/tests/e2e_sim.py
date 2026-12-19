#!/usr/bin/env python3
"""端到端测试：启动仿真模式的 foxcar，用协议客户端走一遍主要功能。

    cd onboard && make host && python3 tests/e2e_sim.py

覆盖：握手与遥测、网页驾驶、看门狗、急停、在线参数、自动驾驶、人工接管、
录制与下载（检查数据格式）、技能（agent 模式）、堵转、受阻禁止前进与超时、MJPEG、强制门户。

装了 numpy 和 Pillow 时（例如用 .work/ml/venv/bin/python 运行）还会检查训练接缝：录三段会话
（手动、auto 接管再松手、auto_steer 人控油门），用 train/foxdata.py 读回来，核对每一帧该有哪些标签。
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "host"))
from foxcar_client import FoxCar, FoxCarError  # noqa: E402

BIN = ROOT / "onboard" / "build" / "host" / "foxcar"

LOG_KEYS = [
    "i", "t_ns", "frame", "mode", "src", "takeover", "steer", "throttle", "cmd_v", "cmd_w",
    "v_l", "v_r", "v", "w", "enc_l", "enc_r", "pwm_l", "pwm_r", "raw",
    "nn_steer", "nn_throttle", "nn_blocked", "battery_v", "tof_mm", "stall", "event",
]
META_KEYS = ["schema", "session", "car_id", "sim", "created_wall", "created_mono_ns", "software", "camera", "vehicle", "notes"]

results: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    results.append((name, bool(cond), detail))
    print(f"{'通过' if cond else '失败'}  {name}  {detail}", flush=True)
    return bool(cond)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Driver:
    """后台按 20Hz 持续发送驾驶指令（模拟网页摇杆）。"""

    def __init__(self, car: FoxCar):
        self.ws = car.ws()
        self.steer = 0.0
        self.throttle = 0.0
        self.sending = True
        self.alive = True
        self.t = threading.Thread(target=self.loop, daemon=True)
        self.t.start()

    def loop(self) -> None:
        while self.alive:
            if self.sending:
                try:
                    self.ws.send({"type": "drive", "steer": self.steer, "throttle": self.throttle,
                                  "raw": {"lx": -self.steer, "ly": 0, "rx": 0, "ry": 0, "lt": 0, "rt": max(0.0, self.throttle)}})
                except OSError:
                    return
            time.sleep(0.05)

    def close(self) -> None:
        self.alive = False
        self.t.join()
        self.ws.close()


def wait_telemetry(ws, pred, timeout: float = 5.0) -> dict | None:
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        try:
            msg = ws.recv_type("telemetry", timeout=max(0.1, end - time.monotonic()))
        except TimeoutError:
            break
        last = msg
        if pred(msg):
            return msg
    return None if last is None or not pred(last) else last


def wait_event(ws, code: str, timeout: float = 5.0) -> dict | None:
    try:
        return ws.recv_type("event", timeout=timeout, where=lambda m: m.get("code") == code)
    except TimeoutError:
        return None


def main() -> int:
    if not BIN.exists():
        print(f"先编译：{BIN} 不存在（cd onboard && make host）")
        return 2
    port, portal = free_port(), free_port()
    data_dir = Path(tempfile.mkdtemp(prefix="foxcar-e2e-"))
    proc = subprocess.Popen(
        [str(BIN), "--sim", "--port", str(port), "--set", f"data_dir={data_dir}",
         "--set", f"runtime_conf={data_dir}/runtime.conf", "--set", f"portal_port={portal}",
         "--set", f"web_root={ROOT / 'web'}", "--set", f"record_usb_dir={data_dir}/udisk"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    log_lines: list[str] = []
    threading.Thread(target=lambda: [log_lines.append(l) for l in proc.stdout], daemon=True).start()
    car = FoxCar("127.0.0.1", port)
    try:
        for _ in range(50):
            try:
                car.status()
                break
            except (OSError, FoxCarError):
                time.sleep(0.1)
        run_tests(car, port, portal, data_dir)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    check("进程正常退出", proc.returncode == 0, f"退出码 {proc.returncode}")
    usb_scenario(log_lines)
    failed = [r for r in results if not r[1]]
    print(f"\n共 {len(results)} 项，失败 {len(failed)} 项")
    if failed:
        print("守护进程日志末尾：\n" + "".join(log_lines[-40:]))
    return 1 if failed else 0


def run_tests(car: FoxCar, port: int, portal: int, data_dir: Path) -> None:
    # 1. 握手
    with car.ws() as ws:
        # 网页的 hello 带手机时间和时区。仿真模式不动 PC 的时钟，时区照样生效：用一个少见的 +05:45 好区分
        ws.send({"type": "hello", "client": "e2e", "proto": 1, "time_ms": int(time.time() * 1000), "tz_offset_min": 345})
        hello = ws.recv_type("hello")
        check("hello", hello.get("proto") == 1 and hello.get("sim") is True, json.dumps(hello.get("caps")))
        info = car.info()
        tz_file = data_dir / "utc_offset_min"
        check("hello 带的时区生效并保存", info.get("utc_offset_min") == 345 and str(info.get("wall", "")).endswith("+05:45")
              and tz_file.exists() and tz_file.read_text().strip() == "345", f"{info.get('wall')} {info.get('utc_offset_min')}")
        t0 = time.monotonic()
        n = 0
        while time.monotonic() - t0 < 1.5:
            ws.recv_type("telemetry")
            n += 1
        check("遥测频率约 10Hz", 10 <= n <= 20, f"1.5 秒收到 {n} 条")
        ws.send({"type": "ping", "t": 42})
        pong = ws.recv_type("pong")
        check("ping/pong", pong.get("t") == 42)

    # 2. 网页驾驶 + 看门狗
    d = Driver(car)
    obs = car.ws()
    d.throttle = 0.6
    msg = wait_telemetry(obs, lambda m: (m.get("v") or 0) > 0.15, timeout=3)
    check("网页驾驶：车动起来", msg is not None and msg["src"] == "web", f"v={msg and msg['v']} src={msg and msg['src']}")
    d.sending = False
    ev = wait_event(obs, "watchdog", timeout=1.5)
    check("看门狗：停发指令后报警", ev is not None)
    msg = wait_telemetry(obs, lambda m: abs(m["cmd_v"]) < 1e-3, timeout=1.5)
    check("看门狗：目标速度归零", msg is not None)

    # 3. 急停
    d.sending = True
    d.throttle = 0.6
    wait_telemetry(obs, lambda m: m["cmd_v"] > 0.1, timeout=3)
    obs.send({"type": "estop"})
    msg = wait_telemetry(obs, lambda m: m["estop"] and m["cmd_v"] == 0 and m["pwm_l"] == 0, timeout=2)
    check("急停：立即停车并锁定", msg is not None)
    time.sleep(0.5)
    msg = wait_telemetry(obs, lambda m: True, timeout=1)
    check("急停期间指令无效", msg is not None and msg["estop"] and msg["cmd_v"] == 0)
    obs.send({"type": "estop_clear"})
    msg = wait_telemetry(obs, lambda m: not m["estop"] and m["cmd_v"] > 0.1, timeout=3)
    check("解除急停后恢复", msg is not None)
    d.throttle = 0.0
    time.sleep(0.6)

    # 3b. 两个页面同时打开：正在操作的页面有控制权，另一个页面每秒 20 次的零值不能打断它
    d2 = Driver(car)
    d.throttle = 0.6
    msg = wait_telemetry(obs, lambda m: m["cmd_v"] > 0.28, timeout=3)
    check("两个页面：操作中的页面不被另一页的零值打断", msg is not None, f"cmd_v={msg and msg['cmd_v']}")
    d.throttle = 0.0
    time.sleep(0.8)
    d2.throttle = -0.6
    msg = wait_telemetry(obs, lambda m: m["cmd_v"] < -0.28, timeout=3)
    check("两个页面：松手后另一页可以接手", msg is not None, f"cmd_v={msg and msg['cmd_v']}")
    d2.throttle = 0.0
    time.sleep(0.6)
    d2.close()
    time.sleep(0.6)

    # 4. 在线参数
    cfg = car.config()
    check("读取参数", "v_max" in cfg and "speed_kp" in cfg, f"{len(cfg)} 项")
    new = car.config(v_max=0.4)
    check("修改参数", abs(new["v_max"] - 0.4) < 1e-9)
    try:
        car.config(http_port=1234)
        check("拒绝修改只读参数", False)
    except FoxCarError as e:
        check("拒绝修改只读参数", "不能在线修改" in str(e), str(e))
    check("参数持久化文件", (data_dir / "runtime.conf").exists())
    car.config(v_max=0.5)

    # 5. 自动驾驶 + 接管
    obs.send({"type": "mode", "mode": "auto"})
    ack = obs.recv_type("ack", where=lambda m: m.get("of") == "mode")
    check("切到 auto", ack.get("ok") is True, json.dumps(ack, ensure_ascii=False))
    msg = wait_telemetry(obs, lambda m: m["src"] == "nn" and (m.get("v") or 0) > 0.1, timeout=4)
    check("auto：模型驾驶", msg is not None, f"nn={msg and msg.get('nn')}")
    d.steer = 0.9
    msg = wait_telemetry(obs, lambda m: m["takeover"] and m["src"] == "web", timeout=2)
    check("人工接管", msg is not None)
    d.steer = 0.0
    msg = wait_telemetry(obs, lambda m: not m["takeover"] and m["src"] == "nn", timeout=3)
    check("松手 1 秒后交还", msg is not None)

    # 6. 录制（auto 模式下行驶）
    obs.send({"type": "record", "on": True})
    ack = obs.recv_type("ack", where=lambda m: m.get("of") == "record")
    sid = ack.get("session")
    check("开始录制", ack.get("ok") is True and bool(sid), f"session={sid}")
    check("没插 U 盘时录到车上", ack.get("storage") == "internal" and (data_dir / sid).is_dir(), json.dumps(ack))
    tl = wait_telemetry(obs, lambda t: t.get("recording") is True)
    check("遥测里的录制存储", tl is not None and tl.get("rec_storage") == "internal", json.dumps(tl and tl.get("rec_storage")))
    time.sleep(2.0)
    t_stop = time.monotonic()
    obs.send({"type": "record", "on": False})
    obs.recv_type("ack", where=lambda m: m.get("of") == "record")
    ack_s = time.monotonic() - t_stop
    done = wait_telemetry(obs, lambda t: t.get("recording") is False)
    check("停止录制不等写盘，写完后录制状态才结束", done is not None and ack_s < 0.5, f"ack {ack_s * 1000:.0f}ms")
    sessions = car.sessions()
    s = next((x for x in sessions if x["id"] == sid), None)
    check("会话列表", s is not None and not s["active"] and 30 <= s["frames"] <= 50, json.dumps(s))
    sl = car.get("/api/sessions")
    check("会话列表带存储位置", s is not None and s.get("storage") == "internal" and sl.get("record_to") == "internal"
          and sl.get("usb", {}).get("mounted") is False and not (data_dir / "udisk").exists(), json.dumps(sl.get("usb")))
    out = data_dir / "download"
    path = car.download_session(sid, out)
    meta = json.loads((path / "meta.json").read_text())
    check("meta.json 字段齐全", all(k in meta for k in META_KEYS), ",".join(k for k in META_KEYS if k not in meta))
    d545 = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 345 * 60))
    check("会话日期和时间按客户端时区", meta["created_wall"].endswith("+05:45") and meta["ended_wall"].endswith("+05:45")
          and sid[:10] == meta["created_wall"][:10] and sid[:10] in (d545, time.strftime("%Y-%m-%d", time.gmtime(time.time() + 345 * 60 - 60))),
          f"{sid} {meta['created_wall']}")
    check("meta.json 摄像头裁剪 5:3", meta["camera"]["width"] == 320 and meta["camera"]["height"] == 192,
          json.dumps(meta["camera"]))
    rows = [json.loads(l) for l in (path / "log.jsonl").read_text().splitlines()]
    check("log.jsonl 行数 = 帧数", len(rows) == meta["frames"] == len(list((path / "frames").glob("*.jpg"))),
          f"{len(rows)} 行，meta.frames={meta['frames']}")
    check("log.jsonl 字段与顺序", all(list(r.keys()) == LOG_KEYS for r in rows),
          f"首行键：{list(rows[0].keys()) if rows else None}")
    check("帧编号连续", [r["i"] for r in rows] == list(range(len(rows))) and
          all((path / r["frame"]).exists() for r in rows))
    ts = [r["t_ns"] for r in rows]
    check("时间戳递增", all(b > a for a, b in zip(ts, ts[1:])))
    check("auto 录制带模型输出", all(r["nn_steer"] is not None for r in rows) and
          all(r["src"] in ("nn", "web") for r in rows))
    jpg = (path / rows[0]["frame"]).read_bytes()
    check("图像是 JPEG", jpg[:2] == b"\xff\xd8" and jpg[-2:] == b"\xff\xd9", f"{len(jpg)} 字节")

    # 6b. 训练接缝：C++ 录的会话能被训练加载器读出正确的标签
    seam_sessions(car, obs, d, data_dir)

    # 7. 技能
    obs.send({"type": "mode", "mode": "manual"})
    obs.recv_type("ack", where=lambda m: m.get("of") == "mode")
    obs.send({"type": "skill", "id": "x1", "name": "drive_for", "args": {"distance_m": 0.3}})
    r = obs.recv_type("skill_result", where=lambda m: m.get("id") == "x1")
    check("非 agent 模式拒绝技能", r["state"] == "failed" and r["detail"]["reason"] == "not_agent_mode")
    d.sending = False  # 网页不再发指令，避免触发接管
    time.sleep(0.4)
    obs.send({"type": "mode", "mode": "agent"})
    obs.recv_type("ack", where=lambda m: m.get("of") == "mode")
    obs.send({"type": "skill", "id": "s1", "name": "drive_for", "args": {"distance_m": 0.5, "speed": 0.25}})
    r = obs.recv_type("skill_result", where=lambda m: m.get("id") == "s1", timeout=10)
    trav = r["detail"].get("traveled_m", 0)
    check("技能 drive_for 0.5m", r["state"] == "succeeded" and abs(trav - 0.5) < 0.05, json.dumps(r["detail"]))
    obs.send({"type": "skill", "id": "s2", "name": "turn", "args": {"angle_deg": 90}})
    r = obs.recv_type("skill_result", where=lambda m: m.get("id") == "s2", timeout=10)
    turned = r["detail"].get("turned_deg", 0)
    check("技能 turn 90°", r["state"] == "succeeded" and abs(turned - 90) < 8, json.dumps(r["detail"]))
    obs.send({"type": "skill", "id": "s3", "name": "head_to", "args": {"bearing_deg": -45, "distance_m": 0.3, "speed": 0.2}})
    r = obs.recv_type("skill_result", where=lambda m: m.get("id") == "s3", timeout=12)
    check("技能 head_to", r["state"] == "succeeded", json.dumps(r["detail"]))
    obs.send({"type": "skill", "id": "s4", "name": "fly", "args": {}})
    r = obs.recv_type("skill_result", where=lambda m: m.get("id") == "s4")
    check("未知技能报错", r["state"] == "failed")
    obs.send({"type": "skill", "id": "s5", "name": "drive_for", "args": {"distance_m": 2.0, "speed": 0.2}})
    time.sleep(0.5)
    obs.send({"type": "skill", "id": "s6", "name": "stop"})
    r5 = obs.recv_type("skill_result", where=lambda m: m.get("id") == "s5")
    r6 = obs.recv_type("skill_result", where=lambda m: m.get("id") == "s6")
    check("新技能取消旧技能", r5["state"] == "aborted" and r5["detail"]["reason"] == "replaced" and r6["state"] == "succeeded")
    obs.send({"type": "skill", "id": "s7", "name": "follow_model", "args": {"seconds": 1.0, "max_speed": 0.2}})
    r = obs.recv_type("skill_result", where=lambda m: m.get("id") == "s7", timeout=5)
    check("技能 follow_model", r["state"] == "succeeded", json.dumps(r["detail"]))

    # 8. 堵转：手动直线开向墙
    obs.send({"type": "mode", "mode": "manual"})
    obs.recv_type("ack", where=lambda m: m.get("of") == "mode")
    d.sending = True
    d.steer = 0.0
    d.throttle = 1.0
    ev = wait_event(obs, "stall", timeout=25)
    check("撞墙触发堵转", ev is not None, ev and ev.get("msg"))
    d.throttle = 0.0
    ev = wait_event(obs, "stall_cleared", timeout=3)
    check("指令回零后解除堵转", ev is not None)

    # 8b. auto 受阻禁止前进与超时。车正顶着墙，仿真驾驶员报受阻 0.95。把解除阈值临时设成 0.01
    # （低于它在通畅时报的 0.02），停住后就不会解除，1 秒后必然超时退出 auto
    d.sending = False
    time.sleep(0.4)
    car.config(auto_blocked_stop=0.8, auto_blocked_release=0.01, auto_blocked_timeout_s=1.0)
    obs.send({"type": "mode", "mode": "auto"})
    ack = obs.recv_type("ack", where=lambda m: m.get("of") == "mode")
    ev = wait_event(obs, "blocked", timeout=3)
    msg = wait_telemetry(obs, lambda m: m.get("blocked_gate") is True, timeout=2)
    check("auto 受阻：禁止前进", ack.get("ok") is True and ev is not None and msg is not None and msg["cmd_v"] <= 1e-3,
          f"event={ev and ev.get('msg')} cmd_v={msg and msg['cmd_v']}")
    ev = wait_event(obs, "blocked_timeout", timeout=4)
    st = car.status()
    check("auto 受阻超时：退出自动模式", ev is not None and st["mode"] == "manual",
          f"event={ev and ev.get('msg')} mode={st['mode']}")
    car.config(auto_blocked_stop=0, auto_blocked_release=0.5, auto_blocked_timeout_s=5)

    # 9. HTTP 指令通道
    rep = car.cmd({"type": "ping", "t": 7})
    check("POST /api/cmd", rep.get("reply", {}).get("t") == 7)

    # 10. 删除会话
    try:
        car.delete_session("../etc")
        check("拒绝非法会话名", False)
    except FoxCarError:
        check("拒绝非法会话名", True)
    car.delete_session(sid)
    check("删除会话", all(x["id"] != sid for x in car.sessions()))

    # 11. MJPEG 与门户
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", "/stream.mjpg")
    resp = conn.getresponse()
    head = resp.read(60000)
    check("MJPEG 视频流", resp.status == 200 and b"--frame" in head and b"\xff\xd8" in head,
          resp.getheader("Content-Type"))
    conn.close()
    conn = http.client.HTTPConnection("127.0.0.1", portal, timeout=5)
    conn.request("GET", "/generate_204", headers={"Host": "connectivitycheck.gstatic.com"})
    resp = conn.getresponse()
    check("强制门户 302", resp.status == 302 and resp.getheader("Location", "").startswith("http://127.0.0.1"),
          f"{resp.status} {resp.getheader('Location')}")
    conn.close()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", "/")
    resp = conn.getresponse()
    body = resp.read()
    check("首页", resp.status == 200 and (b"<html" in body.lower()[:500] or b"<!doctype" in body.lower()[:200]),
          f"{resp.status} {len(body)} 字节")
    check("网页文件不缓存", resp.getheader("Cache-Control") == "no-cache", resp.getheader("Cache-Control"))
    conn.close()

    d.close()
    obs.close()

    # 12. 遥控端全部断开：自动模式超时退出并停车
    with car.ws() as w:
        w.send({"type": "mode", "mode": "auto"})
        ack = w.recv_type("ack", where=lambda m: m.get("of") == "mode")
    check("进入 auto（准备断开测试）", ack.get("ok") is True)
    time.sleep(0.5)
    check("刚断开时仍在 auto", car.status()["mode"] == "auto")
    time.sleep(2.0)
    st = car.status()
    check("网页和手柄全断开 1.5 秒后退出自动模式", st["mode"] == "manual" and abs(st["cmd_v"]) < 0.05,
          f"mode={st['mode']} cmd_v={st['cmd_v']}")


def usb_scenario(log_lines: list[str]) -> None:
    """U 盘：在用户命名空间里把 tmpfs 挂到 record_usb_dir，守护进程看到的是真的挂载点。"""
    probe = subprocess.run(["unshare", "-Urm", "true"], capture_output=True)
    if probe.returncode != 0:
        print("跳过  U 盘场景（这台机器不能 unshare -Urm）", flush=True)
        return
    port, portal = free_port(), free_port()
    data_dir = Path(tempfile.mkdtemp(prefix="foxcar-e2e-usb-"))
    usb = data_dir / "udisk"
    usb.mkdir()
    # tmpfs 的大小只是上限，不占内存；要大于 U 盘的最低剩余空间（128MB）
    proc = subprocess.Popen(
        ["unshare", "-Urm", "sh", "-c", 'mount -t tmpfs -o size=512m none "$0" && exec "$@"', str(usb),
         str(BIN), "--sim", "--port", str(port), "--set", f"data_dir={data_dir}/data",
         "--set", f"runtime_conf={data_dir}/runtime.conf", "--set", f"portal_port={portal}",
         "--set", f"record_usb_dir={usb}"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    threading.Thread(target=lambda: [log_lines.append(l) for l in proc.stdout], daemon=True).start()
    car = FoxCar("127.0.0.1", port)
    try:
        for _ in range(50):
            try:
                car.status()
                break
            except (OSError, FoxCarError):
                time.sleep(0.1)
        info = car.info()
        u = info.get("usb", {})
        check("U 盘：识别挂载点", u.get("mounted") is True and u.get("writable") is True and u.get("fs") == "tmpfs"
              and info.get("record_to") == "usb", json.dumps(u))
        with car.ws() as obs:
            obs.send({"type": "hello", "client": "e2e-usb", "proto": 1})
            obs.recv_type("hello")
            obs.send({"type": "record", "on": True})
            ack = obs.recv_type("ack", where=lambda m: m.get("of") == "record")
            ev = wait_event(obs, "record_start")
            tl = wait_telemetry(obs, lambda t: t.get("recording") is True)
            time.sleep(1.0)
            obs.send({"type": "record", "on": False})
            obs.recv_type("ack", where=lambda m: m.get("of") == "record")
            wait_telemetry(obs, lambda t: t.get("recording") is False)
            sid = ack.get("session")
            check("U 盘：录到 U 盘", ack.get("storage") == "usb" and tl is not None and tl.get("rec_storage") == "usb"
                  and ev is not None and "U 盘" in ev.get("msg", ""), json.dumps(ack))
            sid2 = record_session(car, obs, lambda: time.sleep(0.5))
        # 文件写在命名空间里的 tmpfs 上；外面看到的挂载点目录必须是空的（没写进底下的目录）
        check("U 盘：没写进挂载点底下的目录", not any(usb.iterdir()) and not (data_dir / "data" / sid).exists())
        check("U 盘：编号跨会话连续", bool(sid) and bool(sid2) and int(sid2[-3:]) == int(sid[-3:]) + 1
              and (data_dir / "data" / ".last_session").read_text().strip() == sid2, f"{sid} {sid2}")
        lst = car.get("/api/sessions")
        s = next((x for x in lst["sessions"] if x["id"] == sid), None)
        check("U 盘：会话列表", s is not None and s.get("storage") == "usb" and s.get("frames", 0) >= 10
              and lst.get("record_to") == "usb", json.dumps(s))
        path = car.download_session(sid, data_dir / "download", storage="usb")
        rows = (path / "log.jsonl").read_text().splitlines()
        meta = json.loads((path / "meta.json").read_text())
        check("U 盘：下载", len(rows) == meta.get("frames") == len(list((path / "frames").glob("*.jpg"))) > 0,
              f"{len(rows)} 行，meta.frames={meta.get('frames')}")
        try:
            car.delete_session(sid, storage="internal")
            wrong = True
        except FoxCarError:
            wrong = False
        car.delete_session(sid, storage="usb")
        left = [x["id"] for x in car.sessions()]
        check("U 盘：按存储删除", not wrong and sid not in left and sid2 in left, json.dumps(left))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    check("U 盘：进程正常退出", proc.returncode == 0, f"退出码 {proc.returncode}")


def record_session(car: FoxCar, obs, seconds_fn) -> str:
    obs.send({"type": "record", "on": True})
    ack = obs.recv_type("ack", where=lambda m: m.get("of") == "record")
    seconds_fn()
    obs.send({"type": "record", "on": False})
    obs.recv_type("ack", where=lambda m: m.get("of") == "record")
    wait_telemetry(obs, lambda t: t.get("recording") is False)   # 停止后写盘线程收尾完才算结束
    return ack.get("session")


def set_mode(obs, mode: str) -> bool:
    obs.send({"type": "mode", "mode": mode})
    return obs.recv_type("ack", where=lambda m: m.get("of") == "mode").get("ok") is True


def seam_sessions(car: FoxCar, obs, d: Driver, data_dir: Path) -> None:
    try:
        import numpy  # noqa: F401
        import PIL  # noqa: F401
    except ImportError:
        print("跳过  训练接缝（没有 numpy/Pillow；用 .work/ml/venv/bin/python 运行可以检查）", flush=True)
        return
    sys.path.insert(0, str(ROOT))
    from train.foxdata import build_index, load_session

    # 手动：网页一直在开
    set_mode(obs, "manual")
    d.sending, d.steer, d.throttle = True, 0.3, 0.5
    time.sleep(0.5)
    s_manual = record_session(car, obs, lambda: time.sleep(1.5))
    # auto：模型开 → 人打方向接管 → 松手（保持接管约 1 秒）→ 交还
    d.steer, d.throttle = 0.0, 0.0
    time.sleep(0.6)
    set_mode(obs, "auto")
    time.sleep(0.5)

    def takeover_script():
        time.sleep(0.8)                    # 模型在开
        d.steer, d.throttle = 0.9, 0.0     # 只打方向接管（auto 下接管是人完全控制，车会减速）
        time.sleep(0.7)
        d.steer, d.throttle = 0.6, 0.5     # 方向加油门
        time.sleep(0.7)
        d.steer, d.throttle = 0.0, 0.0     # 松手：板端保持接管约 1 秒再交还
        time.sleep(1.8)
    s_auto = record_session(car, obs, takeover_script)
    # auto_steer：模型转向，人一直给油门
    set_mode(obs, "auto_steer")
    d.throttle = 0.5
    time.sleep(0.5)
    s_steer = record_session(car, obs, lambda: time.sleep(1.5))
    d.throttle = 0.0
    set_mode(obs, "manual")
    time.sleep(0.6)

    dz = car.config()["deadzone"]
    for name, sid in [("手动", s_manual), ("auto 接管", s_auto), ("auto_steer", s_steer)]:
        path = car.download_session(sid, data_dir / "seam")
        rows = load_session(path).rows
        # 按 docs/data-format.md 的标签规则从原始行逐帧推算，和加载器的结果对照
        exp = []
        for r in rows:
            human = r["src"] in ("web", "gamepad")
            tk = bool(r["takeover"]) and human
            st, th = abs(r["steer"] or 0), abs(r["throttle"] or 0)
            if r["mode"] == "manual":
                s_ok = t_ok = human
                w = 1.0
            elif r["mode"] == "auto":
                s_ok = t_ok = tk and (st > dz or th > dz)  # 接管，且不是松手尾巴
                w = 2.0 if s_ok else 1.0
            elif r["mode"] == "auto_steer":
                s_ok, w = tk and st > dz, 2.0 if tk and st > dz else 1.0
                t_ok = True                                # 油门一直是人给的
            else:
                s_ok = t_ok = False
                w = 1.0
            if t_ok and th < 0.02:                         # 油门为零
                if s_ok and r["takeover"]:
                    t_ok = False                           # 接管时只打方向：只用转向
                else:
                    s_ok = t_ok = False                    # 静止帧丢掉
            if s_ok or t_ok:
                exp.append((s_ok, t_ok, w))
        idx = build_index([path])
        got = list(zip(idx.steer_ok.tolist(), idx.throttle_ok.tolist(), idx.weight.tolist()))
        ns = sum(e[0] for e in exp)
        nt = sum(e[1] for e in exp)
        nw = sum(e[2] > 1 for e in exp)
        tk = sum(1 for r in rows if r["takeover"])
        check(f"训练接缝：{name}", got == exp and len(exp) > 0,
              f"{len(rows)} 帧，转向标签 {ns}，油门标签 {nt}，加权 {nw}，接管帧 {tk}；加载器 {len(got)} 条")
        if name == "auto 接管":
            steer_only = sum(1 for e in exp if e[0] and not e[1])
            both = sum(1 for e in exp if e[0] and e[1])
            hold = sum(1 for r in rows if r["takeover"] and abs(r["steer"] or 0) <= dz and abs(r["throttle"] or 0) <= dz)
            check("训练接缝：接管三段都覆盖到", steer_only >= 5 and both >= 5 and hold >= 5,
                  f"只打方向 {steer_only} 帧（只用转向），方向加油门 {both} 帧，松手尾巴 {hold} 帧（不用）")
        if name == "auto_steer":
            check("训练接缝：auto_steer 只有油门标签", ns == 0 and nt >= 10, f"转向 {ns}，油门 {nt}")


if __name__ == "__main__":
    sys.exit(main())

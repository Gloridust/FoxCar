"""FoxCar 车辆接口的 Python 客户端（只用标准库）。

协议见 docs/protocol.md。示例：

    from foxcar_client import FoxCar
    car = FoxCar("192.168.4.1")          # 端口默认 8080
    print(car.status()["mode"])
    with car.ws() as ws:                 # WebSocket：遥测、事件、驾驶指令
        ws.send({"type": "drive", "steer": 0.0, "throttle": 0.3})
        print(ws.recv_type("telemetry"))
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import tarfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterator

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class FoxCarError(RuntimeError):
    pass


class WsClient:
    """最小的 WebSocket 客户端（RFC 6455），只处理文本帧。"""

    def __init__(self, host: str, port: int, path: str = "/ws", timeout: float = 5.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise FoxCarError("握手时连接被关闭")
            resp += chunk
        head, _, rest = resp.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        if " 101 " not in lines[0] + " ":
            raise FoxCarError(f"WebSocket 握手失败：{lines[0]}")
        expect = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        headers = {l.split(":", 1)[0].strip().lower(): l.split(":", 1)[1].strip() for l in lines[1:] if ":" in l}
        if headers.get("sec-websocket-accept") != expect:
            raise FoxCarError("Sec-WebSocket-Accept 不匹配")
        self.buf = rest
        self.lock = threading.Lock()
        self.closed = False

    def __enter__(self) -> "WsClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _send_frame(self, opcode: int, data: bytes) -> None:
        hdr = bytearray([0x80 | opcode])
        n = len(data)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        mask = os.urandom(4)
        hdr += mask
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        with self.lock:
            self.sock.sendall(bytes(hdr) + masked)

    def send(self, obj: dict) -> None:
        self._send_frame(0x1, json.dumps(obj, ensure_ascii=False).encode())

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                self.closed = True
                raise FoxCarError("连接已关闭")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self, timeout: float | None = 5.0) -> dict:
        self.sock.settimeout(timeout)
        message = b""
        while True:
            b0, b1 = self._read(2)
            opcode, n = b0 & 0x0F, b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b1 & 0x80 else None
            payload = self._read(n)
            if mask:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            if opcode == 0x8:
                self.closed = True
                raise FoxCarError("服务器关闭了连接")
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode in (0x1, 0x0):
                message += payload
                if b0 & 0x80:
                    return json.loads(message.decode())
            # 其他帧（pong、二进制）忽略

    def recv_type(self, *types: str, timeout: float = 5.0, where: Callable[[dict], bool] | None = None) -> dict:
        """一直读到指定类型（且满足 where）的消息为止。"""
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"等待 {types} 超时")
            msg = self.recv(timeout=left)
            if msg.get("type") in types and (where is None or where(msg)):
                return msg

    def close(self) -> None:
        if not self.closed:
            try:
                self._send_frame(0x8, struct.pack(">H", 1000))
            except OSError:
                pass
        self.closed = True
        self.sock.close()


class FoxCar:
    """HTTP 接口封装。"""

    def __init__(self, host: str = "192.168.4.1", port: int = 8080, timeout: float = 10.0):
        if ":" in host and not host.startswith("["):
            host, p = host.rsplit(":", 1)
            port = int(p)
        self.host, self.port, self.timeout = host, port, timeout
        self.base = f"http://{host}:{port}"

    def request(self, method: str, path: str, body: Any = None, timeout: float | None = None) -> dict:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                return json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            try:
                detail = json.loads(e.read().decode())
            except Exception:  # noqa: BLE001
                detail = {"ok": False, "error": str(e)}
            raise FoxCarError(detail.get("error", str(e))) from None

    def get(self, path: str, **kw: Any) -> dict:
        return self.request("GET", path, **kw)

    def post(self, path: str, body: Any = None, **kw: Any) -> dict:
        return self.request("POST", path, body if body is not None else {}, **kw)

    def status(self) -> dict:
        return self.get("/api/status")

    def info(self) -> dict:
        return self.get("/api/info")

    def cmd(self, msg: dict) -> dict:
        """通过 HTTP 发送一条与 WebSocket 相同格式的消息（适合脚本）。"""
        return self.post("/api/cmd", msg)

    def config(self, **changes: Any) -> dict:
        if changes:
            return self.post("/api/config", changes)["config"]
        return self.get("/api/config")["config"]

    def sessions(self) -> list[dict]:
        """两个存储（U 盘、车上）里的会话；每条的 storage 是 "usb" 或 "internal"。"""
        return self.get("/api/sessions")["sessions"]

    def delete_session(self, sid: str, storage: str | None = None) -> dict:
        """storage 不给时板端先找 U 盘再找车上；同名会话两边都有时要指定。"""
        return self.request("DELETE", f"/api/sessions/{sid}" + (f"?storage={storage}" if storage else ""))

    def snapshot(self) -> bytes:
        with urllib.request.urlopen(self.base + "/snapshot.jpg", timeout=self.timeout) as resp:
            return resp.read()

    def download_session(self, sid: str, dest_dir: str | Path, progress: Callable[[int, int], None] | None = None,
                         storage: str | None = None) -> Path:
        """下载会话 tar 并解压到 dest_dir/<sid>/，返回该目录。storage 的含义同 delete_session。"""
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        tmp = dest_dir / f".{sid}.tar.part"
        q = f"?storage={storage}" if storage else ""
        with urllib.request.urlopen(f"{self.base}/api/sessions/{sid}.tar{q}", timeout=60) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            got = 0
            with open(tmp, "wb") as f:
                while True:
                    chunk = resp.read(1 << 16)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    if progress:
                        progress(got, total)
        if total and got != total:
            raise FoxCarError(f"下载不完整：{got}/{total} 字节")
        with tarfile.open(tmp) as tf:
            for m in tf.getmembers():
                p = Path(m.name)
                if p.is_absolute() or ".." in p.parts or p.parts[0] != sid:
                    raise FoxCarError(f"tar 里有可疑路径：{m.name}")
            tf.extractall(dest_dir)
        tmp.unlink()
        return dest_dir / sid

    def ws(self, timeout: float = 5.0) -> WsClient:
        ws = WsClient(self.host, self.port, timeout=timeout)
        ws.recv_type("hello", timeout=timeout)
        return ws

    def telemetry(self, seconds: float = 1e9) -> Iterator[dict]:
        with self.ws() as ws:
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                yield ws.recv_type("telemetry", "event", "skill_result", timeout=5)

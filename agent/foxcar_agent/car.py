"""Car client for docs/protocol.md: HTTP snapshot/status plus the ``/ws`` WebSocket.

The client never sends ``estop_clear`` and never sends ``drive``: the intent
layer only ever asks for skills, and stopping is always allowed.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import os
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

import aiohttp

log = logging.getLogger(__name__)

PROTO_VERSION = 1

INTERRUPT_ESTOP = "estop"
INTERRUPT_TAKEOVER = "takeover"
INTERRUPT_MODE = "mode_changed"
INTERRUPT_DISCONNECTED = "disconnected"


class CarError(Exception):
    pass


class CarDisconnected(CarError):
    pass


@dataclass
class SkillOutcome:
    id: str
    name: str
    state: str  # succeeded | failed | aborted | timeout | disconnected (anything but succeeded is a failure)
    detail: dict[str, Any] = field(default_factory=dict)
    duration_s: float = 0.0
    interrupt: str | None = None

    @property
    def ok(self) -> bool:
        return self.state == "succeeded"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "skill": self.name,
            "state": self.state,
            "detail": self.detail,
            "duration_s": round(self.duration_s, 2),
            "interrupt": self.interrupt,
        }


def ws_url_for(base_url: str) -> str:
    base = base_url.rstrip("/")
    if base.startswith("https://"):
        return "wss://" + base[len("https://") :] + "/ws"
    if base.startswith("http://"):
        return "ws://" + base[len("http://") :] + "/ws"
    raise CarError(f"unsupported car URL {base_url!r}")


class CarClient:
    def __init__(
        self,
        base_url: str,
        *,
        session: aiohttp.ClientSession | None = None,
        client_name: str = "agent",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.ws_url = ws_url_for(self.base_url)
        self.client_name = client_name
        self._session = session
        self._own_session = session is None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader: asyncio.Task | None = None
        self._hello: asyncio.Future | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._alert = asyncio.Event()
        self._telemetry_event = asyncio.Event()
        self._seq = itertools.count(1)
        self._prefix = f"ag{os.getpid() % 10000:04d}{int(time.time()) % 1000:03d}"
        self.car_hello: dict[str, Any] | None = None
        self.telemetry: dict[str, Any] | None = None
        self.telemetry_at: float | None = None
        self.events: deque[dict[str, Any]] = deque(maxlen=100)
        self.interrupt: str | None = None  # latched while monitoring is armed
        self.expected_mode: str | None = None
        self.active_skill_id: str | None = None
        self._mode_error: str | None = None

    # ------------------------------------------------------------------ lifecycle

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._ws.closed

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
            self._own_session = True
        return self._session

    async def connect(self, timeout_s: float = 5.0) -> dict[str, Any]:
        """Open the WebSocket, exchange hello and wait for the first telemetry."""
        session = await self._ensure_session()
        loop = asyncio.get_running_loop()
        self._hello = loop.create_future()
        try:
            async with asyncio.timeout(timeout_s):
                self._ws = await session.ws_connect(self.ws_url, heartbeat=10.0)
                self._reader = asyncio.create_task(self._read_loop(self._ws), name="car-ws-reader")
                await self.send({"type": "hello", "client": self.client_name, "proto": PROTO_VERSION})
                hello = await self._hello
                await self._telemetry_event.wait()
        except TimeoutError:
            await self.close()
            raise CarError(f"连接小车超时（{self.ws_url}）") from None
        except (aiohttp.ClientError, OSError) as exc:
            await self.close()
            raise CarError(f"连接小车失败（{self.ws_url}）：{exc}") from exc
        except CarError:
            await self.close()
            raise
        proto = hello.get("proto")
        if proto is not None and proto != PROTO_VERSION:
            await self.close()
            raise CarError(f"小车协议版本 {proto} 与意图层 {PROTO_VERSION} 不一致")
        self.car_hello = hello
        return hello

    async def close(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None and not ws.closed:
            with contextlib.suppress(Exception):
                await ws.close()
        if self._reader is not None:
            self._reader.cancel()
            with contextlib.suppress(BaseException):
                await self._reader
            self._reader = None
        if self._own_session and self._session is not None:
            await self._session.close()
            self._session = None

    async def send(self, msg: dict[str, Any]) -> None:
        if self._ws is None or self._ws.closed:
            raise CarDisconnected("WebSocket 未连接")
        await self._ws.send_str(json.dumps(msg, ensure_ascii=False))

    # ------------------------------------------------------------------ incoming

    async def _read_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        try:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except json.JSONDecodeError:
                        log.warning("car sent invalid JSON: %.200s", msg.data)
                        continue
                    if isinstance(data, dict):
                        self._on_message(data)
                elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                    break
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the reader must never die silently
            log.exception("car WebSocket reader failed")
        finally:
            if ws is self._ws or self._ws is None:
                self._on_disconnect()

    def _on_disconnect(self) -> None:
        if self.expected_mode is not None and self.interrupt is None:
            self.interrupt = INTERRUPT_DISCONNECTED
        for fut in [*self._pending.values(), self._hello]:
            if fut is not None and not fut.done():
                fut.set_exception(CarDisconnected("WebSocket 已断开"))
                fut.exception()  # mark retrieved; waiters still get the exception
        self._alert.set()

    def _on_message(self, msg: dict[str, Any]) -> None:
        kind = msg.get("type")
        if kind == "telemetry":
            self.telemetry = msg
            self.telemetry_at = time.monotonic()
            self._telemetry_event.set()
            self._check_interrupts(msg)
        elif kind == "skill_result":
            sid = str(msg.get("id"))
            if sid == self.active_skill_id:
                self.active_skill_id = None
            fut = self._pending.get(sid)
            if fut is not None and not fut.done():
                fut.set_result(msg)
        elif kind == "ack":
            if msg.get("of") == "mode" and msg.get("ok") is False:
                self._mode_error = str(msg.get("error") or "rejected")
                self._telemetry_event.set()  # wake set_mode
        elif kind == "error":
            self.events.append(msg)
            log.warning("car reported error: %s", msg.get("error"))
        elif kind == "event":
            self.events.append(msg)
            if msg.get("code") == "estop" and self.expected_mode is not None:
                self._set_interrupt(INTERRUPT_ESTOP)
        elif kind == "hello":
            if self._hello is not None and not self._hello.done():
                self._hello.set_result(msg)

    def _check_interrupts(self, telem: dict[str, Any]) -> None:
        if self.expected_mode is None:
            return
        if telem.get("estop"):
            self._set_interrupt(INTERRUPT_ESTOP)
        elif telem.get("takeover"):
            self._set_interrupt(INTERRUPT_TAKEOVER)
        elif telem.get("mode") not in (None, self.expected_mode):
            self._set_interrupt(INTERRUPT_MODE)

    def _set_interrupt(self, reason: str) -> None:
        if self.interrupt is None:
            self.interrupt = reason
            log.warning("car interrupt: %s", reason)
        self._alert.set()

    # ------------------------------------------------------------------ requests

    async def wait_telemetry(self, timeout_s: float = 2.0) -> dict[str, Any]:
        if self.telemetry is not None:
            return self.telemetry
        try:
            async with asyncio.timeout(timeout_s):
                await self._telemetry_event.wait()
        except TimeoutError:
            raise CarError("没有收到遥测") from None
        assert self.telemetry is not None
        return self.telemetry

    async def fresh_telemetry(self, newer_than: float, timeout_s: float = 0.5) -> dict[str, Any]:
        """Wait for telemetry received after ``newer_than`` (``time.monotonic()``).

        Falls back to the latest cached telemetry (or ``{}``) on timeout, so a
        quiet car never blocks the loop for long.
        """
        deadline = time.monotonic() + timeout_s
        while self.telemetry_at is None or self.telemetry_at <= newer_than:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self.connected:
                break
            self._telemetry_event.clear()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(remaining):
                    await self._telemetry_event.wait()
        return dict(self.telemetry or {})

    async def set_mode(self, mode: str, timeout_s: float = 3.0) -> None:
        """Switch mode and wait until telemetry confirms it (or the car refuses)."""
        self._mode_error = None
        await self.send({"type": "mode", "mode": mode})
        deadline = time.monotonic() + timeout_s
        while True:
            if self._mode_error is not None:
                raise CarError(f"小车拒绝切换到 {mode} 模式：{self._mode_error}")
            if self.telemetry is not None and self.telemetry.get("mode") == mode:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CarError(f"小车没有切换到 {mode} 模式")
            self._telemetry_event.clear()
            try:
                async with asyncio.timeout(remaining):
                    await self._telemetry_event.wait()
            except TimeoutError:
                continue
            if not self.connected:
                raise CarDisconnected("切换模式时 WebSocket 断开")

    def arm(self, mode: str) -> None:
        """Start treating estop / takeover / mode change / disconnect as interrupts."""
        self.expected_mode = mode
        self.interrupt = None
        self._alert.clear()
        if self.telemetry is not None:
            self._check_interrupts(self.telemetry)

    def disarm(self) -> None:
        self.expected_mode = None

    async def snapshot(self, timeout_s: float = 5.0) -> bytes:
        session = await self._ensure_session()
        try:
            async with asyncio.timeout(timeout_s):
                async with session.get(f"{self.base_url}/snapshot.jpg") as resp:
                    if resp.status != 200:
                        raise CarError(f"/snapshot.jpg 返回 {resp.status}")
                    data = await resp.read()
        except TimeoutError:
            raise CarError("获取画面超时") from None
        except aiohttp.ClientError as exc:
            raise CarError(f"获取画面失败：{exc}") from exc
        if not data.startswith(b"\xff\xd8"):
            raise CarError("/snapshot.jpg 不是 JPEG")
        return data

    async def status(self, timeout_s: float = 3.0) -> dict[str, Any]:
        session = await self._ensure_session()
        try:
            async with asyncio.timeout(timeout_s):
                async with session.get(f"{self.base_url}/api/status") as resp:
                    if resp.status != 200:
                        raise CarError(f"/api/status 返回 {resp.status}")
                    return await resp.json()
        except TimeoutError:
            raise CarError("获取状态超时") from None
        except aiohttp.ClientError as exc:
            raise CarError(f"获取状态失败：{exc}") from exc

    def _new_id(self) -> str:
        return f"{self._prefix}-{next(self._seq)}"

    async def run_skill(self, name: str, args: dict[str, Any], timeout_s: float) -> SkillOutcome:
        """Send a skill and wait for its ``skill_result``.

        Returns early (state ``aborted``) when an interrupt is raised, and
        cancels the skill and sends ``stop`` when the client-side timeout hits.
        """
        sid = self._new_id()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[sid] = fut
        t0 = time.monotonic()
        try:
            await self.send({"type": "skill", "id": sid, "name": name, "args": args})
            self.active_skill_id = sid
            return await self._wait_result(sid, name, fut, t0, timeout_s)
        finally:
            self._pending.pop(sid, None)

    async def _wait_result(
        self, sid: str, name: str, fut: asyncio.Future, t0: float, timeout_s: float
    ) -> SkillOutcome:
        deadline = t0 + timeout_s

        def outcome(state: str, detail: dict | None = None, interrupt: str | None = None) -> SkillOutcome:
            return SkillOutcome(sid, name, state, detail or {}, time.monotonic() - t0, interrupt)

        def from_result(msg: dict) -> SkillOutcome:
            detail = msg.get("detail")
            return outcome(str(msg.get("state") or "unknown"), detail if isinstance(detail, dict) else {})

        async def finalize(result: SkillOutcome) -> SkillOutcome:
            # A skill_result can arrive before the telemetry/event that explains it
            # (estop, takeover). On failure, look at fresh telemetry before deciding.
            if not result.ok and self.expected_mode is not None:
                reason = result.detail.get("reason")
                if reason in (INTERRUPT_ESTOP, INTERRUPT_TAKEOVER, INTERRUPT_MODE):
                    self._set_interrupt(reason)
                elif self.interrupt is None:
                    await self.fresh_telemetry(time.monotonic(), timeout_s=0.3)
            result.interrupt = self.interrupt
            return result

        while True:
            if fut.done():
                try:
                    return await finalize(from_result(fut.result()))
                except CarDisconnected:
                    return outcome("disconnected", {"reason": "disconnected"}, INTERRUPT_DISCONNECTED)
            if self.interrupt is not None:
                # Give the car a moment to report how the skill ended.
                try:
                    async with asyncio.timeout(0.5):
                        msg = await asyncio.shield(fut)
                    result = from_result(msg)
                except (TimeoutError, CarDisconnected):
                    result = outcome("aborted", {"reason": self.interrupt})
                result.interrupt = self.interrupt
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                await self._cancel(sid)
                return outcome("timeout", {"reason": "client_timeout", "timeout_s": round(timeout_s, 1)})
            self._alert.clear()
            alert = asyncio.ensure_future(self._alert.wait())
            try:
                await asyncio.wait({fut, alert}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            finally:
                alert.cancel()

    async def _cancel(self, sid: str) -> None:
        with contextlib.suppress(CarError, ConnectionError, RuntimeError):
            await self.send({"type": "skill_cancel", "id": sid})
            await self.send({"type": "skill", "id": self._new_id(), "name": "stop", "args": {}})
        if self.active_skill_id == sid:
            self.active_skill_id = None

    async def safe_stop(self, timeout_s: float = 3.0) -> bool:
        """Best-effort stop that never raises: cancel the active skill, send ``stop``.

        Reconnects once if the WebSocket is gone.
        """
        try:
            async with asyncio.timeout(timeout_s):
                if not self.connected:
                    await self._reconnect_for_stop()
                if self.active_skill_id:
                    await self.send({"type": "skill_cancel", "id": self.active_skill_id})
                sid = self._new_id()
                loop = asyncio.get_running_loop()
                fut: asyncio.Future = loop.create_future()
                self._pending[sid] = fut
                try:
                    await self.send({"type": "skill", "id": sid, "name": "stop", "args": {}})
                    with contextlib.suppress(Exception):
                        async with asyncio.timeout(min(1.0, timeout_s / 2)):
                            await asyncio.shield(fut)
                finally:
                    self._pending.pop(sid, None)
                self.active_skill_id = None
                return True
        except Exception as exc:  # noqa: BLE001 - must never raise
            log.error("stop failed: %s", exc)
            return False

    async def _reconnect_for_stop(self) -> None:
        old_reader = self._reader
        session = await self._ensure_session()
        self._ws = await session.ws_connect(self.ws_url)
        self._reader = asyncio.create_task(self._read_loop(self._ws), name="car-ws-reader-2")
        if old_reader is not None and not old_reader.done():
            old_reader.cancel()
        await self.send({"type": "hello", "client": self.client_name, "proto": PROTO_VERSION})

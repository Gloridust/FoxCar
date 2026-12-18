"""CarClient against the fake car over a real loopback WebSocket."""

import asyncio

import pytest

from foxcar_agent.car import INTERRUPT_ESTOP, INTERRUPT_TAKEOVER, CarClient, CarError, ws_url_for
from foxcar_agent.config import ConfigError, normalize_car_url


def test_url_helpers() -> None:
    assert normalize_car_url("192.168.1.50") == "http://192.168.1.50:8080"
    assert normalize_car_url("foxcar.local:9000") == "http://foxcar.local:9000"
    assert normalize_car_url("http://10.0.0.2:8080/ws") == "http://10.0.0.2:8080"
    assert normalize_car_url("ws://10.0.0.2") == "http://10.0.0.2:8080"
    assert normalize_car_url(" 10.0.0.3 ") == "http://10.0.0.3:8080"
    for bad in ("", "ftp://x", "http://"):
        with pytest.raises(ConfigError):
            normalize_car_url(bad)
    assert ws_url_for("http://10.0.0.2:8080") == "ws://10.0.0.2:8080/ws"
    assert ws_url_for("https://car:443") == "wss://car:443/ws"


async def connected(harness) -> CarClient:
    car = CarClient(harness.car_url)
    await car.connect()
    return car


async def wait_until(predicate, timeout_s: float = 2.0) -> None:
    """The client returns as soon as it has sent; give the fake car time to process."""
    for _ in range(int(timeout_s / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    assert predicate()


async def test_handshake_telemetry_snapshot_status(harness) -> None:
    car = await connected(harness)
    try:
        assert car.car_hello["car"] == "foxcar" and car.car_hello["proto"] == 1
        hello = next(m for m in harness.sim.received if m["type"] == "hello")
        assert hello == {"type": "hello", "client": "agent", "proto": 1}
        assert car.telemetry["type"] == "telemetry" and car.telemetry["mode"] == "manual"
        jpeg = await car.snapshot()
        assert jpeg[:2] == b"\xff\xd8"
        status = await car.status()
        assert status["battery_v"] == pytest.approx(11.8)
    finally:
        await car.close()


async def test_connect_failure_is_a_car_error() -> None:
    car = CarClient("http://127.0.0.1:9")  # nothing listens on the discard port
    with pytest.raises(CarError):
        await car.connect(timeout_s=2.0)


async def test_skill_round_trip_in_agent_mode(harness) -> None:
    car = await connected(harness)
    try:
        await car.set_mode("agent")
        assert harness.sim.mode == "agent"
        out = await car.run_skill("drive_for", {"distance_m": 0.5, "speed": 0.25}, timeout_s=5)
        assert out.ok and out.state == "succeeded" and out.interrupt is None
        sent = harness.sim.skills()[-1]
        assert sent["name"] == "drive_for" and sent["args"] == {"distance_m": 0.5, "speed": 0.25}
        assert sent["id"] == out.id
        assert harness.sim.x == pytest.approx(0.5, abs=0.02)
        out2 = await car.run_skill("turn", {"angle_deg": 90}, timeout_s=5)
        assert out2.ok and out2.id != out.id
    finally:
        await car.close()


async def test_skill_outside_agent_mode_fails(harness) -> None:
    car = await connected(harness)
    try:
        out = await car.run_skill("drive_for", {"distance_m": 0.5, "speed": 0.25}, timeout_s=2)
        assert out.state == "failed" and out.detail == {"reason": "not_agent_mode"} and not out.ok
        assert harness.sim.x == 0.0
    finally:
        await car.close()


async def test_hanging_skill_client_timeout_sends_cancel_and_stop(harness) -> None:
    harness.sim.injection.hang.add(1)
    car = await connected(harness)
    try:
        await car.set_mode("agent")
        out = await car.run_skill("drive_for", {"distance_m": 0.5, "speed": 0.25}, timeout_s=0.3)
        assert out.state == "timeout"
        await wait_until(lambda: harness.sim.received[-1].get("name") == "stop")
        cancel = next(m for m in harness.sim.received if m["type"] == "skill_cancel")
        assert cancel["id"] == out.id
        assert harness.sim.received[-1]["name"] == "stop"
        await asyncio.sleep(0.05)
        cancelled = next(r for r in harness.sim.results if r["id"] == out.id)
        assert (cancelled["state"], cancelled["detail"]["reason"]) == ("aborted", "cancelled")
    finally:
        await car.close()


async def test_estop_interrupts_a_running_skill(harness) -> None:
    harness.sim.injection.estop.add(1)
    car = await connected(harness)
    try:
        await car.set_mode("agent")
        car.arm("agent")
        out = await car.run_skill("drive_for", {"distance_m": 1.0, "speed": 0.2}, timeout_s=5)
        assert out.state == "aborted" and out.detail["reason"] == "estop"
        assert out.interrupt == INTERRUPT_ESTOP and car.interrupt == INTERRUPT_ESTOP
        assert harness.sim.estop
        assert not any(m["type"] == "estop_clear" for m in harness.sim.received)
    finally:
        await car.close()


async def test_takeover_interrupts(harness) -> None:
    harness.sim.injection.takeover.add(1)
    car = await connected(harness)
    try:
        await car.set_mode("agent")
        car.arm("agent")
        out = await car.run_skill("turn", {"angle_deg": 90}, timeout_s=5)
        assert out.interrupt == INTERRUPT_TAKEOVER
    finally:
        await car.close()


async def test_mode_change_by_someone_else_interrupts(harness) -> None:
    car = await connected(harness)
    other = await connected(harness)
    try:
        await car.set_mode("agent")
        car.arm("agent")
        await other.send({"type": "mode", "mode": "manual"})
        for _ in range(100):
            if car.interrupt:
                break
            await asyncio.sleep(0.01)
        assert car.interrupt == "mode_changed"
    finally:
        await other.close()
        await car.close()


async def test_new_skill_preempts_old_in_fake(harness) -> None:
    harness.sim.injection.hang.add(1)
    car = await connected(harness)
    try:
        await car.set_mode("agent")
        first = asyncio.create_task(car.run_skill("drive_for", {"distance_m": 1.0, "speed": 0.2}, timeout_s=5))
        await asyncio.sleep(0.05)
        second = await car.run_skill("turn", {"angle_deg": 30}, timeout_s=5)
        out = await first
        assert out.state == "aborted" and out.detail["reason"] == "replaced"
        assert second.ok
    finally:
        await car.close()


async def test_safe_stop_reconnects_after_a_dropped_connection(harness) -> None:
    harness.sim.injection.drop_connection.add(1)
    car = await connected(harness)
    try:
        await car.set_mode("agent")
        car.arm("agent")
        out = await car.run_skill("drive_for", {"distance_m": 1.0, "speed": 0.2}, timeout_s=5)
        assert out.state in ("disconnected", "aborted") and out.interrupt == "disconnected"
        assert harness.sim._skill is not None  # the car is still executing it
        car.disarm()
        assert await car.safe_stop(timeout_s=3.0)
        await wait_until(lambda: harness.sim._skill is None)
        names = [(m["type"], m.get("name")) for m in harness.sim.received[-3:]]
        assert ("skill_cancel", None) in names and ("skill", "stop") in names
    finally:
        await car.close()


async def test_safe_stop_never_raises_when_car_is_gone() -> None:
    car = CarClient("http://127.0.0.1:9")
    assert await car.safe_stop(timeout_s=1.0) is False
    await car.close()


async def test_mode_refusal_fails_fast(harness) -> None:
    harness.sim.refuse_modes.add("agent")
    car = await connected(harness)
    try:
        t0 = asyncio.get_running_loop().time()
        with pytest.raises(CarError, match="refused"):
            await car.set_mode("agent", timeout_s=3.0)
        assert asyncio.get_running_loop().time() - t0 < 1.0
    finally:
        await car.close()

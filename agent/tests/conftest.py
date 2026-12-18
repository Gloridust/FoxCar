"""Shared fixtures. Every test runs with outbound network blocked except loopback."""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestServer

from foxcar_agent.car import CarClient
from foxcar_agent.config import AgentConfig, Limits
from foxcar_agent.llm import DeepSeekClient
from foxcar_agent.mission import Mission, MissionResult
from foxcar_agent.mock.fake_car import FakeCarSim
from foxcar_agent.mock.fake_llm import FakeDeepSeek

TEST_KEY = "mock-test-key"


def _is_loopback(host: Any) -> bool:
    if host in (None, "localhost", "", b"localhost"):
        return True
    if isinstance(host, bytes):
        host = host.decode()
    try:
        return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
    except ValueError:
        return False


class BlockedNetwork(RuntimeError):
    pass


@pytest.fixture(autouse=True)
def _no_external_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any connect or DNS lookup that is not loopback; scrub DeepSeek env vars."""
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo

    def check(sock: socket.socket, address: Any) -> None:
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            host = address[0] if isinstance(address, tuple) else address
            if not _is_loopback(host):
                raise BlockedNetwork(f"blocked non-loopback connect to {address!r}")

    def guarded_connect(self: socket.socket, address: Any) -> Any:
        check(self, address)
        return real_connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any) -> Any:
        check(self, address)
        return real_connect_ex(self, address)

    def guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if not _is_loopback(host):
            raise BlockedNetwork(f"blocked DNS lookup of {host!r}")
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    for key in ("DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL", "FOXCAR_HOST"):
        monkeypatch.delenv(key, raising=False)


def make_limits(**overrides: Any) -> Limits:
    base = Limits(max_steps=10, mission_timeout_s=20.0, llm_timeout_s=5.0)
    return replace(base, **overrides)


class Harness:
    """A fake car and a fake DeepSeek on loopback, plus helpers to run missions."""

    def __init__(self, sim: FakeCarSim, llm: FakeDeepSeek, car_url: str, llm_url: str, tmp_path: Path) -> None:
        self.sim = sim
        self.llm = llm
        self.car_url = car_url
        self.llm_url = llm_url
        self.tmp_path = tmp_path
        self.report_lines: list[str] = []
        self.said: list[str] = []

    def config(self, *, limits: Limits | None = None, **overrides: Any) -> AgentConfig:
        cfg = AgentConfig(
            api_key=TEST_KEY,
            base_url=self.llm_url,
            car_url=self.car_url,
            limits=limits or make_limits(),
            log_dir=self.tmp_path / "runs",
        )
        for key, value in overrides.items():
            setattr(cfg, key, value)
        return cfg

    def clients(self, cfg: AgentConfig) -> tuple[CarClient, DeepSeekClient]:
        car = CarClient(cfg.car_url or self.car_url)
        llm = DeepSeekClient(cfg.api_key, cfg.base_url, cfg.model, backoff_s=0.01, timeout_s=cfg.limits.llm_timeout_s)
        return car, llm

    def mission(self, cfg: AgentConfig) -> tuple[Mission, CarClient, DeepSeekClient]:
        car, llm = self.clients(cfg)
        mission = Mission(cfg, car, llm, on_say=self.said.append, report=self.report_lines.append)
        return mission, car, llm

    async def run(self, cfg: AgentConfig | None = None, instruction: str = "去找红色的杯子") -> tuple[MissionResult, Mission]:
        cfg = cfg or self.config()
        mission, car, llm = self.mission(cfg)
        try:
            result = await mission.run(instruction)
        finally:
            await car.close()
            await llm.close()
        return result, mission


async def _serve(app: Any) -> TestServer:
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    return server


@pytest.fixture
async def harness(tmp_path: Path):
    sim = FakeCarSim(time_scale=0.01)
    llm = FakeDeepSeek()
    car_server = await _serve(sim.make_app())
    llm_server = await _serve(llm.make_app())
    h = Harness(
        sim,
        llm,
        str(car_server.make_url("")).rstrip("/"),
        str(llm_server.make_url("")).rstrip("/"),
        tmp_path,
    )
    try:
        yield h
    finally:
        await car_server.close()
        await llm_server.close()

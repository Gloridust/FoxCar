"""The agent against the real onboard daemon in simulation mode (``onboard/build/host/foxcar --sim``).

The rest of the suite talks to the Python fake car (``foxcar_agent.mock.fake_car``). This test checks that
the agent's client and the C++ daemon agree on docs/protocol.md: hello, telemetry, switching to agent mode,
every motion skill, stop and /snapshot.jpg. DeepSeek is still the loopback fake answering from a fixed
script, so no API key is involved. Skipped when the daemon has not been built (``cd onboard && make host``).
"""

from __future__ import annotations

import json
import socket
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestServer

from foxcar_agent.car import CarClient
from foxcar_agent.config import AgentConfig, Limits
from foxcar_agent.llm import DeepSeekClient
from foxcar_agent.mission import Mission
from foxcar_agent.mock.fake_llm import FakeDeepSeek, assistant, tool_call

ROOT = Path(__file__).resolve().parents[2]
DAEMON = ROOT / "onboard" / "build" / "host" / "foxcar"

pytestmark = pytest.mark.skipif(not DAEMON.exists(), reason=f"{DAEMON} 不存在：先 cd onboard && make host")

MOTIONS = ("turn", "drive_for", "arc", "head_to", "follow_model")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get_json(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=2) as resp:
        return json.load(resp)


@pytest.fixture
def daemon(tmp_path: Path):
    port, portal = _free_port(), _free_port()
    data = tmp_path / "data"
    data.mkdir()
    log_path = tmp_path / "daemon.log"
    with log_path.open("w") as log:
        proc = subprocess.Popen(
            [str(DAEMON), "--sim", "--port", str(port),
             "--set", f"data_dir={data}", "--set", f"runtime_conf={data}/runtime.conf",
             "--set", f"portal_port={portal}", "--set", f"web_root={ROOT / 'web'}"],
            stdout=log, stderr=subprocess.STDOUT,
        )
        url = f"http://127.0.0.1:{port}"
        try:
            deadline = time.monotonic() + 10
            while True:
                try:
                    _get_json(url + "/api/status")
                    break
                except (OSError, ValueError):
                    if proc.poll() is not None or time.monotonic() > deadline:
                        raise RuntimeError("守护进程没有起来：\n" + log_path.read_text()[-2000:]) from None
                    time.sleep(0.1)
            yield url
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    assert proc.returncode == 0, log_path.read_text()[-2000:]


def call(name: str, **args: Any) -> dict[str, Any]:
    return tool_call(name, args)


async def test_every_tool_on_the_real_daemon(daemon: str, tmp_path: Path) -> None:
    script = [
        assistant(call("say", text="开始联调"), call("turn", angle_deg=30, reason="向左转")),
        assistant(call("drive_for", distance_m=0.3, speed_mps=0.2, reason="前进")),
        assistant(call("arc", distance_m=0.3, angle_deg=-30, speed_mps=0.2, reason="向右弧线")),
        assistant(call("head_to", arrow=4, distance_m=0.3, reason="朝正前方")),
        assistant(call("follow_model", duration_s=1.0, max_speed_mps=0.2, reason="让模型开一秒")),
        assistant(call("look", detail="low", reason="再看一眼")),
        assistant(call("stop", reason="停车")),
        assistant(call("done", success=True, summary="联调完成")),
        # the mission asks to confirm done against a fresh frame
        assistant(call("done", success=True, summary="联调完成")),
    ]
    llm = FakeDeepSeek(script=script)
    server = TestServer(llm.make_app(), host="127.0.0.1")
    await server.start_server()
    cfg = AgentConfig(
        api_key="mock-test-key",
        base_url=str(server.make_url("")).rstrip("/"),
        car_url=daemon,
        limits=Limits(max_steps=12, mission_timeout_s=90.0, llm_timeout_s=5.0),
        log_dir=tmp_path / "runs",
    )
    car = CarClient(daemon)
    client = DeepSeekClient(cfg.api_key, cfg.base_url, cfg.model, backoff_s=0.01, timeout_s=5.0)
    said: list[str] = []
    mission = Mission(cfg, car, client, on_say=said.append, report=lambda line: None)
    try:
        result = await mission.run("联调：每种动作各做一次")
    finally:
        await car.close()
        await client.close()
        await server.close()

    assert result.outcome == "success", result
    assert result.steps == len(script)
    assert result.stop_sent
    assert said == ["开始联调"]

    assert result.run_dir is not None
    steps = sorted(Path(result.run_dir).glob("step_*.json"))
    results = {c["name"]: c["result"] for p in steps for c in json.loads(p.read_text())["tool_calls"]}
    for name in MOTIONS:
        r = results[name]
        # the daemon ran the skill to the end and reported it over /ws
        assert r["ok"] and r["state"] == "succeeded", (name, r)
        assert r["executed"]["skill"], (name, r)
    # units agree across the seam (metres, degrees, sign of a left turn)
    d = {name: results[name]["detail"] for name in MOTIONS}
    assert abs(d["turn"]["turned_deg"] - 30) < 5, d["turn"]
    assert abs(d["drive_for"]["traveled_m"] - 0.3) < 0.03, d["drive_for"]
    assert abs(d["arc"]["traveled_m"] - 0.3) < 0.03 and abs(d["arc"]["turned_deg"] + 30) < 5, d["arc"]
    assert abs(d["head_to"]["traveled_m"] - 0.3) < 0.03, d["head_to"]
    assert 0.05 < d["follow_model"]["traveled_m"] <= 0.25, d["follow_model"]
    assert results["stop"]["ok"], results["stop"]
    assert results["look"]["ok"], results["look"]
    # every observation was a real JPEG from the daemon's /snapshot.jpg
    jpegs = sorted(Path(result.run_dir).glob("obs_*_raw.jpg"))
    assert len(jpegs) >= len(MOTIONS) + 1
    assert all(p.read_bytes()[:2] == b"\xff\xd8" for p in jpegs)

    # the car is left stopped, with no skill running
    telem = _get_json(daemon + "/api/status")  # {"ok": true, ...the telemetry fields}
    assert telem["cmd_v"] == 0 and telem["cmd_w"] == 0, telem
    assert telem["skill"] is None, telem  # null when no skill is running

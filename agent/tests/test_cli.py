"""The command line, run as a real subprocess (``python -m foxcar_agent``)."""

import json
import os
import signal
import subprocess
import sys
import time
import wave
from pathlib import Path

import pytest

from foxcar_agent.__main__ import build_config, build_parser
from foxcar_agent.config import DEFAULT_BASE_URL, ConfigError, load_env, parse_env_file
from foxcar_agent.mock.demo import MOCK_API_KEY, MockEnvironment

AGENT_DIR = Path(__file__).resolve().parents[1]


def run_cli(*args: str, tmp_path: Path, extra_env: dict | None = None, timeout: float = 90) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DEEPSEEK_", "FOXCAR_"))}
    # Anything that leaked to a real endpoint would go nowhere.
    env.update({"PYTHONDONTWRITEBYTECODE": "1", "DEEPSEEK_BASE_URL": "http://127.0.0.1:9", "HOME": str(tmp_path)})
    env.update(extra_env or {})
    return subprocess.run(
        [sys.executable, "-m", "foxcar_agent", *args],
        cwd=AGENT_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_mock_mission_end_to_end(tmp_path: Path) -> None:
    log_dir = tmp_path / "runs"
    proc = run_cli("去找红色的杯子", "--mock", "--log-dir", str(log_dir), "--mock-time-scale", "0.02", tmp_path=tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "结果：success" in proc.stdout
    assert "[小车说]" in proc.stdout and "费用约 $" in proc.stdout
    (run,) = list(log_dir.iterdir())
    summary = json.loads((run / "summary.json").read_text())
    assert summary["outcome"] == "success" and summary["stop_sent"] is True
    assert (run / "step_001.json").exists() and (run / "obs_000_annotated.jpg").exists()


def test_mock_with_max_steps_fails_cleanly(tmp_path: Path) -> None:
    proc = run_cli("去找红色的杯子", "--mock", "--no-log", "--max-steps", "1", "--mock-time-scale", "0.02", tmp_path=tmp_path)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "结果：max_steps" in proc.stdout


def test_mock_voice(tmp_path: Path) -> None:
    wav = tmp_path / "cmd.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 16000)
    proc = run_cli("--mock", "--voice", str(wav), "--no-log", "--mock-time-scale", "0.02", tmp_path=tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "[语音识别] 去找红色的杯子" in proc.stdout


def test_bad_voice_file_is_a_usage_error(tmp_path: Path) -> None:
    bad = tmp_path / "cmd.mp3"
    bad.write_bytes(b"ID3\x03not really audio")
    proc = run_cli("--mock", "--voice", str(bad), "--no-log", tmp_path=tmp_path)
    assert proc.returncode == 2 and "语音文件不可用" in proc.stderr


def test_real_mode_without_key_exits_before_any_network(tmp_path: Path) -> None:
    empty_env = tmp_path / "empty.env"
    empty_env.write_text("# nothing here\n")
    proc = run_cli("去找红色的杯子", "--car", "127.0.0.1:9", "--env-file", str(empty_env), tmp_path=tmp_path)
    assert proc.returncode == 2
    assert "DEEPSEEK_API_KEY" in proc.stderr
    assert "[任务]" not in proc.stdout


def test_real_mode_without_car_address(tmp_path: Path) -> None:
    env_file = tmp_path / "x.env"
    env_file.write_text("DEEPSEEK_API_KEY=placeholder-never-used\n")
    proc = run_cli("hi", "--env-file", str(env_file), tmp_path=tmp_path)
    assert proc.returncode == 2 and "FOXCAR_HOST" in proc.stderr


@pytest.mark.parametrize(
    "args",
    [[], ["hi", "--voice", "x.wav"], ["hi", "--arrows", "4"], ["hi", "--detail", "ultra"]],
)
def test_argument_errors(tmp_path: Path, args: list[str]) -> None:
    proc = run_cli(*args, "--mock", tmp_path=tmp_path)
    assert proc.returncode == 2


async def test_mock_ignores_environment_and_forces_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "placeholder-never-used")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("FOXCAR_HOST", "10.9.9.9")
    cfg = build_config(build_parser().parse_args(["hi", "--mock"]))
    assert cfg.api_key is None and cfg.car_url is None  # neither .env nor the environment was read
    assert cfg.base_url == DEFAULT_BASE_URL
    async with MockEnvironment(cfg, time_scale=0.01) as env:
        env.apply(cfg)
        assert cfg.base_url.startswith("http://127.0.0.1:") and cfg.car_url.startswith("http://127.0.0.1:")
        assert cfg.api_key == MOCK_API_KEY
    with pytest.raises(ConfigError):
        build_config(build_parser().parse_args(["hi", "--mock", "--car", "10.0.0.5"]))


def test_overrides_reach_the_config(tmp_path: Path) -> None:
    env_file = tmp_path / "x.env"
    env_file.write_text("DEEPSEEK_API_KEY=placeholder\nFOXCAR_HOST=10.1.2.3\nFOXCAR_CAM_HFOV_DEG=90\n")
    args = build_parser().parse_args(
        ["hi", "--env-file", str(env_file), "--max-steps", "7", "--max-distance", "3", "--timeout", "60",
         "--arrows", "9", "--pitch", "15", "--image-in", "user", "--keep-images", "3", "--thinking", "disabled"]
    )
    cfg = build_config(args)
    assert cfg.car_url == "http://10.1.2.3:8080"
    assert (cfg.limits.max_steps, cfg.limits.max_total_distance_m, cfg.limits.mission_timeout_s) == (7, 3.0, 60.0)
    assert (cfg.camera.hfov_deg, cfg.camera.pitch_deg, cfg.arrows.count) == (90.0, 15.0, 9)
    assert (cfg.image_in, cfg.keep_images, cfg.thinking) == ("user", 3, "disabled")
    assert "placeholder" not in json.dumps(cfg.snapshot()) and "placeholder" not in repr(cfg)


def test_env_file_parsing(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text(
        "# comment\nDEEPSEEK_API_KEY=\nexport FOXCAR_HOST=192.168.1.50  # car\n"
        "DEEPSEEK_MODEL='deepseek-flash'\nBROKEN LINE\nQUOTED=\"a # b\"\n"
    )
    values = parse_env_file(path)
    assert values == {
        "DEEPSEEK_API_KEY": "",
        "FOXCAR_HOST": "192.168.1.50",
        "DEEPSEEK_MODEL": "deepseek-flash",
        "QUOTED": "a # b",
    }
    merged = load_env(path, environ={"FOXCAR_HOST": "10.0.0.1"})
    assert merged["FOXCAR_HOST"] == "10.0.0.1"  # the process environment wins
    with pytest.raises(ConfigError):
        load_env(tmp_path / "missing.env", environ={})


def test_snapshot_mode_is_read_only_and_needs_no_key(tmp_path: Path) -> None:
    out = tmp_path / "calib.jpg"
    proc = run_cli("--mock", "--snapshot", str(out), "--hfov", "80", tmp_path=tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert out.read_bytes()[:2] == b"\xff\xd8"
    assert "hfov=80°" in proc.stdout and "0=原地掉头" in proc.stdout
    env_file = tmp_path / "x.env"
    env_file.write_text("FOXCAR_HOST=127.0.0.1:9\n")  # no key: fine for --snapshot, but nothing listens
    proc = run_cli("--snapshot", str(out), "--env-file", str(env_file), tmp_path=tmp_path)
    assert proc.returncode == 1 and "取图失败" in proc.stderr


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_signal_mid_skill_stops_the_car_and_exits_130(tmp_path: Path, sig: int) -> None:
    log_dir = tmp_path / "runs"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DEEPSEEK_", "FOXCAR_"))}
    env.update({"PYTHONDONTWRITEBYTECODE": "1", "HOME": str(tmp_path)})
    proc = subprocess.Popen(
        [sys.executable, "-m", "foxcar_agent", "去找红色的杯子", "--mock", "--mock-time-scale", "1",
         "--log-dir", str(log_dir)],
        cwd=AGENT_DIR, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        seen = []
        assert proc.stdout is not None
        for line in proc.stdout:  # the first skill takes ~4 s at time scale 1
            seen.append(line)
            if "执行" in line:
                break
        assert any("执行" in line for line in seen), "".join(seen)
        time.sleep(0.5)
        proc.send_signal(sig)
        out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 130, out + err
    assert "结果：cancelled" in out and "停车指令已发送" in out
    summary = json.loads(next(log_dir.glob("*/summary.json")).read_text())
    assert summary["outcome"] == "cancelled" and summary["stop_sent"] is True

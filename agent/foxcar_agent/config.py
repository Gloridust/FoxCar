"""Configuration: .env loading, car URL normalisation and the tunable dataclasses.

Everything numeric that matters for safety lives in :class:`Limits`; the tool
JSON schemas are generated from it so the schema and the clamping code can
never disagree.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_CAR_PORT = 8080

PACKAGE_DIR = Path(__file__).resolve().parent
AGENT_DIR = PACKAGE_DIR.parent
REPO_DIR = AGENT_DIR.parent
DEFAULT_LOG_DIR = AGENT_DIR / "runs"


class ConfigError(ValueError):
    """Missing or invalid configuration."""


# --------------------------------------------------------------------------- .env


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a minimal ``KEY=VALUE`` file (comments, ``export``, quotes)."""
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            hash_pos = value.find(" #")
            if hash_pos >= 0:
                value = value[:hash_pos].rstrip()
        if key:
            values[key] = value
    return values


def default_env_file() -> Path | None:
    """``<repo>/.env`` if it exists, else ``./.env`` if it exists."""
    for candidate in (REPO_DIR / ".env", Path.cwd() / ".env"):
        if candidate.is_file():
            return candidate
    return None


def load_env(env_file: Path | None, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Merge an env file with the process environment (the process wins)."""
    merged: dict[str, str] = {}
    if env_file is not None:
        if not env_file.is_file():
            raise ConfigError(f"找不到配置文件 {env_file}")
        merged.update(parse_env_file(env_file))
    merged.update(dict(os.environ if environ is None else environ))
    return merged


# --------------------------------------------------------------------------- URLs


def normalize_car_url(value: str) -> str:
    """Turn ``host``, ``host:port``, ``http://host:port/...`` or ``ws://...`` into
    ``http://host:port`` (port defaults to 8080)."""
    text = (value or "").strip()
    if not text:
        raise ConfigError("没有小车地址：用 --car 或 .env 里的 FOXCAR_HOST 指定")
    if "://" not in text:
        text = "http://" + text
    parts = urlsplit(text)
    scheme = {"ws": "http", "wss": "https"}.get(parts.scheme, parts.scheme)
    if scheme not in ("http", "https"):
        raise ConfigError(f"小车地址协议不支持：{value!r}")
    host = parts.hostname
    if not host:
        raise ConfigError(f"小车地址里没有主机名：{value!r}")
    try:
        port = parts.port or DEFAULT_CAR_PORT
    except ValueError as exc:
        raise ConfigError(f"小车地址端口无效：{value!r}") from exc
    host_part = f"[{host}]" if ":" in host else host
    return f"{scheme}://{host_part}:{port}"


def normalize_base_url(value: str | None) -> str:
    text = (value or "").strip().rstrip("/")
    if not text:
        return DEFAULT_BASE_URL
    if "://" not in text:
        raise ConfigError(f"DEEPSEEK_BASE_URL 需要 http(s):// 前缀：{value!r}")
    return text


# --------------------------------------------------------------------------- dataclasses


@dataclass(frozen=True)
class CameraConfig:
    """Pinhole model of the snapshot frame. Calibrate on the real car.

    ``hfov_deg`` is the horizontal field of view of the *snapshot* image (after
    any sensor crop), ``pitch_deg`` the downward tilt (positive = looking down),
    ``height_m`` the lens height above the floor.
    """

    hfov_deg: float = 90.0
    pitch_deg: float = 20.0
    height_m: float = 0.12

    def validate(self) -> None:
        if not 20.0 <= self.hfov_deg <= 170.0:
            raise ConfigError(f"hfov_deg 超出范围 [20, 170]：{self.hfov_deg}")
        if not -30.0 <= self.pitch_deg <= 60.0:
            raise ConfigError(f"pitch_deg 超出范围 [-30, 60]：{self.pitch_deg}")
        if not 0.02 <= self.height_m <= 1.0:
            raise ConfigError(f"height_m 超出范围 [0.02, 1.0]：{self.height_m}")


@dataclass(frozen=True)
class ArrowConfig:
    count: int = 7  # candidate arrows, 5..9
    length_m: float = 1.0  # ground distance of the arrow tips
    fov_margin: float = 0.85  # fraction of the usable half-FOV the arrows span
    tof_cone_deg: float = 12.5  # half-angle covered by the forward ToF sensor
    blocked_m: float = 0.25  # ToF reading below which arrows in the cone are blocked
    tof_margin_m: float = 0.15  # head_to never drives closer than ToF - margin

    def validate(self) -> None:
        if not 5 <= self.count <= 9:
            raise ConfigError(f"箭头数量必须在 5–9 之间：{self.count}")
        if not 0.3 <= self.length_m <= 5.0:
            raise ConfigError(f"箭头长度超出范围：{self.length_m}")
        if not 0.2 <= self.fov_margin <= 1.0:
            raise ConfigError(f"fov_margin 超出范围：{self.fov_margin}")


@dataclass(frozen=True)
class Limits:
    """Hard limits. Tool schemas advertise them and the code clamps again."""

    max_steps: int = 20  # LLM calls per mission
    max_total_distance_m: float = 8.0  # commanded distance per mission
    mission_timeout_s: float = 300.0  # wall clock per mission
    max_cost_usd: float = 0.50  # high estimate per mission
    max_step_m: float = 1.5  # forward distance per action
    max_reverse_m: float = 0.3  # no rear sensors: reverse very little
    min_move_m: float = 0.05
    speed_min_mps: float = 0.05
    speed_max_mps: float = 0.30
    default_speed_mps: float = 0.20
    default_head_to_m: float = 0.5
    turn_rate_min_radps: float = 0.3
    turn_rate_max_radps: float = 2.0
    assumed_turn_rate_radps: float = 1.0  # for timeout estimates when w is not given
    follow_min_s: float = 0.5
    follow_max_s: float = 10.0
    llm_timeout_s: float = 90.0
    snapshot_timeout_s: float = 5.0
    skill_margin_s: float = 6.0  # onboard uses 2x estimate + 3..4 s; ours must be later
    min_skill_timeout_s: float = 5.0
    max_corrections: int = 3  # consecutive replies without a usable tool call
    say_max_chars: int = 200
    reason_max_chars: int = 200

    def validate(self) -> None:
        if self.max_steps < 1:
            raise ConfigError("max_steps 至少为 1")
        for name in ("max_total_distance_m", "mission_timeout_s", "max_cost_usd", "max_step_m"):
            if getattr(self, name) <= 0:
                raise ConfigError(f"{name} 必须为正数")
        if not 0 < self.speed_min_mps <= self.default_speed_mps <= self.speed_max_mps:
            raise ConfigError("速度上下限设置不一致")


@dataclass(frozen=True)
class Pricing:
    """USD per 1M tokens for deepseek-flash as given in the project brief.

    The brief only gives ranges (input 0.15–0.30, output 0.60–1.20) without
    saying what selects the low or high end, so costs are reported as a
    low–high range. Off-peak is half price; the off-peak window is not
    hard-coded because it was not verified.
    """

    input_low: float = 0.15
    input_high: float = 0.30
    output_low: float = 0.60
    output_high: float = 1.20
    off_peak_factor: float = 0.5


@dataclass
class AgentConfig:
    api_key: str | None = field(default=None, repr=False)
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    car_url: str | None = None
    camera: CameraConfig = field(default_factory=CameraConfig)
    arrows: ArrowConfig = field(default_factory=ArrowConfig)
    limits: Limits = field(default_factory=Limits)
    pricing: Pricing = field(default_factory=Pricing)
    image_detail: str = "low"  # detail of the automatic per-step image
    image_in: str = "tool"  # "tool": image rides in the last tool message; "user": separate user message
    keep_images: int = 2  # images kept in the context; older ones become a text placeholder
    image_width: int = 640  # annotated image width sent to the model
    confirm_done: bool = True  # VLMnav: done(success) must be repeated after a fresh look
    thinking: str | None = None  # None = API default; "enabled"/"disabled" sends {"thinking":{"type":..}} (unverified)
    max_tokens: int | None = None
    log_dir: Path | None = DEFAULT_LOG_DIR

    def validate(self) -> None:
        self.camera.validate()
        self.arrows.validate()
        self.limits.validate()
        if self.image_detail not in ("low", "high"):
            raise ConfigError(f"image_detail 只能是 low 或 high：{self.image_detail}")
        if self.image_in not in ("tool", "user"):
            raise ConfigError(f"image_in 只能是 tool 或 user：{self.image_in}")
        if self.keep_images < 1:
            raise ConfigError("keep_images 至少为 1")
        if not 160 <= self.image_width <= 2048:
            raise ConfigError(f"image_width 超出范围：{self.image_width}")
        if self.thinking not in (None, "enabled", "disabled"):
            raise ConfigError(f"thinking 只能是 enabled 或 disabled：{self.thinking}")

    def snapshot(self) -> dict:
        """JSON-safe copy for logs. Never contains the API key."""
        data = asdict(self)
        data.pop("api_key", None)
        data["api_key_set"] = bool(self.api_key)
        data["log_dir"] = str(self.log_dir) if self.log_dir else None
        return data


def _float_env(env: Mapping[str, str], key: str, default: float) -> float:
    raw = (env.get(key) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} 不是数字：{raw!r}") from exc


def camera_from_env(env: Mapping[str, str]) -> CameraConfig:
    base = CameraConfig()
    return CameraConfig(
        hfov_deg=_float_env(env, "FOXCAR_CAM_HFOV_DEG", base.hfov_deg),
        pitch_deg=_float_env(env, "FOXCAR_CAM_PITCH_DEG", base.pitch_deg),
        height_m=_float_env(env, "FOXCAR_CAM_HEIGHT_M", base.height_m),
    )


def config_from_env(env: Mapping[str, str]) -> AgentConfig:
    """Build a config from ``.env``-style values (see ``.env.example``)."""
    host = (env.get("FOXCAR_HOST") or "").strip()
    thinking = (env.get("DEEPSEEK_THINKING") or "").strip().lower() or None
    log_dir = (env.get("FOXCAR_AGENT_LOG_DIR") or "").strip()
    return AgentConfig(
        api_key=(env.get("DEEPSEEK_API_KEY") or "").strip() or None,
        base_url=normalize_base_url(env.get("DEEPSEEK_BASE_URL")),
        model=(env.get("DEEPSEEK_MODEL") or "").strip() or DEFAULT_MODEL,
        car_url=normalize_car_url(host) if host else None,
        camera=camera_from_env(env),
        thinking=thinking,
        log_dir=Path(log_dir) if log_dir else DEFAULT_LOG_DIR,
    )

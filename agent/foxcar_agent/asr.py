"""Speech to text through DeepSeek's ASR endpoint.

``POST {base}/v1/tools/asr`` with a multipart field ``file``; 16-bit PCM WAV or
Ogg Opus, at most 120 s and 8 MiB. The files are checked locally first. The
response shape was not verified, so the text is extracted defensively.
"""

from __future__ import annotations

import asyncio
import json
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp

from .llm import MOCK_KEY_PREFIX, LLMConfigError, LLMError, is_loopback_url

MAX_BYTES = 8 * 1024 * 1024
MAX_SECONDS = 120.0


class AudioError(ValueError):
    pass


@dataclass(frozen=True)
class AudioInfo:
    format: str  # "wav" | "ogg"
    content_type: str
    duration_s: float
    size: int
    sample_rate: int | None
    channels: int | None


def inspect_audio(path: Path) -> AudioInfo:
    path = Path(path)
    if not path.is_file():
        raise AudioError(f"找不到语音文件 {path}")
    size = path.stat().st_size
    if size > MAX_BYTES:
        raise AudioError(f"语音文件 {size / 1048576:.1f} MiB，超过 8 MiB 上限")
    with path.open("rb") as fh:
        head = fh.read(12)
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        info = _inspect_wav(path, size)
    elif head[:4] == b"OggS":
        info = _inspect_ogg(path.read_bytes(), size)
    else:
        raise AudioError("只支持 16 位 PCM WAV 或 Ogg Opus")
    if info.duration_s > MAX_SECONDS:
        raise AudioError(f"语音时长 {info.duration_s:.1f} 秒，超过 120 秒上限")
    if info.duration_s <= 0:
        raise AudioError("语音文件是空的")
    return info


def _inspect_wav(path: Path, size: int) -> AudioInfo:
    try:
        with wave.open(str(path), "rb") as w:
            channels, width, rate, frames = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
            comptype = w.getcomptype()
    except (wave.Error, EOFError) as exc:
        raise AudioError(f"WAV 无法解析（需要 16 位 PCM）：{exc}") from None
    if comptype != "NONE" or width != 2:
        raise AudioError(f"WAV 必须是 16 位 PCM，当前是 {width * 8} 位 {comptype}")
    if rate <= 0:
        raise AudioError("WAV 采样率无效")
    return AudioInfo("wav", "audio/wav", frames / rate, size, rate, channels)


def _inspect_ogg(data: bytes, size: int) -> AudioInfo:
    head_at = data.find(b"OpusHead", 0, 4096)
    if head_at < 0:
        raise AudioError("Ogg 文件必须是 Opus 编码")
    channels = data[head_at + 9] if len(data) > head_at + 9 else None
    pre_skip = int.from_bytes(data[head_at + 10 : head_at + 12], "little")
    last = data.rfind(b"OggS")
    granule = int.from_bytes(data[last + 6 : last + 14], "little", signed=True)
    duration = max(0.0, (granule - pre_skip) / 48000.0)  # Opus granule rate is always 48 kHz
    return AudioInfo("ogg", "audio/ogg", duration, size, 48000, channels)


def asr_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    return base + ("/tools/asr" if base.endswith("/v1") else "/v1/tools/asr")


def extract_text(data: Any) -> str:
    """Find the transcript in an unknown response shape."""
    if isinstance(data, str):
        return data.strip()
    if isinstance(data, list):
        return "".join(extract_text(item) for item in data).strip()
    if isinstance(data, dict):
        for key in ("text", "transcript", "result", "data"):
            if key in data:
                text = extract_text(data[key])
                if text:
                    return text
        if isinstance(data.get("segments"), list):
            return extract_text([seg.get("text", "") for seg in data["segments"] if isinstance(seg, dict)])
    return ""


async def transcribe(
    path: Path,
    *,
    api_key: str | None,
    base_url: str,
    session: aiohttp.ClientSession | None = None,
    timeout_s: float = 60.0,
) -> str:
    if not api_key:
        raise LLMConfigError("没有 DEEPSEEK_API_KEY，无法做语音识别")
    if api_key.startswith(MOCK_KEY_PREFIX) and not is_loopback_url(base_url):
        raise LLMConfigError("mock key 只能发往本机假服务")
    path = Path(path)
    info = inspect_audio(path)
    form = aiohttp.FormData()
    form.add_field("file", path.read_bytes(), filename=path.name, content_type=info.content_type)
    own = session is None
    session = session or aiohttp.ClientSession()
    try:
        async with asyncio.timeout(timeout_s):
            async with session.post(
                asr_url(base_url), data=form, headers={"Authorization": f"Bearer {api_key}"}
            ) as resp:
                body = await resp.text()
                status = resp.status
    except TimeoutError:
        raise LLMError("语音识别超时", retryable=True) from None
    except aiohttp.ClientError as exc:
        raise LLMError(f"语音识别连接失败：{exc}", retryable=True) from exc
    finally:
        if own:
            await session.close()
    if status != 200:
        raise LLMError(f"语音识别返回 {status}：{body[:300]}", status=status)
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        data = body
    text = extract_text(data)
    if not text:
        raise LLMError("语音识别结果为空")
    return text

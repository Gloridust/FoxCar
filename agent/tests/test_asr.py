import struct
import wave
from pathlib import Path

import pytest

from conftest import TEST_KEY
from foxcar_agent.asr import AudioError, asr_url, extract_text, inspect_audio, transcribe
from foxcar_agent.llm import LLMConfigError, LLMError


def make_wav(path: Path, seconds: float, *, rate: int = 16000, width: int = 2, channels: int = 1) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(b"\x00" * int(seconds * rate) * width * channels)
    return path


def ogg_page(granule: int, payload: bytes, seq: int) -> bytes:
    header = b"OggS" + bytes([0, 0]) + struct.pack("<q", granule) + struct.pack("<I", 1) + struct.pack("<I", seq)
    header += b"\x00\x00\x00\x00" + bytes([1, len(payload)])
    return header + payload


def make_ogg_opus(path: Path, seconds: float, pre_skip: int = 312) -> Path:
    opus_head = b"OpusHead" + bytes([1, 1]) + struct.pack("<H", pre_skip) + struct.pack("<I", 48000) + b"\x00\x00\x00"
    data = ogg_page(0, opus_head, 0) + ogg_page(0, b"OpusTags" + b"\x00" * 8, 1)
    data += ogg_page(int(seconds * 48000) + pre_skip, b"\x00" * 20, 2)
    path.write_bytes(data)
    return path


def test_valid_wav(tmp_path: Path) -> None:
    info = inspect_audio(make_wav(tmp_path / "a.wav", 2.5))
    assert (info.format, info.content_type, info.sample_rate, info.channels) == ("wav", "audio/wav", 16000, 1)
    assert info.duration_s == pytest.approx(2.5)


def test_wav_must_be_16_bit(tmp_path: Path) -> None:
    with pytest.raises(AudioError, match="16"):
        inspect_audio(make_wav(tmp_path / "a.wav", 1.0, width=1))


def test_wav_longer_than_120s_rejected(tmp_path: Path) -> None:
    with pytest.raises(AudioError, match="120"):
        inspect_audio(make_wav(tmp_path / "a.wav", 121.0, rate=8000))


def test_file_over_8_mib_rejected(tmp_path: Path) -> None:
    path = make_wav(tmp_path / "big.wav", 0.1)
    with path.open("r+b") as fh:
        fh.truncate(8 * 1024 * 1024 + 1)
    with pytest.raises(AudioError, match="8 MiB"):
        inspect_audio(path)


@pytest.mark.parametrize("content", [b"ID3\x03mp3data....", b"", b"RIFF\x00\x00\x00\x00AVI LIST"])
def test_other_formats_rejected(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "x.bin"
    path.write_bytes(content)
    with pytest.raises(AudioError):
        inspect_audio(path)


def test_ogg_opus_duration(tmp_path: Path) -> None:
    info = inspect_audio(make_ogg_opus(tmp_path / "a.ogg", 3.0))
    assert (info.format, info.content_type) == ("ogg", "audio/ogg")
    assert info.duration_s == pytest.approx(3.0)
    with pytest.raises(AudioError, match="120"):
        inspect_audio(make_ogg_opus(tmp_path / "long.ogg", 130.0))


def test_ogg_without_opus_rejected(tmp_path: Path) -> None:
    path = tmp_path / "v.ogg"
    path.write_bytes(ogg_page(0, b"\x01vorbis" + b"\x00" * 20, 0))
    with pytest.raises(AudioError, match="Opus"):
        inspect_audio(path)


def test_url_and_text_extraction() -> None:
    assert asr_url("https://api.deepseek.com") == "https://api.deepseek.com/v1/tools/asr"
    assert asr_url("https://api.deepseek.com/v1/") == "https://api.deepseek.com/v1/tools/asr"
    assert extract_text({"text": " 去找杯子 "}) == "去找杯子"
    assert extract_text({"data": {"transcript": "前进"}}) == "前进"
    assert extract_text({"segments": [{"text": "向左"}, {"text": "转"}]}) == "向左转"
    assert extract_text({"unexpected": 1}) == ""


async def test_transcribe_against_fake(harness, tmp_path: Path) -> None:
    harness.llm.asr_text = "去厨房看看"
    text = await transcribe(make_wav(tmp_path / "cmd.wav", 1.0), api_key=TEST_KEY, base_url=harness.llm_url)
    assert text == "去厨房看看"
    (upload,) = harness.llm.asr_uploads
    assert upload["filename"] == "cmd.wav" and upload["content_type"] == "audio/wav"
    assert upload["head"] == b"RIFF"


async def test_transcribe_refuses_without_key_or_bad_audio(harness, tmp_path: Path) -> None:
    wav = make_wav(tmp_path / "cmd.wav", 1.0)
    with pytest.raises(LLMConfigError):
        await transcribe(wav, api_key=None, base_url=harness.llm_url)
    with pytest.raises(LLMConfigError):
        await transcribe(wav, api_key="mock-x", base_url="https://api.deepseek.com")
    with pytest.raises(AudioError):
        await transcribe(make_wav(tmp_path / "b.wav", 1.0, width=1), api_key=TEST_KEY, base_url=harness.llm_url)
    assert harness.llm.asr_uploads == []


async def test_transcribe_empty_result_is_an_error(harness, tmp_path: Path) -> None:
    harness.llm.asr_text = ""
    with pytest.raises(LLMError, match="为空"):
        await transcribe(make_wav(tmp_path / "cmd.wav", 1.0), api_key=TEST_KEY, base_url=harness.llm_url)

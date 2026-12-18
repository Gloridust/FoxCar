"""DeepSeek chat client over plain HTTP (OpenAI-compatible ``/chat/completions``).

Raw JSON on purpose: the assistant message is kept exactly as the API returned
it (including ``reasoning_content``) and appended to the history unchanged.
No SDK object round-trip, no hand-built assistant messages.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from .config import DEFAULT_BASE_URL, DEFAULT_MODEL

log = logging.getLogger(__name__)

MOCK_KEY_PREFIX = "mock-"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class LLMError(Exception):
    def __init__(self, message: str, *, status: int | None = None, retryable: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class LLMConfigError(LLMError):
    pass


def is_loopback_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host in LOOPBACK_HOSTS or host.startswith("127.")


def _int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    reasoning_tokens: int = 0

    @classmethod
    def from_api(cls, data: Any) -> Usage:
        """Parse ``usage`` defensively; unknown or missing fields count as 0."""
        if not isinstance(data, dict):
            return cls()
        details = data.get("completion_tokens_details")
        reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
        prompt = _int(data.get("prompt_tokens"))
        completion = _int(data.get("completion_tokens"))
        return cls(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=_int(data.get("total_tokens")) or prompt + completion,
            cache_hit_tokens=_int(data.get("prompt_cache_hit_tokens")),
            cache_miss_tokens=_int(data.get("prompt_cache_miss_tokens")),
            reasoning_tokens=_int(reasoning),
        )

    def to_dict(self) -> dict[str, int]:
        return asdict(self)


@dataclass
class ChatResult:
    message: dict[str, Any]  # assistant message exactly as returned
    usage: Usage
    finish_reason: str | None
    latency_s: float
    attempts: int
    request_bytes: int
    response_id: str | None = None
    model: str | None = None


def _error_text(body: str) -> str:
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return body[:300]
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])[:300]
        if isinstance(err, str):
            return err[:300]
    return body[:300]


class DeepSeekClient:
    RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

    def __init__(
        self,
        api_key: str | None,
        base_url: str = DEFAULT_BASE_URL,
        model: str = DEFAULT_MODEL,
        *,
        session: aiohttp.ClientSession | None = None,
        timeout_s: float = 90.0,
        max_retries: int = 2,
        backoff_s: float = 1.0,
        thinking: str | None = None,
        max_tokens: int | None = None,
    ) -> None:
        # Refuse before any network I/O can happen.
        if not api_key:
            raise LLMConfigError("没有 DEEPSEEK_API_KEY：在 .env 里填写，或者用 --mock 离线运行")
        if api_key.startswith(MOCK_KEY_PREFIX) and not is_loopback_url(base_url):
            raise LLMConfigError("mock key 只能发往本机假服务")
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.backoff_s = backoff_s
        self.thinking = thinking
        self.max_tokens = max_tokens
        self._session = session
        self._own_session = session is None

    def __repr__(self) -> str:  # never show the key
        return f"DeepSeekClient(base_url={self.base_url!r}, model={self.model!r})"

    @property
    def chat_url(self) -> str:
        return f"{self.base_url}/chat/completions"

    async def close(self) -> None:
        if self._own_session and self._session is not None:
            await self._session.close()
            self._session = None

    def build_body(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> dict[str, Any]:
        body: dict[str, Any] = {"model": self.model, "messages": messages, "stream": False}
        if tools:
            body["tools"] = tools
        if self.max_tokens:
            body["max_tokens"] = self.max_tokens
        if self.thinking:
            body["thinking"] = {"type": self.thinking}
        return body

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> ChatResult:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
            self._own_session = True
        payload = json.dumps(self.build_body(messages, tools), ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        budget = self.timeout_s if timeout_s is None else min(self.timeout_s, timeout_s)
        deadline = time.monotonic() + budget
        t0 = time.monotonic()
        last_error: LLMError | None = None
        for attempt in range(1, self.max_retries + 2):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                data = await self._post(payload, headers, remaining)
            except LLMError as exc:
                last_error = exc
                if not exc.retryable or attempt > self.max_retries:
                    raise
                delay = min(self.backoff_s * 2 ** (attempt - 1), max(0.0, deadline - time.monotonic()))
                log.warning("DeepSeek request failed (%s), retry %d in %.1fs", exc, attempt, delay)
                await asyncio.sleep(delay)
                continue
            return self._parse(data, attempt, len(payload), time.monotonic() - t0)
        raise last_error or LLMError("DeepSeek 请求超时", retryable=True)

    async def _post(self, payload: bytes, headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
        assert self._session is not None
        try:
            async with asyncio.timeout(timeout_s):
                async with self._session.post(self.chat_url, data=payload, headers=headers) as resp:
                    text = await resp.text()
                    status = resp.status
        except TimeoutError:
            raise LLMError("DeepSeek 请求超时", retryable=True) from None
        except aiohttp.ClientError as exc:
            raise LLMError(f"DeepSeek 连接失败：{exc}", retryable=True) from exc
        if status != 200:
            raise LLMError(
                f"DeepSeek 返回 {status}：{_error_text(text)}",
                status=status,
                retryable=status in self.RETRY_STATUSES,
            )
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            raise LLMError("DeepSeek 返回的不是 JSON", retryable=True) from None
        if not isinstance(data, dict):
            raise LLMError("DeepSeek 返回格式不对")
        return data

    @staticmethod
    def _parse(data: dict[str, Any], attempts: int, request_bytes: int, latency_s: float) -> ChatResult:
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise LLMError("DeepSeek 返回里没有 choices")
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise LLMError("DeepSeek 返回里没有 message")
        return ChatResult(
            message=message,
            usage=Usage.from_api(data.get("usage")),
            finish_reason=choices[0].get("finish_reason"),
            latency_s=latency_s,
            attempts=attempts,
            request_bytes=request_bytes,
            response_id=data.get("id"),
            model=data.get("model"),
        )

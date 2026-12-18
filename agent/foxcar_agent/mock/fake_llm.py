"""A fake DeepSeek API (chat completions + ASR) served by aiohttp on localhost.

Responses come from a script (a list of assistant messages) or from a policy
callable. Every request body is captured for assertions.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
from collections import deque
from collections.abc import Callable
from typing import Any

from aiohttp import web

_ids = itertools.count(1)


def tool_call(name: str, args: dict[str, Any] | str, *, call_id: str | None = None) -> dict[str, Any]:
    """A ``tool_calls`` entry as the API returns it (arguments as a JSON string)."""
    arguments = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
    return {
        "id": call_id or f"call_{next(_ids):04d}",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def assistant(*calls: dict[str, Any], content: str = "", reasoning: str | None = "（思考）") -> dict[str, Any]:
    """An assistant message in thinking mode, optionally with tool calls."""
    msg: dict[str, Any] = {"role": "assistant", "content": content}
    if reasoning is not None:
        msg["reasoning_content"] = reasoning
    if calls:
        msg["tool_calls"] = list(calls)
    return msg


def estimate_usage(body: dict[str, Any], message: dict[str, Any]) -> dict[str, Any]:
    """Rough token counts so cost accounting has something to add up."""
    images = 0
    text_chars = 0
    for m in body.get("messages", []):
        content = m.get("content")
        if isinstance(content, list):
            for part in content:
                if part.get("type") == "image_url":
                    images += 1
                else:
                    text_chars += len(str(part.get("text", "")))
        else:
            text_chars += len(str(content or ""))
        text_chars += len(str(m.get("reasoning_content") or "")) + len(json.dumps(m.get("tool_calls") or []))
    text_chars += len(json.dumps(body.get("tools") or [], ensure_ascii=False))
    prompt = text_chars // 3 + images * 300
    reasoning = len(str(message.get("reasoning_content") or "")) // 2 + 40
    completion = reasoning + len(json.dumps(message.get("tool_calls") or [], ensure_ascii=False)) // 3
    hit = min(prompt, 1500 * max(0, len(body.get("messages", [])) - 2))
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "prompt_cache_hit_tokens": hit,
        "prompt_cache_miss_tokens": prompt - hit,
        "completion_tokens_details": {"reasoning_tokens": reasoning},
    }


Policy = Callable[[dict[str, Any]], dict[str, Any]]


class FakeDeepSeek:
    """Scripted stand-in for the DeepSeek HTTP API.

    ``script`` entries are assistant messages, or ``{"message": ..., "usage": ...}``
    to pin the usage numbers. When the script runs out, ``policy`` (if any)
    answers; otherwise the server returns HTTP 400 so a test fails loudly.
    """

    def __init__(
        self,
        script: list[dict[str, Any]] | None = None,
        *,
        policy: Policy | None = None,
        asr_text: str = "去找红色的杯子",
    ) -> None:
        self.script: deque[dict[str, Any]] = deque(script or [])
        self.policy = policy
        self.asr_text = asr_text
        self.requests: list[dict[str, Any]] = []
        self.responses: list[dict[str, Any]] = []  # full response bodies
        self.auth_headers: list[str | None] = []
        self.fail_statuses: deque[int] = deque()  # fail the next requests with these statuses
        self.hang_requests = 0  # hang the next N requests (until the client gives up)
        self.reject_tool_images = False  # answer 400 when a tool message carries content parts
        self.asr_uploads: list[dict[str, Any]] = []

    @property
    def assistant_messages(self) -> list[dict[str, Any]]:
        return [r["choices"][0]["message"] for r in self.responses]

    def _next(self, body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
        if self.script:
            entry = self.script.popleft()
            if "message" in entry and "role" not in entry:
                message = entry["message"]
                usage = entry.get("usage") or estimate_usage(body, message)
            else:
                message = entry
                usage = estimate_usage(body, message)
            return copy.deepcopy(message), usage
        if self.policy is not None:
            message = self.policy(body)
            return message, estimate_usage(body, message)
        return None

    async def chat_handler(self, request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization")
        self.auth_headers.append(auth)
        raw = await request.read()
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            return web.json_response({"error": {"message": "invalid JSON"}}, status=400)
        self.requests.append(body)
        if not auth or not auth.startswith("Bearer ") or len(auth) <= len("Bearer "):
            return web.json_response({"error": {"message": "missing API key"}}, status=401)
        if self.hang_requests > 0:
            self.hang_requests -= 1
            await asyncio.Event().wait()
        if self.reject_tool_images and any(
            m.get("role") == "tool" and isinstance(m.get("content"), list) for m in body.get("messages", [])
        ):
            return web.json_response({"error": {"message": "tool message content must be a string"}}, status=400)
        if self.fail_statuses:
            status = self.fail_statuses.popleft()
            return web.json_response({"error": {"message": f"injected {status}"}}, status=status)
        nxt = self._next(body)
        if nxt is None:
            return web.json_response({"error": {"message": "fake script exhausted"}}, status=400)
        message, usage = nxt
        response = {
            "id": f"fake-{len(self.responses) + 1}",
            "object": "chat.completion",
            "model": body.get("model"),
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if message.get("tool_calls") else "stop",
                }
            ],
            "usage": usage,
        }
        self.responses.append(copy.deepcopy(response))
        return web.json_response(response)

    async def asr_handler(self, request: web.Request) -> web.Response:
        if not request.headers.get("Authorization", "").startswith("Bearer "):
            return web.json_response({"error": {"message": "missing API key"}}, status=401)
        reader = await request.multipart()
        upload: dict[str, Any] = {}
        while True:
            part = await reader.next()
            if part is None:
                break
            data = await part.read()
            if part.name == "file":
                upload = {
                    "filename": part.filename,
                    "content_type": part.headers.get("Content-Type"),
                    "size": len(data),
                    "head": bytes(data[:4]),
                }
        self.asr_uploads.append(upload)
        if not upload:
            return web.json_response({"error": {"message": "missing file"}}, status=400)
        return web.json_response({"text": self.asr_text})

    def make_app(self) -> web.Application:
        app = web.Application(client_max_size=16 * 1024 * 1024)
        app.router.add_post("/chat/completions", self.chat_handler)
        app.router.add_post("/v1/chat/completions", self.chat_handler)
        app.router.add_post("/v1/tools/asr", self.asr_handler)
        return app

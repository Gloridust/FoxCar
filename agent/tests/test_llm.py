"""DeepSeekClient against the fake API on loopback; no request can reach the real one."""

import socket
import time

import pytest

from conftest import TEST_KEY, BlockedNetwork
from foxcar_agent.cost import CostTracker, cost_range
from foxcar_agent.config import Pricing
from foxcar_agent.llm import DeepSeekClient, LLMConfigError, LLMError, Usage
from foxcar_agent.mission import prune_images
from foxcar_agent.mock.fake_llm import assistant, tool_call


def test_network_guard_blocks_external_hosts() -> None:
    with pytest.raises(BlockedNetwork):
        socket.getaddrinfo("api.deepseek.com", 443)
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(BlockedNetwork):
            s.connect(("203.0.113.1", 443))  # TEST-NET-3, never routed anyway
    finally:
        s.close()


@pytest.mark.parametrize("key", [None, ""])
async def test_missing_key_refused_before_any_io(key) -> None:
    with pytest.raises(LLMConfigError):
        DeepSeekClient(key, "https://api.deepseek.com")


def test_mock_key_refused_for_non_loopback() -> None:
    with pytest.raises(LLMConfigError):
        DeepSeekClient("mock-anything", "https://api.deepseek.com")
    DeepSeekClient("mock-anything", "http://127.0.0.1:1")  # fine


def test_repr_hides_key() -> None:
    assert "secret" not in repr(DeepSeekClient("mock-secret", "http://127.0.0.1:1"))


async def test_request_shape_and_auth(harness) -> None:
    harness.llm.script.append(assistant(tool_call("stop", {"reason": "x"}), reasoning="想一想"))
    client = DeepSeekClient(TEST_KEY, harness.llm_url, "deepseek-flash", thinking="disabled", max_tokens=512)
    try:
        messages = [
            {"role": "system", "content": "sys"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "看"},
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA", "detail": "low"}},
                ],
            },
        ]
        res = await client.chat(messages, [{"type": "function", "function": {"name": "stop"}}])
    finally:
        await client.close()
    body = harness.llm.requests[0]
    assert body["model"] == "deepseek-flash" and body["stream"] is False
    assert body["messages"] == messages
    assert body["tools"][0]["function"]["name"] == "stop"
    assert body["thinking"] == {"type": "disabled"} and body["max_tokens"] == 512
    assert harness.llm.auth_headers[0] == f"Bearer {TEST_KEY}"
    assert res.message == harness.llm.assistant_messages[0]
    assert res.message["reasoning_content"] == "想一想"
    assert res.finish_reason == "tool_calls" and res.attempts == 1


async def test_defaults_do_not_send_optional_fields(harness) -> None:
    harness.llm.script.append(assistant(content="hi"))
    client = DeepSeekClient(TEST_KEY, harness.llm_url)
    try:
        await client.chat([{"role": "user", "content": "hi"}])
    finally:
        await client.close()
    body = harness.llm.requests[0]
    assert "thinking" not in body and "max_tokens" not in body and "tools" not in body
    assert body["model"] == "deepseek-flash"


async def test_retries_transient_errors(harness) -> None:
    harness.llm.fail_statuses.extend([500, 429])
    harness.llm.script.append(assistant(content="ok"))
    client = DeepSeekClient(TEST_KEY, harness.llm_url, backoff_s=0.01)
    try:
        res = await client.chat([{"role": "user", "content": "x"}])
    finally:
        await client.close()
    assert res.attempts == 3 and len(harness.llm.requests) == 3


@pytest.mark.parametrize("status", [400, 401, 402, 422])
async def test_client_errors_not_retried(harness, status: int) -> None:
    harness.llm.fail_statuses.append(status)
    client = DeepSeekClient(TEST_KEY, harness.llm_url, backoff_s=0.01)
    try:
        with pytest.raises(LLMError) as info:
            await client.chat([{"role": "user", "content": "x"}])
    finally:
        await client.close()
    assert info.value.status == status and len(harness.llm.requests) == 1
    assert f"injected {status}" in str(info.value)


async def test_gives_up_after_retries(harness) -> None:
    harness.llm.fail_statuses.extend([503, 503, 503, 503])
    client = DeepSeekClient(TEST_KEY, harness.llm_url, backoff_s=0.01, max_retries=2)
    try:
        with pytest.raises(LLMError):
            await client.chat([{"role": "user", "content": "x"}])
    finally:
        await client.close()
    assert len(harness.llm.requests) == 3


async def test_hanging_server_bounded_by_timeout(harness) -> None:
    harness.llm.hang_requests = 10
    client = DeepSeekClient(TEST_KEY, harness.llm_url, backoff_s=0.01)
    t0 = time.monotonic()
    try:
        with pytest.raises(LLMError):
            await client.chat([{"role": "user", "content": "x"}], timeout_s=0.5)
    finally:
        await client.close()
    assert time.monotonic() - t0 < 2.0


def test_usage_parsing_is_defensive() -> None:
    u = Usage.from_api(
        {
            "prompt_tokens": 1200,
            "completion_tokens": 300,
            "total_tokens": 1500,
            "prompt_cache_hit_tokens": 1000,
            "prompt_cache_miss_tokens": 200,
            "completion_tokens_details": {"reasoning_tokens": 250},
        }
    )
    assert (u.prompt_tokens, u.completion_tokens, u.cache_hit_tokens, u.cache_miss_tokens, u.reasoning_tokens) == (
        1200,
        300,
        1000,
        200,
        250,
    )
    assert Usage.from_api(None) == Usage()
    assert Usage.from_api({"prompt_tokens": "x", "completion_tokens": -5}).total_tokens == 0


def test_cost_accounting() -> None:
    pricing = Pricing()
    assert cost_range(1_000_000, 0, pricing) == pytest.approx((0.15, 0.30))
    assert cost_range(0, 1_000_000, pricing) == pytest.approx((0.60, 1.20))
    tracker = CostTracker(pricing)
    first = tracker.add(Usage(prompt_tokens=2000, completion_tokens=500, cache_hit_tokens=1500, reasoning_tokens=400))
    assert first == {"usd_low": pytest.approx(0.0006), "usd_high": pytest.approx(0.0012)}
    tracker.add(Usage(prompt_tokens=3000, completion_tokens=100))
    s = tracker.summary()
    assert (s["calls"], s["prompt_tokens"], s["completion_tokens"], s["cache_hit_tokens"], s["reasoning_tokens"]) == (
        2,
        5000,
        600,
        1500,
        400,
    )
    assert s["usd_low"] == pytest.approx((5000 * 0.15 + 600 * 0.60) / 1e6)
    assert s["usd_high"] == pytest.approx((5000 * 0.30 + 600 * 1.20) / 1e6)
    assert s["usd_high_off_peak"] == pytest.approx(s["usd_high"] / 2)
    assert "2 次调用" in tracker.describe()


def test_prune_images_keeps_newest_and_never_touches_assistant() -> None:
    def img(n: int) -> dict:
        return {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{n}", "detail": "low"}}

    a1 = assistant(tool_call("turn", {"angle_deg": 30}), reasoning="r1")
    a2 = assistant(tool_call("turn", {"angle_deg": 30}), reasoning="r2")
    messages = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": [{"type": "text", "text": "t0"}, img(0)]},
        a1,
        {"role": "tool", "tool_call_id": "x", "content": [{"type": "text", "text": "t1"}, img(1)]},
        a2,
        {"role": "tool", "tool_call_id": "y", "content": [{"type": "text", "text": "t2"}, img(2)]},
    ]
    snapshot = repr(messages)
    out = prune_images(messages, keep=2)
    assert repr(messages) == snapshot  # input untouched
    assert out[2] is a1 and out[4] is a2  # assistant messages passed through as-is
    assert isinstance(out[1]["content"], str) and "t0" in out[1]["content"] and "省略" in out[1]["content"]
    assert out[3] is messages[3] and out[5] is messages[5]
    assert prune_images(messages, keep=1)[3]["content"].startswith("t1")

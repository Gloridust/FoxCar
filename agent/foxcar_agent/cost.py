"""Token and cost accounting.

The brief gives price *ranges* for deepseek-flash without saying what selects
the low or the high end, so every cost is reported as ``[low, high]`` computed
on all prompt tokens (cache hits included). Off-peak is half price.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .config import Pricing
from .llm import Usage


def cost_range(prompt_tokens: int, completion_tokens: int, pricing: Pricing) -> tuple[float, float]:
    low = (prompt_tokens * pricing.input_low + completion_tokens * pricing.output_low) / 1e6
    high = (prompt_tokens * pricing.input_high + completion_tokens * pricing.output_high) / 1e6
    return low, high


@dataclass
class CostTracker:
    pricing: Pricing = field(default_factory=Pricing)
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    reasoning_tokens: int = 0

    def add(self, usage: Usage) -> dict[str, float]:
        """Add one call; returns that call's cost range."""
        self.calls += 1
        self.prompt_tokens += usage.prompt_tokens
        self.completion_tokens += usage.completion_tokens
        self.cache_hit_tokens += usage.cache_hit_tokens
        self.cache_miss_tokens += usage.cache_miss_tokens
        self.reasoning_tokens += usage.reasoning_tokens
        low, high = cost_range(usage.prompt_tokens, usage.completion_tokens, self.pricing)
        return {"usd_low": round(low, 6), "usd_high": round(high, 6)}

    @property
    def usd_low(self) -> float:
        return cost_range(self.prompt_tokens, self.completion_tokens, self.pricing)[0]

    @property
    def usd_high(self) -> float:
        return cost_range(self.prompt_tokens, self.completion_tokens, self.pricing)[1]

    def summary(self) -> dict[str, float | int]:
        f = self.pricing.off_peak_factor
        return {
            "calls": self.calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cache_hit_tokens": self.cache_hit_tokens,
            "cache_miss_tokens": self.cache_miss_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "usd_low": round(self.usd_low, 6),
            "usd_high": round(self.usd_high, 6),
            "usd_low_off_peak": round(self.usd_low * f, 6),
            "usd_high_off_peak": round(self.usd_high * f, 6),
        }

    def describe(self) -> str:
        return (
            f"{self.calls} 次调用；输入 {self.prompt_tokens:,} token（缓存命中 {self.cache_hit_tokens:,}），"
            f"输出 {self.completion_tokens:,} token（其中推理 {self.reasoning_tokens:,}）；"
            f"费用约 ${self.usd_low:.4f}–${self.usd_high:.4f}，非高峰时段减半"
        )

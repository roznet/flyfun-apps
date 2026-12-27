"""
LLM token usage and cost accounting for one agent run.

`LLMUsage` accumulates LangChain `usage_metadata` per model and prices it with
`MODEL_PRICING`. It is fed once per completed LLM call (on_chat_model_end), so
streamed and non-streamed calls are counted exactly once.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelPrice:
    """USD per million tokens."""

    input: float
    output: float
    cache_read: float
    cache_write: float  # 5-minute TTL write (what `cache_control: ephemeral` uses)


# Keyed by model-name prefix; the longest matching prefix wins, so dated IDs
# (e.g. "gpt-4o-mini-2024-07-18", "claude-haiku-4-5-20251001") resolve.
# Anthropic: cache read = 0.1x input, 5m cache write = 1.25x input.
MODEL_PRICING: Dict[str, ModelPrice] = {
    "claude-sonnet-5-5": ModelPrice(input=2.00, output=10.00, cache_read=0.10, cache_write=2.50),
    "claude-sonnet-5": ModelPrice(input=2.00, output=10.00, cache_read=0.20, cache_write=2.50),
    "claude-sonnet-4-6": ModelPrice(input=3.00, output=15.00, cache_read=0.30, cache_write=3.75),
    "claude-haiku-5-5": ModelPrice(input=0.10, output=0.50, cache_read=0.01, cache_write=0.125),
    "claude-haiku-4-5": ModelPrice(input=1.00, output=5.00, cache_read=0.10, cache_write=1.25),
    "claude-opus-5-5": ModelPrice(input=4.00, output=20.00, cache_read=0.20, cache_write=5.00),
    "gpt-4o-mini": ModelPrice(input=0.15, output=0.60, cache_read=0.075, cache_write=0.15),
    "gpt-4o": ModelPrice(input=2.50, output=10.00, cache_read=1.25, cache_write=2.50),
}


# Models missing from MODEL_PRICING (or responses without a model name) are
# priced at the most expensive known rate, never at $0: the spend cap must fail
# closed, not let unpriced calls through for free.
FALLBACK_PRICE = max(MODEL_PRICING.values(), key=lambda p: (p.output, p.input))


def price_for(model: Optional[str]) -> Optional[ModelPrice]:
    if not model:
        return None
    matches = [k for k in MODEL_PRICING if model.startswith(k)]
    return MODEL_PRICING[max(matches, key=len)] if matches else None


@dataclass
class ModelUsage:
    input_tokens: int = 0  # total input, including cache reads/writes
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    calls: int = 0

    def cost_usd(self, model: str) -> float:
        price = price_for(model) or FALLBACK_PRICE
        # Clamp so a reporting change can never make uncached input negative.
        cached = min(self.cache_read_tokens + self.cache_write_tokens, self.input_tokens)
        uncached = self.input_tokens - cached
        return (
            uncached * price.input
            + self.cache_read_tokens * price.cache_read
            + self.cache_write_tokens * price.cache_write
            + self.output_tokens * price.output
        ) / 1_000_000


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


@dataclass
class LLMUsage:
    """Token usage of one agent run, broken down by model."""

    by_model: Dict[str, ModelUsage] = field(default_factory=dict)

    def record_message(self, message: Any) -> None:
        """Record usage from a finished LLM output (AIMessage / AIMessageChunk / dict)."""
        usage = _get(message, "usage_metadata")
        if not usage:
            return
        metadata = _get(message, "response_metadata") or {}
        model = metadata.get("model_name") or metadata.get("model") or "unknown"
        details = _get(usage, "input_token_details") or {}
        self.record(
            model,
            input_tokens=_get(usage, "input_tokens", 0) or 0,
            output_tokens=_get(usage, "output_tokens", 0) or 0,
            cache_read_tokens=_get(details, "cache_read", 0) or 0,
            cache_write_tokens=_get(details, "cache_creation", 0) or 0,
        )

    def record(
        self,
        model: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> None:
        m = self.by_model.setdefault(model, ModelUsage())
        m.input_tokens += input_tokens
        m.output_tokens += output_tokens
        m.cache_read_tokens += cache_read_tokens
        m.cache_write_tokens += cache_write_tokens
        m.calls += 1

    @property
    def input_tokens(self) -> int:
        return sum(m.input_tokens for m in self.by_model.values())

    @property
    def output_tokens(self) -> int:
        return sum(m.output_tokens for m in self.by_model.values())

    @property
    def cost_usd(self) -> float:
        """Estimated cost; models missing from MODEL_PRICING are priced at FALLBACK_PRICE (and logged)."""
        for model in self.unpriced_models:
            logger.warning(f"No price for model '{model}'; costed at the fallback (most expensive) rate")
        return sum(m.cost_usd(model) for model, m in self.by_model.items())

    @property
    def unpriced_models(self) -> list:
        return [model for model in self.by_model if price_for(model) is None]

    @property
    def models(self) -> str:
        """Comma-joined model names, most output tokens first."""
        return ",".join(sorted(self.by_model, key=lambda k: -self.by_model[k].output_tokens))

    def to_dict(self) -> Dict[str, Any]:
        """Shape of the `tokens` field in the stream's `done` event."""
        return {
            "input": self.input_tokens,
            "output": self.output_tokens,
            "total": self.input_tokens + self.output_tokens,
            "cache_read": sum(m.cache_read_tokens for m in self.by_model.values()),
            "cache_write": sum(m.cache_write_tokens for m in self.by_model.values()),
            "cost_usd": round(self.cost_usd, 6),
            "by_model": {
                model: {
                    "calls": m.calls,
                    "input": m.input_tokens,
                    "output": m.output_tokens,
                    "cache_read": m.cache_read_tokens,
                    "cache_write": m.cache_write_tokens,
                    "cost_usd": round(m.cost_usd(model), 6),
                    "priced": price_for(model) is not None,
                }
                for model, m in self.by_model.items()
            },
        }

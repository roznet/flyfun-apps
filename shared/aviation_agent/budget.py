"""
Hard LLM spend cap, enforced at the LLM layer.

Every chat model built by `llm_factory` carries an `LLMBudgetCallback`, so the
cap covers every path that can reach an LLM - web chat, and the rules tools
the MCP server exposes (reformulation, question matching, comparison synthesis) -
in every process that shares the database.

- Before each call: refuse (`LLMBudgetExceeded`) if today's or this month's
  recorded spend is at or over the limit. Fails closed: if spend cannot be read,
  the call is refused.
- After each call: its cost is written to the shared `cost_ledger`
  (service `flyfun-maps`, action `llm:<role>`) immediately, so concurrent
  requests are counted as they go.
- Failed or aborted calls (error, client disconnect, cancelled stream) are
  recorded too, from the partial response LangChain passes to `on_llm_error`:
  reported input tokens, and output estimated from the text streamed so far
  (Anthropic only reports output tokens at the end of a stream). Output
  generated after the abort but never streamed is not seen; `max_tokens`
  bounds it.
- Models without a price are costed at the most expensive known rate
  (usage.FALLBACK_PRICE), so an unpriced model can't bypass the cap.

Overshoot past a limit is bounded by (calls in flight) x (max cost of one call),
which `max_tokens` and the chat concurrency limit keep small.

Enabled by default in production (ENVIRONMENT=production); elsewhere only when
LLM_DAILY_BUDGET_USD or LLM_MONTHLY_BUDGET_USD is set. The provider-side spend
limit on the API key remains the backstop.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from langchain_core.callbacks import BaseCallbackHandler

from .usage import LLMUsage

logger = logging.getLogger(__name__)

LEDGER_SERVICE = "flyfun-maps"
UNATTRIBUTED_USER = "unattributed"  # LLM calls outside a chat request (e.g. MCP tools)

DEFAULT_PROD_DAILY_USD = 1.0
DEFAULT_PROD_MONTHLY_USD = 10.0


class LLMBudgetExceeded(RuntimeError):
    """Raised before an LLM call when the spend cap is reached (or cannot be checked)."""


@dataclass(frozen=True)
class BudgetLimits:
    daily_usd: Optional[float]
    monthly_usd: Optional[float]

    @property
    def enabled(self) -> bool:
        return self.daily_usd is not None or self.monthly_usd is not None


def _env_float(name: str) -> Optional[float]:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else None


def get_limits() -> BudgetLimits:
    daily = _env_float("LLM_DAILY_BUDGET_USD")
    monthly = _env_float("LLM_MONTHLY_BUDGET_USD")
    if os.environ.get("ENVIRONMENT", "").lower() == "production":
        daily = DEFAULT_PROD_DAILY_USD if daily is None else daily
        monthly = DEFAULT_PROD_MONTHLY_USD if monthly is None else monthly
    return BudgetLimits(daily_usd=daily, monthly_usd=monthly)


# Who the cost of LLM calls in the current request is charged to.
_attribution: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar(
    "llm_cost_attribution", default=None
)


def set_cost_attribution(
    user_id: Optional[str], *, anon_id: Optional[str] = None, reference_id: Optional[str] = None
) -> contextvars.Token:
    """Charge LLM calls made in this context to `user_id` (or "anonymous"). Reset with the returned token."""
    return _attribution.set(
        {"user_id": user_id or "anonymous", "anon_id": None if user_id else anon_id, "reference_id": reference_id}
    )


def reset_cost_attribution(token: contextvars.Token) -> None:
    _attribution.reset(token)


def _session():
    from flyfun_common.db import SessionLocal
    from flyfun_common.db.engine import get_engine

    get_engine()  # binds SessionLocal (DATABASE_URL in production)
    return SessionLocal()


def spend_since(since: datetime) -> float:
    from sqlalchemy import func
    from flyfun_common.db.models import CostLedgerRow

    db = _session()
    try:
        total = (
            db.query(func.coalesce(func.sum(CostLedgerRow.cost), 0.0))
            .filter(CostLedgerRow.service == LEDGER_SERVICE, CostLedgerRow.created_at >= since)
            .scalar()
        )
        return float(total or 0.0)
    finally:
        db.close()


def check_budget(limits: Optional[BudgetLimits] = None) -> None:
    """Raise LLMBudgetExceeded if the daily or monthly cap is reached. No-op when disabled."""
    limits = limits or get_limits()
    if not limits.enabled:
        return
    now = datetime.now(timezone.utc)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = day_start.replace(day=1)
    try:
        if limits.daily_usd is not None:
            spent = spend_since(day_start)
            if spent >= limits.daily_usd:
                raise LLMBudgetExceeded(
                    f"Daily LLM budget reached (${spent:.2f} of ${limits.daily_usd:.2f}). Try again tomorrow."
                )
        if limits.monthly_usd is not None:
            spent = spend_since(month_start)
            if spent >= limits.monthly_usd:
                raise LLMBudgetExceeded(
                    f"Monthly LLM budget reached (${spent:.2f} of ${limits.monthly_usd:.2f})."
                )
    except LLMBudgetExceeded:
        logger.warning("LLM budget cap hit", exc_info=False)
        raise
    except Exception as exc:  # fail closed
        logger.error(f"LLM budget check failed, refusing call: {exc}")
        raise LLMBudgetExceeded("LLM budget check unavailable") from exc


def record_llm_cost(
    role: str, usage: LLMUsage, attribution: Optional[Dict[str, Any]] = None, *, aborted: bool = False
) -> None:
    """Write the cost of one LLM call to the shared cost ledger."""
    if not usage.by_model:
        return
    from flyfun_common.costs import record_cost

    attribution = attribution or _attribution.get() or {"user_id": UNATTRIBUTED_USER}
    d = usage.to_dict()
    metadata = {
        "role": role,
        "model": usage.models,
        "input_tokens": d["input"],
        "output_tokens": d["output"],
        "cache_read_tokens": d["cache_read"],
        "cache_write_tokens": d["cache_write"],
    }
    if attribution.get("anon_id"):
        metadata["anon_id"] = attribution["anon_id"]
    if aborted:
        metadata["aborted"] = True
    db = _session()
    try:
        record_cost(
            db,
            attribution["user_id"],
            service=LEDGER_SERVICE,
            action=f"llm:{role}"[:64],
            cost=d["cost_usd"],
            metadata=metadata,
            reference_id=attribution.get("reference_id"),
        )
        db.commit()
    except Exception:
        db.rollback()
        logger.exception(f"Failed to record LLM cost: {json.dumps(metadata)} cost={d['cost_usd']}")
    finally:
        db.close()


class LLMBudgetCallback(BaseCallbackHandler):
    """Checks the cap before, and records cost after, every call of the model it is attached to."""

    raise_error = True  # a refused budget check must abort the LLM call
    # Not inline: on async calls (the streaming agent) LangChain runs this sync
    # handler in an executor with the context copied, so the ledger queries stay
    # off the event loop and the cost attribution contextvar is still visible.
    run_inline = False

    def __init__(self, role: str, limits: Optional[BudgetLimits] = None):
        self.role = role
        self._limits = limits

    @property
    def limits(self) -> BudgetLimits:
        return self._limits or get_limits()

    def on_chat_model_start(self, serialized: Any, messages: Any, **kwargs: Any) -> None:
        check_budget(self.limits)

    def on_llm_start(self, serialized: Any, prompts: Any, **kwargs: Any) -> None:
        check_budget(self.limits)

    def on_llm_end(self, response: Any, **kwargs: Any) -> None:
        if not self.limits.enabled:
            return
        record_llm_cost(self.role, _usage_from_response(response))

    def on_llm_error(self, error: BaseException, **kwargs: Any) -> None:
        """Cost what a failed/aborted call already used (partial response from LangChain)."""
        if not self.limits.enabled:
            return
        usage = _usage_from_response(kwargs.get("response"), estimate_output=True)
        if not usage.by_model:
            return  # nothing was generated (e.g. refused before the request): nothing billed
        # The handler may run inside a task being cancelled (client disconnect),
        # where any await can be cut short: write from a thread, attribution captured now.
        threading.Thread(
            target=record_llm_cost,
            args=(self.role, usage, _attribution.get()),
            kwargs={"aborted": True},
            name="llm-cost-aborted",
            daemon=True,
        ).start()


def _usage_from_response(response: Any, *, estimate_output: bool = False) -> LLMUsage:
    usage = LLMUsage()
    for generations in getattr(response, "generations", None) or []:
        for gen in generations:
            message = getattr(gen, "message", None)
            if estimate_output and message is not None and getattr(message, "usage_metadata", None):
                message = _with_estimated_output(message)
            usage.record_message(message)
    return usage


def _with_estimated_output(message: Any) -> Any:
    """Partial streams carry input tokens but not (all) output tokens: estimate
    output from the streamed text (~3 chars/token, on the high side)."""
    text = getattr(message, "text", "") or ""
    estimated = -(-len(text) // 3)
    um = dict(message.usage_metadata)
    if estimated > (um.get("output_tokens") or 0):
        um["output_tokens"] = estimated
        return message.model_copy(update={"usage_metadata": um})
    return message

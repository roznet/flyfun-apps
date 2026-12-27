"""Chat usage: rate limits (reserved before the LLM runs) and usage logging.

Limits, all per UTC day, checked and reserved atomically before a chat starts
(concurrent requests cannot all slip past a count, as they could when usage was
only recorded after the stream):

- per signed-in user: DAILY_CHAT_LIMIT
- per anonymous cookie: ANON_DAILY_LIMIT (cookies are free to reset, hence...)
- all anonymous chats together: CHAT_ANON_GLOBAL_DAILY_LIMIT
- per client IP, signed in or not: CHAT_PER_IP_DAILY_LIMIT (in memory; resets on restart)
- all chats together: CHAT_GLOBAL_DAILY_LIMIT (caps throwaway-account farms)

LLM cost is not recorded here: every LLM call writes its own cost to the shared
cost ledger (shared.aviation_agent.budget), which also enforces the spend cap.
"""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from datetime import date, datetime, timezone

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from db.models import AnonChatUsageRow, ChatUsageRow

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


DAILY_CHAT_LIMIT = 20  # messages per day per signed-in user (free tier)
ANON_DAILY_LIMIT = 3   # anonymous trial queries per day per cookie
ANON_COOKIE_NAME = "flyfun_anon"
GLOBAL_DAILY_LIMIT = _env_int("CHAT_GLOBAL_DAILY_LIMIT", 60)
ANON_GLOBAL_DAILY_LIMIT = _env_int("CHAT_ANON_GLOBAL_DAILY_LIMIT", 20)
PER_IP_DAILY_LIMIT = _env_int("CHAT_PER_IP_DAILY_LIMIT", 20)


def _today_start() -> datetime:
    now = datetime.now(timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _count_today(db: Session, row_cls, *filters) -> int:
    return (
        db.query(func.count())
        .select_from(row_cls)
        .filter(row_cls.timestamp >= _today_start(), *filters)
        .scalar()
    ) or 0


def get_today_chat_count(db: Session, user_id: str) -> int:
    """Count chat messages sent today by user."""
    return _count_today(db, ChatUsageRow, ChatUsageRow.user_id == user_id)


def get_today_anon_count(db: Session, anon_id: str) -> int:
    """Count anonymous chat messages sent today."""
    return _count_today(db, AnonChatUsageRow, AnonChatUsageRow.anon_id == anon_id)


class _IpCounter:
    """Per-IP daily chat counter (in memory, single server process)."""

    def __init__(self) -> None:
        self.day: date | None = None
        self.counts: dict[str, int] = {}

    def get(self, ip: str) -> int:
        self._roll()
        return self.counts.get(ip, 0)

    def add(self, ip: str) -> None:
        self._roll()
        self.counts[ip] = self.counts.get(ip, 0) + 1

    def remove(self, ip: str) -> None:
        self._roll()
        if self.counts.get(ip, 0) > 0:
            self.counts[ip] -= 1

    def _roll(self) -> None:
        today = datetime.now(timezone.utc).date()
        if self.day != today:
            self.day, self.counts = today, {}


_reserve_lock = threading.Lock()
_ip_counter = _IpCounter()


@dataclass(frozen=True)
class ChatReservation:
    """What `reserve_chat` recorded, so `release_chat` can give it back."""

    user_row_id: int | None = None
    anon_row_id: int | None = None
    client_ip: str | None = None


def reserve_chat(
    db: Session,
    *,
    user_id: str | None,
    anon_id: str | None,
    client_ip: str | None,
    thread_id: str | None = None,
    persona_id: str | None = None,
) -> ChatReservation:
    """Check every chat limit and, if all pass, record the chat now.

    Raises HTTPException (429, or 403 "trial_exhausted" for anonymous users)
    when a limit is reached. The reservation is completed by
    `finalize_chat_usage` once the stream ends, or handed back with
    `release_chat` if the chat never runs (server busy, setup error).
    """
    with _reserve_lock:
        total_today = _count_today(db, ChatUsageRow) + _count_today(db, AnonChatUsageRow)
        if total_today >= GLOBAL_DAILY_LIMIT:
            logger.warning(f"Global daily chat limit reached ({GLOBAL_DAILY_LIMIT})")
            raise HTTPException(status_code=429, detail="The assistant has reached its daily limit. Try again tomorrow.")
        if client_ip and _ip_counter.get(client_ip) >= PER_IP_DAILY_LIMIT:
            logger.warning(f"Per-IP daily chat limit reached for {client_ip}")
            raise HTTPException(status_code=429, detail="Daily chat limit reached. Try again tomorrow.")

        user_row_id: int | None = None
        anon_row_id: int | None = None
        if user_id:
            if get_today_chat_count(db, user_id) >= DAILY_CHAT_LIMIT:
                raise HTTPException(
                    status_code=429,
                    detail=f"Daily chat limit reached ({DAILY_CHAT_LIMIT} messages/day). Try again tomorrow.",
                )
            row = ChatUsageRow(user_id=user_id, thread_id=thread_id, persona_id=persona_id)
            db.add(row)
            db.flush()
            user_row_id = row.id
        else:
            if not anon_id:
                raise HTTPException(status_code=403, detail="trial_exhausted")
            if (
                get_today_anon_count(db, anon_id) >= ANON_DAILY_LIMIT
                or _count_today(db, AnonChatUsageRow) >= ANON_GLOBAL_DAILY_LIMIT
            ):
                raise HTTPException(status_code=403, detail="trial_exhausted")
            anon_row = AnonChatUsageRow(anon_id=anon_id)
            db.add(anon_row)
            db.flush()
            anon_row_id = anon_row.id
        db.commit()
        if client_ip:
            _ip_counter.add(client_ip)
        return ChatReservation(user_row_id=user_row_id, anon_row_id=anon_row_id, client_ip=client_ip)


def release_chat(db: Session, reservation: ChatReservation) -> None:
    """Give back a reservation for a chat that never ran, so it doesn't count against any limit."""
    with _reserve_lock:
        if reservation.user_row_id is not None:
            db.query(ChatUsageRow).filter(ChatUsageRow.id == reservation.user_row_id).delete()
        if reservation.anon_row_id is not None:
            db.query(AnonChatUsageRow).filter(AnonChatUsageRow.id == reservation.anon_row_id).delete()
        db.commit()
        if reservation.client_ip:
            _ip_counter.remove(reservation.client_ip)


def finalize_chat_usage(
    db: Session,
    usage_row_id: int | None,
    *,
    user_id: str | None,
    anon_id: str | None,
    tokens: dict | None,
    thread_id: str | None = None,
) -> None:
    """Fill in tokens/cost of a reserved chat and log one summary line.

    `tokens` is the `tokens` dict of the agent stream's `done` event
    (shared.aviation_agent.usage.LLMUsage.to_dict).
    """
    tokens = tokens or {}
    by_model = tokens.get("by_model", {})
    models = ",".join(sorted(by_model, key=lambda m: -by_model[m].get("output", 0)))[:100] or None
    input_tokens = int(tokens.get("input", 0))
    output_tokens = int(tokens.get("output", 0))
    cost_usd = float(tokens.get("cost_usd", 0.0))

    if usage_row_id is not None:
        row = db.get(ChatUsageRow, usage_row_id)
        if row is not None:
            row.model = models
            row.input_tokens = input_tokens
            row.output_tokens = output_tokens
            row.cost_usd = cost_usd
            db.flush()

    logger.info(
        "Chat usage: %s models=%s in=%d out=%d cache_read=%s cache_write=%s cost_usd=%.5f thread=%s",
        f"user={user_id}" if user_id else f"anon={anon_id}",
        models, input_tokens, output_tokens,
        tokens.get("cache_read", 0), tokens.get("cache_write", 0), cost_usd, thread_id,
    )

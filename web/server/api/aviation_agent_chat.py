from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path
from typing import List, Optional

import anyio
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from fastapi import Request as FastAPIRequest
from flyfun_common.db import current_user_id, optional_user_id, SessionLocal

from shared.aviation_agent.adapters import (
    ChatRequest,
    build_agent,
    stream_aviation_agent,
)
from shared.aviation_agent.adapters.logging import (
    find_conversation_by_run_id,
    log_conversation_from_state,
    log_feedback,
)
from shared.aviation_agent.budget import (
    LLMBudgetExceeded,
    check_budget,
    reset_cost_attribution,
    set_cost_attribution,
)
from shared.aviation_agent.config import AviationAgentSettings, get_settings
from shared.tool_context import get_tool_context_settings

from api.client_ip import get_client_ip

router = APIRouter(tags=["aviation-agent"])
logger = logging.getLogger(__name__)

# Lazy-loaded LangSmith client for feedback
_langsmith_client = None


def langsmith_enabled() -> bool:
    """LangSmith is used only when tracing is explicitly switched on (and has a key)."""
    tracing = (os.getenv("LANGSMITH_TRACING") or os.getenv("LANGCHAIN_TRACING_V2") or "").lower() == "true"
    has_key = bool(os.getenv("LANGSMITH_API_KEY") or os.getenv("LANGCHAIN_API_KEY"))
    return tracing and has_key


def _get_langsmith_client():
    """Get or create LangSmith client (lazy initialization); None when LangSmith is off."""
    global _langsmith_client
    if not langsmith_enabled():
        return None
    if _langsmith_client is None:
        try:
            from langsmith import Client
            _langsmith_client = Client()
        except Exception as e:
            logger.warning(f"Failed to initialize LangSmith client: {e}")
            return None
    return _langsmith_client


def _generate_thread_id() -> str:
    """Generate a unique thread ID for a new conversation."""
    return f"thread_{uuid.uuid4().hex}"


class QuickAction(BaseModel):
    """Quick action button definition."""
    icon: str  # Emoji (≤2 chars) or FontAwesome icon name (without 'fa-')
    title: str
    prompt: str


class QuickActionsResponse(BaseModel):
    """Response containing quick actions."""
    actions: List[QuickAction]


class FeedbackRequest(BaseModel):
    """User feedback for a conversation."""
    run_id: str
    score: int  # 1 = thumbs up, 0 = thumbs down
    comment: Optional[str] = None


class FeedbackResponse(BaseModel):
    """Response after submitting feedback."""
    status: str
    feedback_id: Optional[str] = None


def feature_enabled(settings: Optional[AviationAgentSettings] = None) -> bool:
    settings = settings or get_settings()
    return bool(settings.enabled)


# Global cap on agent runs in flight (single server process). Bounds how far
# concurrent requests can overshoot the LLM budget, and stops one client from
# monopolising the server.
MAX_CONCURRENT_CHATS = int(os.getenv("CHAT_MAX_CONCURRENT", "3"))
_chat_slots = threading.BoundedSemaphore(MAX_CONCURRENT_CHATS)

# Only these token fields go back to the browser; cost and per-model detail stay server-side.
_CLIENT_TOKEN_FIELDS = ("input", "output", "total")


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post("/chat/stream")
async def aviation_agent_chat_stream(
    request: ChatRequest,
    http_request: FastAPIRequest,
    user_id: str | None = Depends(optional_user_id),
    settings: AviationAgentSettings = Depends(get_settings),
    session_id: Optional[str] = None,  # Extract from header if available
) -> StreamingResponse:
    """
    SSE streaming chat endpoint (the only chat endpoint: every agent run goes
    through these limits).

    Signed-in users get 20 queries/day, anonymous users 3 trial queries/day
    (``flyfun_anon`` cookie), with global, anonymous-total and per-IP daily caps
    on top (see api/chat_usage.py). Every LLM call is also checked against the
    LLM spend cap and costed in the shared ledger (shared/aviation_agent/budget.py).

    Returns:
        StreamingResponse with SSE events including thread_id in the 'done' event.
    """
    if not settings.enabled:
        raise HTTPException(status_code=404, detail="Aviation agent is disabled.")

    from api.chat_usage import ANON_COOKIE_NAME, finalize_chat_usage, release_chat, reserve_chat

    # DB work runs in the threadpool, never on the event loop (a slow query
    # must not stall every open SSE stream).
    def _with_db(fn, *args, **kwargs):
        db = SessionLocal()
        try:
            return fn(db, *args, **kwargs)
        finally:
            db.close()

    # 1. Spend cap: refuse cleanly before anything is reserved or run.
    try:
        await run_in_threadpool(check_budget)
    except LLMBudgetExceeded as exc:
        raise HTTPException(status_code=503, detail="The assistant is paused (usage cap reached). Try again later.") from exc

    # 2. Rate limits, checked and reserved atomically before the agent runs.
    anon_id = None if user_id else (http_request.cookies.get(ANON_COOKIE_NAME) or uuid.uuid4().hex)
    thread_id = request.thread_id or _generate_thread_id()
    reservation = await run_in_threadpool(
        _with_db,
        reserve_chat,
        user_id=user_id,
        anon_id=anon_id,
        client_ip=get_client_ip(http_request),
        thread_id=thread_id,
        persona_id=request.persona_id,
    )

    async def _release_reservation() -> None:
        """The chat never ran: hand its quota back."""
        try:
            with anyio.CancelScope(shield=True):
                await run_in_threadpool(_with_db, release_chat, reservation)
        except Exception as e:
            logger.error(f"Failed to release chat reservation: {e}")

    try:
        graph = build_agent(settings=settings)
        messages = request.to_langchain()
        start_time = time.time()

        # Get session_id from request or header
        if not session_id:
            session_id = getattr(request, 'session_id', None) or f"session_{int(time.time())}"

        # Setup conversation logging
        log_dir = Path(os.getenv("CONVERSATION_LOG_DIR", "logs/conversations"))

        async def event_generator():
            # 3. Concurrency: taken here (not before) so a stream that never
            # starts can never leak a slot.
            if not _chat_slots.acquire(blocking=False):
                logger.warning("Chat refused: %d chats already in flight", MAX_CONCURRENT_CHATS)
                await _release_reservation()
                yield _sse("error", {"message": "The assistant is busy. Please try again in a minute."})
                return
            attribution = set_cost_attribution(user_id, anon_id=anon_id, reference_id=thread_id)
            final_state = None
            run_id = None
            captured_tokens: dict = {}
            try:
                stream_timeout = 300  # 5 minute max for a single chat response
                stream_start = time.time()
                async for event in stream_aviation_agent(
                    messages,
                    graph,
                    session_id=session_id,
                    persona_id=request.persona_id,
                    thread_id=thread_id,
                ):
                    event_name = event.get("event")
                    event_data = event.get("data", {})

                    # Capture final state when graph completes
                    if event_name == "final_answer":
                        final_state = event_data.get("state")

                    # Capture run_id and token counts from done event
                    if event_name == "done":
                        run_id = event_data.get("run_id")
                        captured_tokens = event_data.get("tokens", {}) or {}
                        event_data = {
                            **event_data,
                            "tokens": {k: captured_tokens.get(k, 0) for k in _CLIENT_TOKEN_FIELDS},
                        }

                    yield _sse(event_name, event_data)

                    if time.time() - stream_start > stream_timeout:
                        yield _sse("error", {"detail": "Stream timeout exceeded"})
                        break
            finally:
                _chat_slots.release()
                try:
                    reset_cost_attribution(attribution)
                except ValueError:
                    pass  # generator finalised in another context; nothing to restore

                # After streaming completes, log conversation using captured state
                try:
                    end_time = time.time()

                    if final_state:
                        logger.info(f"Logging conversation for session {session_id}...")
                        log_conversation_from_state(
                            session_id=session_id,
                            state=final_state,
                            messages=messages,
                            start_time=start_time,
                            end_time=end_time,
                            log_dir=log_dir,
                            run_id=run_id,
                            usage=captured_tokens,
                        )
                        logger.info("Conversation logged successfully")
                    else:
                        logger.warning("Final state not captured during streaming, skipping conversation logging")
                except Exception as e:
                    logger.error(f"Error in conversation logging: {e}", exc_info=True)

                # Fill in tokens/cost on the reserved usage row
                def _finalize(db):
                    finalize_chat_usage(
                        db,
                        reservation.user_row_id,
                        user_id=user_id,
                        anon_id=anon_id,
                        tokens=captured_tokens,
                        thread_id=thread_id,
                    )
                    db.commit()

                # Shielded: on client disconnect this finally runs inside a
                # cancelled scope, where an unshielded await is cut short.
                try:
                    with anyio.CancelScope(shield=True):
                        await run_in_threadpool(_with_db, _finalize)
                except Exception as e:
                    logger.error(f"Failed to log chat usage: {e}")

        streaming_response = StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no"
            }
        )

        # Set anonymous tracking cookie if this is an anonymous request
        if anon_id:
            streaming_response.set_cookie(
                ANON_COOKIE_NAME,
                anon_id,
                max_age=90 * 24 * 3600,  # 90 days
                httponly=True,
                samesite="lax",
            )

        return streaming_response
    except Exception as exc:
        logger.exception("Aviation agent streaming failed")
        await _release_reservation()  # setup failed before the agent ran
        raise HTTPException(status_code=503, detail="The assistant is unavailable right now.") from exc


@router.get("/quick-actions", response_model=QuickActionsResponse)
def get_quick_actions(
    settings: AviationAgentSettings = Depends(get_settings),
) -> QuickActionsResponse:
    """
    Get quick action buttons for the chatbot UI.
    
    Returns a list of predefined actions that users can click to quickly
    send common queries to the aviation agent.
    """
    if not settings.enabled:
        raise HTTPException(status_code=404, detail="Aviation agent is disabled.")
    
    actions = [
        QuickAction(
            icon="✈️",
            title="Airports near route",
            prompt="Find airports between EGTF and LFMD"
        ),
        QuickAction(
            icon="plane",
            title="Border crossing airports",
            prompt="Show me border crossing airports in France"
        ),
        QuickAction(
            icon="map-marker-alt",
            title="Airports near location",
            prompt="Find airports near Paris"
        ),
        QuickAction(
            icon="fuel-pump",
            title="Airports with AVGAS",
            prompt="Find airports with AVGAS in Germany"
        ),
        QuickAction(
            icon="route",
            title="IFR procedures",
            prompt="Show airports with IFR near EGTF"
        ),
    ]
    if get_tool_context_settings().rules_enabled:
        actions.append(QuickAction(
            icon="book",
            title="Country rules",
            prompt="What are the rules for flying IFR to an uncontrolled airport in France?"
        ))

    return QuickActionsResponse(actions=actions)


@router.post("/feedback", response_model=FeedbackResponse)
async def submit_feedback(
    request: FeedbackRequest,
    user_id: str = Depends(current_user_id),
    settings: AviationAgentSettings = Depends(get_settings),
) -> FeedbackResponse:
    """
    Submit user feedback (thumbs up/down) for a conversation.

    This feedback is sent to LangSmith for quality monitoring and analysis,
    and also saved locally to conversation logs.

    Args:
        request: FeedbackRequest with run_id, score (1=good, 0=bad), and optional comment

    Returns:
        FeedbackResponse with status and feedback_id
    """
    if not settings.enabled:
        raise HTTPException(status_code=404, detail="Aviation agent is disabled.")

    # Send feedback to LangSmith
    client = _get_langsmith_client()
    feedback_id = None
    if client is None:
        logger.debug("LangSmith off: feedback saved locally only")
    else:
        try:
            feedback = client.create_feedback(
                run_id=request.run_id,
                key="user-rating",
                score=request.score,
                comment=request.comment,
            )
            feedback_id = str(feedback.id)
            logger.info(f"Feedback submitted to LangSmith for run {request.run_id}: score={request.score}")
        except Exception as e:
            logger.error(f"Failed to submit feedback to LangSmith: {e}")
            # Continue to save locally even if LangSmith fails

    # Also save feedback locally to conversation logs
    try:
        log_dir = Path(os.getenv("CONVERSATION_LOG_DIR", "logs/conversations"))
        conversation_entry = find_conversation_by_run_id(request.run_id, log_dir)
        log_feedback(
            run_id=request.run_id,
            score=request.score,
            comment=request.comment,
            conversation_entry=conversation_entry,
            log_dir=log_dir,
        )
    except Exception as e:
        logger.error(f"Failed to save feedback locally: {e}", exc_info=True)
        # Don't fail the request if local logging fails

    return FeedbackResponse(
        status="ok" if feedback_id else "skipped",
        feedback_id=feedback_id,
    )


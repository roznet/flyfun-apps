"""Friendly user-facing messages for LLM provider errors."""
from __future__ import annotations

import asyncio
import logging

import pytest
from langchain_core.runnables import RunnableLambda

from shared.aviation_agent.adapters.langgraph_runner import build_agent, run_aviation_agent
from shared.aviation_agent.adapters.streaming import stream_aviation_agent
from shared.aviation_agent.errors import (
    QUOTA_MESSAGE,
    RATE_LIMIT_MESSAGE,
    UNAVAILABLE_MESSAGE,
    classify_provider_error,
    user_facing_error,
)

# Exact text users saw on the web chatbot
OPENAI_NO_CREDITS = (
    "Error code: 429 - {'error': {'message': 'You have no credits remaining. Add credits to "
    "continue using the API at https://platform.openai.com/settings/organization/billing/.', "
    "'type': 'insufficient_quota', 'param': None, 'code': 'credit_balance_exhausted'}}"
)


@pytest.mark.parametrize("error, kind", [
    (OPENAI_NO_CREDITS, "quota"),
    ("Error code: 429 - {'error': {'type': 'insufficient_quota', 'message': 'You exceeded your current quota'}}", "quota"),
    ("Your credit balance is too low to access the Anthropic API.", "quota"),
    ("429 RESOURCE_EXHAUSTED. Quota exceeded for metric generate_content", "quota"),
    ("Error code: 429 - {'error': {'type': 'rate_limit_error', 'message': 'Rate limit reached'}}", "rate_limit"),
    ("Error code: 529 - {'type': 'error', 'error': {'type': 'overloaded_error'}}", "unavailable"),
    ("Error code: 401 - {'error': {'code': 'invalid_api_key'}}", "auth"),
    ("No tools selected in plan", None),
    ("Unknown filter 'foo'", None),
    (None, None),
])
def test_classify_provider_error(error, kind):
    assert classify_provider_error(error) == kind


def test_exception_type_name_is_used():
    class APIConnectionError(Exception):
        pass

    assert classify_provider_error(APIConnectionError("boom")) == "unavailable"


def test_user_facing_error_messages():
    assert user_facing_error(OPENAI_NO_CREDITS, default="x") == QUOTA_MESSAGE
    assert user_facing_error("Rate limit reached", default="x") == RATE_LIMIT_MESSAGE
    assert user_facing_error("overloaded_error", default="x") == UNAVAILABLE_MESSAGE
    assert user_facing_error("something else", default="x") == "x"


def test_quota_message_does_not_leak_provider_details():
    message = user_facing_error(OPENAI_NO_CREDITS, default="x")
    assert "openai" not in message.lower()
    assert "http" not in message.lower()


def test_agent_shows_friendly_message_when_planner_hits_quota(
    agent_settings, sample_messages, formatter_llm_stub,
):
    def _raise(_):
        raise RuntimeError(OPENAI_NO_CREDITS)

    state = run_aviation_agent(
        sample_messages,
        settings=agent_settings,
        planner_llm=RunnableLambda(_raise),
        formatter_llm=formatter_llm_stub,
    )

    assert state.get("final_answer") == QUOTA_MESSAGE
    # The raw error is kept in state for logging
    assert "insufficient_quota" in str(state.get("error"))


INVALID_KEY = "Error code: 401 - {'error': {'code': 'invalid_api_key'}}"


@pytest.mark.parametrize("raw_error, message, log_line", [
    (OPENAI_NO_CREDITS, QUOTA_MESSAGE, "LLM provider quota exhausted"),
    (INVALID_KEY, UNAVAILABLE_MESSAGE, "LLM provider rejected the API key"),
])
def test_streaming_logs_provider_error_once(
    agent_settings, sample_messages, formatter_llm_stub, caplog, raw_error, message, log_line,
):
    """Alerts count these lines, so one failed request must log exactly one."""
    def _raise(_):
        raise RuntimeError(raw_error)

    graph = build_agent(
        settings=agent_settings,
        planner_llm=RunnableLambda(_raise),
        formatter_llm=formatter_llm_stub,
    )

    async def _collect():
        return [event async for event in stream_aviation_agent(sample_messages, graph)]

    with caplog.at_level(logging.ERROR):
        events = asyncio.run(_collect())

    errors = [e["data"]["message"] for e in events if e["event"] == "error"]
    assert errors == [message]
    assert [r.getMessage() for r in caplog.records].count(f"{log_line}: {raw_error}") == 1

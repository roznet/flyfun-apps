"""LLM spend cap (shared/aviation_agent/budget.py) against a real (SQLite) cost ledger."""

import asyncio
import json

import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage

from flyfun_common.costs import record_cost
from flyfun_common.db import SessionLocal
from flyfun_common.db.engine import get_engine, reset_engine
from flyfun_common.db.models import Base, CostLedgerRow

from shared.aviation_agent import budget
from shared.aviation_agent.budget import (
    BudgetLimits,
    LLMBudgetCallback,
    LLMBudgetExceeded,
    check_budget,
    get_limits,
    reset_cost_attribution,
    set_cost_attribution,
)


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    for var in ("LLM_DAILY_BUDGET_USD", "LLM_MONTHLY_BUDGET_USD", "ENVIRONMENT"):
        monkeypatch.delenv(var, raising=False)
    reset_engine()
    engine = get_engine(f"sqlite:///{tmp_path}/ledger.db")
    Base.metadata.create_all(engine)
    yield SessionLocal
    reset_engine()


def _spend(session_factory, amount, service="flyfun-maps"):
    db = session_factory()
    record_cost(db, "u1", service=service, action="llm:planner", cost=amount)
    db.commit()
    db.close()


def _llm(limits):
    reply = AIMessage(
        content="ok",
        response_metadata={"model_name": "claude-sonnet-5-5"},
        usage_metadata={"input_tokens": 10_000, "output_tokens": 1_000, "total_tokens": 11_000},
    )
    return FakeMessagesListChatModel(responses=[reply], callbacks=[LLMBudgetCallback("planner", limits)])


class TestLimits:
    def test_off_outside_production(self, monkeypatch):
        monkeypatch.delenv("ENVIRONMENT", raising=False)
        monkeypatch.delenv("LLM_DAILY_BUDGET_USD", raising=False)
        monkeypatch.delenv("LLM_MONTHLY_BUDGET_USD", raising=False)
        assert not get_limits().enabled

    def test_production_defaults_and_overrides(self, monkeypatch):
        monkeypatch.setenv("ENVIRONMENT", "production")
        monkeypatch.delenv("LLM_MONTHLY_BUDGET_USD", raising=False)
        monkeypatch.setenv("LLM_DAILY_BUDGET_USD", "0.5")
        limits = get_limits()
        assert limits.daily_usd == 0.5
        assert limits.monthly_usd == budget.DEFAULT_PROD_MONTHLY_USD


class TestCheckBudget:
    def test_under_cap_passes(self, ledger):
        _spend(ledger, 0.40)
        check_budget(BudgetLimits(daily_usd=1.0, monthly_usd=10.0))

    def test_daily_cap(self, ledger):
        _spend(ledger, 1.00)
        with pytest.raises(LLMBudgetExceeded, match="Daily"):
            check_budget(BudgetLimits(daily_usd=1.0, monthly_usd=10.0))

    def test_other_services_do_not_count(self, ledger):
        _spend(ledger, 50.0, service="flyfun-weather")
        check_budget(BudgetLimits(daily_usd=1.0, monthly_usd=10.0))

    def test_fails_closed_when_ledger_unreadable(self, ledger, monkeypatch):
        def boom(_since):
            raise RuntimeError("db down")

        monkeypatch.setattr(budget, "spend_since", boom)
        with pytest.raises(LLMBudgetExceeded, match="unavailable"):
            check_budget(BudgetLimits(daily_usd=1.0, monthly_usd=None))


class TestCallback:
    def test_records_each_call_with_attribution(self, ledger):
        llm = _llm(BudgetLimits(daily_usd=1.0, monthly_usd=10.0))
        token = set_cost_attribution(None, anon_id="anon-1", reference_id="thread-1")
        try:
            llm.invoke([HumanMessage(content="hi")])
        finally:
            reset_cost_attribution(token)

        db = ledger()
        row = db.query(CostLedgerRow).one()
        assert (row.user_id, row.service, row.action, row.reference_id) == (
            "anonymous", "flyfun-maps", "llm:planner", "thread-1",
        )
        assert row.cost == pytest.approx((10_000 * 2.0 + 1_000 * 10.0) / 1e6)
        meta = json.loads(row.metadata_json)
        assert meta["anon_id"] == "anon-1" and meta["model"] == "claude-sonnet-5-5"
        db.close()

    def test_unattributed_calls_still_recorded(self, ledger):
        _llm(BudgetLimits(daily_usd=1.0, monthly_usd=None)).invoke([HumanMessage(content="hi")])
        db = ledger()
        assert db.query(CostLedgerRow).one().user_id == budget.UNATTRIBUTED_USER
        db.close()

    def test_refuses_call_when_capped(self, ledger):
        _spend(ledger, 1.0)
        with pytest.raises(LLMBudgetExceeded):
            _llm(BudgetLimits(daily_usd=1.0, monthly_usd=None)).invoke([HumanMessage(content="hi")])
        db = ledger()
        assert db.query(CostLedgerRow).count() == 1  # nothing new recorded
        db.close()

    def test_disabled_does_nothing(self, ledger):
        _llm(BudgetLimits(daily_usd=None, monthly_usd=None)).invoke([HumanMessage(content="hi")])
        db = ledger()
        assert db.query(CostLedgerRow).count() == 0
        db.close()


def test_factory_attaches_budget_callback(monkeypatch):
    from shared.aviation_agent.llm_factory import create_llm

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    llm = create_llm(provider="anthropic", model="claude-sonnet-5-5", role="formatter", max_tokens=2048)
    assert any(isinstance(cb, LLMBudgetCallback) and cb.role == "formatter" for cb in llm.callbacks)
    assert llm.max_tokens == 2048


class TestAsyncPaths:
    """The agent streams with astream_events, so the cap must hold on async calls too."""

    def test_ainvoke_refused_when_capped(self, ledger):
        _spend(ledger, 1.0)
        llm = _llm(BudgetLimits(daily_usd=1.0, monthly_usd=None))
        with pytest.raises(LLMBudgetExceeded):
            asyncio.run(llm.ainvoke([HumanMessage(content="hi")]))

    def test_astream_records_cost(self, ledger):
        llm = _llm(BudgetLimits(daily_usd=1.0, monthly_usd=None))

        async def run():
            token = set_cost_attribution("u42", reference_id="t9")
            try:
                async for _ in llm.astream([HumanMessage(content="hi")]):
                    pass
            finally:
                reset_cost_attribution(token)

        asyncio.run(run())
        db = ledger()
        row = db.query(CostLedgerRow).one()
        assert row.user_id == "u42" and row.cost > 0
        db.close()


def test_budget_check_runs_off_the_event_loop(ledger, monkeypatch):
    """On async calls the ledger query must not block the event loop thread."""
    import threading

    seen = {}
    real = budget.spend_since

    def spy(since):
        seen["thread"] = threading.current_thread()
        return real(since)

    monkeypatch.setattr(budget, "spend_since", spy)
    llm = _llm(BudgetLimits(daily_usd=1.0, monthly_usd=None))

    async def run():
        seen["loop_thread"] = threading.current_thread()
        await llm.ainvoke([HumanMessage(content="hi")])

    asyncio.run(run())
    assert seen["thread"] is not seen["loop_thread"]


def test_build_agent_builds_planner_and_formatter_from_config(monkeypatch):
    """max_tokens/thinking/effort must reach the main LLMs, not only the side ones."""
    from shared.aviation_agent.adapters import langgraph_runner
    from shared.aviation_agent.config import AviationAgentSettings

    built = {}

    class Stop(Exception):
        pass

    def fake(llm_config, *, role, **kwargs):
        built[role] = llm_config
        if role == "formatter":
            raise Stop
        return object()

    monkeypatch.setattr(langgraph_runner, "create_llm_from_config", fake)
    settings = AviationAgentSettings(enabled=True, AVIATION_AGENT_CONFIG="anthropic")
    with pytest.raises(Stop):
        langgraph_runner.build_agent(settings=settings)
    assert built["planner"].max_tokens == 1024
    assert built["formatter"].max_tokens == 2048
    assert built["formatter"].thinking == {"type": "between_tools"}


def _wait_for_cost_threads():
    import threading

    for t in threading.enumerate():
        if t.name == "llm-cost-aborted":
            t.join(timeout=5)


class TestAbortedCalls:
    """A scanner aborting streams early must not get its tokens for free."""

    def test_on_llm_error_records_partial_usage_with_estimated_output(self, ledger):
        from langchain_core.outputs import ChatGeneration, LLMResult

        partial = AIMessage(
            content="x" * 300,  # streamed before the abort: ~100 output tokens
            response_metadata={"model_name": "claude-sonnet-5-5"},
            usage_metadata={"input_tokens": 1_000, "output_tokens": 1, "total_tokens": 1_001},
        )
        cb = LLMBudgetCallback("formatter", BudgetLimits(daily_usd=1.0, monthly_usd=None))
        cb.on_llm_error(RuntimeError("client gone"), response=LLMResult(generations=[[ChatGeneration(message=partial)]]))
        _wait_for_cost_threads()

        db = ledger()
        row = db.query(CostLedgerRow).one()
        assert row.cost == pytest.approx((1_000 * 2.0 + 100 * 10.0) / 1e6)
        assert json.loads(row.metadata_json)["aborted"] is True
        db.close()

    def test_error_before_any_output_records_nothing(self, ledger):
        from langchain_core.outputs import LLMResult

        cb = LLMBudgetCallback("planner", BudgetLimits(daily_usd=1.0, monthly_usd=None))
        cb.on_llm_error(RuntimeError("400"), response=LLMResult(generations=[]))
        _wait_for_cost_threads()
        db = ledger()
        assert db.query(CostLedgerRow).count() == 0
        db.close()

    def test_cancelled_stream_is_costed(self, ledger):
        """Real cancellation (client disconnect) of a streaming call mid-generation."""
        from langchain_core.language_models import BaseChatModel
        from langchain_core.messages import AIMessageChunk
        from langchain_core.outputs import ChatGenerationChunk

        class HangingStream(BaseChatModel):
            @property
            def _llm_type(self):
                return "hanging"

            def _generate(self, *a, **k):
                raise NotImplementedError

            async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
                yield ChatGenerationChunk(message=AIMessageChunk(
                    content="y" * 90,
                    response_metadata={"model_name": "claude-sonnet-5-5"},
                    usage_metadata={"input_tokens": 2_000, "output_tokens": 1, "total_tokens": 2_001},
                ))
                await asyncio.sleep(3600)  # the model keeps going; the client leaves

        llm = HangingStream(callbacks=[LLMBudgetCallback("formatter", BudgetLimits(daily_usd=1.0, monthly_usd=None))])

        async def run():
            token = set_cost_attribution("u7", reference_id="t-cancel")
            try:
                async def consume():
                    async for _ in llm.astream([HumanMessage(content="hi")]):
                        pass

                task = asyncio.create_task(consume())
                await asyncio.sleep(0.05)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                reset_cost_attribution(token)

        asyncio.run(run())
        _wait_for_cost_threads()
        db = ledger()
        row = db.query(CostLedgerRow).one()
        assert (row.user_id, row.reference_id) == ("u7", "t-cancel")
        assert row.cost == pytest.approx((2_000 * 2.0 + 30 * 10.0) / 1e6)
        db.close()

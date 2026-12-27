"""LLM usage/cost accounting and the provider factory (no network calls)."""

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from shared.aviation_agent.behavior_config import AgentBehaviorConfig
from shared.aviation_agent.config import get_behavior_config
from shared.aviation_agent.llm_factory import create_llm, create_llm_from_config, with_tool_structured_output
from shared.aviation_agent.planning import AviationPlan
from shared.aviation_agent.usage import LLMUsage, price_for


def _ai(model, inp, out, cache_read=0, cache_write=0):
    return AIMessage(
        content="x",
        response_metadata={"model_name": model},
        usage_metadata={
            "input_tokens": inp,
            "output_tokens": out,
            "total_tokens": inp + out,
            "input_token_details": {"cache_read": cache_read, "cache_creation": cache_write},
        },
    )


class TestPricing:
    def test_longest_prefix_wins(self):
        assert price_for("claude-sonnet-5-5").input == 2.0
        assert price_for("claude-sonnet-5").cache_read == 0.20  # not the 5-5 entry
        assert price_for("gpt-4o-mini-2024-07-18").input == 0.15  # not gpt-4o
        assert price_for("claude-haiku-4-5-20251001").input == 1.0
        assert price_for("some-unknown-model") is None

    def test_cache_tokens_are_subsets_of_input(self):
        usage = LLMUsage()
        # 10k input of which 8k cache read + 1k cache write; 500 output
        usage.record_message(_ai("claude-sonnet-5-5", 10_000, 500, cache_read=8_000, cache_write=1_000))
        expected = (1_000 * 2.0 + 8_000 * 0.10 + 1_000 * 2.50 + 500 * 10.0) / 1e6
        assert usage.cost_usd == pytest.approx(expected)

    def test_per_model_breakdown_and_totals(self):
        usage = LLMUsage()
        usage.record_message(_ai("claude-sonnet-5-5", 3_000, 100))
        usage.record_message(_ai("claude-sonnet-5-5", 2_000, 400))
        usage.record_message(_ai("claude-haiku-5-5", 1_000, 50))
        d = usage.to_dict()
        assert d["input"] == 6_000 and d["output"] == 550 and d["total"] == 6_550
        assert d["by_model"]["claude-sonnet-5-5"]["calls"] == 2
        assert usage.models == "claude-sonnet-5-5,claude-haiku-5-5"
        assert d["cost_usd"] == pytest.approx((5_000 * 2 + 500 * 10 + 1_000 * 0.1 + 50 * 0.5) / 1e6)

    def test_unknown_model_fails_closed_at_fallback_rate(self):
        """A cap must not let an unpriced model (or a missing model name) through for free."""
        from shared.aviation_agent.usage import FALLBACK_PRICE, MODEL_PRICING

        assert FALLBACK_PRICE.output == max(p.output for p in MODEL_PRICING.values())
        usage = LLMUsage()
        usage.record_message(_ai("mystery-model", 1_000, 100))
        usage.record_message(AIMessage(content="x", usage_metadata={"input_tokens": 10, "output_tokens": 1, "total_tokens": 11}))
        assert usage.unpriced_models == ["mystery-model", "unknown"]
        expected = (1_010 * FALLBACK_PRICE.input + 101 * FALLBACK_PRICE.output) / 1e6
        assert usage.cost_usd == pytest.approx(expected)
        assert usage.to_dict()["by_model"]["mystery-model"]["priced"] is False

    def test_messages_without_usage_are_ignored(self):
        usage = LLMUsage()
        usage.record_message(AIMessage(content="x"))
        usage.record_message(None)
        assert usage.by_model == {}


@pytest.fixture
def anthropic_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")


class TestAnthropicFactory:
    def _payload(self, runnable_or_llm, llm):
        kwargs = getattr(runnable_or_llm, "kwargs", {})
        return llm._get_request_payload([HumanMessage(content="hi")], **kwargs)

    def test_temperature_dropped_thinking_and_effort_passed(self, anthropic_key):
        llm = create_llm(
            provider="anthropic", model="claude-sonnet-5-5", role="planner",
            temperature=0.0, thinking={"type": "between_tools"}, effort="low",
        )
        payload = self._payload(llm, llm)
        assert "temperature" not in payload
        assert payload["thinking"] == {"type": "between_tools"}
        assert payload["output_config"]["effort"] == "low"

    def test_structured_output_does_not_force_tool_choice(self, anthropic_key):
        llm = create_llm(provider="anthropic", model="claude-sonnet-5-5", role="planner")
        structured = with_tool_structured_output(llm, AviationPlan)
        binding = structured.first  # bind_tools(...) | parser | check
        payload = self._payload(binding, llm)
        assert [t["name"] for t in payload["tools"]] == ["AviationPlan"]
        assert payload["tool_choice"] == {"type": "auto"}

    def test_structured_output_parses_tool_call(self, anthropic_key):
        llm = create_llm(provider="anthropic", model="claude-sonnet-5-5", role="planner")
        structured = with_tool_structured_output(llm, AviationPlan)
        parse = structured.last
        msg = AIMessage(content="", tool_calls=[{
            "name": "AviationPlan", "id": "t1",
            "args": {"selected_tool": "search_airports", "arguments": {"query": "EGLL"}, "answer_style": "brief"},
        }])
        plan = parse.invoke(msg)
        assert plan.selected_tool == "search_airports"
        with pytest.raises(ValueError, match="did not call the AviationPlan tool"):
            parse.invoke(AIMessage(content="I think you want search_airports"))

    @pytest.mark.parametrize("text", [
        # seen in production: Sonnet 5.5 wrote the plan as text instead of a tool call
        '{"selected_tool": "find_airports_near_location", "arguments": {"location_query": "Lyon", '
        '"filters": {"point_of_entry": true}}, "answer_style": "narrative_markdown"}',
        'Here is the plan:\n```json\n{"selected_tool": "find_airports_near_location", '
        '"arguments": {"location_query": "Lyon"}, "answer_style": "brief"}\n```',
    ])
    def test_structured_output_accepts_plan_written_as_json_text(self, anthropic_key, text):
        llm = create_llm(provider="anthropic", model="claude-sonnet-5-5", role="planner")
        plan = with_tool_structured_output(llm, AviationPlan).last.invoke(AIMessage(content=text))
        assert plan.selected_tool == "find_airports_near_location"
        assert plan.arguments["location_query"] == "Lyon"

    def test_structured_output_rejects_json_that_is_not_a_plan(self, anthropic_key):
        llm = create_llm(provider="anthropic", model="claude-sonnet-5-5", role="planner")
        with pytest.raises(ValueError, match="did not call"):
            with_tool_structured_output(llm, AviationPlan).last.invoke(AIMessage(content='{"answer": "EGTF is Fairoaks"}'))

    def test_openai_keeps_forced_tool_choice(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        llm = create_llm(provider="openai", model="gpt-4o-mini", role="planner")
        structured = with_tool_structured_output(llm, AviationPlan)
        assert structured.first.kwargs["tool_choice"]["function"]["name"] == "AviationPlan"

    def test_missing_key_is_actionable(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
            create_llm(provider="anthropic", model="claude-sonnet-5-5", role="planner")


def test_anthropic_config_builds_all_roles(anthropic_key):
    cfg = get_behavior_config("anthropic")
    assert isinstance(cfg, AgentBehaviorConfig) and cfg.name == "anthropic"
    for role in ("planner", "formatter", "router"):
        llm_cfg = getattr(cfg.llms, role)
        assert price_for(llm_cfg.model) is not None, f"{role} model has no price"
        llm = create_llm_from_config(llm_cfg, role=role)
        assert llm.model == llm_cfg.model
        assert "temperature" not in llm._get_request_payload([HumanMessage(content="hi")])

"""RULES_ENABLED: what the chatbot offers with the country rules feature off and on (no LLM calls)."""
from types import SimpleNamespace

import pytest

from shared.airport_tools import RULES_TOOL_NAMES, get_shared_tool_specs
from shared.aviation_agent.config import DEFAULT_AGENT_CONFIG, get_behavior_config
from shared.aviation_agent.next_query_predictor import NextQueryPredictor, QueryContext
from shared.aviation_agent.planning import _example_tool, select_rules_sections
from shared.aviation_agent.tools import AviationToolClient
from shared.tool_context import ToolContextSettings


def _tools(rules_manager):
    return set(AviationToolClient(SimpleNamespace(rules_manager=rules_manager)).tools)


def test_rules_are_off_by_default(monkeypatch):
    monkeypatch.delenv("RULES_ENABLED", raising=False)
    assert ToolContextSettings(_env_file=None).rules_enabled is False


def test_rules_tools_need_the_rules_manager():
    assert RULES_TOOL_NAMES <= set(get_shared_tool_specs())
    assert _tools(None) == set(get_shared_tool_specs()) - RULES_TOOL_NAMES
    assert _tools(object()) == set(get_shared_tool_specs())


def test_planner_prompt_only_names_available_tools():
    prompt = get_behavior_config(DEFAULT_AGENT_CONFIG).load_prompt("planner")
    off = select_rules_sections(prompt, rules_enabled=False)
    on = select_rules_sections(prompt, rules_enabled=True)

    assert not any(name in off for name in RULES_TOOL_NAMES)
    assert "{available_tags}" not in off and "No tool covers the aviation rules" in off
    assert all(name in on for name in RULES_TOOL_NAMES)
    assert "{available_tags}" in on and "No tool covers the aviation rules" not in on
    for text in (off, on):
        assert "<!-- rules" not in text
        assert "{tool_catalog}" in text and "Follow-up Context Awareness" in text


def test_every_example_names_a_tool():
    for example in get_behavior_config(DEFAULT_AGENT_CONFIG).load_examples("planner"):
        assert _example_tool(example) in get_shared_tool_specs()


@pytest.mark.parametrize("tool", ["find_airports_near_route", "search_airports"])
def test_no_rules_suggestions_when_off(tool):
    context = QueryContext(
        user_query="x", tool_used=tool, tool_arguments={}, filters_applied={},
        locations_mentioned=[], icao_codes_mentioned=["LFPG"], countries_mentioned=["FR"],
    )
    config = get_behavior_config(DEFAULT_AGENT_CONFIG).next_query_prediction
    on = NextQueryPredictor(config=config).predict_next_queries(context, max_suggestions=20)
    off = NextQueryPredictor(config=config, rules_enabled=False).predict_next_queries(context, max_suggestions=20)
    assert any(s.tool_name in RULES_TOOL_NAMES for s in on)
    assert not any(s.tool_name in RULES_TOOL_NAMES for s in off)

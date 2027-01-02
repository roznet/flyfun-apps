"""The LLM step fails loudly: a partial regex result never replaces a complete row (no network calls)."""
import sqlite3
from types import SimpleNamespace

import pytest

from shared.ga_notification_agent.batch_processor import NotificationBatchProcessor
from shared.ga_notification_agent.config import get_notification_config
from shared.ga_notification_agent.parser import NotificationLLMError, NotificationParser

COMPLEX = (
    "MON-FRI: PPR 24 HR before 1100. SAT-SUN, HOL: PPR 48 HR, last working day before 1500. "
    "Schengen flights O/R; non-Schengen flights prohibited except with customs approval."
)


def test_missing_key_raises(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(NotificationLLMError, match="ANTHROPIC_API_KEY"):
        NotificationParser(use_llm_fallback=True).parse("LFXX", COMPLEX)


@pytest.mark.parametrize("stop_reason", ["max_tokens", "refusal"])
def test_unusable_answer_raises(stop_reason):
    parser = NotificationParser(use_llm_fallback=True, llm_api_key="test")
    answer = SimpleNamespace(stop_reason=stop_reason, parsed_output=None)
    parser._client = SimpleNamespace(messages=SimpleNamespace(parse=lambda **kw: answer))
    with pytest.raises(NotificationLLMError, match=stop_reason):
        parser.parse("LFXX", COMPLEX)


def test_batch_keeps_the_previous_row(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    source = tmp_path / "airports.db"
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE aip_entries (airport_icao TEXT, std_field_id INTEGER, value TEXT)")
        conn.execute("INSERT INTO aip_entries VALUES ('LFXX', 302, ?)", (COMPLEX,))
    output = tmp_path / "out.db"
    processor = NotificationBatchProcessor(output, config=get_notification_config())
    processor.save_result("LFXX", {"summary": "previous", "raw_text": "old text", "extraction_method": "llm"})

    stats = processor.process_airports(source, mode="changed", delay=0)

    assert stats["failed"] == 1
    with sqlite3.connect(output) as conn:
        row = conn.execute("SELECT summary, raw_text FROM ga_notification_requirements").fetchone()
    assert row == ("previous", "old text")  # still differs from the AIP, so the next run retries it

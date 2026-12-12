"""Chat usage + LLM cost recording (signed-in and anonymous)."""

import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

_server_dir = Path(__file__).resolve().parents[2] / "web" / "server"
if str(_server_dir) not in sys.path:
    sys.path.insert(0, str(_server_dir))

from flyfun_common.db.models import Base, CostLedgerRow  # noqa: E402

import db.models  # noqa: E402,F401  (registers chat usage tables on Base)
from api.chat_usage import record_chat_usage  # noqa: E402
from db.models import AnonChatUsageRow, ChatUsageRow  # noqa: E402

TOKENS = {
    "input": 5_000,
    "output": 300,
    "total": 5_300,
    "cache_read": 4_000,
    "cache_write": 0,
    "cost_usd": 0.0054,
    "by_model": {
        "claude-haiku-5-5": {"output": 20},
        "claude-sonnet-5-5": {"output": 280},
    },
}


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def test_signed_in_chat_records_usage_and_ledger(session):
    record_chat_usage(session, user_id="u1", anon_id=None, tokens=TOKENS, thread_id="th1")
    session.commit()

    row = session.query(ChatUsageRow).one()
    assert (row.user_id, row.input_tokens, row.output_tokens) == ("u1", 5_000, 300)
    assert row.cost_usd == pytest.approx(0.0054)
    assert row.model == "claude-sonnet-5-5,claude-haiku-5-5"

    ledger = session.query(CostLedgerRow).one()
    assert (ledger.user_id, ledger.service, ledger.action) == ("u1", "flyfun-maps", "chat")
    assert ledger.cost == pytest.approx(0.0054)
    assert ledger.reference_id == "th1"


def test_anonymous_chat_cost_goes_to_ledger(session):
    record_chat_usage(session, user_id=None, anon_id="a1", tokens=TOKENS)
    session.commit()

    assert session.query(AnonChatUsageRow).one().anon_id == "a1"
    assert session.query(ChatUsageRow).count() == 0
    ledger = session.query(CostLedgerRow).one()
    assert ledger.user_id == "anonymous"
    assert '"anon_id": "a1"' in ledger.metadata_json


def test_missing_tokens_still_counts_for_rate_limit(session):
    record_chat_usage(session, user_id=None, anon_id="a1", tokens=None)
    session.commit()
    assert session.query(AnonChatUsageRow).count() == 1
    assert session.query(CostLedgerRow).count() == 0

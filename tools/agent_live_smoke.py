#!/usr/bin/env python3
"""
Live smoke test of the aviation agent streaming pipeline (planner -> tool -> formatter).

Makes real LLM calls (a few cents per question). Prints the streamed answer and
the token/cost dict that the chat endpoint logs to chat_usage / cost_ledger.

    python tools/agent_live_smoke.py                       # anthropic config, 2 default questions
    python tools/agent_live_smoke.py --config default "Airports near Lyon with customs"

Keys come from web/server/.env(.secrets) like the server (ANTHROPIC_API_KEY for the
Claude config; OPENAI_API_KEY is still needed for rules-RAG embeddings).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DEFAULT_QUESTIONS = [
    "Tell me about EGTF",
    "Do I need to file a flight plan to fly VFR from the UK to France?",
]


async def run(question: str) -> dict:
    from langchain_core.messages import HumanMessage

    from shared.aviation_agent.adapters import build_agent, stream_aviation_agent
    from shared.aviation_agent.config import get_settings

    graph = build_agent(settings=get_settings())
    tokens: dict = {}
    print(f"\n=== {question}")
    async for event in stream_aviation_agent([HumanMessage(content=question)], graph):
        name, data = event.get("event"), event.get("data", {})
        if name == "plan":
            print(f"[plan] {data.get('selected_tool')} {json.dumps(data.get('arguments'))[:200]}")
        elif name == "message":
            print(data.get("content", ""), end="", flush=True)
        elif name == "error":
            print(f"\n[error] {data}")
        elif name == "done":
            tokens = data.get("tokens", {})
    print(f"\n[usage] {json.dumps(tokens, indent=2)}")
    return tokens


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("questions", nargs="*", default=DEFAULT_QUESTIONS)
    parser.add_argument("--config", default="anthropic", help="configs/aviation_agent/<name>.json")
    args = parser.parse_args()

    from shared.env_loader import load_component_env

    load_component_env(ROOT / "web" / "server")
    os.environ["AVIATION_AGENT_CONFIG"] = args.config  # after .env so it wins

    total = 0.0
    for q in args.questions:
        total += asyncio.run(run(q)).get("cost_usd", 0.0)
    print(f"\nTotal estimated cost: ${total:.4f} ({args.config})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

from __future__ import annotations

from typing import List, Literal, Optional, Sequence

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, Field, model_validator

from ..state import AgentState


# Input bounds: the request is public (anonymous trial), so its size directly
# bounds LLM input cost. The web client resends the whole history each turn,
# so old turns are trimmed rather than rejected.
MAX_USER_MESSAGE_CHARS = 2000
MAX_HISTORY_CHARS = 24000  # ~6k tokens of conversation sent to the LLM


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str = Field(..., max_length=10000)

    @model_validator(mode="after")
    def _bound_user_message(self) -> "ChatMessage":
        if self.role == "user" and len(self.content) > MAX_USER_MESSAGE_CHARS:
            raise ValueError(f"Message too long (max {MAX_USER_MESSAGE_CHARS} characters)")
        return self

    def to_langchain(self) -> BaseMessage:
        if self.role == "system":
            return SystemMessage(content=self.content)
        if self.role == "assistant":
            return AIMessage(content=self.content)
        return HumanMessage(content=self.content)


class ChatRequest(BaseModel):
    messages: List[ChatMessage] = Field(default_factory=list, max_length=30)
    persona_id: Optional[str] = Field(
        default="ifr_touring_sr22",
        description="Persona ID for airport prioritization"
    )
    thread_id: Optional[str] = Field(
        default=None,
        description="Thread ID for conversation memory. If provided, continues an existing conversation. If None, starts a new conversation (server will generate thread_id)."
    )

    def to_langchain(self) -> List[BaseMessage]:
        """Conversation for the agent: client `system` messages dropped (only the
        server sets system prompts), newest messages kept within MAX_HISTORY_CHARS."""
        if not self.messages:
            raise ValueError("ChatRequest.messages cannot be empty.")
        kept: List[ChatMessage] = []
        total = 0
        for msg in reversed(self.messages):
            if msg.role == "system":
                continue
            total += len(msg.content)
            if kept and total > MAX_HISTORY_CHARS:
                break
            kept.append(msg)
        while kept and kept[-1].role != "user":  # history must start with a user turn
            kept.pop()
        if not kept:
            raise ValueError("ChatRequest.messages has no user message.")
        return [msg.to_langchain() for msg in reversed(kept)]


class ChatResponse(BaseModel):
    answer: str
    planner_meta: dict | None = None
    ui_payload: dict | None = None
    thread_id: Optional[str] = Field(
        default=None,
        description="Thread ID for continuing this conversation"
    )


def build_chat_response(state: AgentState, thread_id: Optional[str] = None) -> ChatResponse:
    """
    Build ChatResponse from agent state.

    Args:
        state: Agent state after execution
        thread_id: Thread ID for conversation continuity

    Returns:
        ChatResponse with answer, metadata, and thread_id
    """
    planner = state.get("plan")
    planner_meta = planner.model_dump() if hasattr(planner, "model_dump") else planner
    return ChatResponse(
        answer=state.get("final_answer") or "",
        planner_meta=planner_meta,
        ui_payload=state.get("ui_payload"),
        thread_id=thread_id,
    )


from __future__ import annotations

import logging
import uuid
from typing import Any, AsyncIterator, Dict, List, Optional

from langchain_core.messages import BaseMessage

from ..errors import user_facing_error

logger = logging.getLogger(__name__)


async def stream_aviation_agent(
    messages: List[BaseMessage],
    graph: Any,  # Compiled graph from LangGraph (type: CompiledGraph from langgraph.checkpoint)
    session_id: Optional[str] = None,
    persona_id: Optional[str] = None,
    thread_id: Optional[str] = None,
) -> AsyncIterator[Dict[str, Any]]:
    """
    Stream agent execution with SSE-compatible events and token tracking.

    Uses LangGraph's astream_events() which is the standard pattern for:
    - Streaming node execution
    - Tracking token usage from LLM calls
    - Capturing tool execution

    Args:
        messages: List of messages to process
        graph: Compiled LangGraph graph
        session_id: Optional session ID for tracing
        persona_id: Optional persona ID for the agent
        thread_id: Optional thread ID for conversation memory. When provided with
            checkpointing enabled, enables multi-turn conversation resume.

    Yields SSE events:
        - {"event": "plan", "data": {...}} - Planner output
        - {"event": "thinking", "data": {"content": "..."}} - Planning reasoning
        - {"event": "tool_call_start", "data": {"name": "...", "arguments": {...}}}
        - {"event": "tool_call_end", "data": {"name": "...", "result": {...}}}
        - {"event": "message", "data": {"content": "..."}} - Character-by-character answer
        - {"event": "thinking_done", "data": {}} - Thinking complete
        - {"event": "ui_payload", "data": {...}} - Visualization data
        - {"event": "final_answer", "data": {"state": {...}}} - Final complete state for logging
        - {"event": "done", "data": {"session_id": "...", "thread_id": "...", "tokens": {...}}}
        - {"event": "error", "data": {"message": "..."}} - Error occurred
    """
    # Track token usage across all LLM calls
    total_input_tokens = 0
    total_output_tokens = 0
    final_state = None

    # Generate a unique run ID for LangSmith tracing
    # This is always a fresh UUID to ensure unique tracking per conversation turn
    run_id = str(uuid.uuid4())

    try:
        # Use LangGraph's astream_events for fine-grained streaming
        # This is the standard LangGraph pattern for streaming + token tracking
        # Note: We don't filter by include_names for LLM events - they come from inside chains
        # Don't filter by names - we want to capture all events including LLM streaming
        # The LLM events might not have the node name in their name field
        initial_state = {"messages": messages}
        if persona_id:
            initial_state["persona_id"] = persona_id

        # Generate thread_id if not provided (checkpointing requires it)
        # This enables conversation memory even for single-turn requests
        effective_thread_id = thread_id or f"thread_{uuid.uuid4().hex[:12]}"

        # Config for LangSmith observability and checkpointing
        # See: https://docs.langchain.com/langsmith
        config = {
            "run_id": run_id,  # Explicit run_id for LangSmith feedback tracking
            "run_name": f"aviation-agent-{run_id[:8]}",
            "tags": ["aviation-agent", "streaming"],
            "metadata": {
                "session_id": session_id,
                "persona_id": persona_id,
                "thread_id": effective_thread_id,
                "agent_version": "1.0",
            },
            # thread_id is required when checkpointing is enabled
            "configurable": {"thread_id": effective_thread_id},
        }

        message_streamed = False  # Track if any message content was streamed
        tool_completed = False  # Only stream LLM output after tool execution

        async for event in graph.astream_events(
            initial_state,
            version="v2",
            config=config,
        ):
            kind = event.get("event")
            name = event.get("name", "")
            
            if kind == "on_chain_start" and event.get("name") == "planner":
                # Planner started
                continue

            elif kind == "on_chain_end" and event.get("name") == "planner":
                # Planner completed - emit plan and thinking
                output = event.get("data", {}).get("output", {})
                plan = output.get("plan") if isinstance(output, dict) else output
                
                if plan:
                    plan_dict = plan.model_dump() if hasattr(plan, "model_dump") else plan
                    yield {
                        "event": "plan",
                        "data": plan_dict
                    }
                
                # Emit thinking if planning_reasoning is available
                if isinstance(output, dict) and output.get("planning_reasoning"):
                    yield {
                        "event": "thinking",
                        "data": {"content": output["planning_reasoning"]}
                    }
            
            elif kind == "on_chain_start" and event.get("name") == "tool":
                # Tool execution started
                plan = event.get("data", {}).get("input", {}).get("plan")
                if plan:
                    plan_dict = plan.model_dump() if hasattr(plan, "model_dump") else plan
                    yield {
                        "event": "tool_call_start",
                        "data": {
                            "name": plan_dict.get("selected_tool") if isinstance(plan_dict, dict) else getattr(plan, "selected_tool", ""),
                            "arguments": plan_dict.get("arguments") if isinstance(plan_dict, dict) else getattr(plan, "arguments", {})
                        }
                    }
            
            elif kind == "on_chain_end" and event.get("name") == "tool":
                # Tool execution completed — LLM streaming after this is from formatter
                tool_completed = True
                output = event.get("data", {}).get("output", {})
                result = output.get("tool_result") if isinstance(output, dict) else None
                plan = event.get("data", {}).get("input", {}).get("plan")
                
                if plan and result:
                    plan_dict = plan.model_dump() if hasattr(plan, "model_dump") else plan
                    yield {
                        "event": "tool_call_end",
                        "data": {
                            "name": plan_dict.get("selected_tool") if isinstance(plan_dict, dict) else getattr(plan, "selected_tool", ""),
                            "arguments": plan_dict.get("arguments") if isinstance(plan_dict, dict) else getattr(plan, "arguments", {}),
                            "result": result
                        }
                    }
            
            # Track token usage from LLM calls (LangGraph standard pattern)
            elif kind == "on_llm_end" or kind == "on_chat_model_end":
                # Extract token usage from LLM response
                # Output might be an AIMessage object, not a dict
                output = event.get("data", {}).get("output")
                
                # Try different paths for token usage
                usage = None
                if hasattr(output, "response_metadata"):
                    # AIMessage object
                    usage = output.response_metadata.get("token_usage") if output.response_metadata else None
                elif isinstance(output, dict):
                    # Dict output
                    usage = (
                        output.get("response_metadata", {}).get("token_usage") or
                        output.get("token_usage")
                    )
                
                # Also check event data directly
                if not usage:
                    usage = event.get("data", {}).get("token_usage")
                
                if usage:
                    if isinstance(usage, dict):
                        total_input_tokens += usage.get("prompt_tokens", 0)
                        total_output_tokens += usage.get("completion_tokens", 0)
                    elif hasattr(usage, "prompt_tokens"):
                        # TokenUsage object
                        total_input_tokens += usage.prompt_tokens or 0
                        total_output_tokens += usage.completion_tokens or 0

                # Fallback: check standardized usage_metadata (Anthropic, Google providers)
                # LangChain AIMessage populates usage_metadata with input_tokens/output_tokens
                if not usage and hasattr(output, "usage_metadata"):
                    um = output.usage_metadata
                    if um:
                        if isinstance(um, dict):
                            total_input_tokens += um.get("input_tokens", 0)
                            total_output_tokens += um.get("output_tokens", 0)
                        elif hasattr(um, "input_tokens"):
                            total_input_tokens += um.input_tokens or 0
                            total_output_tokens += um.output_tokens or 0
            
            # Capture LLM streaming - LangGraph uses on_chat_model_stream for ChatOpenAI
            # This is emitted when the LLM streams chunks inside a chain.invoke() call
            # We want to capture this from the formatter's LLM, not the planner's
            elif kind == "on_chat_model_stream" and tool_completed:
                # Only capture streaming after tool execution (formatter LLM)
                # Ignores planner and any LLM calls during tool execution (e.g., QuestionMatcher)
                chunk = event.get("data", {}).get("chunk")
                if chunk:
                    # Handle AIMessageChunk - has .content attribute
                    content = None
                    if hasattr(chunk, "content"):
                        content = chunk.content
                    elif isinstance(chunk, dict):
                        content = chunk.get("content") or chunk.get("text") or chunk.get("delta", {}).get("content", "")
                    elif isinstance(chunk, str):
                        content = chunk

                    if content:
                        message_streamed = True
                        yield {
                            "event": "message",
                            "data": {"content": content}
                        }

                    # Capture streaming token usage from usage_metadata (sent on final chunk)
                    # This is different from non-streaming which uses response_metadata.token_usage
                    usage_metadata = getattr(chunk, "usage_metadata", None)
                    if usage_metadata:
                        if isinstance(usage_metadata, dict):
                            total_input_tokens += usage_metadata.get("input_tokens", 0)
                            total_output_tokens += usage_metadata.get("output_tokens", 0)
                        elif hasattr(usage_metadata, "input_tokens"):
                            total_input_tokens += usage_metadata.input_tokens or 0
                            total_output_tokens += usage_metadata.output_tokens or 0
            
            # Also capture streaming from StrOutputParser (which streams strings)
            # This is important - StrOutputParser streams string chunks after LLM
            # Capture all chain_stream events (they'll be from formatter's StrOutputParser)
            elif kind == "on_chain_stream" and tool_completed:
                # StrOutputParser outputs strings directly (from formatter only)
                chunk = event.get("data", {}).get("chunk")
                if chunk:
                    if isinstance(chunk, str) and chunk.strip():
                        yield {
                            "event": "message",
                            "data": {"content": chunk}
                        }
                    elif hasattr(chunk, "content") and not isinstance(chunk, str):
                        yield {
                            "event": "message",
                            "data": {"content": chunk.content}
                        }
                    elif isinstance(chunk, dict) and "content" in chunk:
                        yield {
                            "event": "message",
                            "data": {"content": chunk["content"]}
                        }

            elif kind == "on_chain_end" and event.get("name") == "formatter":
                # Formatter completed - emit final results
                # Output should be a dict from the formatter node
                output = event.get("data", {}).get("output")
                
                # Handle case where output might not be a dict
                if output is None:
                    output = {}
                elif not isinstance(output, dict):
                    # If output is not a dict, try to extract from it
                    # This shouldn't happen, but handle gracefully
                    logger.warning(f"Formatter output is not a dict: {type(output)}")
                    output = {}
                
                # Emit thinking if available (combined from planning + formatting)
                if output.get("thinking"):
                    # Thinking was already streamed from planner, just mark as done
                    yield {
                        "event": "thinking_done",
                        "data": {}
                    }
                
                # If formatter short-circuited (no LLM call), emit final_answer as message
                if not message_streamed and output.get("final_answer"):
                    yield {
                        "event": "message",
                        "data": {"content": output["final_answer"]}
                    }

                # Emit error if present
                if output.get("error"):
                    yield {
                        "event": "error",
                        "data": {"message": user_facing_error(output["error"], default=output["error"])}
                    }

                # Emit UI payload
                if output.get("ui_payload"):
                    yield {
                        "event": "ui_payload",
                        "data": output.get("ui_payload")
                    }

                # Capture complete state from input (which includes all state fields)
                # The formatter receives the entire state as input
                input_data = event.get("data", {}).get("input")
                if input_data:
                    # Merge output into state to get final complete state
                    final_state = dict(input_data) if isinstance(input_data, dict) else {}
                    final_state.update(output)

                    # Filter out non-serializable objects (like HumanMessage) for JSON serialization
                    # Only include JSON-serializable fields for logging
                    serializable_state = {
                        k: v for k, v in final_state.items()
                        if k != "messages" and not hasattr(v, "model_dump")
                    }

                    # Emit final_answer event with serializable state for logging
                    yield {
                        "event": "final_answer",
                        "data": {"state": serializable_state}
                    }

                # Emit done event with metadata for observability
                yield {
                    "event": "done",
                    "data": {
                        "session_id": session_id,
                        "thread_id": effective_thread_id,
                        "run_id": run_id,  # For LangSmith feedback
                        "tokens": {
                            "input": total_input_tokens,
                            "output": total_output_tokens,
                            "total": total_input_tokens + total_output_tokens
                        },
                        "metadata": {
                            "persona_id": persona_id,
                        }
                    }
                }

    except Exception as e:
        logger.exception("Error in stream_aviation_agent")
        yield {
            "event": "error",
            "data": {"message": user_facing_error(e, default=str(e))}
        }


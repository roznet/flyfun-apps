"""
Single place that turns an LLM config (provider + model + knobs) into a LangChain chat model.

Every LLM the aviation agent uses (planner, formatter, query reformulation,
rules question matching, comparison synthesis) is built here so switching
provider is a config change, not a code change.
"""

from __future__ import annotations

import importlib
import logging
import os
from typing import TYPE_CHECKING, Any, Dict, Optional, Type

from langchain_core.language_models import BaseChatModel
from langchain_core.output_parsers.openai_tools import PydanticToolsParser
from langchain_core.runnables import Runnable, RunnableLambda
from pydantic import BaseModel

from .budget import LLMBudgetCallback

if TYPE_CHECKING:
    from .behavior_config import LLMConfig

logger = logging.getLogger(__name__)


# Per-provider wiring. Capabilities that differ between providers live here,
# not as `if provider == ...` checks scattered through the agent.
PROVIDER_REGISTRY: Dict[str, Dict[str, Any]] = {
    "openai": {
        "class_path": "langchain_openai.ChatOpenAI",
        "api_key_env": "OPENAI_API_KEY",
        "extra_kwargs": lambda streaming: {"stream_usage": streaming},
        "supports_temperature": True,
        "supports_thinking_effort": False,
    },
    "anthropic": {
        "class_path": "langchain_anthropic.ChatAnthropic",
        "api_key_env": "ANTHROPIC_API_KEY",
        "extra_kwargs": lambda streaming: {"cache_control": {"type": "ephemeral"}},
        # Current Claude models reject non-default sampling params (400), so the
        # config temperature is ignored for Anthropic.
        "supports_temperature": False,
        "supports_thinking_effort": True,
    },
    "google": {
        "class_path": "langchain_google_genai.ChatGoogleGenerativeAI",
        "api_key_env": "GOOGLE_API_KEY",
        "extra_kwargs": lambda streaming: {},
        "supports_temperature": True,
        "supports_thinking_effort": False,
    },
}


def create_llm(
    *,
    provider: str,
    model: Optional[str],
    role: str,
    temperature: Optional[float] = 0.0,
    streaming: bool = False,
    max_retries: int = 3,
    request_timeout: int = 60,
    thinking: Optional[Dict[str, Any]] = None,
    effort: Optional[str] = None,
    max_tokens: Optional[int] = None,
    config_name: Optional[str] = None,
) -> BaseChatModel:
    """Build a chat model for `provider`/`model`.

    Every model carries an `LLMBudgetCallback` (spend cap + cost ledger, see budget.py).

    Raises RuntimeError with an actionable message when the model is missing,
    the provider is unknown, its API key is not set, or its package is not installed.
    """
    if not model:
        config_hint = f" in configs/aviation_agent/{config_name}.json" if config_name else ""
        raise RuntimeError(
            f"No {role} LLM configured. Set llms.{role}.model{config_hint} or pass an llm instance."
        )

    reg = PROVIDER_REGISTRY.get(provider)
    if reg is None:
        raise RuntimeError(
            f"Unknown LLM provider '{provider}' for {role}. "
            f"Supported providers: {', '.join(sorted(PROVIDER_REGISTRY))}"
        )

    api_key_env = reg["api_key_env"]
    if not os.environ.get(api_key_env):
        raise RuntimeError(
            f"{api_key_env} environment variable is required for provider '{provider}' ({role} LLM). "
            f"Set it in your .env file or environment."
        )

    module_path, class_name = reg["class_path"].rsplit(".", 1)
    try:
        llm_class = getattr(importlib.import_module(module_path), class_name)
    except (ImportError, AttributeError) as exc:
        raise RuntimeError(
            f"Cannot import {reg['class_path']} for {role} LLM. "
            f"Install the required package: pip install {module_path.replace('_', '-')}"
        ) from exc

    kwargs: Dict[str, Any] = {
        "model": model,
        "streaming": streaming,
        "max_retries": max_retries,
        "timeout": request_timeout,
        "callbacks": [LLMBudgetCallback(role)],
    }
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    if temperature is not None and reg["supports_temperature"]:
        kwargs["temperature"] = temperature
    if reg["supports_thinking_effort"]:
        if thinking is not None:
            kwargs["thinking"] = thinking
        if effort is not None:
            kwargs["effort"] = effort
    elif thinking is not None or effort is not None:
        logger.warning(f"Ignoring thinking/effort for {role} LLM: not supported by provider '{provider}'")
    kwargs.update(reg["extra_kwargs"](streaming))

    logger.debug(
        f"Created {role} LLM: provider={provider}, model={model}, "
        f"max_retries={max_retries}, timeout={request_timeout}s"
    )
    return llm_class(**kwargs)


def create_llm_from_config(
    llm_config: "LLMConfig",
    *,
    role: str,
    model: Optional[str] = None,
    temperature: Optional[float] = None,
    streaming: Optional[bool] = None,
    config_name: Optional[str] = None,
) -> BaseChatModel:
    """Build a chat model from an `LLMConfig`, optionally overriding model/temperature/streaming."""
    return create_llm(
        provider=llm_config.provider,
        model=model or llm_config.model,
        role=role,
        temperature=temperature if temperature is not None else llm_config.temperature,
        streaming=llm_config.streaming if streaming is None else streaming,
        max_retries=llm_config.max_retries,
        request_timeout=llm_config.request_timeout,
        thinking=llm_config.thinking,
        effort=llm_config.effort,
        max_tokens=llm_config.max_tokens,
        config_name=config_name,
    )


def _supports_forced_tool_choice(llm: Any) -> bool:
    # Current Claude models (Sonnet 5.5, Opus 5.5, ...) return 400 on forced
    # tool_choice ("any"/"tool"), which is what LangChain's
    # with_structured_output(method="function_calling") sends.
    return getattr(llm, "_llm_type", None) != "anthropic-chat"


def with_tool_structured_output(llm: Any, schema: Type[BaseModel]) -> Runnable:
    """Structured output via a tool call, working on every provider.

    Uses LangChain's forced tool call where the provider allows it; otherwise
    binds the schema as an (unforced) tool and fails loudly if the model
    answers without calling it. Callers should tell the model in the prompt to
    call the tool named after `schema`.
    """
    if _supports_forced_tool_choice(llm):
        return llm.with_structured_output(schema, method="function_calling")

    parser = PydanticToolsParser(tools=[schema], first_tool_only=True)

    def _parse(message: Any) -> Any:
        result = parser.invoke(message)
        if result is not None:
            return result
        # Unforced, the model occasionally writes the plan as JSON text instead
        # of calling the tool (it imitates JSON few-shot examples). Accept it
        # when it validates against the same schema; otherwise fail loudly.
        plan = _schema_from_text(getattr(message, "text", "") or "", schema)
        if plan is None:
            raise ValueError(f"Model did not call the {schema.__name__} tool")
        logger.info(f"{schema.__name__} parsed from text (no tool call)")
        return plan

    return llm.bind_tools([schema], tool_choice="auto") | RunnableLambda(_parse)


def _schema_from_text(text: str, schema: Type[BaseModel]) -> Optional[BaseModel]:
    """The outermost JSON object in `text` (code fences allowed), validated as `schema`."""
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        return schema.model_validate_json(text[start : end + 1])
    except ValueError:
        return None

"""The chat model used by the review extractor and the summary generator."""

from typing import Any, Optional

from shared.ga_friendliness.exceptions import ReviewExtractionError

DEFAULT_LLM_MODEL = "claude-haiku-5-5"


def create_review_llm(model: str, api_key: Optional[str] = None, max_retries: int = 3) -> Any:
    """Build the Claude chat model (key from ANTHROPIC_API_KEY unless given).

    No temperature: current Claude models reject it.
    """
    try:
        from langchain_anthropic import ChatAnthropic
    except ImportError as e:
        raise ReviewExtractionError(
            f"LangChain not available. Install with: pip install langchain-anthropic. Error: {e}"
        )

    kwargs = {"api_key": api_key} if api_key else {}
    # max_tokens leaves room for the model's thinking, which counts towards it
    return ChatAnthropic(model=model, max_tokens=4096, effort="low", max_retries=max_retries, **kwargs)

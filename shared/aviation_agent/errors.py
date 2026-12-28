"""User-facing messages for errors raised by LLM providers.

Agent nodes keep the raw error in state (it is logged); what is shown to the
user goes through ``user_facing_error`` so provider details such as billing
URLs or quota messages never reach the chat.
"""
from __future__ import annotations

import logging
from typing import Optional, Union

logger = logging.getLogger(__name__)

QUOTA_MESSAGE = (
    "The assistant is temporarily unavailable because its AI service has reached "
    "its usage limit. Please try again later. The map, airport search and filters "
    "still work in the meantime."
)
RATE_LIMIT_MESSAGE = (
    "The assistant is receiving too many requests right now. Please try again in a minute."
)
UNAVAILABLE_MESSAGE = (
    "The assistant's AI service is temporarily unavailable. Please try again in a few minutes."
)

_MESSAGES = {
    "quota": QUOTA_MESSAGE,
    "rate_limit": RATE_LIMIT_MESSAGE,
    "unavailable": UNAVAILABLE_MESSAGE,
}

# Checked in order: the first group with a matching marker wins. Markers are
# lower-case substrings of the error text from OpenAI, Anthropic, Google and
# Cohere SDKs.
_CLASSIFIERS = (
    ("quota", (
        "insufficient_quota",
        "credit_balance",
        "credit balance is too low",
        "no credits remaining",
        "exceeded your current quota",
        "resource_exhausted",
        "billing",
    )),
    ("rate_limit", (
        "rate_limit",
        "rate limit",
        "too many requests",
        "error code: 429",
    )),
    ("unavailable", (
        "invalid_api_key",
        "incorrect api key",
        "authentication_error",
        "error code: 401",
        "overloaded",
        "error code: 529",
        "error code: 503",
        "service unavailable",
        "apiconnectionerror",
        "connection error",
    )),
)


def classify_provider_error(error: Union[BaseException, str, None]) -> Optional[str]:
    """Return 'quota', 'rate_limit' or 'unavailable' for LLM provider errors, else None."""
    if error is None:
        return None
    text = str(error)
    if isinstance(error, BaseException):
        text = f"{type(error).__name__}: {text}"
    text = text.lower()
    for kind, markers in _CLASSIFIERS:
        if any(marker in text for marker in markers):
            return kind
    return None


def user_facing_error(error: Union[BaseException, str, None], default: str) -> str:
    """Friendly message for provider errors, ``default`` for anything else."""
    kind = classify_provider_error(error)
    if kind is None:
        return default
    if kind == "quota":
        # Distinct log line so the condition is easy to find or alert on
        logger.error("LLM provider quota exhausted: %s", error)
    return _MESSAGES[kind]

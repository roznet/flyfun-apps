#!/usr/bin/env python3
"""
Base classes for airport filtering system.

Each filter declares, besides ``apply``:

- ``description`` / ``expose_to_llm``: the MCP server and the agent tool specs
  build their ``filters`` documentation from these (see
  ``FilterRegistry.llm_description``), so the docs cannot drift from the code.
- ``normalize``: turns a caller's value into the canonical one, or raises
  ``ValueError`` so the engine can report it instead of silently ignoring it.
- ``describe``: the airport's own value for this criterion, returned to the
  caller as the reason an airport matched.
- ``has_data``: False when the airport was excluded only because the data
  needed to evaluate the filter is missing.
"""
from abc import ABC, abstractmethod
from typing import Any, Optional, Sequence, TYPE_CHECKING
from euro_aip.models.airport import Airport

if TYPE_CHECKING:
    from shared.tool_context import ToolContext


_TRUE_STRINGS = {"true", "yes", "y", "1"}
_FALSE_STRINGS = {"false", "no", "n", "0"}


def as_bool(value: Any) -> bool:
    """Parse a boolean filter value (bool, 0/1, or 'true'/'yes'/'false'/'no')."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _TRUE_STRINGS:
            return True
        if lowered in _FALSE_STRINGS:
            return False
    raise ValueError(f"expected a boolean, got {value!r}")


def as_number(value: Any) -> float:
    """Parse a numeric filter value."""
    if isinstance(value, bool):
        raise ValueError(f"expected a number, got {value!r}")
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ValueError(f"expected a number, got {value!r}") from None


def as_choice(value: Any, choices: Sequence[str]) -> str:
    """Parse a value that must be one of ``choices`` (case-insensitive)."""
    if isinstance(value, str):
        lowered = value.strip().lower()
        for choice in choices:
            if lowered == choice.lower():
                return choice
    raise ValueError(f"expected one of {', '.join(choices)}, got {value!r}")


class Filter(ABC):
    """
    Base class for all airport filters.

    Each filter is responsible for evaluating a single criterion.
    Filters can be composed using AND/OR logic.
    """

    # Override these in subclasses
    name: str = "base_filter"
    description: str = "Base filter"
    # Whether LLM clients (MCP, agent) are told about this filter
    expose_to_llm: bool = True

    @abstractmethod
    def apply(
        self,
        airport: Airport,
        value: Any,
        context: Optional["ToolContext"] = None,
    ) -> bool:
        """
        Check if airport passes this filter.

        Args:
            airport: Airport to check
            value: Normalized filter value (see ``normalize``)
            context: ToolContext with services some filters need

        Returns:
            True if airport passes filter, False otherwise
        """
        raise NotImplementedError

    def normalize(self, value: Any) -> Any:
        """Return the canonical value, None for "don't filter", or raise ValueError."""
        return value

    def describe(
        self,
        airport: Airport,
        context: Optional["ToolContext"] = None,
    ) -> Any:
        """Return the airport's value for this criterion (None if not meaningful)."""
        return None

    def has_data(
        self,
        airport: Airport,
        context: Optional["ToolContext"] = None,
    ) -> bool:
        """Return False if the data needed to evaluate this filter is missing."""
        return True

    def __repr__(self):
        return f"<Filter: {self.name}>"


class BooleanFilter(Filter):
    """Base for filters on a boolean airport attribute."""

    @abstractmethod
    def airport_value(self, airport: Airport) -> bool:
        raise NotImplementedError

    def normalize(self, value: Any) -> Optional[bool]:
        if value is None:
            return None
        return as_bool(value)

    def apply(
        self,
        airport: Airport,
        value: Any,
        context: Optional["ToolContext"] = None,
    ) -> bool:
        if value is None:
            return True
        return self.airport_value(airport) == bool(value)

    def describe(
        self,
        airport: Airport,
        context: Optional["ToolContext"] = None,
    ) -> Any:
        return self.airport_value(airport)

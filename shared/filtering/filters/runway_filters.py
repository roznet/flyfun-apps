#!/usr/bin/env python3
"""
Runway-related filters (length, surface, etc.)
"""
from typing import Any, Optional, TYPE_CHECKING
from euro_aip.models.airport import Airport
from .base import Filter, as_number

if TYPE_CHECKING:
    from shared.tool_context import ToolContext


class _RunwayLengthFilter(Filter):
    """Common logic for runway length bounds (airports without runway data are excluded)."""

    def normalize(self, value: Any) -> Optional[float]:
        if value is None:
            return None
        return as_number(value)

    def within(self, longest_runway: float, bound: float) -> bool:
        raise NotImplementedError

    def apply(
        self,
        airport: Airport,
        value: Any,
        context: Optional["ToolContext"] = None,
    ) -> bool:
        if value is None:
            return True

        try:
            bound = float(value)
        except (TypeError, ValueError):
            return True

        longest_runway = getattr(airport, "longest_runway_length_ft", None)
        if longest_runway is None:
            return False  # No runway data, exclude

        return self.within(longest_runway, bound)

    def describe(self, airport: Airport, context: Optional["ToolContext"] = None) -> Any:
        return getattr(airport, "longest_runway_length_ft", None)

    def has_data(self, airport: Airport, context: Optional["ToolContext"] = None) -> bool:
        return getattr(airport, "longest_runway_length_ft", None) is not None


class MaxRunwayLengthFilter(_RunwayLengthFilter):
    """Filter airports by maximum runway length."""
    name = "max_runway_length_ft"
    description = "Longest runway at most this many feet (e.g. 8000)"

    def within(self, longest_runway: float, bound: float) -> bool:
        return longest_runway <= bound


class MinRunwayLengthFilter(_RunwayLengthFilter):
    """Filter airports by minimum runway length."""
    name = "min_runway_length_ft"
    description = "Longest runway at least this many feet (e.g. 3000)"

    def within(self, longest_runway: float, bound: float) -> bool:
        return longest_runway >= bound

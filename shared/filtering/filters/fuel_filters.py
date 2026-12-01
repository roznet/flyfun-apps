#!/usr/bin/env python3
"""
Fuel availability filters (AVGAS, Jet-A, etc.)
"""
from typing import Any, List, Optional, TYPE_CHECKING
from euro_aip.models.airport import Airport
from .base import BooleanFilter, Filter, as_choice

if TYPE_CHECKING:
    from shared.tool_context import ToolContext


FUEL_TYPES = ("avgas", "jet_a")


def _airport_fuels(airport: Airport) -> List[str]:
    return [fuel for fuel in FUEL_TYPES if getattr(airport, fuel, False)]


class HasAvgasFilter(BooleanFilter):
    """Filter airports by AVGAS availability."""
    name = "has_avgas"
    description = "AVGAS (100LL) available"

    def airport_value(self, airport: Airport) -> bool:
        return bool(getattr(airport, "avgas", False))


class HasJetAFilter(BooleanFilter):
    """Filter airports by Jet-A fuel availability."""
    name = "has_jet_a"
    description = "Jet-A available"

    def airport_value(self, airport: Airport) -> bool:
        return bool(getattr(airport, "jet_a", False))


class FuelTypeFilter(Filter):
    """
    Filter airports by fuel type availability.

    Filter values:
        - "avgas": Airport has AVGAS (100LL)
        - "jet_a": Airport has Jet-A fuel
        - None: No filter applied

    This is the preferred filter for UI dropdowns, providing a cleaner
    single-selection interface. The individual HasAvgasFilter and HasJetAFilter
    are kept for backwards compatibility with existing API/chatbot usage.
    """

    name = "fuel_type"
    description = "Fuel available: 'avgas' or 'jet_a'"

    _ALIASES = {"100ll": "avgas", "jet-a": "jet_a", "jeta": "jet_a", "jet a1": "jet_a", "jet-a1": "jet_a"}

    def normalize(self, value: Any) -> Optional[str]:
        if value is None or value == "":
            return None
        if isinstance(value, str):
            value = self._ALIASES.get(value.strip().lower(), value)
        return as_choice(value, FUEL_TYPES)

    def apply(
        self,
        airport: Airport,
        value: Any,
        context: Optional["ToolContext"] = None,
    ) -> bool:
        if value is None:
            return True  # No filter applied

        if value == "avgas":
            return bool(getattr(airport, "avgas", False))
        elif value == "jet_a":
            return bool(getattr(airport, "jet_a", False))
        else:
            return True  # Unknown filter value - don't filter

    def describe(self, airport: Airport, context: Optional["ToolContext"] = None) -> Any:
        return _airport_fuels(airport)

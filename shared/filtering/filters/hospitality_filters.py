#!/usr/bin/env python3
"""
Hospitality-related filters (hotel, restaurant availability).

These filters use AIP-derived data from the GA friendliness service.
They follow a "fail-closed" approach: airports are excluded if data is unavailable.
"""
import logging
from typing import Any, Optional, TYPE_CHECKING
from euro_aip.models.airport import Airport
from .base import Filter, as_bool

if TYPE_CHECKING:
    from shared.tool_context import ToolContext

logger = logging.getLogger(__name__)


AT_AIRPORT = "at_airport"
VICINITY = "vicinity"
_LEVELS = (AT_AIRPORT, VICINITY)

# Aliases accepted from callers, mapped to the canonical level.
# Integers follow the web app encoding (1=vicinity, 2=at_airport).
_ALIASES = {
    "any": VICINITY,
    "nearby": VICINITY,
    "on_site": AT_AIRPORT,
    "onsite": AT_AIRPORT,
    "on_field": AT_AIRPORT,
}
_INT_LEVELS = {1: VICINITY, 2: AT_AIRPORT}


class _HospitalityFilter(Filter):
    """
    Filter airports by hotel/restaurant availability.

    Filter values:
        - "vicinity": available nearby or at the airport (includes at_airport)
        - "at_airport": on-site at the airport only (most restrictive)
        - True is accepted and means "vicinity"; False means no filter.

    Fail-closed behavior: Excludes airports when:
        - GA service is unavailable
        - No data for airport
        - the info is "unknown" or None
    """

    # Key in GAFriendlinessService.get_summary_dict()
    info_key: str = ""

    def normalize(self, value: Any) -> Optional[str]:
        if value is None or value == "":
            return None
        if isinstance(value, bool):
            return VICINITY if value else None
        if isinstance(value, int) and value in _INT_LEVELS:
            return _INT_LEVELS[value]
        if isinstance(value, int) and value <= 0:
            return None  # web app encoding: 0/-1 mean "no filter"
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in _LEVELS:
                return lowered
            if lowered in _ALIASES:
                return _ALIASES[lowered]
            try:
                return VICINITY if as_bool(lowered) else None
            except ValueError:
                pass
        raise ValueError(f"expected 'at_airport', 'vicinity' or true, got {value!r}")

    def _info(self, airport: Airport, context: Optional["ToolContext"]) -> Optional[str]:
        """Return 'at_airport', 'vicinity' or 'none', or None when unknown."""
        if not context or not context.ga_friendliness_service:
            return None
        summary = context.ga_friendliness_service.get_summary_dict(airport.ident)
        if not summary or not summary.get("has_data"):
            return None
        info = summary.get(self.info_key)
        if info is None or info == "unknown":
            return None
        return info

    def apply(
        self,
        airport: Airport,
        value: Any,
        context: Optional["ToolContext"] = None,
    ) -> bool:
        if value is None:
            return True  # No filter applied

        try:
            info = self._info(airport, context)
        except Exception as e:
            logger.warning(f"Error applying {self.name} filter to {airport.ident}: {e}")
            return False  # Error - exclude (fail closed)

        if info is None:
            return False  # No known data - exclude

        if value == AT_AIRPORT:
            return info == AT_AIRPORT
        if value == VICINITY:
            # "vicinity" includes "at_airport"
            return info in (AT_AIRPORT, VICINITY)
        # normalize() only produces the two levels; anything else is a caller
        # bypassing it, and we fail closed rather than return everything.
        return False

    def describe(self, airport: Airport, context: Optional["ToolContext"] = None) -> Any:
        try:
            return self._info(airport, context)
        except Exception:
            return None

    def has_data(self, airport: Airport, context: Optional["ToolContext"] = None) -> bool:
        return self.describe(airport, context) is not None


class HotelFilter(_HospitalityFilter):
    """Filter airports by hotel availability."""
    name = "hotel"
    description = "Hotel: 'at_airport' (on site) or 'vicinity' (nearby or on site); true means 'vicinity'"
    info_key = "hotel_info"


class RestaurantFilter(_HospitalityFilter):
    """Filter airports by restaurant availability."""
    name = "restaurant"
    description = "Restaurant: 'at_airport' (on site) or 'vicinity' (nearby or on site); true means 'vicinity'"
    info_key = "restaurant_info"

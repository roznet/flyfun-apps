#!/usr/bin/env python3
"""
Basic airport filters (country, procedures, border crossing, etc.)
"""
from typing import Any, Optional, TYPE_CHECKING
from euro_aip.models.airport import Airport
from .base import BooleanFilter, Filter, as_bool

if TYPE_CHECKING:
    from shared.tool_context import ToolContext


class CountryFilter(Filter):
    """Filter airports by ISO country code."""
    name = "country"
    description = "ISO-2 country code, e.g. 'FR', 'GB'"

    def normalize(self, value: Any) -> Optional[str]:
        if value is None or value == "":
            return None
        if not isinstance(value, str) or len(value.strip()) != 2 or not value.strip().isalpha():
            raise ValueError(f"expected an ISO-2 country code like 'FR', got {value!r}")
        return value.strip().upper()

    def apply(
        self,
        airport: Airport,
        value: Any,
        context: Optional["ToolContext"] = None,
    ) -> bool:
        if not value:
            return True
        country_code = str(value).upper()
        airport_country = (airport.iso_country or "").upper()
        return airport_country == country_code

    def describe(self, airport: Airport, context: Optional["ToolContext"] = None) -> Any:
        return airport.iso_country


class HasProceduresFilter(BooleanFilter):
    """Filter airports by procedure availability."""
    name = "has_procedures"
    description = "Has published instrument procedures (IFR capable)"

    def airport_value(self, airport: Airport) -> bool:
        return bool(airport.procedures)


class HasAipDataFilter(BooleanFilter):
    """Filter airports by AIP data availability."""
    name = "has_aip_data"
    description = "Has AIP data in the database"
    expose_to_llm = False

    def airport_value(self, airport: Airport) -> bool:
        return bool(len(airport.aip_entries) > 0)


class HasHardRunwayFilter(BooleanFilter):
    """Filter airports by hard surface runway availability."""
    name = "has_hard_runway"
    description = "Has a hard-surface (paved) runway"

    def airport_value(self, airport: Airport) -> bool:
        return bool(getattr(airport, "has_hard_runway", False))


class PointOfEntryFilter(BooleanFilter):
    """Filter airports by border crossing (customs) capability."""
    name = "point_of_entry"
    description = "Is a border-crossing / customs airport (point of entry)"

    def airport_value(self, airport: Airport) -> bool:
        return bool(getattr(airport, "point_of_entry", False))


class ExcludeLargeAirportsFilter(Filter):
    """Filter to exclude large airports (typically commercial hubs not suitable for GA)."""
    name = "exclude_large_airports"
    description = "Exclude large commercial airports (boolean, default True for GA searches)"
    expose_to_llm = False  # tools expose include_large_airports instead

    def normalize(self, value: Any) -> Any:
        if value is None:
            return None
        return as_bool(value)

    def apply(
        self,
        airport: Airport,
        value: Any,
        context: Optional["ToolContext"] = None,
    ) -> bool:
        if value is None or not value:
            return True  # Don't filter if not set or False
        airport_type = getattr(airport, "type", "") or ""
        # Exclude if type is "large_airport"
        return airport_type.lower() != "large_airport"

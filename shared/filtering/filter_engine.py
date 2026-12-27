#!/usr/bin/env python3
"""
Filter engine for applying multiple filters to airports.
"""
import logging
from dataclasses import dataclass, field
from typing import Dict, Any, List, Iterable, Optional, Tuple, TYPE_CHECKING
from euro_aip.models.airport import Airport

from .filters import (
    Filter,
    CountryFilter,
    HasProceduresFilter,
    HasAipDataFilter,
    HasHardRunwayFilter,
    PointOfEntryFilter,
    ExcludeLargeAirportsFilter,
    MaxRunwayLengthFilter,
    MinRunwayLengthFilter,
    HasAvgasFilter,
    HasJetAFilter,
    FuelTypeFilter,
    MaxLandingFeeFilter,
    TripDistanceFilter,
    HotelFilter,
    RestaurantFilter,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from shared.tool_context import ToolContext


class FilterRegistry:
    """Registry of all available filters."""

    _filters: Dict[str, Filter] = {}

    @classmethod
    def register(cls, filter_instance: Filter):
        """Register a filter by its name."""
        cls._filters[filter_instance.name] = filter_instance
        logger.debug(f"Registered filter: {filter_instance.name}")

    @classmethod
    def get(cls, name: str) -> Optional[Filter]:
        """Get a filter by name."""
        return cls._filters.get(name)

    @classmethod
    def list_all(cls) -> List[str]:
        """List all registered filter names."""
        return list(cls._filters.keys())

    @classmethod
    def get_all(cls) -> Dict[str, Filter]:
        """Get all registered filters."""
        return cls._filters.copy()

    @classmethod
    def llm_filters(cls) -> Dict[str, Filter]:
        """Filters that LLM clients (MCP server, agent) are told about."""
        return {name: f for name, f in cls._filters.items() if f.expose_to_llm}

    @classmethod
    def llm_description(cls) -> str:
        """One-line-per-filter description of the ``filters`` argument."""
        lines = [f"- {name}: {f.description}" for name, f in cls.llm_filters().items()]
        return "Optional dict of airport criteria, all must match. Keys:\n" + "\n".join(lines)


# Auto-register all filters
#
# IMPORTANT: If you add or rename a filter that should be exposed to the LLM planner,
# you MUST also update the filter list in:
#   configs/aviation_agent/prompts/planner_v1.md
#
# Filters NOT exposed to LLM (internal use only):
#   - has_aip_data, exclude_large_airports, trip_distance
#
FilterRegistry.register(CountryFilter())
FilterRegistry.register(HasProceduresFilter())
FilterRegistry.register(HasAipDataFilter())
FilterRegistry.register(HasHardRunwayFilter())
FilterRegistry.register(PointOfEntryFilter())
FilterRegistry.register(ExcludeLargeAirportsFilter())
FilterRegistry.register(MaxRunwayLengthFilter())
FilterRegistry.register(MinRunwayLengthFilter())
FilterRegistry.register(HasAvgasFilter())
FilterRegistry.register(HasJetAFilter())
FilterRegistry.register(FuelTypeFilter())
FilterRegistry.register(MaxLandingFeeFilter())
FilterRegistry.register(TripDistanceFilter())
FilterRegistry.register(HotelFilter())
FilterRegistry.register(RestaurantFilter())

logger.info(f"Filter registry initialized with {len(FilterRegistry.list_all())} filters")


@dataclass
class FilterReport:
    """Outcome of ``FilterEngine.apply_with_report``.

    Attributes:
        airports: Airports passing every filter
        applied: The normalized filters that were applied
        warnings: Unknown filter names or invalid values that were ignored
        excluded_for_missing_data: Per filter, how many airports were excluded
            only because the data needed to evaluate it is missing
    """
    airports: List[Airport]
    applied: Dict[str, Any] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)
    excluded_for_missing_data: Dict[str, int] = field(default_factory=dict)


class FilterEngine:
    """
    Engine for applying filters to airports.

    Usage:
        engine = FilterEngine(context=ctx)
        filtered = engine.apply(airports, {"country": "FR", "has_avgas": True})
    """

    def __init__(
        self,
        context: Optional["ToolContext"] = None,
    ):
        """
        Initialize filter engine.

        Args:
            context: ToolContext with services for filters that need them
        """
        self.context = context

    @staticmethod
    def normalize(filters: Optional[Dict[str, Any]]) -> Tuple[Dict[str, Any], List[str]]:
        """Validate and normalize filter values.

        Returns (normalized filters, warnings). Unknown filter names and
        invalid values are dropped with a warning; values meaning "don't
        filter" (None, False for hospitality...) are dropped silently.
        """
        normalized: Dict[str, Any] = {}
        warnings: List[str] = []
        for filter_name, filter_value in (filters or {}).items():
            filter_obj = FilterRegistry.get(filter_name)
            if not filter_obj:
                known = ", ".join(FilterRegistry.llm_filters())
                warnings.append(f"Unknown filter '{filter_name}' ignored (known filters: {known})")
                continue
            try:
                value = filter_obj.normalize(filter_value)
            except ValueError as e:
                warnings.append(f"Filter '{filter_name}' ignored: {e}")
                continue
            if value is not None:
                normalized[filter_name] = value
        return normalized, warnings

    def apply(
        self,
        airports: Iterable[Airport],
        filters: Optional[Dict[str, Any]] = None
    ) -> List[Airport]:
        """
        Apply multiple filters to a list of airports.

        Args:
            airports: Iterable of Airport objects
            filters: Dict of filter_name -> filter_value

        Returns:
            Filtered list of airports

        Example:
            filters = {
                "country": "FR",
                "has_hard_runway": True,
                "max_runway_length_ft": 8000,
                "has_avgas": True,
                "max_landing_fee": 50
            }
        """
        return self.apply_with_report(airports, filters).airports

    def apply_with_report(
        self,
        airports: Iterable[Airport],
        filters: Optional[Dict[str, Any]] = None,
    ) -> FilterReport:
        """Apply filters and report what was applied, ignored, or lacked data."""
        airports = list(airports)
        normalized, warnings = self.normalize(filters)
        for warning in warnings:
            logger.warning(warning)
        if not normalized:
            return FilterReport(airports=airports, applied={}, warnings=warnings)

        filter_objs = [(name, FilterRegistry.get(name), value) for name, value in normalized.items()]
        filtered: List[Airport] = []
        excluded_for_missing_data: Dict[str, int] = {}

        for airport in airports:
            passes_all_filters = True

            for filter_name, filter_obj, filter_value in filter_objs:
                try:
                    passed = filter_obj.apply(airport, filter_value, self.context)
                except Exception as e:
                    logger.error(f"Error applying filter {filter_name} to {airport.ident}: {e}")
                    passed = False
                if not passed:
                    passes_all_filters = False
                    try:
                        missing = not filter_obj.has_data(airport, self.context)
                    except Exception:
                        missing = False
                    if missing:
                        excluded_for_missing_data[filter_name] = excluded_for_missing_data.get(filter_name, 0) + 1
                    break  # Airport failed this filter, no need to check others

            if passes_all_filters:
                filtered.append(airport)

        logger.info(f"Filters applied: {list(normalized)} | Input: {len(airports)} airports → Output: {len(filtered)} airports")

        return FilterReport(
            airports=filtered,
            applied=normalized,
            warnings=warnings,
            excluded_for_missing_data=excluded_for_missing_data,
        )

    def describe_matches(self, airport: Airport, filters: Dict[str, Any]) -> Dict[str, Any]:
        """Return the airport's own value for each applied filter.

        ``filters`` must already be normalized (e.g. ``FilterReport.applied``).
        Filters with nothing meaningful to report are left out.
        """
        matched: Dict[str, Any] = {}
        for filter_name in filters:
            filter_obj = FilterRegistry.get(filter_name)
            if not filter_obj or not filter_obj.expose_to_llm:
                continue
            try:
                value = filter_obj.describe(airport, self.context)
            except Exception:
                value = None
            if value is not None:
                matched[filter_name] = value
        return matched

    def get_available_filters(self) -> Dict[str, str]:
        """Get all available filters with descriptions."""
        return {
            name: filter_obj.description
            for name, filter_obj in FilterRegistry.get_all().items()
        }

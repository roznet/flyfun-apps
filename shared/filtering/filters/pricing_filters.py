#!/usr/bin/env python3
"""
Pricing-related filters (landing fees, etc.)
"""
from typing import Any, Dict, Optional, TYPE_CHECKING
from euro_aip.models.airport import Airport
from .base import Filter, as_number

if TYPE_CHECKING:
    from shared.tool_context import ToolContext


class MaxLandingFeeFilter(Filter):
    """Filter airports by maximum landing fee (C172 equivalent)."""
    name = "max_landing_fee"
    description = "Maximum landing fee for a C172-weight aircraft, in the airport's local currency"

    def normalize(self, value: Any) -> Optional[float]:
        if value is None:
            return None
        return as_number(value)

    def _fee(self, airport: Airport, context: Optional["ToolContext"]) -> Optional[Dict[str, Any]]:
        if not context or not context.ga_friendliness_service:
            return None
        from shared.ga_friendliness.features import AIRCRAFT_MTOW_MAP
        return context.ga_friendliness_service.get_landing_fee_by_weight(
            airport.ident, AIRCRAFT_MTOW_MAP["c172"]
        )

    def describe(self, airport: Airport, context: Optional["ToolContext"] = None) -> Any:
        fee_data = self._fee(airport, context)
        if not fee_data or fee_data.get("fee") is None:
            return None
        return {"fee": fee_data["fee"], "currency": fee_data.get("currency")}

    def apply(
        self,
        airport: Airport,
        value: Any,
        context: Optional["ToolContext"] = None,
    ) -> bool:
        if value is None:
            return True  # Not filtering by landing fee

        try:
            max_fee = float(value)
        except (TypeError, ValueError):
            return True  # Invalid value, skip filter

        try:
            fee_data = self._fee(airport, context)
        except Exception:
            return True  # Error getting fee data - don't filter (graceful degradation)
        if not fee_data or fee_data.get("fee") is None:
            return True  # No fee data - don't filter

        try:
            return float(fee_data["fee"]) <= max_fee
        except (TypeError, ValueError):
            return True  # Invalid fee data - don't filter

"""Unit tests for filter normalization, reporting and match descriptions.

Uses stand-in airport objects and a fake GA service, so no database is needed.
"""
from types import SimpleNamespace
from typing import Any

import pytest

from shared.filtering import FilterEngine, FilterRegistry


def _airport(ident, **attrs) -> Any:
    defaults = dict(
        iso_country="FR",
        procedures=[],
        aip_entries=[],
        has_hard_runway=True,
        point_of_entry=False,
        type="small_airport",
        longest_runway_length_ft=3000,
        avgas=False,
        jet_a=False,
    )
    defaults.update(attrs)
    return SimpleNamespace(ident=ident, **defaults)


class _FakeGAService:
    def __init__(self, restaurant_info):
        self._restaurant_info = restaurant_info

    def get_summary_dict(self, icao):
        if icao not in self._restaurant_info:
            return {"has_data": False}
        return {"has_data": True, "restaurant_info": self._restaurant_info[icao], "hotel_info": None}


@pytest.fixture
def hospitality_engine():
    ctx: Any = SimpleNamespace(
        ga_friendliness_service=_FakeGAService({
            "ONSITE": "at_airport",
            "NEARBY": "vicinity",
            "NONE": "none",
            "UNKNOWN": "unknown",
        })
    )
    airports = [_airport(i) for i in ("ONSITE", "NEARBY", "NONE", "UNKNOWN", "NODATA")]
    return FilterEngine(context=ctx), airports


# ---------------------------------------------------------------------------
# normalize
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value, expected", [
    (True, "vicinity"),
    ("true", "vicinity"),
    ("any", "vicinity"),
    ("vicinity", "vicinity"),
    ("AT_AIRPORT", "at_airport"),
    ("on_site", "at_airport"),
    (1, "vicinity"),
    (2, "at_airport"),
])
def test_hospitality_values_normalized(value, expected):
    normalized, warnings = FilterEngine.normalize({"restaurant": value})
    assert normalized == {"restaurant": expected}
    assert warnings == []


@pytest.mark.parametrize("value", [False, None, "", 0, -1, "no"])
def test_hospitality_no_filter_values_dropped_silently(value):
    normalized, warnings = FilterEngine.normalize({"hotel": value})
    assert normalized == {}
    assert warnings == []


def test_invalid_values_and_unknown_filters_reported():
    normalized, warnings = FilterEngine.normalize({
        "restaurant": "maybe",
        "min_runway_length_ft": "long",
        "has_avgas": "sure",
        "country": "France",
        "customs": True,
    })
    assert normalized == {}
    assert len(warnings) == 5
    assert any("'restaurant'" in w for w in warnings)
    assert any("Unknown filter 'customs'" in w for w in warnings)


def test_boolean_numeric_and_choice_values_normalized():
    normalized, warnings = FilterEngine.normalize({
        "has_avgas": "yes",
        "point_of_entry": 1,
        "min_runway_length_ft": "2500",
        "country": "fr",
        "fuel_type": "100LL",
    })
    assert warnings == []
    assert normalized == {
        "has_avgas": True,
        "point_of_entry": True,
        "min_runway_length_ft": 2500.0,
        "country": "FR",
        "fuel_type": "avgas",
    }


# ---------------------------------------------------------------------------
# apply_with_report
# ---------------------------------------------------------------------------

def test_restaurant_true_excludes_airports_whose_data_says_none(hospitality_engine):
    """Regression: `true` used to match every airport with known data, including 'none'."""
    engine, airports = hospitality_engine
    report = engine.apply_with_report(airports, {"restaurant": True})
    assert [a.ident for a in report.airports] == ["ONSITE", "NEARBY"]
    assert report.applied == {"restaurant": "vicinity"}


def test_restaurant_at_airport(hospitality_engine):
    engine, airports = hospitality_engine
    report = engine.apply_with_report(airports, {"restaurant": "at_airport"})
    assert [a.ident for a in report.airports] == ["ONSITE"]


def test_excluded_for_missing_data_counts_only_missing(hospitality_engine):
    engine, airports = hospitality_engine
    report = engine.apply_with_report(airports, {"restaurant": "vicinity"})
    # UNKNOWN and NODATA lack data; NONE has data that says "none"
    assert report.excluded_for_missing_data == {"restaurant": 2}


def test_invalid_filter_does_not_filter_and_warns(hospitality_engine):
    engine, airports = hospitality_engine
    report = engine.apply_with_report(airports, {"restaurant": "maybe"})
    assert len(report.airports) == len(airports)
    assert report.warnings


def test_apply_returns_list_like_before():
    airports = [_airport("A", point_of_entry=True), _airport("B")]
    result = FilterEngine().apply(airports, {"point_of_entry": True})
    assert [a.ident for a in result] == ["A"]


def test_runway_without_data_counted_as_missing():
    airports = [_airport("A", longest_runway_length_ft=None), _airport("B", longest_runway_length_ft=4000)]
    report = FilterEngine().apply_with_report(airports, {"min_runway_length_ft": 3500})
    assert [a.ident for a in report.airports] == ["B"]
    assert report.excluded_for_missing_data == {"min_runway_length_ft": 1}


# ---------------------------------------------------------------------------
# describe_matches
# ---------------------------------------------------------------------------

def test_describe_matches(hospitality_engine):
    engine, _ = hospitality_engine
    airport = _airport("ONSITE", avgas=True, longest_runway_length_ft=3200)
    matched = engine.describe_matches(airport, {
        "restaurant": "vicinity",
        "fuel_type": "avgas",
        "min_runway_length_ft": 3000.0,
        "exclude_large_airports": True,  # internal, not reported
    })
    assert matched == {
        "restaurant": "at_airport",
        "fuel_type": ["avgas"],
        "min_runway_length_ft": 3200,
    }


# ---------------------------------------------------------------------------
# Generated description
# ---------------------------------------------------------------------------

def test_llm_description_lists_exposed_filters_only():
    description = FilterRegistry.llm_description()
    for name in FilterRegistry.llm_filters():
        assert f"- {name}:" in description
    for internal in ("exclude_large_airports", "has_aip_data", "trip_distance"):
        assert f"- {internal}:" not in description
    assert "restaurant" in FilterRegistry.llm_filters()

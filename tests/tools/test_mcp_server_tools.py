def _call_tool_fn(tool, **kwargs):
    return tool.fn(**kwargs)


def test_server_search_airports(server_module):
    result = _call_tool_fn(
        server_module.search_airports,
        query="LFPG",
        max_results=5,
        filters={"country": "FR"},
        include_large_airports=True,
    )

    assert result["count"] >= 1
    assert any(airport["ident"] == "LFPG" for airport in result["airports"])


def test_server_search_airports_ga(server_module):
    """Default search excludes large commercial airports."""
    result = _call_tool_fn(
        server_module.search_airports,
        query="LFPT",
        max_results=5,
    )
    assert result["count"] >= 1


def test_server_find_airports_near_route(server_module):
    result = _call_tool_fn(
        server_module.find_airports_near_route,
        from_location="EGTF",
        to_location="LFPT",
        max_distance_nm=40,
    )

    assert result["count"] >= 1
    assert result["airports"]


def test_server_get_data_coverage(server_module):
    result = _call_tool_fn(server_module.get_data_coverage)
    assert result["available"] is True
    assert len(result["countries_with_aip_data"]) > 0
    country = result["countries_with_aip_data"][0]
    assert "country_iso" in country
    assert "airac_date" in country
    assert "airports_with_aip_data" in country


def test_server_calculate_flight_distance(server_module):
    result = _call_tool_fn(
        server_module.calculate_flight_distance,
        from_location="EGTF",
        to_location="LFPT",
    )
    assert result["found"] is True
    assert result["distance_nm"] > 0



def test_server_near_location_restaurant_true_matches_vicinity(server_module):
    """Regression: restaurant=true must not return airports whose data says 'none'."""
    as_bool = _call_tool_fn(
        server_module.find_airports_near_location,
        location_query="ENRY", max_distance_nm=60, max_results=30,
        filters={"restaurant": True},
    )
    as_level = _call_tool_fn(
        server_module.find_airports_near_location,
        location_query="ENRY", max_distance_nm=60, max_results=30,
        filters={"restaurant": "vicinity"},
    )
    assert [a["ident"] for a in as_bool["airports"]] == [a["ident"] for a in as_level["airports"]]
    for airport in as_bool["airports"]:
        assert airport["matched"]["restaurant"] in ("at_airport", "vicinity")
    assert as_bool["filter_profile"]["restaurant"] == "vicinity"


def test_server_filter_warnings(server_module):
    result = _call_tool_fn(
        server_module.find_airports_near_location,
        location_query="LFPN", max_distance_nm=30,
        filters={"restaurant": "maybe", "customs": True},
    )
    assert len(result["filter_warnings"]) == 2


def test_server_near_route_include_fields(server_module):
    result = _call_tool_fn(
        server_module.find_airports_near_route,
        from_location="EGTF", to_location="LFMD", max_distance_nm=30, max_results=3,
        filters={"point_of_entry": True, "max_hours_notice": 24},
        include_fields=["302", "Restaurants", "not a field"],
    )
    assert result["airports"]
    for airport in result["airports"]:
        assert airport["matched"] == {"point_of_entry": True}
        assert set(airport["aip_fields"]) == {"Customs and immigration", "Restaurants"}
    assert result["field_warnings"]
    assert result["filter_profile"]["max_hours_notice"] == 24
    # The map payload is not repeated to the MCP client
    assert "visualization" not in result


def test_server_query_aip_fields_contains(server_module):
    result = _call_tool_fn(
        server_module.query_aip_fields,
        field="Customs and immigration", icao_prefix="LF", contains="H24",
    )
    assert result["airports"]
    assert all("h24" in a["value"].lower() for a in result["airports"])

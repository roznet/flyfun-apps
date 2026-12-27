"""The procedures API finds each procedure's airport, and the notification statistics accept rows without a type."""

import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_server_dir = Path(__file__).resolve().parents[2] / "web" / "server"
if str(_server_dir) not in sys.path:
    sys.path.insert(0, str(_server_dir))

from euro_aip.models.airport import Airport
from euro_aip.models.euro_aip_model import EuroAipModel
from euro_aip.models.procedure import Procedure

from api import notifications, procedures
from shared.ga_notification_agent.service import NotificationService


@pytest.fixture
def client(monkeypatch):
    model = EuroAipModel()
    for icao in ("EGLL", "LFPG"):
        airport = Airport(ident=icao, name=f"{icao} name")
        # Same names at both airports: only the owning airport tells them apart.
        for kind in ("approach", "departure", "arrival"):
            airport.add_procedure(Procedure(
                name=f"{kind} 09L", procedure_type=kind, runway_ident="09L",
                approach_type="ILS" if kind == "approach" else None,
            ))
        model.add_airport(airport)
    monkeypatch.setattr(procedures, "model", model)
    app = FastAPI()
    app.include_router(procedures.router, prefix="/api/procedures")
    app.include_router(notifications.router)
    return TestClient(app)


@pytest.mark.parametrize("path,per_airport", [
    ("/", 3), ("/approaches", 1), ("/departures", 1), ("/arrivals", 1),
])
def test_procedures_carry_their_airport(client, path, per_airport):
    rows = client.get(f"/api/procedures{path}").json()
    assert sorted(r["airport_ident"] for r in rows) == ["EGLL"] * per_airport + ["LFPG"] * per_airport
    assert all(r["airport_name"] == f"{r['airport_ident']} name" for r in rows)

    rows = client.get(f"/api/procedures{path}", params={"airport": "lfpg"}).json()
    assert [r["airport_ident"] for r in rows] == ["LFPG"] * per_airport
    assert client.get(f"/api/procedures{path}", params={"airport": "ZZZZ"}).json() == []


def test_notification_statistics_with_untyped_rows(client, monkeypatch, tmp_path):
    db = tmp_path / "n.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE ga_notification_requirements (notification_type TEXT, confidence REAL, hours_notice INT)")
        conn.executemany("INSERT INTO ga_notification_requirements VALUES (?, ?, ?)",
                         [("h24", 0.9, None), (None, 0.5, 24), (None, 0.7, 48)])
    service = NotificationService(db_path=str(db))
    monkeypatch.setattr(notifications, "_notification_service", service)
    r = client.get("/api/notifications/stats/summary")
    assert r.status_code == 200
    assert r.json()["by_type"] == {"unknown": 2, "h24": 1}


@pytest.mark.parametrize("environment,status", [("production", 404), ("development", 200)])
def test_api_docs_only_outside_production(environment, status):
    from config_helpers import api_docs_kwargs

    client = TestClient(FastAPI(**api_docs_kwargs(environment)))
    assert {client.get(p).status_code for p in ("/docs", "/redoc", "/openapi.json")} == {status}

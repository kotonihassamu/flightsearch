import json
from datetime import date, time
from flightdeal.history import export
from flightdeal.models import Flight, RouteConfig, RouteResult, WeekendDates


def test_archive_keeps_unnotified_observations_and_partial_route(tmp_path, monkeypatch):
    day = date(2026, 12, 19)
    back = date(2026, 12, 20)
    route = RouteConfig("CTS", "札幌", 20000, 15000, True)
    wk = WeekendDates(day, back, 1)
    flight = Flight("HND", "CTS", day, "Test", time(8), time(10), 9000)
    no_match = RouteResult(route, wk, observed_outbound=[flight], observed_inbound=[])
    failed = RouteResult(route, wk, error="fetch failed", observed_outbound=[flight])
    path = tmp_path / "history.json"
    monkeypatch.setenv("FLIGHTDEAL_HISTORY_PATH", str(path))
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    export([(route, day, back, no_match), (route, day, back, failed)],
           mode="scheduled", origin="HND", conditions={"outbound_arrive_by": time(7)})
    data = json.loads(path.read_text())
    assert data["run_id"] == "123"
    assert data["status"] == "partial_failure"
    assert data["routes"][0]["outbound"][0]["price"] == 9000
    assert data["routes"][0]["inbound"] == []
    assert data["routes"][1]["inbound"] is None
    assert data["conditions"]["outbound_arrive_by"] == "07:00:00"

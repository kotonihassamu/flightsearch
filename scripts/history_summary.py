"""Make route-level summaries for analysis; retain all normalized observations in JSON."""
import json
import statistics
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo


def rows(payload):
    observed = datetime.fromisoformat(payload["search_started_at"]).astimezone(ZoneInfo("Asia/Tokyo")).date()
    for route in payload["routes"]:
        result = [payload["run_id"], observed.isoformat(), payload["mode"], payload["origin"],
                  route["destination"], route["out_date"], route["back_date"],
                  (date.fromisoformat(route["out_date"]) - observed).days, route["status"]]
        for direction in ("outbound", "inbound"):
            flights = route[direction]
            prices = sorted(f["price"] for f in (flights or []))
            cheapest = min(flights or [], key=lambda f: f["price"], default={})
            result += [None if flights is None else len(flights), min(prices, default=None),
                       statistics.median(prices) if prices else None,
                       cheapest.get("airline"), cheapest.get("flight_number"), cheapest.get("depart_time")]
        yield [*result, route["cheapest_total_jpy"]]


if __name__ == "__main__":
    print(json.dumps(list(rows(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")))), ensure_ascii=False))

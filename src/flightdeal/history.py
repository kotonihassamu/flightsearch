"""Opt-in, local JSON export of flight observations (no external writes)."""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict
from datetime import date, datetime, time, timezone
from pathlib import Path


def export(routes, *, mode, origin, conditions, started_at=None):
    target = os.environ.get("FLIGHTDEAL_HISTORY_PATH")
    if not target:
        return
    timestamp = started_at or datetime.now(timezone.utc).isoformat()
    run_id = os.environ.get("GITHUB_RUN_ID") or str(uuid.uuid4())
    rows = []
    for route, out_date, back_date, result in routes:
        rows.append({
            "destination": route.iata,
            "out_date": out_date,
            "back_date": back_date,
            "status": "failed" if result.failed else ("matched" if result.combinations else "no_match"),
            "outbound": None if result.observed_outbound is None else [asdict(f) for f in result.observed_outbound],
            "inbound": None if result.observed_inbound is None else [asdict(f) for f in result.observed_inbound],
            "cheapest_total_jpy": getattr(result, "cheapest_total", None) if mode != "manual" else (result.best.total_price if result.best else None),
        })
    failures = sum(row["status"] == "failed" for row in rows)
    payload = {
        "schema_version": 1, "run_id": run_id, "mode": mode,
        "search_started_at": timestamp, "exported_at": datetime.now(timezone.utc).isoformat(),
        "origin": origin, "currency": "JPY", "conditions": conditions,
        "status": ("no_routes" if not rows else "all_failed" if failures == len(rows) else
                   "partial_failure" if failures else "completed"),
        "routes": rows,
    }
    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temp.write_text(json.dumps(payload, ensure_ascii=False, default=_iso) + "\n", encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _iso(value):
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    raise TypeError(f"Unsupported history type: {type(value).__name__}")

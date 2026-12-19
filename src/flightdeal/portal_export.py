"""Source-free key handling and encrypted transport for the existing search result."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from . import filters, history
from .search_link import oneway_url


def identity(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def build(record,result,cfg,selected,*,notify_enabled):
    rule=identity([cfg.rank_thresholds,cfg.baggage_surcharge_oneway,
        cfg.lcc_airlines,cfg.fsc_airlines,cfg.carry_on_free_airlines,
        [[d.iata,d.market_price,d.max_price] for d in cfg.enabled_destinations],
        cfg.notify_top_n_per_route,cfg.notify_max_total,
        (Path(__file__).parent/"ranking.py").read_text(encoding="utf-8"),
        (Path(__file__).parent/"pricing.py").read_text(encoding="utf-8")])
    routes=[]
    observations=[]
    for r in result.results:
        observed=r.inbound_observed_at or r.outbound_observed_at or record["saved_at"]
        route_id=f"{cfg.origin}-{r.route.iata}:{r.weekend.saturday}:{r.weekend.sunday}"
        routes.append(dict(route_id=route_id,destination=r.route.iata,name=r.route.name,
            out_date=r.weekend.saturday.isoformat(),return_date=r.weekend.sunday.isoformat(),
            status="failed" if r.failed else "ok",observed_at=observed,
            warning_code="fetch_failed" if r.failed else None))
        for direction,flights,at in (
            ("outbound",filters.filter_outbound(r.outbound_flights,cfg.time_filter.outbound_arrive_by),r.outbound_observed_at),
            ("return",filters.filter_return(r.inbound_flights,cfg.time_filter.return_depart_after),r.inbound_observed_at)):
            for f in flights:
                item=dict(run_id=record["run_id"],observed_at=at or observed,route_id=route_id,
                          direction=direction,flight=history.flight_dict(f),currency="JPY")
                item["observation_id"]=identity(item)
                observations.append(item)
    candidates=[]
    route_times={r["route_id"]:r["observed_at"] for r in routes}
    for c in selected:
        out,ret=c.outbound,c.inbound
        route_id=f"{cfg.origin}-{c.route.iata}:{c.weekend.saturday}:{c.weekend.sunday}"
        item=dict(route_id=route_id,rank=c.rank.value,origin=out.origin,destination=out.destination,
            destination_name=c.route.name,out_date=c.weekend.saturday.isoformat(),return_date=c.weekend.sunday.isoformat(),
            total_yen=c.total_price,market_yen=c.route.market_price,currency="JPY",
            price_unit="往復（片道2便合算・手荷物補正込み）",observed_at=route_times[route_id],
            reason=f"相場比{round(c.discount_rate*100)}%安・既存{c.rank.value}判定",
            outbound=history.flight_dict(out),inbound=history.flight_dict(ret),
            outbound_surcharge=c.outbound_surcharge,inbound_surcharge=c.inbound_surcharge,
            provisional_surcharge=c.provisional_surcharge,
            outbound_search_url=oneway_url(out.origin,out.destination,c.weekend.saturday),
            inbound_search_url=oneway_url(ret.origin,ret.destination,c.weekend.sunday))
        item["candidate_id"]=identity([route_id,item["outbound"],item["inbound"],rule])
        candidates.append(item)
    web=dict(schema_version=1,run_id=record["run_id"],started_at=record["started_at"],
        completed_at=record["saved_at"],status=record["status"],dry_run=record["dry_run"],
        notify_enabled=notify_enabled,rule_version=rule,conditions={**record["conditions"],"notify_max_total":cfg.notify_max_total},
        routes=routes,candidates=candidates)
    observations=list({row['observation_id']:row for row in observations}.values())
    return dict(schema="personal-portal-flight/1",web=web,history=record,oneway_observations=observations)


def save(record,result,cfg,selected,*,notify_enabled):
    key=os.environ.get("PORTAL_EXPORT_KEY")
    if not key:
        return None
    from cryptography.fernet import Fernet
    payload=build(record,result,cfg,selected,notify_enabled=notify_enabled)
    encrypted=Fernet(key.encode()).encrypt(json.dumps(payload,ensure_ascii=False,separators=(",", ":")).encode())
    directory=Path(os.environ.get("PORTAL_EXPORT_DIR","portal-transfer"))
    directory.mkdir(parents=True,exist_ok=True)
    target=directory/(record["run_id"]+".fernet")
    temporary=target.with_suffix(".pending")
    temporary.write_bytes(encrypted)
    temporary.replace(target)
    return target

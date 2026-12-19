import json
from dataclasses import replace
from datetime import date
from cryptography.fernet import Fernet

from flightdeal import formatter,history,pipeline,portal_export
from flightdeal.fetchers.stub import StubFetcher
from flightdeal.main import main


def result(cfg):
    cfg=replace(cfg,search=replace(cfg.search,sleep_between_searches=(0,0),retry_wait_seconds=0))
    run=pipeline.run(StubFetcher(),cfg,today=date(2026,7,27))
    record=history.build_scheduled_record(run,cfg,started=history.now_jst(),today=date(2026,7,27),dry_run=True,fetcher="stub")
    return cfg,run,record


def test_same_selection_as_line(cfg):
    cfg,run,record=result(cfg)
    selected=formatter.select_for_notification(run,2)
    bundle=portal_export.build(record,run,cfg,selected,notify_enabled=False)
    assert [r["total_yen"] for r in bundle["web"]["candidates"]]==[c.total_price for c in selected]
    assert formatter.format_run(run,max_total=2)==formatter.format_run(run,max_total=2,selected=selected)


def test_oneway_observations_are_time_filtered_and_not_ranked(cfg):
    cfg,run,record=result(cfg)
    bundle=portal_export.build(record,run,cfg,[],notify_enabled=False)
    assert bundle["oneway_observations"]
    for row in bundle["oneway_observations"]:
        assert "rank" not in row
        assert row["observed_at"]
        if row["direction"]=="outbound":
            assert row["flight"]["arrive"] <= cfg.time_filter.outbound_arrive_by.strftime('%H:%M')
        else:
            assert row["flight"]["depart"] >= cfg.time_filter.return_depart_after.strftime('%H:%M')

def test_duplicate_raw_flight_is_one_observation(cfg):
    cfg,run,record=result(cfg)
    r=run.results[0]
    r.outbound_flights+=r.outbound_flights[:1]
    bundle=portal_export.build(record,run,cfg,[],notify_enabled=False)
    ids=[row['observation_id'] for row in bundle['oneway_observations']]
    assert len(ids)==len(set(ids))


def test_encrypted_handoff_roundtrip(tmp_path,monkeypatch,cfg):
    cfg,run,record=result(cfg)
    key=Fernet.generate_key()
    monkeypatch.setenv("PORTAL_EXPORT_KEY",key.decode())
    monkeypatch.setenv("PORTAL_EXPORT_DIR",str(tmp_path))
    target=portal_export.save(record,run,cfg,formatter.select_for_notification(run,2),notify_enabled=False)
    raw=target.read_bytes()
    assert b'"history"' not in raw
    data=json.loads(Fernet(key).decrypt(raw))
    assert data["web"]["run_id"]==record["run_id"]
    assert data["history"]["run_id"]==record["run_id"]
    assert key.decode() not in json.dumps(data)


def test_no_notify_does_not_build_notifier(monkeypatch):
    def fail(*args,**kwargs):
        raise AssertionError("notifier must not be constructed")
    monkeypatch.setattr("flightdeal.main.build_notifier",fail)
    assert main(["--dry-run","--no-notify","--today","2026-07-27"])==0


def test_export_failure_does_not_block_existing_notification(monkeypatch):
    monkeypatch.setattr(portal_export,"save",lambda *a,**kw:(_ for _ in ()).throw(OSError("test")))
    assert main(["--dry-run","--today","2026-07-27"])==0

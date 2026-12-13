"""検索履歴の保存（Issue #2）のテスト。外部接続は行わない。"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

import pytest

from flightdeal import history, main as main_mod, onedrive, pipeline
from flightdeal.fetchers.stub import StubFetcher
from flightdeal.main import main

TODAY = date(2026, 7, 27)  # 第1週末は 8/1(土)・8/2(日)
STARTED = datetime(2026, 7, 27, 6, 10, 12, tzinfo=history.JST)


@pytest.fixture
def fast_cfg(cfg):
    search = replace(cfg.search, sleep_between_searches=(0, 0), retry_wait_seconds=0)
    return replace(cfg, search=search)


@pytest.fixture
def local_env(monkeypatch):
    """GitHub Actions 以外での実行を再現する。"""
    for key in ("GITHUB_ACTIONS", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def gh_env(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "987654321")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "repository_dispatch")


def _record(fast_cfg, fetcher=None, dry_run=False):
    result = pipeline.run(fetcher or StubFetcher(), fast_cfg, today=TODAY)
    return history.build_scheduled_record(
        result, fast_cfg, started=STARTED, today=TODAY, dry_run=dry_run, fetcher="stub"
    )


# --- 記録の中身 ---------------------------------------------------------------


def test_record_keeps_all_fetched_flights_not_only_notified(fast_cfg, local_env):
    rec = _record(fast_cfg)
    hij = next(r for r in rec["routes"] if r["iata"] == "HIJ")

    # 通知用の上位N件だけでなく、取得した全便（時間帯フィルター前）が残る
    assert hij["outbound_count"] == len(hij["outbound_flights"]) > 0
    assert hij["inbound_count"] == len(hij["inbound_flights"]) > 0
    assert len(hij["outbound_flights"]) >= len(hij["combinations"])

    f = hij["outbound_flights"][0]
    assert set(f) >= {"origin", "destination", "date", "airline", "depart", "arrive", "price"}
    assert f["date"] == "2026-08-01"
    assert hij["out_date"] == "2026-08-01" and hij["back_date"] == "2026-08-02"

    c = hij["combinations"][0]
    assert {"total_price", "rank", "discount_rate", "outbound", "inbound"} <= set(c)


def test_record_has_run_metadata_and_conditions(fast_cfg, local_env):
    rec = _record(fast_cfg)
    assert rec["schema"] == history.SCHEMA
    assert rec["kind"] == "scheduled"
    assert rec["started_at"] == "2026-07-27T06:10:12+09:00"
    assert rec["trigger"] == {"source": "local"}
    assert rec["conditions"]["routes"] == ["HIJ", "MYJ"]
    assert rec["conditions"]["time_filter"]["outbound_arrive_by"] == "11:00"
    assert rec["summary"]["flights_observed"] > 0
    json.dumps(rec, ensure_ascii=False)  # JSON にできること


def test_status_partial_and_all_failed(fast_cfg, local_env):
    partial = _record(fast_cfg, StubFetcher(fail_routes={"HND-HIJ"}))
    assert partial["status"] == "partial"
    hij = next(r for r in partial["routes"] if r["iata"] == "HIJ")
    assert hij["status"] == "failed" and hij["error"]

    failed = _record(fast_cfg, StubFetcher(fail_routes={"HND-HIJ", "HND-MYJ"}))
    assert failed["status"] == "all_failed"


def test_status_no_deal_is_distinguished_from_failure(fast_cfg, local_env):
    # 上限価格を極端に下げ、取得は成功するが通知対象が0件の状態を作る
    cheap = replace(
        fast_cfg,
        destinations=[replace(d, market_price=1000, max_price=500) for d in fast_cfg.destinations],
    )
    rec = _record(cheap)
    assert rec["status"] == "no_deal"
    assert rec["summary"]["notifiable"] == 0
    assert rec["summary"]["flights_observed"] > 0  # 観測そのものは残る


def test_record_contains_no_credentials(fast_cfg, local_env, monkeypatch):
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "secret-token-value-xyz")
    monkeypatch.setenv("LINE_TO_USER_ID", "U0123456789abcdef0123456789abcdef")
    raw = history.serialize(_record(fast_cfg)).decode("utf-8")
    assert "secret-token-value-xyz" not in raw
    assert "U0123456789abcdef0123456789abcdef" not in raw


# --- ファイル名・重複防止 ------------------------------------------------------


def test_github_run_id_makes_path_stable_for_retries(fast_cfg, gh_env):
    a = _record(fast_cfg)
    b = _record(fast_cfg)
    # 同じ実行（同じ run_id / attempt / 開始時刻）の再試行は同じファイルになる＝重複しない
    assert history.relative_path(a) == history.relative_path(b)
    assert a["run_id"] == "20260727-061012_scheduled_gh987654321-1"
    assert a["trigger"]["event"] == "repository_dispatch"


def test_rerun_attempt_is_a_separate_observation(fast_cfg, gh_env, monkeypatch):
    first = _record(fast_cfg)
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    second = _record(fast_cfg)
    # Re-run は別時点の観測。上書きしない
    assert history.relative_path(first) != history.relative_path(second)


def test_dry_run_goes_to_separate_folder(fast_cfg, local_env):
    rec = _record(fast_cfg, dry_run=True)
    path = history.relative_path(rec)
    assert path.parts[:3] == ("_dryrun", "2026", "07")
    assert not history.relative_path(_record(fast_cfg)).parts[0].startswith("_")


def test_save_local_writes_readable_json(fast_cfg, local_env, tmp_path):
    rec = _record(fast_cfg)
    path = history.save_local(rec, base_dir=tmp_path)
    assert path is not None and path.exists()
    assert path.relative_to(tmp_path).parts[:2] == ("2026", "07")
    assert json.loads(path.read_text(encoding="utf-8"))["run_id"] == rec["run_id"]
    assert not list(tmp_path.rglob("*.tmp"))


def test_save_local_failure_returns_none(fast_cfg, local_env, tmp_path):
    blocker = tmp_path / "blocked"
    blocker.write_text("x")  # ファイルなのでディレクトリを作れない
    assert history.save_local(_record(fast_cfg), base_dir=blocker) is None


# --- main との統合 -------------------------------------------------------------


def _history_files() -> list[Path]:
    return list(Path(os.environ["FLIGHTDEAL_HISTORY_DIR"]).rglob("*.json"))


def test_main_dry_run_saves_history(local_env):
    before = set(_history_files())
    assert main(["--dry-run", "--today", "2026-07-27"]) == 0
    new = set(_history_files()) - before
    assert len(new) == 1
    rec = json.loads(next(iter(new)).read_text(encoding="utf-8"))
    assert rec["dry_run"] is True and rec["kind"] == "scheduled"


def test_history_is_saved_even_if_notification_fails(local_env, monkeypatch):
    class BrokenNotifier:
        name = "broken"

        def send(self, text):
            raise RuntimeError("LINE down")

    monkeypatch.setattr(main_mod, "build_notifier", lambda name: BrokenNotifier())
    before = set(_history_files())
    assert main(["--dry-run", "--today", "2026-07-27"]) == 3  # 通知失敗
    assert len(set(_history_files()) - before) == 1  # それでも履歴は残る


def test_history_failure_does_not_break_notification(local_env, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(history, "build_scheduled_record", boom)
    assert main(["--dry-run", "--today", "2026-07-27"]) == 0


# --- OneDrive -----------------------------------------------------------------


class FakeResponse:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self._body = body or {}
        self.headers = headers or {}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


@pytest.fixture
def od_env(monkeypatch, tmp_path, local_env):
    monkeypatch.delenv("FLIGHTDEAL_ONEDRIVE", raising=False)
    monkeypatch.setenv("ONEDRIVE_CLIENT_ID", "client-id")
    monkeypatch.setenv("ONEDRIVE_REFRESH_TOKEN", "old-refresh-token")
    monkeypatch.setenv("ONEDRIVE_HISTORY_DIR", "/個人/フライト検索/history/")
    out = tmp_path / "new_token"
    monkeypatch.setenv("ONEDRIVE_TOKEN_OUT", str(out))
    monkeypatch.setattr(onedrive.time, "sleep", lambda s: None)
    return out


def test_onedrive_skipped_when_not_configured(fast_cfg, local_env, monkeypatch):
    monkeypatch.delenv("ONEDRIVE_REFRESH_TOKEN", raising=False)
    monkeypatch.delenv("FLIGHTDEAL_ONEDRIVE", raising=False)
    calls = []
    monkeypatch.setattr(onedrive.requests, "request", lambda *a, **k: calls.append(a))
    assert onedrive.upload_record(_record(fast_cfg)) is False
    assert calls == []


def test_onedrive_off_switch_wins(fast_cfg, od_env, monkeypatch):
    monkeypatch.setenv("FLIGHTDEAL_ONEDRIVE", "off")
    assert onedrive.is_configured() is False


def test_onedrive_upload_refreshes_token_and_replaces_same_path(fast_cfg, od_env, monkeypatch):
    calls = []

    def fake(method, url, **kw):
        calls.append((method, url, kw))
        if "oauth2" in url:
            assert kw["data"]["refresh_token"] == "old-refresh-token"
            return FakeResponse(200, {"access_token": "acc", "refresh_token": "new-refresh"})
        return FakeResponse(201, {"size": len(kw["data"])})

    monkeypatch.setattr(onedrive.requests, "request", fake)
    rec = _record(fast_cfg)
    assert onedrive.upload_record(rec) is True

    method, url, kw = calls[1]
    assert method == "PUT"
    assert "conflictBehavior=replace" in url
    assert url.startswith(f"{onedrive.GRAPH}/me/drive/root:/%E5%80%8B%E4%BA%BA/")  # 「個人」
    assert url.split("?")[0].endswith(f"/2026/07/{rec['run_id']}.json:/content")
    assert kw["headers"]["Authorization"] == "Bearer acc"
    assert json.loads(kw["data"])["run_id"] == rec["run_id"]
    # 新しいリフレッシュトークンは Secrets 更新用にファイルへ
    assert od_env.read_text(encoding="utf-8") == "new-refresh"


def test_onedrive_token_failure_is_not_raised_and_not_logged(fast_cfg, od_env, monkeypatch, caplog):
    monkeypatch.setattr(
        onedrive.requests,
        "request",
        lambda method, url, **kw: FakeResponse(
            400, {"error": "invalid_grant", "error_description": "expired"}
        ),
    )
    with caplog.at_level("INFO"):
        assert onedrive.upload_record(_record(fast_cfg)) is False
    failed = [r for r in caplog.records if r.getMessage() == "onedrive_upload_failed"]
    assert failed and "invalid_grant" in failed[0].error  # 原因はログに残る
    dumped = " ".join(str(vars(r)) for r in caplog.records)
    assert "old-refresh-token" not in dumped  # トークンは残さない


def test_onedrive_retries_on_server_error(fast_cfg, od_env, monkeypatch):
    responses = iter(
        [
            FakeResponse(200, {"access_token": "acc"}),
            FakeResponse(503),
            FakeResponse(201, {"size": 1}),
        ]
    )
    monkeypatch.setattr(onedrive.requests, "request", lambda *a, **k: next(responses))
    assert onedrive.upload_record(_record(fast_cfg)) is True


def test_history_save_reports_upload_result(fast_cfg, od_env, monkeypatch, tmp_path):
    monkeypatch.setenv("FLIGHTDEAL_HISTORY_DIR", str(tmp_path / "h"))
    monkeypatch.setattr(onedrive, "upload_record", lambda rec: True)
    local, uploaded = history.save(_record(fast_cfg))
    assert local is not None and local.exists() and uploaded is True

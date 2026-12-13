"""検索履歴の保存（Issue #2）。

定期実行（main.py）・手動検索（scripts/search.py）の結果を、1実行＝1ファイルの
JSON として残す。あとから日付・路線・価格で参照・分析するための原本。

方針:
    - 通知と保存は分離する。保存は通知より先に行い、通知に失敗しても履歴は残る。
    - 保存は best-effort。ここでの失敗が検索・通知を止めてはいけない。
    - 通知対象外の便も記録する（取得した全便＝価格観測そのもの）。
    - 正常0件・一部失敗・全失敗を status で区別する。
    - 認証情報や通知先の識別子（LINE の userId 等）は保存しない。
    - 別時点の観測は上書きしない。ファイル名に取得時刻と実行IDを含める。
      GitHub Actions の「Re-run」は新しい観測なので attempt 番号で別ファイルになる。
      同じ実行内でのアップロード再試行は同じファイル名になり、重複しない。

保存先:
    ローカル: `FLIGHTDEAL_HISTORY_DIR`（既定 `./history/`）配下の YYYY/MM/
    OneDrive: onedrive.py が同じ相対パスでアップロードする（設定時のみ）
"""

from __future__ import annotations

import json
import logging
import os
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from .models import Combination, Flight, RouteResult, RunResult

log = logging.getLogger(__name__)

SCHEMA = "flightdeal.history/1"
ENV_DIR = "FLIGHTDEAL_HISTORY_DIR"
DEFAULT_DIR = "history"

# zoneinfo は Windows では tzdata が無いと使えないため固定オフセットにする（JSTは夏時間なし）
JST = timezone(timedelta(hours=9), name="JST")


def now_jst() -> datetime:
    return datetime.now(JST)


def history_dir() -> Path:
    return Path(os.environ.get(ENV_DIR) or DEFAULT_DIR)


def make_run_id(kind: str, started: datetime) -> str:
    """実行IDを作る。ファイル名にもそのまま使う。

    例: 20261213-061012_scheduled_gh1234567890-1
        20261213-120455_manual_local-3fa2c1
    """
    stamp = started.astimezone(JST).strftime("%Y%m%d-%H%M%S")
    gh_run = os.environ.get("GITHUB_RUN_ID")
    if gh_run:
        attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
        suffix = f"gh{gh_run}-{attempt}"
    else:
        suffix = f"local-{secrets.token_hex(3)}"
    return f"{stamp}_{kind}_{suffix}"


def relative_path(record: dict[str, Any]) -> PurePosixPath:
    """保存先の相対パス（ローカル・OneDrive 共通）。

    dry-run（StubFetcher のダミーデータ）は本番の履歴と混ざらないよう `_dryrun/` に分ける。
    """
    started = datetime.fromisoformat(record["started_at"])
    base = PurePosixPath("_dryrun") if record.get("dry_run") else PurePosixPath()
    return base / f"{started:%Y}" / f"{started:%m}" / f"{record['run_id']}.json"


def _trigger() -> dict[str, Any]:
    """何が起動したか。GitHub Actions 以外は local。"""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return {"source": "local"}
    return {
        "source": "github_actions",
        "workflow": os.environ.get("GITHUB_WORKFLOW"),
        "event": os.environ.get("GITHUB_EVENT_NAME"),
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
    }


# ---------------------------------------------------------------------------
# 値の変換（dataclass -> JSON 化できる dict）
# ---------------------------------------------------------------------------


def flight_dict(f: Flight) -> dict[str, Any]:
    return {
        "origin": f.origin,
        "destination": f.destination,
        "date": f.flight_date.isoformat(),
        "airline": f.airline,
        "flight_number": f.flight_number,
        "depart": f.depart_time.strftime("%H:%M"),
        "arrive": f.arrive_time.strftime("%H:%M"),
        "price": f.price,
        "carry_on_included": f.carry_on_included,
    }


def combination_dict(c: Combination) -> dict[str, Any]:
    return {
        "outbound": flight_dict(c.outbound),
        "inbound": flight_dict(c.inbound),
        "outbound_surcharge": c.outbound_surcharge,
        "inbound_surcharge": c.inbound_surcharge,
        "total_price": c.total_price,
        "rank": c.rank.value,
        "discount_rate": round(c.discount_rate, 4),
        "provisional_surcharge": c.provisional_surcharge,
    }


@dataclass
class RouteRecord:
    """1路線（・1週末）分。定期と手動で共通の形にそろえる。"""

    iata: str
    name: str
    market_price: int
    max_price: int
    out_date: date
    back_date: date
    error: str | None
    outbound_flights: list[Flight]
    inbound_flights: list[Flight]
    combinations: list[Combination]
    weekend_index: int | None = None
    excluded_count: int = 0
    cheapest_total: int | None = None

    def to_dict(self) -> dict[str, Any]:
        if self.error is not None:
            status = "failed"
        elif self.combinations:
            status = "ok"
        else:
            status = "no_result"
        return {
            "iata": self.iata,
            "name": self.name,
            "market_price": self.market_price,
            "max_price": self.max_price,
            "out_date": self.out_date.isoformat(),
            "back_date": self.back_date.isoformat(),
            "weekend_index": self.weekend_index,
            "status": status,
            "error": self.error,
            "outbound_count": len(self.outbound_flights),
            "inbound_count": len(self.inbound_flights),
            "excluded_count": self.excluded_count,
            "cheapest_total": self.cheapest_total,
            "combinations": [combination_dict(c) for c in self.combinations],
            "outbound_flights": [flight_dict(f) for f in self.outbound_flights],
            "inbound_flights": [flight_dict(f) for f in self.inbound_flights],
        }


def route_record_from_result(r: RouteResult) -> RouteRecord:
    return RouteRecord(
        iata=r.route.iata,
        name=r.route.name,
        market_price=r.route.market_price,
        max_price=r.route.max_price,
        out_date=r.weekend.saturday,
        back_date=r.weekend.sunday,
        weekend_index=r.weekend.index,
        error=r.error,
        outbound_flights=list(r.outbound_flights),
        inbound_flights=list(r.inbound_flights),
        combinations=list(r.combinations),
        excluded_count=r.excluded_count,
        cheapest_total=r.cheapest_total,
    )


def _overall_status(routes: list[RouteRecord], has_deal: bool) -> str:
    """正常0件・一部失敗・全失敗を区別する。"""
    if not routes:
        return "empty"
    failed = sum(1 for r in routes if r.error is not None)
    if failed == len(routes):
        return "all_failed"
    if failed:
        return "partial"
    return "ok" if has_deal else "no_deal"


def build_record(
    *,
    kind: str,
    started: datetime,
    routes: Iterable[RouteRecord],
    conditions: dict[str, Any],
    dry_run: bool,
    fetcher: str,
    has_deal: bool,
    elapsed_seconds: float | None = None,
) -> dict[str, Any]:
    """1実行分の記録を組み立てる。"""
    route_list = list(routes)
    status = _overall_status(route_list, has_deal)
    return {
        "schema": SCHEMA,
        "run_id": make_run_id(kind, started),
        "kind": kind,
        "status": status,
        "dry_run": dry_run,
        "fetcher": fetcher,
        "started_at": started.astimezone(JST).isoformat(timespec="seconds"),
        "saved_at": now_jst().isoformat(timespec="seconds"),
        "elapsed_seconds": elapsed_seconds,
        "trigger": _trigger(),
        "conditions": conditions,
        "summary": {
            "routes": len(route_list),
            "failed": sum(1 for r in route_list if r.error is not None),
            "flights_observed": sum(
                len(r.outbound_flights) + len(r.inbound_flights) for r in route_list
            ),
        },
        "routes": [r.to_dict() for r in route_list],
    }


def build_scheduled_record(
    result: RunResult,
    cfg,
    *,
    started: datetime,
    today: date,
    dry_run: bool,
    fetcher: str,
) -> dict[str, Any]:
    """定期実行（main.py）の記録。"""
    conditions = {
        "origin": cfg.origin,
        "base_date": today.isoformat(),
        "weekends_ahead": cfg.weekends_ahead,
        "time_filter": {
            "outbound_arrive_by": cfg.time_filter.outbound_arrive_by.strftime("%H:%M"),
            "return_depart_after": cfg.time_filter.return_depart_after.strftime("%H:%M"),
        },
        "routes": [d.iata for d in cfg.enabled_destinations],
        "notify_top_n_per_route": cfg.notify_top_n_per_route,
    }
    record = build_record(
        kind="scheduled",
        started=started,
        routes=[route_record_from_result(r) for r in result.results],
        conditions=conditions,
        dry_run=dry_run,
        fetcher=fetcher,
        has_deal=bool(result.notifiable),
        elapsed_seconds=result.elapsed_seconds,
    )
    record["summary"]["notifiable"] = len(result.notifiable)
    return record


# ---------------------------------------------------------------------------
# 保存
# ---------------------------------------------------------------------------


def serialize(record: dict[str, Any]) -> bytes:
    # 1行JSON。インデントなしでも AI・jq で読める。容量を抑えるため。
    return json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def save_local(record: dict[str, Any], base_dir: Path | None = None) -> Path | None:
    """ローカルに保存してパスを返す。失敗した場合は None（本処理は止めない）。"""
    path = (base_dir or history_dir()) / Path(*relative_path(record).parts)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_bytes(serialize(record))
        tmp.replace(path)  # 書きかけのファイルを残さない
    except OSError as e:
        log.warning("history_save_failed", extra={"path": str(path), "error": str(e)})
        return None
    log.info(
        "history_saved",
        extra={"path": str(path), "bytes": path.stat().st_size, "status": record["status"]},
    )
    return path


def save(record: dict[str, Any]) -> tuple[Path | None, bool]:
    """ローカル保存 → （設定されていれば）OneDrive へアップロード。

    どちらが失敗しても例外は投げない。
    Returns: (ローカルのパス or None, OneDrive にアップロードできたか)
    """
    local = save_local(record)
    uploaded = False
    try:
        from . import onedrive

        uploaded = onedrive.upload_record(record)
    except Exception as e:  # 想定外の例外も吸収する（通知を止めない）
        log.warning("onedrive_upload_unexpected_error", extra={"error": f"{type(e).__name__}: {e}"})
    return local, uploaded

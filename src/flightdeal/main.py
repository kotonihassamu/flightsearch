"""エントリポイント。

使い方:
    python -m flightdeal.main --status      実装状況（TODO一覧）を表示
    python -m flightdeal.main --dry-run     StubFetcher + コンソール通知で実行
    python -m flightdeal.main               config.json の設定どおりに実行

環境変数（要件4.4）:
    LINE_CHANNEL_ACCESS_TOKEN, LINE_TO_USER_ID
"""

from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import replace
from datetime import date, datetime, timezone

from .config import load_config
from .env import load_dotenv
from .fetchers import build_fetcher
from .logging_setup import setup_logging
from .notifiers import build_notifier

log = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="flightdeal", description="週末格安航空券 自動発見・通知")
    p.add_argument("--config", default=None, help="config.json のパス")
    p.add_argument("--dry-run", action="store_true", help="StubFetcher + コンソール通知で実行")
    p.add_argument("--today", default=None, help="基準日を上書き (YYYY-MM-DD)。週末算出のテスト用")
    p.add_argument("--status", action="store_true", help="実装状況（TODO一覧）を表示して終了")
    p.add_argument(
        "--fail-route",
        action="append",
        default=[],
        metavar="HND-HIJ",
        help="ドライラン時に指定区間を意図的に失敗させる（障害系の手動テスト用。複数指定可）",
    )
    p.add_argument(
        "--test-notify",
        action="store_true",
        help="検索せずテストメッセージだけ送る（LINE疎通確認用）",
    )
    p.add_argument("--verbose", action="store_true")
    return p


TEST_MESSAGE = (
    "【テスト送信】週末格安航空券システム\n"
    "この通知が届いていれば、LINEへの送信経路は正常です。\n"
    "（検索は実行していません）"
)


def send_test_notification(cfg, notifier_name: str) -> int:
    """通知経路だけを確認する（要件2 Phase 2 の 2-4 用）。"""
    notifier = build_notifier(notifier_name)
    try:
        notifier.send(TEST_MESSAGE)
    except Exception as e:
        log.error("test_notify_failed", extra={"notifier": notifier_name, "error": str(e)})
        print(f"\n送信に失敗しました: {e}")
        return 2

    log.info("test_notify_sent", extra={"notifier": notifier_name})
    print(f"\n{notifier_name} への送信に成功しました。")
    return 0


def print_status(config_path: str | None) -> int:
    """骨組みの実装状況を一覧表示する（開発の進捗確認用）。"""
    from . import status

    print(status.render(config_path))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(logging.DEBUG if args.verbose else logging.INFO)

    # .env があれば読み込む（既存の環境変数=GitHub Secrets が優先。要件4.4）
    load_dotenv()

    if args.status:
        return print_status(args.config)

    try:
        cfg = load_config(args.config)
    except (ValueError, KeyError, OSError) as e:
        # 設定ミスは検索を始める前に、読める形で止める（要件4.5）
        log.error("config_invalid", extra={"error": str(e)})
        print(f"\n設定ファイルに問題があります: {e}")
        print("config.json を確認してください（docs/テスト手順.md T4-4 参照）。")
        return 2

    fetcher_name = "stub" if args.dry_run else cfg.fetcher
    notifier_name = "console" if args.dry_run else cfg.notifier

    if args.test_notify:
        return send_test_notification(cfg, notifier_name)

    if args.fail_route and fetcher_name != "stub":
        print("--fail-route は --dry-run（StubFetcher）との併用時のみ有効です。")
        return 2

    if args.dry_run:
        # 外部サイトへ接続しないため、負荷抑制の待機は不要（要件4.3の対象外）
        cfg = replace(
            cfg, search=replace(cfg.search, sleep_between_searches=(0, 0), retry_wait_seconds=0)
        )

    today = date.fromisoformat(args.today) if args.today else date.today()

    log.info(
        "run_start",
        extra={
            "fetcher": fetcher_name,
            "notifier": notifier_name,
            "routes": [d.iata for d in cfg.enabled_destinations],
            "weekends_ahead": cfg.weekends_ahead,
            "today": today.isoformat(),
        },
    )

    from . import formatter, history, pipeline

    fetcher = build_fetcher(fetcher_name)
    if args.fail_route:
        fetcher.fail_routes = set(args.fail_route)  # StubFetcher のみ（上でガード済み）
        log.warning("failure_injected", extra={"segments": sorted(fetcher.fail_routes)})

    started_at = datetime.now(timezone.utc).isoformat()
    with fetcher:
        result = pipeline.run(fetcher, cfg, today=today)

    if not args.dry_run:
        try:
            history.export(
                ((r.route, r.weekend.saturday, r.weekend.sunday, r) for r in result.results),
                mode="scheduled", origin=cfg.origin, started_at=started_at,
                conditions={"base_date": today, "weekends_ahead": cfg.weekends_ahead,
                            "destinations": [r.iata for r in cfg.enabled_destinations],
                            "outbound_arrive_by": cfg.time_filter.outbound_arrive_by,
                            "return_depart_after": cfg.time_filter.return_depart_after},
            )
        except (OSError, ValueError, TypeError):
            log.exception("history_export_failed")

    notifier = build_notifier(notifier_name)

    if result.all_failed:
        # 要件4.3: サイレント障害防止。通知にも失敗しても、取得失敗の事実は必ず残す。
        log.error(
            "run_all_failed",
            extra={
                "routes": len(result.results),
                "errors": [r.error for r in result.results if r.error][:5],
            },
        )
        notified = _notify(notifier, formatter.format_failure(result))
        return 2 if notified else 3

    body = formatter.format_run(result, max_total=cfg.notify_max_total)
    if not body:
        log.info("run_no_deal", extra={"elapsed": result.elapsed_seconds})
        # 0件でも通知する設定なら「該当なし」を1通送る。
        # 通知が来ないと「止まっているのか条件に合わないのか」が利用者に分からないため。
        if cfg.notify_when_no_deal:
            if not _notify(notifier, formatter.format_no_deal(result)):
                return 3
        return 0

    if not _notify(notifier, body):
        return 3

    log.info(
        "run_done",
        extra={"notified": len(result.notifiable), "elapsed": result.elapsed_seconds},
    )
    return 0


def _notify(notifier, text: str) -> bool:
    """通知を送る。失敗しても例外を投げず False を返す。

    通知の失敗でスタックトレースを吐いて落ちると、本当の原因（取得失敗など）が
    ログに埋もれる。ここで受け止めて、原因が読める形にしてから終了コードで伝える。
    """
    try:
        notifier.send(text)
        return True
    except Exception as e:
        log.error("notify_failed", extra={"notifier": notifier.name, "error": str(e)})
        print(f"\n通知の送信に失敗しました: {e}")
        if "環境変数が未設定" in str(e):
            print(
                "  ローカル実行なら .env を確認、"
                "GitHub Actions なら Settings > Secrets and variables > Actions に\n"
                "  LINE_CHANNEL_ACCESS_TOKEN と LINE_TO_USER_ID を登録してください。"
            )
        # 送れなかった本文は標準出力に残す（通知が届かなくても内容は追える）
        print("--- 送信できなかった本文 ---")
        print(text)
        print("--------------------------")
        return False


if __name__ == "__main__":
    sys.exit(main())

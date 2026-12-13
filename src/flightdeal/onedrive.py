"""検索履歴を OneDrive（個人用 Microsoft アカウント）へアップロードする（Issue #2）。

GitHub Actions から PC の電源に関係なく保存するための経路。
Microsoft Graph の委任アクセス（リフレッシュトークン方式）を使う。

環境変数:
    ONEDRIVE_CLIENT_ID       Entra に登録したアプリのクライアントID（必須）
    ONEDRIVE_REFRESH_TOKEN   scripts/onedrive_login.py で取得したトークン（必須）
    ONEDRIVE_HISTORY_DIR     保存先フォルダ（ドライブのルートからの相対パス）
                             既定: flightdeal/history
    ONEDRIVE_TOKEN_OUT       新しいリフレッシュトークンを書き出すファイル（任意）
                             ワークフローがこれを読み Secrets を更新する（トークンの期限切れ防止）
    FLIGHTDEAL_ONEDRIVE=off  アップロードを無効化（テスト用）

CLIENT_ID か REFRESH_TOKEN が無ければ何もしない（ローカル保存のみ）。
アップロードは best-effort。失敗しても例外は投げず、ログに残すだけ。
トークンの値は絶対にログ・標準出力に出さない（要件4.4）。
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from urllib.parse import quote

import requests

from . import history

log = logging.getLogger(__name__)

TOKEN_URL = "https://login.microsoftonline.com/consumers/oauth2/v2.0/token"
GRAPH = "https://graph.microsoft.com/v1.0"
SCOPE = "Files.ReadWrite offline_access"
DEFAULT_REMOTE_DIR = "flightdeal/history"

SIMPLE_UPLOAD_LIMIT = 4 * 1024 * 1024  # これを超えたらアップロードセッション
CHUNK = 320 * 1024 * 10  # 3.2MB（320KiB の倍数である必要がある）
TIMEOUT = 60
RETRIES = 3


class OneDriveError(Exception):
    pass


def is_configured() -> bool:
    if os.environ.get("FLIGHTDEAL_ONEDRIVE", "").lower() == "off":
        return False
    return bool(os.environ.get("ONEDRIVE_CLIENT_ID") and os.environ.get("ONEDRIVE_REFRESH_TOKEN"))


def remote_dir() -> str:
    return (os.environ.get("ONEDRIVE_HISTORY_DIR") or DEFAULT_REMOTE_DIR).strip("/")


def _mask(value: str) -> None:
    """GitHub Actions のログに値が出ても伏字になるよう登録する。"""
    if os.environ.get("GITHUB_ACTIONS") == "true" and value:
        print(f"::add-mask::{value}", flush=True)


def _request(method: str, url: str, **kwargs) -> requests.Response:
    """429 / 5xx / 通信エラーは数回だけ再試行する。"""
    last: Exception | None = None
    for attempt in range(1, RETRIES + 1):
        try:
            resp = requests.request(method, url, timeout=TIMEOUT, **kwargs)
        except requests.RequestException as e:
            last = e
        else:
            if resp.status_code != 429 and resp.status_code < 500:
                return resp
            last = OneDriveError(f"HTTP {resp.status_code}")
            retry_after = resp.headers.get("Retry-After", "")
            if retry_after.isdigit():
                time.sleep(min(int(retry_after), 60))
                continue
        if attempt < RETRIES:
            time.sleep(2 ** attempt)
    raise OneDriveError(f"{method} に{RETRIES}回失敗しました: {last}")


def get_access_token() -> str:
    """リフレッシュトークンからアクセストークンを得る。

    新しいリフレッシュトークンが返ってきたら ONEDRIVE_TOKEN_OUT に書き出す。
    個人用アカウントのリフレッシュトークンは発行から90日で失効するため、
    使うたびに新しいものへ差し替えていけば期限切れにならない。
    """
    resp = _request(
        "POST",
        TOKEN_URL,
        data={
            "client_id": os.environ["ONEDRIVE_CLIENT_ID"],
            "grant_type": "refresh_token",
            "refresh_token": os.environ["ONEDRIVE_REFRESH_TOKEN"],
            "scope": SCOPE,
        },
    )
    if resp.status_code != 200:
        # エラー本文にトークンは含まれない（error / error_description のみ）
        try:
            body = resp.json()
            detail = f"{body.get('error')}: {str(body.get('error_description', ''))[:200]}"
        except ValueError:
            detail = resp.text[:200]
        raise OneDriveError(f"トークン更新に失敗 (HTTP {resp.status_code}) {detail}")

    data = resp.json()
    access = data["access_token"]
    _mask(access)

    new_refresh = data.get("refresh_token")
    out = os.environ.get("ONEDRIVE_TOKEN_OUT")
    if new_refresh and out:
        _mask(new_refresh)
        try:
            Path(out).write_text(new_refresh, encoding="utf-8")
        except OSError as e:
            log.warning("onedrive_token_out_failed", extra={"error": str(e)})
    return access


def _item_url(remote_path: str) -> str:
    encoded = "/".join(quote(part, safe="") for part in remote_path.split("/") if part)
    return f"{GRAPH}/me/drive/root:/{encoded}"


def upload_bytes(remote_path: str, content: bytes, access_token: str) -> dict:
    """ファイルを置く（同名は上書き＝同じ実行の再試行で重複しない）。"""
    headers = {"Authorization": f"Bearer {access_token}"}

    if len(content) <= SIMPLE_UPLOAD_LIMIT:
        resp = _request(
            "PUT",
            f"{_item_url(remote_path)}:/content?@microsoft.graph.conflictBehavior=replace",
            headers={**headers, "Content-Type": "application/json"},
            data=content,
        )
        if resp.status_code not in (200, 201):
            raise OneDriveError(f"アップロード失敗 (HTTP {resp.status_code}) {resp.text[:200]}")
        return resp.json()

    # 4MB 超はアップロードセッション（通常は発生しない想定）
    resp = _request(
        "POST",
        f"{_item_url(remote_path)}:/createUploadSession",
        headers=headers,
        json={"item": {"@microsoft.graph.conflictBehavior": "replace"}},
    )
    if resp.status_code != 200:
        raise OneDriveError(f"セッション作成失敗 (HTTP {resp.status_code}) {resp.text[:200]}")
    upload_url = resp.json()["uploadUrl"]  # 認証ヘッダーは付けない（URL自体に権限を含む）

    total = len(content)
    result: dict = {}
    for start in range(0, total, CHUNK):
        chunk = content[start : start + CHUNK]
        end = start + len(chunk) - 1
        r = _request(
            "PUT",
            upload_url,
            headers={"Content-Length": str(len(chunk)), "Content-Range": f"bytes {start}-{end}/{total}"},
            data=chunk,
        )
        if r.status_code not in (200, 201, 202):
            raise OneDriveError(f"分割アップロード失敗 (HTTP {r.status_code}) {r.text[:200]}")
        if r.status_code in (200, 201):
            result = r.json()
    return result


def upload_record(record: dict) -> bool:
    """履歴1件をアップロードする。未設定なら何もせず False。失敗しても例外は投げない。"""
    if not is_configured():
        log.info("onedrive_skipped", extra={"reason": "not_configured"})
        return False

    remote_path = f"{remote_dir()}/{history.relative_path(record).as_posix()}"
    try:
        token = get_access_token()
        item = upload_bytes(remote_path, history.serialize(record), token)
    except (OneDriveError, KeyError, ValueError) as e:
        log.error("onedrive_upload_failed", extra={"path": remote_path, "error": str(e)})
        return False

    log.info(
        "onedrive_uploaded",
        extra={"path": remote_path, "bytes": item.get("size"), "run_id": record.get("run_id")},
    )
    return True

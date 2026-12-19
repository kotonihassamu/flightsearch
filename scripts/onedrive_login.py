#!/usr/bin/env python3
"""OneDrive 保存用のリフレッシュトークンを取得する（初回の1回だけ）。

デバイスコード方式でサインインし、得たリフレッシュトークンを
ファイル（既定 onedrive_refresh_token.txt。.gitignore 済み）に書き出す。
トークンは画面には表示しない。

使い方:
    python scripts/onedrive_login.py --client-id <アプリのクライアントID>

その後:
    gh secret set ONEDRIVE_REFRESH_TOKEN < onedrive_refresh_token.txt
    （または GitHub の Settings > Secrets に貼り付け）
    登録できたらファイルは削除する。

手順の全体は docs/履歴の保存.md を参照。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import requests

AUTHORITY = "https://login.microsoftonline.com/consumers/oauth2/v2.0"
SCOPE = "Files.ReadWrite offline_access"


def main() -> int:
    p = argparse.ArgumentParser(description="OneDrive のリフレッシュトークンを取得する")
    p.add_argument("--client-id", required=True, help="Entra に登録したアプリのクライアントID")
    p.add_argument("--out", default="onedrive_refresh_token.txt", help="書き出し先")
    args = p.parse_args()

    r = requests.post(
        f"{AUTHORITY}/devicecode",
        data={"client_id": args.client_id, "scope": SCOPE},
        timeout=30,
    )
    if r.status_code != 200:
        print(f"デバイスコードの取得に失敗しました (HTTP {r.status_code}): {r.text[:300]}")
        print("クライアントIDと、アプリの「パブリック クライアント フローを許可」を確認してください。")
        return 1
    flow = r.json()

    print()
    print(flow.get("message") or f"{flow['verification_uri']} を開き、コード {flow['user_code']} を入力")
    print()
    print("※ 保存先にしたい OneDrive の個人用アカウントでサインインしてください。")
    print("待機中...", flush=True)

    interval = int(flow.get("interval", 5))
    deadline = time.monotonic() + int(flow.get("expires_in", 900))
    while time.monotonic() < deadline:
        time.sleep(interval)
        t = requests.post(
            f"{AUTHORITY}/token",
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "client_id": args.client_id,
                "device_code": flow["device_code"],
            },
            timeout=30,
        )
        body = t.json()
        if t.status_code == 200:
            token = body.get("refresh_token")
            if not token:
                print("リフレッシュトークンが返りませんでした（offline_access の許可を確認）。")
                return 1
            out = Path(args.out)
            out.write_text(token, encoding="utf-8")
            print(f"\n取得しました。書き出し先: {out.resolve()}")
            print("次のコマンドで GitHub に登録し、終わったらファイルを削除してください:")
            print(f"  gh secret set ONEDRIVE_REFRESH_TOKEN < {out}")
            return 0
        err = body.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        print(f"\nサインインに失敗しました: {err}: {body.get('error_description', '')[:300]}")
        return 1

    print("\n時間切れです。もう一度実行してください。")
    return 1


if __name__ == "__main__":
    sys.exit(main())

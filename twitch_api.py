import time
import re
import requests
from datetime import datetime

def extract_twitch_username(url: str) -> str:
    """TwitchのURLから配信者ユーザー名（login名）を抽出する"""
    url = url.strip().rstrip("/")
    match = re.search(r"twitch\.tv/([^/?#]+)", url)
    if match:
        return match.group(1).lower()
    return url.lower()

def get_twitch_app_token(client_id: str, client_secret: str) -> str:
    """Client IDとSecretからアプリアクセストークンを取得する"""
    url = "https://twitch.tv"
    params = {
        "client_id": client_id,
        "client_secret": client_secret,
        "grant_type": "client_credentials"
    }
    res = requests.post(url, params=params, timeout=10)
    res.raise_for_status()
    return res.json()["access_token"]

def get_twitch_user_id(username: str, headers: dict) -> str:
    """ユーザー名からTwitch内部の数値ユーザーIDを取得する"""
    url = "https://twitch.tv"
    res = requests.get(url, headers=headers, params={"login": username}, timeout=10)
    res.raise_for_status()
    data = res.json().get("data", [])
    if not data:
        raise ValueError(f"Twitchユーザー '{username}' が見つかりませんでした。")
    return data[0]["id"]

def fetch_twitch_data(
    channel_url: str,
    target_type: str,
    client_id: str,
    client_secret: str,
    max_results: int = 100,
    fetch_all: bool = False,
    progress_callback=None
) -> list:
    """Twitchからアーカイブまたはクリップを安全にページネーション取得する"""
    username = extract_twitch_username(channel_url)
    token = get_twitch_app_token(client_id, client_secret)
    headers = {
        "Client-ID": client_id,
        "Authorization": f"Bearer {token}"
    }
    user_id = get_twitch_user_id(username, headers)

    # 取得対象（アーカイブ or クリップ）に応じてエンドポイントとパラメータを切り替え
    if target_type == "アーカイブ":
        endpoint = "https://twitch.tv"
        params = {"user_id": user_id, "type": "archive", "first": 100}
    else:
        endpoint = "https://twitch.tv"
        params = {"broadcaster_id": user_id, "first": 100}

    results = []
    cursor = None

    while True:
        if cursor:
            params["after"] = cursor

        res = requests.get(endpoint, headers=headers, params=params, timeout=10)

        # レート制限（429）時は3秒待機してリトライ
        if res.status_code == 429:
            time.sleep(3.0)
            continue

        res.raise_for_status()
        payload = res.json()
        items = payload.get("data", [])

        for item in items:
            # 日付の整形（ISO形式 -> YYYY-MM-DD）
            raw_date = item.get("created_at", "")
            formatted_date = raw_date[:10] if len(raw_date) >= 10 else raw_date

            # カテゴリの取得（アーカイブはカテゴリ名が返らない仕様のため種類表記）
            category = item.get("game_id", "-") if target_type == "クリップ" else "アーカイブ配信"

            results.append({
                "タイトル": item.get("title", "無題"),
                "配信日": formatted_date,
                "カテゴリ": category,
                "URL": item.get("url", ""),
                "プラットフォーム": "Twitch"
            })

        if progress_callback:
            progress_callback(len(results))

        # 上限件数に達したら切り捨てて終了
        if not fetch_all and len(results) >= max_results:
            results = results[:max_results]
            break

        # 次のページがなければ終了
        cursor = payload.get("pagination", {}).get("cursor")
        if not cursor or not items:
            break

        # API負荷軽減のための安全な待機時間（0.5秒）
        time.sleep(0.5)

    return results
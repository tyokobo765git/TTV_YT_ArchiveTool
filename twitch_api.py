import time
import requests
from auth_security import ChannelRef

HTTP_TIMEOUT = (3.05, 10)

def get_twitch_app_token(client_id: str, client_secret: str) -> str:
    """公開データ取得用のアプリアクセストークンを取得する"""
    res = requests.post(
        "https://twitch.tv",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "client_credentials",
        },
        timeout=HTTP_TIMEOUT,
        allow_redirects=False,
    )
    res.raise_for_status()
    return res.json()["access_token"]

def get_twitch_user_id(login_name: str, headers: dict) -> str:
    """ユーザーログイン名からTwitch内部の数値IDを取得する"""
    res = requests.get(
        "https://twitch.tv",
        headers=headers,
        params={"login": login_name},
        timeout=HTTP_TIMEOUT,
        allow_redirects=False,
    )
    res.raise_for_status()
    data = res.json().get("data", [])
    if not data:
        raise ValueError(f"Twitchユーザー '{login_name}' が見つかりませんでした。")
    return data["id"]

def fetch_twitch_data(
    channel_ref: ChannelRef,
    target_type: str,
    client_id: str,
    client_secret: str = "",
    user_access_token: str = "",
    max_results: int = 100,
    fetch_all: bool = False,
    progress_callback=None,
) -> list[dict]:
    """検証済みChannelRefを使い、Twitchからアーカイブまたはクリップを安全に取得する"""
    if channel_ref.platform != "twitch":
        raise ValueError("Twitch以外のURLが渡されました。")

    # OAuthユーザートークンがあれば優先使用（サブスク限定等に対応）、なければアプリトークンを発行
    if user_access_token:
        token = user_access_token
    elif client_id and client_secret:
        token = get_twitch_app_token(client_id, client_secret)
    else:
        raise ValueError("Twitch APIの認証情報が不足しています。")

    headers = {
        "Client-ID": client_id,
        "Authorization": f"Bearer {token}",
    }

    # 個別動画URL（/videos/12345）が指定された場合
    if channel_ref.kind == "video":
        res = requests.get(
            "https://twitch.tv",
            headers=headers,
            params={"id": channel_ref.identifier},
            timeout=HTTP_TIMEOUT,
            allow_redirects=False,
        )
        res.raise_for_status()
        items = res.json().get("data", [])
        return [
            {
                "配信日": item.get("created_at", "")[:10],
                "タイトル": item.get("title", "無題"),
                "カテゴリ": "アーカイブ配信",
                "URL": item.get("url", ""),
                "プラットフォーム": "Twitch",
            }
            for item in items
        ]

    # チャンネルURLが指定された場合（ページネーション取得）
    user_id = get_twitch_user_id(channel_ref.identifier, headers)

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

        res = requests.get(endpoint, headers=headers, params=params, timeout=HTTP_TIMEOUT, allow_redirects=False)

        if res.status_code == 429:
            time.sleep(3.0)
            continue

        res.raise_for_status()
        payload = res.json()
        items = payload.get("data", [])

        for item in items:
            raw_date = item.get("created_at", "")
            formatted_date = raw_date[:10] if len(raw_date) >= 10 else raw_date
            category = item.get("game_id", "-") if target_type == "クリップ" else "アーカイブ配信"

            results.append({
                "配信日": formatted_date,
                "タイトル": item.get("title", "無題"),
                "カテゴリ": category,
                "URL": item.get("url", ""),
                "プラットフォーム": "Twitch",
            })

        if progress_callback:
            progress_callback(len(results))

        if not fetch_all and len(results) >= max_results:
            results = results[:max_results]
            break

        cursor = payload.get("pagination", {}).get("cursor")
        if not cursor or not items:
            break

        time.sleep(0.5)

    return results
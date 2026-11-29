import time
import re
import requests

def extract_youtube_identifier(url: str) -> tuple:
    """YouTubeのURLから(種別, ID/ハンドル名)を抽出する"""
    url = url.strip().rstrip("/")
    # @ハンドル形式
    handle_match = re.search(r"youtube\.com/(@[^/?#]+)", url)
    if handle_match:
        return ("handle", handle_match.group(1))
    # /channel/UC... 形式
    channel_match = re.search(r"youtube\.com/channel/(UC[^/?#]+)", url)
    if channel_match:
        return ("id", channel_match.group(1))
    # 直接IDまたはハンドルが入力された場合
    if url.startswith("@"):
        return ("handle", url)
    return ("id", url)

def get_uploads_playlist_id(identifier_type: str, identifier_val: str, api_key: str) -> str:
    """チャンネル情報から「アップロード済み動画一覧」の再生リストIDを取得する"""
    url = "https://googleapis.com"
    params = {"part": "contentDetails", "key": api_key}
    if identifier_type == "handle":
        params["forHandle"] = identifier_val
    else:
        params["id"] = identifier_val

    res = requests.get(url, params=params, timeout=10)
    res.raise_for_status()
    items = res.json().get("items", [])
    if not items:
        raise ValueError(f"YouTubeチャンネル '{identifier_val}' が見つかりませんでした。")

    return items[0]["contentDetails"]["relatedPlaylists"]["uploads"]

def parse_iso8601_duration(duration_str: str) -> int:
    """YouTubeの動画時間（PT1M30Sなど）を秒数に変換する"""
    match = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", duration_str)
    if not match:
        return 0
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2) or 0)
    seconds = int(match.group(3) or 0)
    return hours * 3600 + minutes * 60 + seconds

def fetch_youtube_data(
    channel_url: str,
    target_type: str,
    api_key: str,
    max_results: int = 50,
    fetch_all: bool = False,
    progress_callback=None
) -> list:
    """YouTubeから動画またはショートをクォータ節約方式で安全に取得する"""
    id_type, id_val = extract_youtube_identifier(channel_url)
    uploads_playlist_id = get_uploads_playlist_id(id_type, id_val, api_key)

    playlist_url = "https://googleapis.com"
    videos_url = "https://googleapis.com"

    results = []
    next_page_token = None

    while True:
        params = {
            "part": "snippet",
            "playlistId": uploads_playlist_id,
            "maxResults": 50,
            "key": api_key
        }
        if next_page_token:
            params["pageToken"] = next_page_token

        res = requests.get(playlist_url, params=params, timeout=10)
        if res.status_code == 429:
            time.sleep(3.0)
            continue

        res.raise_for_status()
        payload = res.json()
        items = payload.get("items", [])
        if not items:
            break

        # 動画IDをまとめて取得し、動画詳細（長さ・カテゴリID）を一括照会（1リクエストで最大50件）
        video_ids = [item["snippet"]["resourceId"]["videoId"] for item in items]
        vid_res = requests.get(
            videos_url,
            params={"part": "contentDetails,snippet", "id": ",".join(video_ids), "key": api_key},
            timeout=10
        )
        vid_res.raise_for_status()
        vid_details = {v["id"]: v for v in vid_res.json().get("items", [])}

        for item in items:
            snippet = item["snippet"]
            vid_id = snippet["resourceId"]["videoId"]
            detail = vid_details.get(vid_id, {})

            # 動画の長さ（秒）からショート（60秒以下）と通常動画を判定
            duration_iso = detail.get("contentDetails", {}).get("duration", "")
            duration_sec = parse_iso8601_duration(duration_iso)
            is_short = (0 < duration_sec <= 60)

            if target_type == "ショート" and not is_short:
                continue
            if target_type == "動画" and is_short:
                continue

            raw_date = snippet.get("publishedAt", "")
            formatted_date = raw_date[:10] if len(raw_date) >= 10 else raw_date
            category_id = detail.get("snippet", {}).get("categoryId", "-")
            video_link = f"https://youtube.com{vid_id}" if is_short else f"https://youtube.com{vid_id}"

            results.append({
                "タイトル": snippet.get("title", "無題"),
                "配信日": formatted_date,
                "カテゴリ": f"カテゴリID:{category_id}",
                "URL": video_link,
                "プラットフォーム": "YouTube"
            })

            if not fetch_all and len(results) >= max_results:
                break

        if progress_callback:
            progress_callback(len(results))

        if not fetch_all and len(results) >= max_results:
            results = results[:max_results]
            break

        next_page_token = payload.get("nextPageToken")
        if not next_page_token:
            break

        # API負荷軽減のための安全な待機時間（0.5秒）
        time.sleep(0.5)

    return results
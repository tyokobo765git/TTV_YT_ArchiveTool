import time
import re
import requests
from auth_security import ChannelRef

HTTP_TIMEOUT = (3.05, 10)

def get_uploads_playlist_id(channel_ref: ChannelRef, api_key: str) -> str:
    """チャンネル情報から「アップロード済み動画一覧」の再生リストIDを取得する"""
    url = "https://googleapis.com"
    params = {"part": "contentDetails", "key": api_key}

    if channel_ref.identifier.startswith("@"):
        params["forHandle"] = channel_ref.identifier
    else:
        params["id"] = channel_ref.identifier

    res = requests.get(url, params=params, timeout=HTTP_TIMEOUT, allow_redirects=False)
    res.raise_for_status()
    items = res.json().get("items", [])
    if not items:
        raise ValueError(f"YouTubeチャンネル '{channel_ref.identifier}' が見つかりませんでした。")

    return items["contentDetails"]["relatedPlaylists"]["uploads"]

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
    channel_ref: ChannelRef,
    target_type: str,
    api_key: str,
    max_results: int = 50,
    fetch_all: bool = False,
    progress_callback=None,
) -> list[dict]:
    """検証済みChannelRefを使い、YouTubeから動画またはショートを安全に取得する"""
    if channel_ref.platform != "youtube":
        raise ValueError("YouTube以外のURLが渡されました。")

    videos_url = "https://googleapis.com"

    # 個別動画URL（/watch?v=... や youtu.be/...）が指定された場合
    if channel_ref.kind == "video":
        vid_res = requests.get(
            videos_url,
            params={"part": "contentDetails,snippet", "id": channel_ref.identifier, "key": api_key},
            timeout=HTTP_TIMEOUT,
            allow_redirects=False,
        )
        vid_res.raise_for_status()
        items = vid_res.json().get("items", [])
        results = []
        for v in items:
            snippet = v.get("snippet", {})
            duration_sec = parse_iso8601_duration(v.get("contentDetails", {}).get("duration", ""))
            is_short = 0 < duration_sec <= 60
            video_link = f"https://youtube.com{v['id']}" if is_short else f"https://youtube.com{v['id']}"
            results.append({
                "配信日": snippet.get("publishedAt", "")[:10],
                "タイトル": snippet.get("title", "無題"),
                "カテゴリ": f"カテゴリID:{snippet.get('categoryId', '-')}",
                "URL": video_link,
                "プラットフォーム": "YouTube",
            })
        return results

    # チャンネルURLが指定された場合（playlistItemsによるクォータ節約ループ）
    uploads_playlist_id = get_uploads_playlist_id(channel_ref, api_key)
    playlist_url = "https://googleapis.com"

    results = []
    next_page_token = None

    while True:
        params = {
            "part": "snippet",
            "playlistId": uploads_playlist_id,
            "maxResults": 50,
            "key": api_key,
        }
        if next_page_token:
            params["pageToken"] = next_page_token

        res = requests.get(playlist_url, params=params, timeout=HTTP_TIMEOUT, allow_redirects=False)
        if res.status_code == 429:
            time.sleep(3.0)
            continue

        res.raise_for_status()
        payload = res.json()
        items = payload.get("items", [])
        if not items:
            break

        video_ids = [item["snippet"]["resourceId"]["videoId"] for item in items]
        vid_res = requests.get(
            videos_url,
            params={"part": "contentDetails,snippet", "id": ",".join(video_ids), "key": api_key},
            timeout=HTTP_TIMEOUT,
            allow_redirects=False,
        )
        vid_res.raise_for_status()
        vid_details = {v["id"]: v for v in vid_res.json().get("items", [])}

        for item in items:
            snippet = item["snippet"]
            vid_id = snippet["resourceId"]["videoId"]
            detail = vid_details.get(vid_id, {})

            duration_iso = detail.get("contentDetails", {}).get("duration", "")
            duration_sec = parse_iso8601_duration(duration_iso)
            is_short = 0 < duration_sec <= 60

            if target_type == "ショート" and not is_short:
                continue
            if target_type == "動画" and is_short:
                continue

            raw_date = snippet.get("publishedAt", "")
            formatted_date = raw_date[:10] if len(raw_date) >= 10 else raw_date
            category_id = detail.get("snippet", {}).get("categoryId", "-")
            video_link = f"https://youtube.com{vid_id}" if is_short else f"https://youtube.com{vid_id}"

            results.append({
                "配信日": formatted_date,
                "タイトル": snippet.get("title", "無題"),
                "カテゴリ": f"カテゴリID:{category_id}",
                "URL": video_link,
                "プラットフォーム": "YouTube",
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

        time.sleep(0.5)

    return results
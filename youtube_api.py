"""youtube_api.py - YouTube Data API v3 から動画/ショートを取得する

APIキーは URL のクエリではなく X-Goog-Api-Key ヘッダで送る。
（クエリに載せると、例外メッセージやログ経由で漏えいするため）
"""
from __future__ import annotations

import re
import time
from typing import Callable, Optional

from api_common import (
    HARD_MAX_RESULTS,
    MAX_FETCH_SECONDS,
    ApiError,
    FetchResult,
    format_date,
    request_json,
    resolve_limit,
    sanitize_image_url,
)
from auth_security import ChannelRef

BASE = "https://www." + "googleapis.com" + "/youtube/v3"
MAX_SCAN_ITEMS = 10000  # 絞り込みのために走査する最大アイテム数（クォータ保護）

# YouTube Shorts は現在最大約3分。API に「ショートか」を示す項目は無いため、長さによる推定。
SHORTS_MAX_SECONDS = 180

_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")
_DURATION = re.compile(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?")


def _yt_get(path: str, params: dict, api_key: str) -> dict:
    try:
        return request_json(
            "GET", f"{BASE}/{path}", params=params, label="YouTube API",
            headers={"X-Goog-Api-Key": api_key},
        )
    except ApiError as exc:
        if exc.status == 400:
            raise ApiError("YouTube API: APIキーまたはリクエストが正しくありません。", 400) from None
        raise


def parse_iso8601_duration(duration_str: str) -> int:
    """YouTube の動画時間（PT1M30S, P1DT2H など）を秒数に変換する。"""
    m = _DURATION.fullmatch(duration_str or "")
    if not m:
        return 0
    d, h, mi, s = (int(g or 0) for g in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def _extract_youtube_channel_info(ch_item: dict) -> dict:
    """YouTube channels レスポンスから表示用のチャンネル情報を安全に抽出する。"""
    cid = str(ch_item.get("id") or "").strip()
    snippet = ch_item.get("snippet") or {}
    branding = ch_item.get("brandingSettings") or {}
    image_cfg = branding.get("image") or {}
    thumbs = snippet.get("thumbnails") or {}

    title = str(snippet.get("title") or "YouTube Channel").strip()
    custom_url = str(snippet.get("customUrl") or "").strip()
    description = " ".join(str(snippet.get("description") or "").split())

    raw_avatar = (
        (thumbs.get("high") or {}).get("url")
        or (thumbs.get("medium") or {}).get("url")
        or (thumbs.get("default") or {}).get("url")
        or ""
    )
    avatar_url = sanitize_image_url(raw_avatar)

    # YouTube バナーは =w1920 などのサイズ指定パラメータを付与すると高解像度で取得できる
    raw_banner = str(image_cfg.get("bannerExternalUrl") or "").strip()
    banner_url = sanitize_image_url(raw_banner)
    if banner_url and "=" not in banner_url.split("/")[-1]:
        banner_url = f"{banner_url}=w1920"

    if custom_url.startswith("@"):
        channel_url = f"https://{'://youtube.com'}/{custom_url}"
    elif _CHANNEL_ID.fullmatch(cid):
        channel_url = f"https://{'://youtube.com'}/channel/{cid}"
    else:
        channel_url = f"https://{'://youtube.com'}"

    return {
        "platform": "YouTube",
        "name": title,
        "handle": custom_url if custom_url.startswith("@") else "",
        "description": description[:140],
        "avatar_url": avatar_url,
        "banner_url": banner_url,
        "channel_url": channel_url,
    }


def _fetch_channel_bundle(params: dict, api_key: str) -> tuple[str, dict]:
    """(uploads_playlist_id, channel_info) を1回の channels.list 呼び出し（クォータ1）で取得する。"""
    query = dict(params, part="contentDetails,snippet,brandingSettings")
    items = _yt_get("channels", query, api_key).get("items") or []
    ch_item = next(iter(items), None)
    if not isinstance(ch_item, dict):
        raise ApiError("YouTubeチャンネルが見つかりませんでした。")
    try:
        uploads_id = ch_item["contentDetails"]["relatedPlaylists"]["uploads"]
    except (KeyError, TypeError):
        raise ApiError("YouTube API: チャンネル情報の形式が不正です。") from None
    return uploads_id, _extract_youtube_channel_info(ch_item)


def get_uploads_playlist_id(channel_ref: ChannelRef, api_key: str) -> str:
    """後方互換: チャンネルの「アップロード済み動画」再生リストIDを取得する。"""
    params = {"forHandle": channel_ref.identifier} if channel_ref.identifier.startswith("@") else {"id": channel_ref.identifier}
    uploads_id, _ = _fetch_channel_bundle(params, api_key)
    return uploads_id


def _is_short(detail: dict) -> bool:
    sec = parse_iso8601_duration((detail.get("contentDetails") or {}).get("duration", ""))
    return 0 < sec <= SHORTS_MAX_SECONDS


def _record(vid: str, detail: dict, fallback_date: str = "") -> dict:
    snippet = detail.get("snippet") or {}
    yt_base = "https://" + "://youtube.com"
    link = f"{yt_base}/shorts/{vid}" if _is_short(detail) else f"{yt_base}/watch?v={vid}"
    return {
        "配信日": format_date(snippet.get("publishedAt") or fallback_date),
        "タイトル": str(snippet.get("title") or "無題"),
        "カテゴリ": f"カテゴリID:{snippet.get('categoryId', '-')}",
        "URL": link,
        "プラットフォーム": "YouTube",
    }


def _video_details(ids: list, api_key: str) -> dict:
    body = _yt_get("videos", {"part": "contentDetails,snippet", "id": ",".join(ids)}, api_key)
    return {v["id"]: v for v in body.get("items") or [] if isinstance(v.get("id"), str)}


def fetch_youtube_data(
    channel_ref: ChannelRef,
    target_type: str,
    api_key: str,
    max_results: int = 50,
    fetch_all: bool = False,
    progress_callback: Optional[Callable[[int], None]] = None,
) -> FetchResult:
    """検証済み ChannelRef を使い、動画またはショートを取得する。"""
    if channel_ref.platform != "youtube":
        raise ValueError("YouTube以外のURLが渡されました。")
    if not api_key:
        raise ApiError("YouTube APIキーが設定されていません。")
    limit = resolve_limit(max_results, fetch_all)

    # --- 個別動画URL ---
    if channel_ref.kind == "video":
        details = _video_details([channel_ref.identifier], api_key)
        recs = [_record(vid, d) for vid, d in details.items() if _VIDEO_ID.fullmatch(vid)]
        ch_info = None
        first_detail = next(iter(details.values()), None)
        if isinstance(first_detail, dict):
            cid = (first_detail.get("snippet") or {}).get("channelId")
            if isinstance(cid, str) and _CHANNEL_ID.fullmatch(cid):
                try:
                    _, ch_info = _fetch_channel_bundle({"id": cid}, api_key)
                except ApiError:
                    ch_info = None
        return FetchResult(recs, channel_info=ch_info)

    # --- チャンネルURL（playlistItems でクォータ節約） ---
    ch_params = {"forHandle": channel_ref.identifier} if channel_ref.identifier.startswith("@") else {"id": channel_ref.identifier}
    playlist_id, channel_info = _fetch_channel_bundle(ch_params, api_key)

    want_short = target_type == "ショート"
    results: list = []
    scanned = 0
    page_token: Optional[str] = None
    note = ""
    deadline = time.monotonic() + MAX_FETCH_SECONDS

    while True:
        params = {"part": "snippet", "playlistId": playlist_id, "maxResults": 50}
        if page_token:
            params["pageToken"] = page_token
        page = _yt_get("playlistItems", params, api_key)
        items = page.get("items") or []
        if not items:
            break
        scanned += len(items)

        entries = []  # (video_id, playlist側の日付)
        for it in items:
            snip = it.get("snippet") or {}
            vid = (snip.get("resourceId") or {}).get("videoId")
            if isinstance(vid, str) and _VIDEO_ID.fullmatch(vid):
                entries.append((vid, snip.get("publishedAt") or ""))
        details = _video_details([v for v, _ in entries], api_key) if entries else {}

        for vid, fallback_date in entries:
            detail = details.get(vid)
            if detail is None:  # 削除済み・非公開
                continue
            if _is_short(detail) != want_short:
                continue
            results.append(_record(vid, detail, fallback_date))
            if len(results) >= limit:
                break

        if progress_callback:
            progress_callback(len(results))

        page_token = page.get("nextPageToken")
        if len(results) >= limit:
            if fetch_all and page_token:
                note = f"安全のため上限 {HARD_MAX_RESULTS} 件で取得を打ち切りました。"
            break
        if not page_token:
            break
        if scanned >= MAX_SCAN_ITEMS:
            note = f"走査上限（{MAX_SCAN_ITEMS} 件）に達したため、途中までの結果を表示しています。"
            break
        if time.monotonic() > deadline:
            note = "取得に時間がかかりすぎたため、途中までの結果を表示しています。"
            break
        time.sleep(0.2)

    return FetchResult(results[:limit], note, channel_info=channel_info)
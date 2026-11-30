"""twitch_api.py - Twitch Helix からアーカイブ/クリップを取得する"""
from __future__ import annotations

import re
import threading
import time
from typing import Callable, Optional

from api_common import (
    HARD_MAX_RESULTS,
    MAX_FETCH_SECONDS,
    ApiError,
    ApiUnauthorized,
    FetchResult,
    format_date,
    request_json,
    resolve_limit,
    sanitize_image_url,
)
from auth_security import ChannelRef

TOKEN_URL = "https://" + "id.twitch.tv/oauth2/token"
HELIX = "https://" + "api.twitch.tv/helix"

_VIDEO_ID = re.compile(r"[0-9]{1,20}")
_CLIP_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
_GAME_ID = re.compile(r"[0-9]{1,20}")

# アプリトークンのキャッシュ。サーバー所有の資格情報に限って使う（ユーザー入力の秘密は保持しない）。
_TOKEN_CACHE: "dict[str, tuple[str, float]]" = {}
_TOKEN_LOCK = threading.Lock()


def get_twitch_app_token(client_id: str, client_secret: str, *, use_cache: bool = False) -> str:
    """公開データ取得用のアプリアクセストークンを取得する。"""
    if use_cache:
        with _TOKEN_LOCK:
            hit = _TOKEN_CACHE.get(client_id)
            if hit and time.time() < hit[1]:
                return hit[0]
    try:
        body = request_json(
            "POST", TOKEN_URL,
            data={"client_id": client_id, "client_secret": client_secret, "grant_type": "client_credentials"},
            label="Twitch認証",
        )
    except ApiError as exc:
        if exc.status in (400, 401, 403):
            raise ApiError("Twitch認証: Client ID / Client Secret が正しいか確認してください。", exc.status) from None
        raise
    token = body.get("access_token")
    if not isinstance(token, str) or not token:
        raise ApiError("Twitch認証: 応答の形式が不正です。")
    if use_cache:
        try:
            ttl = int(body.get("expires_in", 3600))
        except (TypeError, ValueError):
            ttl = 3600
        with _TOKEN_LOCK:
            _TOKEN_CACHE[client_id] = (token, time.time() + max(60, ttl - 300))
    return token


def _invalidate_cached_token(client_id: str) -> None:
    with _TOKEN_LOCK:
        _TOKEN_CACHE.pop(client_id, None)


def _extract_twitch_channel_info(user: dict) -> dict:
    """Twitch users レスポンスから表示用のチャンネル情報を安全に抽出する。"""
    login = str(user.get("login") or "").strip().lower()
    display_name = str(user.get("display_name") or login or "Twitch Channel").strip()
    description = " ".join(str(user.get("description") or "").split())
    avatar_url = sanitize_image_url(user.get("profile_image_url"))
    banner_url = sanitize_image_url(user.get("offline_image_url"))
    channel_url = f"https://{'www.twitch.tv'}/{login}" if login else f"https://{'www.twitch.tv'}"
    return {
        "platform": "Twitch",
        "name": display_name,
        "handle": f"@{login}" if login else "",
        "description": description[:140],
        "avatar_url": avatar_url,
        "banner_url": banner_url,
        "channel_url": channel_url,
    }


def _video_record(item: dict, default_category: str = "アーカイブ配信") -> Optional[dict]:
    vid = item.get("id")
    if not isinstance(vid, str) or not _VIDEO_ID.fullmatch(vid):
        return None
    base_url = "https://" + "www.twitch.tv"
    return {
        "配信日": format_date(item.get("created_at")),
        "タイトル": str(item.get("title") or "無題"),
        "カテゴリ": default_category,
        "URL": f"{base_url}/videos/{vid}",
        "プラットフォーム": "Twitch",
    }


def _clip_record(item: dict) -> Optional[dict]:
    cid = item.get("id")
    if not isinstance(cid, str) or not _CLIP_ID.fullmatch(cid):
        return None
    return {
        "配信日": format_date(item.get("created_at")),
        "タイトル": str(item.get("title") or "無題"),
        "カテゴリ": "-",  # 取得後にゲーム名へ置換
        "URL": f"https://{'clips.twitch.tv'}/{cid}",
        "プラットフォーム": "Twitch",
    }


def fetch_twitch_data(
    channel_ref: ChannelRef,
    target_type: str,
    client_id: str,
    client_secret: str = "",
    user_access_token: str = "",
    max_results: int = 100,
    fetch_all: bool = False,
    progress_callback: Optional[Callable[[int], None]] = None,
    cache_app_token: bool = False,
) -> FetchResult:
    """検証済み ChannelRef を使い、アーカイブまたはクリップを取得する。"""
    if channel_ref.platform != "twitch":
        raise ValueError("Twitch以外のURLが渡されました。")
    if not client_id:
        raise ApiError("Twitch の Client ID が設定されていません。")
    limit = resolve_limit(max_results, fetch_all)

    using_user_token = bool(user_access_token)
    if using_user_token:
        token = user_access_token
    elif client_secret:
        token = get_twitch_app_token(client_id, client_secret, use_cache=cache_app_token)
    else:
        raise ApiError("Twitch APIの認証情報が不足しています。")

    def call(path: str, params: dict) -> dict:
        nonlocal token
        def once() -> dict:
            return request_json(
                "GET", f"{HELIX}/{path}", params=params, label="Twitch API",
                headers={"Client-Id": client_id, "Authorization": f"Bearer {token}"},
            )
        try:
            return once()
        except ApiUnauthorized:
            # キャッシュ済みアプリトークンが失効していた場合のみ、1回だけ取り直す
            if using_user_token or not (cache_app_token and client_secret):
                raise
            _invalidate_cached_token(client_id)
            token = get_twitch_app_token(client_id, client_secret, use_cache=True)
            return once()

    # --- 個別動画URL ---
    if channel_ref.kind == "video":
        body = call("videos", {"id": channel_ref.identifier})
        raw_items = body.get("data") or []
        recs = [r for r in (_video_record(i) for i in raw_items) if r]
        ch_info = None
        first_item = next(iter(raw_items), None)
        if isinstance(first_item, dict) and isinstance(first_item.get("user_id"), str):
            u_list = call("users", {"id": first_item.get("user_id")}).get("data") or []
            u_obj = next(iter(u_list), None)
            if isinstance(u_obj, dict):
                ch_info = _extract_twitch_channel_info(u_obj)
        return FetchResult(recs, channel_info=ch_info)

# --- チャンネルURL ---
    users = call("users", {"login": channel_ref.identifier}).get("data") or []
    user_obj = next(iter(users), None)
    raw_uid = user_obj.get("id") if isinstance(user_obj, dict) else None
    if not isinstance(user_obj, dict) or not isinstance(raw_uid, str):
        raise ApiError(f"Twitchユーザー '{channel_ref.identifier}' が見つかりませんでした。")
    user_id: str = raw_uid
    channel_info = _extract_twitch_channel_info(user_obj)

    is_archive = target_type == "アーカイブ"
    fallback_category = "アーカイブ配信"
    if is_archive:
        try:
            ch_list = call("channels", {"broadcaster_id": user_id}).get("data") or []
            ch_obj = next(iter(ch_list), None)
            if isinstance(ch_obj, dict):
                gname = str(ch_obj.get("game_name") or "").strip()
                if gname:
                    fallback_category = gname
        except ApiError:
            pass

    endpoint = "videos" if is_archive else "clips"
    base = {"user_id": user_id, "type": "archive"} if is_archive else {"broadcaster_id": user_id}

    pairs: list = []           # (record, game_id)
    raw_videos: list = []      # アーカイブ期間とクリップを照合するための生データ保持
    cursor: Optional[str] = None
    note = ""
    deadline = time.monotonic() + MAX_FETCH_SECONDS

    while True:
        params = dict(base, first=min(100, limit - len(pairs)))
        if cursor:
            params["after"] = cursor
        body = call(endpoint, params)
        items = body.get("data") or []
        for item in items:
            rec = _video_record(item, fallback_category) if is_archive else _clip_record(item)
            if rec:
                gid = item.get("game_id") if not is_archive else None
                pairs.append((rec, gid if isinstance(gid, str) and _GAME_ID.fullmatch(gid) else None))
                if is_archive:
                    raw_videos.append((rec, item))
        if progress_callback:
            progress_callback(len(pairs))

        cursor = (body.get("pagination") or {}).get("cursor")
        if len(pairs) >= limit:
            if fetch_all and cursor:
                note = f"安全のため上限 {HARD_MAX_RESULTS} 件で取得を打ち切りました。"
            break
        if not cursor or not items:
            break
        if time.monotonic() > deadline:
            note = "取得に時間がかかりすぎたため、途中までの結果を表示しています。"
            break
        time.sleep(0.2)

    if is_archive:
        _fill_archive_categories_from_clips(call, user_id, raw_videos[:limit])
    else:
        _fill_game_names(call, pairs)
    return FetchResult([rec for rec, _ in pairs[:limit]], note, channel_info=channel_info)


def _parse_twitch_duration_sec(dur: object) -> int:
    """Twitch の duration 文字列（例: '3h24m10s'）を秒数に変換する。"""
    if not isinstance(dur, str) or not dur:
        return 0
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", dur)
    if not m:
        return 0
    h, mi, s = (int(g or 0) for g in m.groups())
    return h * 3600 + mi * 60 + s


def _fill_archive_categories_from_clips(
    call: Callable[[str, dict], dict], broadcaster_id: str, video_pairs: list
) -> None:
    """各アーカイブの配信時間内に作成されたクリップを照合し、プレイしていた全ゲーム名を改行区切りで設定する。"""
    if not video_pairs:
        return
    from datetime import datetime, timedelta, timezone

    windows: list = []  # (start_ts, end_ts, record)
    for rec, item in video_pairs:
        created = item.get("created_at")
        if not isinstance(created, str):
            continue
        try:
            start_dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        dur_sec = _parse_twitch_duration_sec(item.get("duration")) or 4 * 3600
        # クリップ作成遅延を考慮し、終了時刻に+15分の余裕を持たせる
        end_dt = start_dt + timedelta(seconds=dur_sec + 900)
        windows.append((start_dt.timestamp(), end_dt.timestamp(), rec))

    if not windows:
        return

    min_ts = min(w[0] for w in windows)
    max_ts = max(w[1] for w in windows)
    started_at_iso = datetime.fromtimestamp(min_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ended_at_iso = datetime.fromtimestamp(max_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 対象期間のクリップを最大300件（3ページ）まで取得して照合
    clips: list = []
    cursor: Optional[str] = None
    try:
        for _ in range(3):
            params = {
                "broadcaster_id": broadcaster_id,
                "started_at": started_at_iso,
                "ended_at": ended_at_iso,
                "first": 100,
            }
            if cursor:
                params["after"] = cursor
            body = call("clips", params)
            items = body.get("data") or []
            clips.extend(items)
            cursor = (body.get("pagination") or {}).get("cursor")
            if not cursor or not items:
                break
    except ApiError:
        return

    if not clips:
        return

    # クリップ時刻と各アーカイブ時間帯を照合して game_id を収集
    rec_gids: dict = {}
    all_gids: set = set()
    for c in clips:
        gid = c.get("game_id")
        c_at = c.get("created_at")
        if not (isinstance(gid, str) and _GAME_ID.fullmatch(gid) and isinstance(c_at, str)):
            continue
        try:
            c_dt = datetime.fromisoformat(c_at.replace("Z", "+00:00"))
            if c_dt.tzinfo is None:
                c_dt = c_dt.replace(tzinfo=timezone.utc)
            c_ts = c_dt.timestamp()
        except ValueError:
            continue
        for s_ts, e_ts, rec in windows:
            if s_ts <= c_ts <= e_ts:
                bucket = rec_gids.setdefault(id(rec), [])
                if gid not in bucket:
                    bucket.append(gid)
                all_gids.add(gid)

    if not all_gids:
        return

    # game_id -> ゲーム名へ一括変換
    names: dict = {}
    gid_list = sorted(all_gids)
    try:
        for i in range(0, len(gid_list), 100):
            body = call("games", {"id": gid_list[i:i + 100]})
            for g in body.get("data") or []:
                gid_val = g.get("id")
                gname_val = g.get("name")
                if isinstance(gid_val, str) and isinstance(gname_val, str):
                    names[gid_val] = gname_val
    except ApiError:
        return

    for _, _, rec in windows:
        gids = rec_gids.get(id(rec))
        if gids:
            game_names = [names[g] for g in gids if g in names]
            if game_names:
                rec["カテゴリ"] = "\n".join(dict.fromkeys(game_names))


def _fill_game_names(call: Callable[[str, dict], dict], pairs: list) -> None:
    """クリップの game_id をゲーム名に置換する（失敗時は ID のまま）。"""
    ids = sorted({gid for _, gid in pairs if gid})
    names: dict = {}
    try:
        for i in range(0, len(ids), 100):
            body = call("games", {"id": ids[i:i + 100]})
            for g in body.get("data") or []:
                gid_val = g.get("id")
                gname_val = g.get("name")
                if isinstance(gid_val, str) and isinstance(gname_val, str):
                    names[gid_val] = gname_val
    except ApiError:
        pass
    for rec, gid in pairs:
        if gid:
            rec["カテゴリ"] = names.get(gid, f"ゲームID:{gid}")
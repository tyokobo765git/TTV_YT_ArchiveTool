"""api_common.py - 外部API呼び出しの共通部分

- 例外メッセージにURL・クエリ・ヘッダ・応答本文を含めない（APIキー/トークン漏えい防止）
- 再試行は回数上限つき。Retry-After / Ratelimit-Reset を尊重（無限ループ防止）
- 非冪等リクエスト(POST)は 5xx で再試行しない（行の二重追記防止）
- 取得件数・時間・レート制限の上限をここで一元管理
"""
from __future__ import annotations

import logging
import random
import threading
import time
import urllib.parse
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import requests

logger = logging.getLogger(__name__)

# ---------- 上限・定数 ----------
HTTP_TIMEOUT = (3.05, 15)          # (connect, read)
HARD_MAX_RESULTS = 5000            # 「上限なし」を選んでもこの件数で打ち切る
MAX_FETCH_SECONDS = 120            # 1回の取得にかける最大時間
MAX_RETRIES = 3
MAX_WAIT_SECONDS = 20              # 1回の待機の上限
RECORD_COLUMNS = ["配信日", "タイトル", "カテゴリ", "URL", "プラットフォーム"]
DISPLAY_TZ = timezone(timedelta(hours=9))  # 配信日の表示タイムゾーン（JST）。UTC にしたい場合は timezone.utc

# チャンネルアイコン・バナー画像の許可ドメイン（SSRF / 任意URL埋め込み防止）
_ALLOWED_IMAGE_HOSTS = frozenset({
    "static-cdn.jtvnw.net",
    "clips-media-assets2.twitch.tv",
    "yt3." + "ggpht.com",
    "yt3." + "googleusercontent.com",
    "lh3." + "googleusercontent.com",
})


# ---------- 例外（メッセージはそのまま画面に出してよい内容のみ） ----------
class ApiError(Exception):
    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


class ApiUnauthorized(ApiError):
    """401: トークン無効・失効。"""


class ApiForbidden(ApiError):
    """403: 権限不足 / クォータ超過など。"""


@dataclass
class FetchResult:
    records: list = field(default_factory=list)
    note: str = ""  # 打ち切り等をユーザーに知らせる補足
    channel_info: Optional[dict] = None  # チャンネル名・アイコンURL・バナーURL等


# ---------- 共通ユーティリティ ----------
def sanitize_image_url(url: object) -> str:
    """外部API由来の画像URLを検証する。許可されたCDNの https URL のみ通し、それ以外は空文字を返す。"""
    if not isinstance(url, str):
        return ""
    u = url.strip()
    if not u or len(u) > 500:
        return ""
    try:
        parsed = urllib.parse.urlsplit(u)
    except ValueError:
        return ""
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.fragment:
        return ""
    host = (parsed.hostname or "").lower().rstrip(".")
    if host not in _ALLOWED_IMAGE_HOSTS:
        return ""
    return u


def resolve_limit(max_results: object, fetch_all: bool) -> int:
    """UI の件数指定を、サーバー側の上限内の整数に正規化する。"""
    if fetch_all:
        return HARD_MAX_RESULTS
    try:
        n = int(max_results)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ApiError("取得件数の指定が不正です。") from None
    return max(1, min(n, HARD_MAX_RESULTS))


def format_date(iso_str: object) -> str:
    """ISO8601 文字列を DISPLAY_TZ の YYYY-MM-DD に変換。解釈できなければ先頭10文字。"""
    if not isinstance(iso_str, str) or not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(DISPLAY_TZ).strftime("%Y-%m-%d")
    except ValueError:
        return iso_str[:10]


def _backoff(attempt: int) -> float:
    return min(2.0 ** attempt, MAX_WAIT_SECONDS) + random.uniform(0, 0.5)


def _retry_delay(res: requests.Response, attempt: int) -> float:
    headers = getattr(res, "headers", {}) or {}
    ra = headers.get("Retry-After")
    if ra:
        try:
            return min(max(float(ra), 0.0), MAX_WAIT_SECONDS)
        except ValueError:
            pass
    reset = headers.get("Ratelimit-Reset")  # Twitch: エポック秒
    if reset:
        try:
            wait = float(reset) - time.time()
            if 0 < wait <= 60:
                return min(wait + 0.5, MAX_WAIT_SECONDS)
        except ValueError:
            pass
    return _backoff(attempt)


_RETRY_GET = frozenset({429, 500, 502, 503, 504})


def request_json(
    method: str,
    url: str,
    *,
    params: Optional[dict] = None,
    headers: Optional[dict] = None,
    data: Optional[dict] = None,
    json_body: Optional[dict] = None,
    timeout=HTTP_TIMEOUT,
    label: str = "API",
    retry_statuses: Optional[frozenset] = None,
    retry_connection: Optional[bool] = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """JSON を返す HTTP 呼び出し。失敗時は ApiError 系のみを送出する。

    例外・ログに URL / クエリ / ヘッダ / 応答本文は一切含めない。
    """
    method = method.upper()
    idempotent = method in ("GET", "HEAD")
    if retry_statuses is None:
        retry_statuses = _RETRY_GET if idempotent else frozenset({429})
    if retry_connection is None:
        retry_connection = idempotent

    attempt = 0
    while True:
        try:
            res = requests.request(
                method, url, params=params, headers=headers, data=data,
                json=json_body, timeout=timeout, allow_redirects=False,
            )
        except requests.RequestException as exc:
            logger.warning("%s 接続失敗: %s", label, type(exc).__name__)
            if retry_connection and attempt < MAX_RETRIES:
                attempt += 1
                sleep(_backoff(attempt))
                continue
            raise ApiError(f"{label}: 接続できませんでした。時間をおいて再試行してください。") from None

        status = res.status_code
        if status in retry_statuses and attempt < MAX_RETRIES:
            attempt += 1
            delay = _retry_delay(res, attempt)
            logger.warning("%s HTTP %s: %.1f秒後に再試行 (%d/%d)", label, status, delay, attempt, MAX_RETRIES)
            sleep(delay)
            continue

        if 200 <= status < 300:
            if status == 204 or not getattr(res, "content", b"x"):
                return {}
            try:
                body = res.json()
            except ValueError:
                raise ApiError(f"{label}: 応答の形式が不正です。", status) from None
            if not isinstance(body, dict):
                raise ApiError(f"{label}: 応答の形式が不正です。", status)
            return body

        logger.warning("%s HTTP %s", label, status)
        if status == 401:
            raise ApiUnauthorized(f"{label}: 認証が無効または期限切れです。", status)
        if status == 403:
            raise ApiForbidden(f"{label}: アクセスが拒否されました（権限不足またはAPI利用上限の可能性）。", status)
        if status == 404:
            raise ApiError(f"{label}: 対象が見つかりません。", status)
        if status == 429 or status >= 500:
            raise ApiError(f"{label}: サーバーが混み合っています。時間をおいて再試行してください。", status)
        raise ApiError(f"{label}: リクエストに失敗しました（HTTP {status}）。", status)


# ---------- レート制限（プロセス内・スライディングウィンドウ） ----------
class SlidingWindowLimiter:
    def __init__(self, max_calls: int, window_seconds: float, max_keys: int = 10000,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._max, self._window, self._max_keys, self._clock = max_calls, window_seconds, max_keys, clock
        self._lock = threading.Lock()
        self._hits: "OrderedDict[str, deque]" = OrderedDict()

    def acquire(self, key: str) -> float:
        """許可なら 0.0（呼び出しを記録）。拒否なら、再試行可能になるまでの秒数。"""
        now = self._clock()
        with self._lock:
            q = self._hits.get(key)
            if q is None:
                while len(self._hits) >= self._max_keys:
                    self._hits.popitem(last=False)
                q = self._hits[key] = deque()
            else:
                self._hits.move_to_end(key)
            while q and q[0] <= now - self._window:
                q.popleft()
            if len(q) >= self._max:
                return max(q[0] + self._window - now, 0.1)
            q.append(now)
            return 0.0


# Streamlit の再実行で作り直されないよう、モジュールレベルの単一インスタンスにする
GLOBAL_FETCH_LIMITER = SlidingWindowLimiter(max_calls=30, window_seconds=60)  # サーバー資格情報の全体枠
IP_FETCH_LIMITER = SlidingWindowLimiter(max_calls=6, window_seconds=60)       # クライアント単位
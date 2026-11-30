"""auth_security.py - Streamlit 向け OAuth 2.0 / 入力検証モジュール

設計方針
- state はセッション (st.session_state) に依存させない。
  プロバイダからのリダイレクトはブラウザの「新規ページ読み込み」になり、
  Streamlit の session_state は空に戻るため。
  → HMAC 署名付き state + サーバープロセス内の単回使用ストア(TTL付き)で検証する。
- 認可コードは取得後すぐ URL から消し、再利用・履歴残りを防ぐ。
- トークンは SecretStr で包み、repr/ログ/例外メッセージに出さない。
- ユーザー入力 URL は「通す」のではなく「パースして ID を取り出し、自前で URL を再構築」する。
"""
from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.parse
from collections import OrderedDict
from dataclasses import dataclass
from typing import Mapping, Optional

import requests
import streamlit as st

logger = logging.getLogger(__name__)

# ==========================================================
# 0. 例外 / SecretStr / Secrets / ログのマスキング
# ==========================================================
class AuthError(Exception):
    """認証関連エラーの基底。メッセージにトークン等を含めないこと。"""


class OAuthStateError(AuthError):
    """state が不正・期限切れ・使用済み。"""


class OAuthProviderError(AuthError):
    """プロバイダが error を返した（ユーザー拒否など）。"""


class TemporaryAuthError(AuthError):
    """一時的な失敗（ネットワーク/5xx/429）。ログアウトせず再試行可能。"""


class ReauthenticationRequired(AuthError):
    """リフレッシュ不能。再ログインが必要。"""


class SecretStr:
    """repr / str / format / pickle で中身を出さない文字列ラッパー。"""
    __slots__ = ("_v",)

    def __init__(self, value: str) -> None:
        self._v = value

    def reveal(self) -> str:
        return self._v

    def __repr__(self) -> str:
        return "SecretStr('***')"

    __str__ = __repr__

    def __bool__(self) -> bool:
        return bool(self._v)

    def __reduce__(self):
        raise TypeError("SecretStr は直列化できません")


def get_secret(key: str, default: str = "") -> str:
    """st.secrets → 環境変数 の順で取得。値は決してログに出さない。"""
    try:
        value = st.secrets.get(key)
    except Exception:  # secrets.toml が無い等
        value = None
    if value is None:
        value = os.environ.get(key)
    return str(value) if value else default


class RedactingFilter(logging.Filter):
    """万一ログに混入したトークン類をマスクする最後の砦。"""
    _KV = re.compile(
        r"(?i)\b(access_token|refresh_token|id_token|client_secret|code_verifier|code|token)"
        r"(\s*[=:]\s*)(\"?)[^&\s\"',}]+"
    )
    _HDR = re.compile(r"(?i)\b(Bearer|OAuth)\s+[A-Za-z0-9._~+/-]+=*")

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        msg = self._KV.sub(r"\1\2\3***", msg)
        msg = self._HDR.sub(r"\1 ***", msg)
        record.msg, record.args = msg, ()
        return True


def install_log_redaction() -> None:
    """アプリ起動時に1回呼ぶ。ルートの各ハンドラにフィルタを付与する。"""
    flt = RedactingFilter()
    for handler in logging.getLogger().handlers:
        handler.addFilter(flt)
    logger.addFilter(flt)


# ==========================================================
# 1. プロバイダ設定
# ==========================================================
@dataclass(frozen=True)
class ProviderConfig:
    name: str
    authorize_url: str
    token_url: str
    revoke_url: str
    use_pkce: bool
    default_scopes: tuple
    extra_auth_params: tuple = ()  # ((key, value), ...)


TWITCH = ProviderConfig(
    name="twitch",
    authorize_url="https://id.twitch.tv/oauth2/authorize",
    token_url="https://id.twitch.tv/oauth2/token",
    revoke_url="https://id.twitch.tv/oauth2/revoke",
    use_pkce=False,  # Twitch の認可コードフローは client_secret による機密クライアント認証
    # 最小権限: 公開アーカイブの取得だけなら通常ユーザースコープは不要。目的に合わせて見直すこと。
    default_scopes=("user:read:subscriptions",),
)
GOOGLE = ProviderConfig(
    name="google",
    authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
    token_url="https://oauth2.googleapis.com/token",
    revoke_url="https://oauth2.googleapis.com/revoke",
    use_pkce=True,
    default_scopes=("https://www.googleapis.com/auth/spreadsheets",),
    extra_auth_params=(
        ("access_type", "offline"),
        ("prompt", "consent"),            # refresh_token を確実に得る
        ("include_granted_scopes", "true"),
    ),
)
PROVIDERS = {TWITCH.name: TWITCH, GOOGLE.name: GOOGLE}

TWITCH_VALIDATE_URL = "https://id.twitch.tv/oauth2/validate"
HTTP_TIMEOUT = (3.05, 10)  # (connect, read)


@dataclass(frozen=True)
class OAuthCredentials:
    client_id: str
    client_secret: SecretStr
    redirect_uri: str  # 必ず secrets 等の固定値。ユーザー入力にしない。

    def __post_init__(self) -> None:
        p = urllib.parse.urlsplit(self.redirect_uri)
        local = p.hostname in ("localhost", "127.0.0.1")
        if p.fragment or not p.hostname or not (p.scheme == "https" or (p.scheme == "http" and local)):
            raise ValueError("redirect_uri は https（開発時のみ http://localhost）で、fragment なしにしてください")


@dataclass
class TokenSet:
    provider: str
    access_token: SecretStr
    refresh_token: Optional[SecretStr]
    expires_at: float
    scopes: tuple = ()

    def is_expired(self, skew: float = 60.0) -> bool:
        return time.time() >= self.expires_at - skew


# ==========================================================
# 2. state（署名付き + 単回使用ストア）と PKCE
# ==========================================================
STATE_TTL_SECONDS = 600
HANDOFF_TTL_SECONDS = 60      # 新規タブ -> 元タブへのトークン引き渡しの有効期限
HANDOFF_MAX_ITEMS = 1000
_GENERIC_STATE_MSG = "認証セッションが無効または期限切れです。もう一度ログインしてください。"


@functools.lru_cache(maxsize=1)
def _signing_key() -> bytes:
    key = get_secret("OAUTH_STATE_SIGNING_KEY")
    if not key:
        logger.warning("OAUTH_STATE_SIGNING_KEY 未設定: プロセス限りの一時鍵を使用（再起動で進行中の認証は無効）")
        return secrets.token_bytes(32)
    if len(key) < 32:
        raise RuntimeError("OAUTH_STATE_SIGNING_KEY は32文字以上にしてください")
    return key.encode()


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _mac(data: bytes) -> bytes:
    return hmac.new(_signing_key(), data, hashlib.sha256).digest()


def _binding_digest(binding: str) -> str:
    return _b64e(_mac(b"binding:" + binding.encode())[:16]) if binding else ""


class _PendingStore:
    """進行中の認可フロー。単回使用・TTL・上限付き（未認証ユーザーによるメモリ枯渇対策）。

    ※ 単一プロセス前提。複数レプリカ構成なら Redis 等に置き換えること。
    """

    def __init__(self, ttl: int = STATE_TTL_SECONDS, max_items: int = 5000) -> None:
        self._ttl, self._max = ttl, max_items
        self._lock = threading.Lock()
        self._items: "OrderedDict[str, tuple[float, dict]]" = OrderedDict()

    def put(self, nonce: str, data: dict) -> None:
        now = time.time()
        with self._lock:
            while self._items and next(iter(self._items.values()))[0] < now:
                self._items.popitem(last=False)
            while len(self._items) >= self._max:
                self._items.popitem(last=False)
            self._items[nonce] = (now + self._ttl, data)

    def pop(self, nonce: str) -> Optional[dict]:
        with self._lock:
            item = self._items.pop(nonce, None)
        if item is None or item[0] < time.time():
            return None
        return item[1]


_PENDING = _PendingStore()
# 新規タブで取得した TokenSet を元タブへ渡すための単回使用ストア（nonce キー・TTL 60 秒・pop で即削除）。
# put されるのは「有効な state + 正規のトークン交換が成功した」場合のみなので、件数は _PENDING により間接的に抑えられる。
_HANDOFF = _PendingStore(ttl=HANDOFF_TTL_SECONDS, max_items=HANDOFF_MAX_ITEMS)


def _encode_state(provider: str, nonce: str, binding: str) -> str:
    payload = json.dumps(
        {"p": provider, "n": nonce, "e": time.time() + STATE_TTL_SECONDS, "b": _binding_digest(binding)},
        separators=(",", ":"),
    ).encode()
    body = _b64e(payload)
    return f"v1.{body}.{_b64e(_mac(body.encode()))}"


def _decode_state(state: object, binding: str = "") -> tuple:
    """署名・期限・binding を検証して (provider, nonce) を返す。失敗理由は外に出さない。"""
    def fail(reason: str) -> OAuthStateError:
        logger.warning("OAuth state 検証失敗: %s", reason)
        return OAuthStateError(_GENERIC_STATE_MSG)

    if not isinstance(state, str) or len(state) > 1024:
        raise fail("形式")
    parts = state.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        raise fail("形式")
    try:
        given_sig = _b64d(parts[2])
        payload = json.loads(_b64d(parts[1]))
    except ValueError:
        raise fail("デコード") from None
    if not hmac.compare_digest(_mac(parts[1].encode()), given_sig):
        raise fail("署名")
    try:
        provider, nonce, exp, bind = payload["p"], payload["n"], float(payload["e"]), payload["b"]
    except (KeyError, TypeError, ValueError):
        raise fail("ペイロード") from None
    if not (isinstance(provider, str) and isinstance(nonce, str) and isinstance(bind, str)):
        raise fail("型")
    if time.time() > exp:
        raise fail("期限切れ")
    if bind and not (binding and hmac.compare_digest(bind, _binding_digest(binding))):
        raise fail("binding 不一致")
    return provider, nonce


def _pkce_challenge(verifier: str) -> str:
    return _b64e(hashlib.sha256(verifier.encode()).digest())


# ==========================================================
# 3. 認可フロー（共通）
# ==========================================================
def _begin_authorization(
    provider: str,
    creds: OAuthCredentials,
    *,
    scopes: Optional[tuple] = None,
    binding: str = "",
) -> tuple:
    """認可 URL と、その state に含まれる nonce を返す。nonce は URL 以外では元タブのセッションにのみ保持する。

    binding: ブラウザ固有の値（Cookie 由来のランダム値など）。渡すとログイン CSRF
             （攻撃者が自分の認可結果を被害者に踏ませる攻撃）まで防げる。
    """
    cfg = PROVIDERS[provider]
    nonce = secrets.token_urlsafe(32)
    pending = {"provider": provider, "redirect_uri": creds.redirect_uri}
    params = {
        "client_id": creds.client_id,
        "redirect_uri": creds.redirect_uri,
        "response_type": "code",
        "scope": " ".join(scopes if scopes is not None else cfg.default_scopes),
        "state": _encode_state(provider, nonce, binding),
        **dict(cfg.extra_auth_params),
    }
    if cfg.use_pkce:
        verifier = secrets.token_urlsafe(64)  # 86文字（RFC 7636: 43〜128）
        pending["code_verifier"] = verifier   # URL には載せずサーバー側にのみ保持
        params["code_challenge"] = _pkce_challenge(verifier)
        params["code_challenge_method"] = "S256"
    _PENDING.put(nonce, pending)
    url = f"{cfg.authorize_url}?{urllib.parse.urlencode(params, quote_via=urllib.parse.quote)}"
    return url, nonce


def begin_authorization(
    provider: str,
    creds: OAuthCredentials,
    *,
    scopes: Optional[tuple] = None,
    binding: str = "",
) -> str:
    """認可 URL を生成する（従来互換のシグネチャ）。

    binding: ブラウザ固有の値。ただし「新規タブ + 引き渡し」方式では新規タブが別セッションになるため、
             session_state 由来の値は渡さないこと（渡すとコールバック側で必ず不一致になる）。
    """
    return _begin_authorization(provider, creds, scopes=scopes, binding=binding)[0]

#各apiの更新に合せてcached_auth_urlを読み込むため
def get_browser_binding(*, secure: bool = False) -> str:
    """ブラウザ単位の紐づけ値（ログインCSRF対策）を生成・保持する"""
    key = "_oauth_browser_binding"
    val = st.session_state.get(key)
    if isinstance(val, str) and val:
        return val
    val = secrets.token_urlsafe(32)
    st.session_state[key] = val
    return ""

def _cache_keys(provider: str) -> tuple:
    return f"_cached_oauth_url_{provider}", f"_cached_oauth_nonce_{provider}"


def discard_cached_auth(provider: str) -> None:
    """キャッシュ済みの認可URLと nonce を破棄する。次回表示時に新しい state / nonce が発行される。"""
    for key in _cache_keys(provider):
        st.session_state.pop(key, None)


def cached_auth_url(
    provider: str,
    creds: OAuthCredentials,
    *,
    scopes: Optional[tuple] = None,
    binding: str = "",
) -> str:
    """再実行（rerun）のたびに新しいstateが発行されるのを防ぐため、認可URLと nonce をセッションに保持する"""
    url_key, nonce_key = _cache_keys(provider)
    cached, nonce = st.session_state.get(url_key), st.session_state.get(nonce_key)
    if isinstance(cached, str) and cached and isinstance(nonce, str) and nonce:
        return cached
    url, nonce = _begin_authorization(provider, creds, scopes=scopes, binding=binding)
    st.session_state[url_key] = url
    st.session_state[nonce_key] = nonce
    return url


def _safe_error_code(body: object) -> str:
    """プロバイダのエラー本文から、ホワイトリスト形式の error コードだけを取り出す。"""
    if isinstance(body, dict):
        code = body.get("error")
        if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,40}", code):
            return code
    return "unknown"


def _parse_scopes(value: object) -> tuple:
    if isinstance(value, list):
        return tuple(str(v) for v in value)
    if isinstance(value, str):
        return tuple(value.split())
    return ()


def _post_token(cfg: ProviderConfig, data: dict, *, is_refresh: bool) -> dict:
    try:
        res = requests.post(cfg.token_url, data=data, timeout=HTTP_TIMEOUT, allow_redirects=False)
    except requests.RequestException as exc:
        logger.warning("%s トークンエンドポイント接続失敗: %s", cfg.name, type(exc).__name__)
        raise TemporaryAuthError("認証サーバーに接続できませんでした。時間をおいて再試行してください。") from None
    try:
        body = res.json()
    except ValueError:
        body = {}
    if res.status_code == 200 and isinstance(body, dict):
        return body
    code = _safe_error_code(body)
    logger.warning("%s トークン要求失敗 status=%s error=%s", cfg.name, res.status_code, code)
    if res.status_code == 429 or res.status_code >= 500:
        raise TemporaryAuthError("認証サーバーが混み合っています。時間をおいて再試行してください。")
    if is_refresh and res.status_code in (400, 401):
        # 失効・取り消し・(Google testingモードの7日期限切れ) 等 → 再ログインが必要
        raise ReauthenticationRequired("セッションの有効期限が切れました。再ログインしてください。")
    raise OAuthProviderError(f"トークン取得に失敗しました（{code}）。")


def _tokenset_from_payload(
    provider: str,
    payload: dict,
    *,
    fallback_refresh: Optional[SecretStr] = None,
    fallback_scopes: tuple = (),
) -> TokenSet:
    access = payload.get("access_token")
    if not isinstance(access, str) or not access:
        raise OAuthProviderError("トークン応答の形式が不正です。")
    refresh = payload.get("refresh_token")
    # Twitch はリフレッシュ毎に refresh_token がローテーションする。Google は通常返さない。
    refresh_s = SecretStr(refresh) if isinstance(refresh, str) and refresh else fallback_refresh
    try:
        expires_in = int(payload.get("expires_in", 3600))
    except (TypeError, ValueError):
        expires_in = 3600
    expires_in = max(0, min(expires_in, 7 * 24 * 3600))
    return TokenSet(
        provider=provider,
        access_token=SecretStr(access),
        refresh_token=refresh_s,
        expires_at=time.time() + expires_in,
        scopes=_parse_scopes(payload.get("scope")) or fallback_scopes,
    )


def complete_authorization(
    provider: str,
    creds: OAuthCredentials,
    params: Mapping[str, str],
    *,
    binding: str = "",
) -> TokenSet:
    """コールバックのクエリ(code/state)を検証し、トークンへ交換する。"""
    cfg = PROVIDERS[provider]
    if "error" in params:
        raise OAuthProviderError(f"認可が完了しませんでした（{_safe_error_code({'error': params.get('error')})}）。")
    code = params.get("code")
    if not isinstance(code, str) or not code or len(code) > 2048:
        raise OAuthStateError(_GENERIC_STATE_MSG)

    state_provider, nonce = _decode_state(params.get("state"), binding)
    pending = _PENDING.pop(nonce)  # 単回使用: 2回目以降/期限切れは None
    if pending is None or state_provider != provider or pending["provider"] != provider:
        logger.warning("OAuth state 検証失敗: 未登録・使用済み・プロバイダ不一致")
        raise OAuthStateError(_GENERIC_STATE_MSG)

    data = {
        "client_id": creds.client_id,
        "client_secret": creds.client_secret.reveal(),
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": pending["redirect_uri"],
    }
    if "code_verifier" in pending:
        data["code_verifier"] = pending["code_verifier"]
    return _tokenset_from_payload(provider, _post_token(cfg, data, is_refresh=False))


def refresh_tokens(provider: str, creds: OAuthCredentials, tokens: TokenSet) -> TokenSet:
    cfg = PROVIDERS[provider]
    if not tokens.refresh_token:
        raise ReauthenticationRequired("再ログインしてください。")
    data = {
        "grant_type": "refresh_token",
        "refresh_token": tokens.refresh_token.reveal(),
        "client_id": creds.client_id,
        "client_secret": creds.client_secret.reveal(),
    }
    payload = _post_token(cfg, data, is_refresh=True)
    return _tokenset_from_payload(
        provider, payload, fallback_refresh=tokens.refresh_token, fallback_scopes=tokens.scopes
    )


def validate_twitch_token(access_token: str) -> bool:
    """Twitch はトークンの定期検証（1時間ごと）を求めている。有効なら True。"""
    try:
        res = requests.get(
            TWITCH_VALIDATE_URL,
            headers={"Authorization": f"OAuth {access_token}"},
            timeout=HTTP_TIMEOUT,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        logger.warning("twitch validate 接続失敗: %s", type(exc).__name__)
        raise TemporaryAuthError("トークン検証に失敗しました。") from None
    if res.status_code == 200:
        return True
    if res.status_code == 401:
        return False
    raise TemporaryAuthError("トークン検証に失敗しました。")


# ==========================================================
# 4. Streamlit セッション連携（メモリ内のみ・ディスク/キャッシュ非保存）
# ==========================================================
_SESSION_KEYS = {"twitch": "_auth_twitch", "google": "_auth_google"}
_CALLBACK_PARAMS = ("code", "state", "error", "error_description", "scope", "authuser", "prompt", "hd")


def store_tokens(tokens: TokenSet) -> None:
    st.session_state[_SESSION_KEYS[tokens.provider]] = tokens


def load_tokens(provider: str) -> Optional[TokenSet]:
    return st.session_state.get(_SESSION_KEYS[provider])


def clear_tokens(provider: str) -> None:
    st.session_state.pop(_SESSION_KEYS[provider], None)


def handle_oauth_callback(
    credentials: Mapping[str, OAuthCredentials], *, binding: str = ""
) -> Optional[TokenSet]:
    """スクリプト先頭で毎回呼ぶ。コールバックでなければ None。

    code は最初に URL から除去する（再実行・戻る・リロードでの再利用防止）。
    失敗時は AuthError 系を送出するので、呼び出し側で st.error(str(e)) する。
    """
    qp = st.query_params.to_dict()
    if not any(k in qp for k in ("code", "error")):
        return None
    for key in _CALLBACK_PARAMS:
        st.query_params.pop(key, None)

    provider, _ = _decode_state(qp.get("state"), binding)  # 署名検証済みの provider を得る
    creds = credentials.get(provider)
    if creds is None:
        raise OAuthStateError(_GENERIC_STATE_MSG)
    tokens = complete_authorization(provider, creds, qp, binding=binding)
    store_tokens(tokens)
    return tokens


def handle_oauth_callback_handoff(
    credentials: Mapping[str, OAuthCredentials], *, binding: str = ""
) -> Optional[str]:
    """【新規タブ側】コールバックを処理し、取得した TokenSet を元タブへ引き渡す。

    - コールバックでなければ None。成功時は provider 名を返す。失敗時は AuthError 系を送出する。
    - TokenSet はこのタブの session_state には保存しない（トークンの置き場所を元タブに一本化する）。
    - code は最初に URL から除去する（再実行・リロードでの再利用防止）。
    """
    qp = st.query_params.to_dict()
    if not any(k in qp for k in ("code", "error")):
        return None
    for key in _CALLBACK_PARAMS:
        st.query_params.pop(key, None)

    provider, nonce = _decode_state(qp.get("state"), binding)
    creds = credentials.get(provider)
    if creds is None:
        raise OAuthStateError(_GENERIC_STATE_MSG)
    tokens = complete_authorization(provider, creds, qp, binding=binding)
    _HANDOFF.put(nonce, {"tokens": tokens})
    return provider


def has_pending_handoff(provider: str) -> bool:
    """【元タブ側】このセッションが引き渡し待ちの認可フロー(nonce)を持っているか。"""
    _, nonce_key = _cache_keys(provider)
    nonce = st.session_state.get(nonce_key)
    return isinstance(nonce, str) and bool(nonce)


def claim_handed_off_tokens(provider: str) -> Optional[TokenSet]:
    """【元タブ側】新規タブが引き渡した TokenSet があれば回収して自セッションに保存する。

    回収は単回使用（pop）。成功時は認可URLキャッシュも破棄し、再ログイン時に新しい state/nonce を発行させる。
    """
    if provider not in PROVIDERS:
        return None
    _, nonce_key = _cache_keys(provider)
    nonce = st.session_state.get(nonce_key)
    if not isinstance(nonce, str) or not nonce:
        return None
    item = _HANDOFF.pop(nonce)
    if item is None:
        return None
    tokens = item.get("tokens")
    if not isinstance(tokens, TokenSet) or tokens.provider != provider:
        logger.warning("引き渡しデータの検証に失敗（provider 不一致または型不正）")
        return None
    store_tokens(tokens)
    discard_cached_auth(provider)
    return tokens


def get_valid_access_token(provider: str, creds: OAuthCredentials) -> str:
    """有効なアクセストークンを返す。期限切れなら自動リフレッシュ。

    戻り値は API 呼び出しの Authorization ヘッダにだけ使い、ログ・表示・キャッシュに渡さないこと。
    """
    tokens = load_tokens(provider)
    if tokens is None:
        raise ReauthenticationRequired("ログインしてください。")
    if tokens.is_expired():
        try:
            tokens = refresh_tokens(provider, creds, tokens)
        except ReauthenticationRequired:
            clear_tokens(provider)
            raise
        store_tokens(tokens)  # TemporaryAuthError の場合は旧トークンを保持して再試行可能にする
    return tokens.access_token.reveal()


def logout(provider: str, creds: OAuthCredentials) -> None:
    """プロバイダ側で失効 → ローカル破棄。失効に失敗してもローカルは必ず消す。"""
    tokens = load_tokens(provider)
    try:
        if tokens is not None:
            cfg = PROVIDERS[provider]
            data = {"token": tokens.access_token.reveal()}
            if provider == "twitch":
                data["client_id"] = creds.client_id
            requests.post(cfg.revoke_url, data=data, timeout=HTTP_TIMEOUT, allow_redirects=False)
    except requests.RequestException as exc:
        logger.warning("%s トークン失効に失敗: %s", provider, type(exc).__name__)
    finally:
        clear_tokens(provider)  # 参照を断つ（Python では完全なメモリ消去は保証できない）


# ==========================================================
# 5. URL入力検証（インジェクション / SSRF 対策）
#    方針: 入力 URL は一切そのまま使わず、ID を抽出して自前で再構築する。
# ==========================================================
@dataclass(frozen=True)
class ChannelRef:
    platform: str
    kind: str          # "channel" | "video"
    identifier: str
    canonical_url: str  # 常に固定ホストの https URL


_TWITCH_HOSTS = frozenset({"twitch.tv", "www.twitch.tv", "m.twitch.tv"})
_YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"})
_MAX_URL_LEN = 300

_TW_LOGIN = re.compile(r"[A-Za-z0-9_]{4,25}")
_TW_VIDEO = re.compile(r"[0-9]{1,20}")
_TW_RESERVED = frozenset({
    "videos", "directory", "downloads", "jobs", "settings", "subscriptions", "turbo", "wallet",
    "p", "friends", "inventory", "drops", "search", "u", "popout", "embed", "moderator",
})
_TW_TABS = frozenset({"videos", "schedule", "about"})
_YT_VIDEO = re.compile(r"[A-Za-z0-9_-]{11}")
_YT_CHANNEL = re.compile(r"UC[A-Za-z0-9_-]{22}")
_YT_HANDLE = re.compile(r"@[\w.\-]{3,30}")  # 日本語ハンドルを許容（\w は Unicode 対応）
_YT_TABS = frozenset({"videos", "streams", "live", "featured"})


def _parse_twitch(segs: list) -> Optional[tuple]:
    if len(segs) == 2 and segs[0] == "videos" and _TW_VIDEO.fullmatch(segs[1]):
        return "video", segs[1], f"https://www.twitch.tv/videos/{segs[1]}"
    if (
        1 <= len(segs) <= 2
        and _TW_LOGIN.fullmatch(segs[0])
        and segs[0].lower() not in _TW_RESERVED
        and (len(segs) == 1 or segs[1] in _TW_TABS)
    ):
        login = segs[0].lower()
        return "channel", login, f"https://www.twitch.tv/{login}"
    return None


def _parse_youtube(host: str, segs: list, query: str) -> Optional[tuple]:
    if host == "youtu.be":
        if len(segs) == 1 and _YT_VIDEO.fullmatch(segs[0]):
            return "video", segs[0], f"https://www.youtube.com/watch?v={segs[0]}"
        return None
    if not segs:
        return None
    head = segs[0]
    if head == "watch" and len(segs) == 1:
        vs = urllib.parse.parse_qs(query).get("v", [])
        if len(vs) == 1 and _YT_VIDEO.fullmatch(vs[0]):
            return "video", vs[0], f"https://www.youtube.com/watch?v={vs[0]}"
    elif head == "live" and len(segs) == 2 and _YT_VIDEO.fullmatch(segs[1]):
        return "video", segs[1], f"https://www.youtube.com/watch?v={segs[1]}"
    elif head.startswith("@") and _YT_HANDLE.fullmatch(head) and (
        len(segs) == 1 or (len(segs) == 2 and segs[1] in _YT_TABS)
    ):
        return "channel", head, f"https://www.youtube.com/{urllib.parse.quote(head, safe='@')}"
    elif head == "channel" and len(segs) == 2 and _YT_CHANNEL.fullmatch(segs[1]):
        return "channel", segs[1], f"https://www.youtube.com/channel/{segs[1]}"
    return None


def parse_channel_url(url: object, platform: str) -> Optional[ChannelRef]:
    """検証に通れば ChannelRef、通らなければ None。以降の通信には canonical_url / identifier のみ使う。"""
    if not isinstance(url, str):
        return None
    url = url.strip()
    if not url or len(url) > _MAX_URL_LEN or "\\" in url:
        return None
    if any(ord(c) < 0x20 or ord(c) == 0x7F or c.isspace() for c in url):
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
        return None
    if port not in (None, 80, 443):
        return None

    host = (parsed.hostname or "").lower().rstrip(".")
    path = urllib.parse.unquote(parsed.path).strip("/")
    segs = path.split("/") if path else []
    if any(s in ("", ".", "..") for s in segs):
        return None

    platform_norm = platform.strip().lower() if isinstance(platform, str) else ""
    if platform_norm == "twitch" and host in _TWITCH_HOSTS:
        result = _parse_twitch(segs)
    elif platform_norm == "youtube" and host in _YOUTUBE_HOSTS:
        result = _parse_youtube(host, segs, parsed.query)
    else:
        return None
    if result is None:
        return None
    kind, identifier, canonical = result
    return ChannelRef(platform_norm, kind, identifier, canonical)


def validate_channel_url(url: str, platform: str) -> bool:
    """後方互換の bool 版。新規コードでは parse_channel_url を推奨。"""
    return parse_channel_url(url, platform) is not None

__all__ = [
    "AuthError", "OAuthStateError", "OAuthProviderError", "TemporaryAuthError", "ReauthenticationRequired",
    "SecretStr", "OAuthCredentials", "TokenSet", "ChannelRef", "TWITCH", "GOOGLE",
    "get_secret", "install_log_redaction", "begin_authorization", "cached_auth_url", "get_browser_binding",
    "complete_authorization", "refresh_tokens", "discard_cached_auth", "handle_oauth_callback_handoff",
    "has_pending_handoff", "claim_handed_off_tokens", "validate_twitch_token", "handle_oauth_callback",
    "get_valid_access_token", "logout", "store_tokens", "load_tokens", "clear_tokens",
    "parse_channel_url", "validate_channel_url",
]
from __future__ import annotations

import html
import logging
import time
from datetime import datetime, timedelta

import pandas as pd
import streamlit as st

from api_common import (
    GLOBAL_FETCH_LIMITER,
    HARD_MAX_RESULTS,
    IP_FETCH_LIMITER,
    RECORD_COLUMNS,
    ApiError,
    ApiUnauthorized,
    FetchResult,
    sanitize_image_url,
)
from auth_security import (
    AuthError,
    OAuthCredentials,
    SecretStr,
    cached_auth_url,
    claim_handed_off_tokens,
    clear_tokens,
    discard_cached_auth,
    get_secret,
    get_valid_access_token,
    handle_oauth_callback_handoff,
    has_pending_handoff,
    install_log_redaction,
    load_tokens,
    logout,
    parse_channel_url,
)
from sheets_api import append_records_to_sheet, sanitize_cell_value
from twitch_api import fetch_twitch_data
from youtube_api import fetch_youtube_data

logger = logging.getLogger("app")

# 1. ページ設定とログマスキング（install_log_redaction は冪等）
st.set_page_config(page_title="配信データ取得ツール", layout="wide")
install_log_redaction()


# 2. OAuth認証情報の構築
def build_oauth_credentials() -> tuple[dict, str]:
    """(認証情報, 設定エラーメッセージ)。APP_REDIRECT_URI 未設定や不正値では OAuth を無効化する。"""
    redirect_uri = get_secret("APP_REDIRECT_URI")
    candidates = {
        "twitch": (get_secret("TWITCH_CLIENT_ID"), get_secret("TWITCH_CLIENT_SECRET")),
        "google": (get_secret("GOOGLE_CLIENT_ID"), get_secret("GOOGLE_CLIENT_SECRET")),
    }
    configured = {k: v for k, v in candidates.items() if all(v)}
    if not configured:
        return {}, ""
    if not redirect_uri:
        return {}, "APP_REDIRECT_URI が未設定のため、OAuthログインを無効にしています。"
    creds = {}
    try:
        for provider, (cid, sec) in configured.items():
            creds[provider] = OAuthCredentials(client_id=cid, client_secret=SecretStr(sec), redirect_uri=redirect_uri)
    except ValueError as exc:
        return {}, f"OAuth設定エラー: {exc}"
    return creds, ""


oauth_creds, oauth_config_error = build_oauth_credentials()

# 新規タブ方式では、コールバックを受ける新規タブが「別の Streamlit セッション」になる。
# session_state 由来の binding は引き継げず、渡すと state 検証で必ず不一致になるため使用しない。
binding = ""


def close_this_tab() -> None:
    """新規タブ自身を閉じる試行。ブラウザが許可しない場合は何も起きない（案内文で補う）。"""
    script = (
        "<script>(function(){"
        "try{window.top.close();}catch(e){}"
        "try{window.close();}catch(e){}"
        "})();</script>"
    )
    try:
        st.html(script, unsafe_allow_javascript=True)
    except TypeError:
        import streamlit.components.v1 as components
        components.html(script, height=0)


# 3. OAuthコールバック（?code=...&state=...）の処理 = 認可後に戻ってきた「新規タブ」側
callback_provider = None
callback_error = ""
try:
    callback_provider = handle_oauth_callback_handoff(oauth_creds, binding=binding)
except AuthError as e:
    callback_error = f"認証エラー: {e}"
except RuntimeError as e:
    logger.error("OAuth設定エラー: %s", type(e).__name__)
    callback_error = "サーバーの認証設定に問題があります。管理者にご連絡ください。"

if callback_error:
    st.error(callback_error)
    st.info("このタブを閉じ、元の画面で「ログインリンクを更新」を押してからやり直してください。")
    st.stop()
if callback_provider is not None:
    st.success("認証が完了しました。自動的に閉じない場合はこのタブを閉じて元の画面にお戻りください。")
    close_this_tab()
    st.stop()

# 4. セッション状態の初期化
st.session_state.setdefault("platform", "Twitch")
st.session_state.setdefault("last_fetch_time", 0.0)

# 元タブ: 新規タブから引き渡されたトークンを回収した直後の通知
claimed_provider = st.session_state.pop("_oauth_just_claimed", None)
if claimed_provider in ("twitch", "google"):
    st.toast(f"{claimed_provider.capitalize()} のOAuth認証が完了しました。")

active_color = "#9146FF" if st.session_state.platform == "Twitch" else "#FF0000"
active_hover = "#772CE8" if st.session_state.platform == "Twitch" else "#CC0000"

# プラットフォームボタン用インラインSVGアイコン（データURI化）
_TW_ICON_FILL = "%23FFFFFF" if st.session_state.platform == "Twitch" else "%239146FF"
_YT_ICON_FILL = "%23FFFFFF" if st.session_state.platform == "YouTube" else "%23FF0000"

_SVG_NS = "http://" + "www.w3.org/2000/svg"
_TW_SVG_URI = (
    f"data:image/svg+xml,%3Csvg xmlns='{_SVG_NS}' viewBox='0 0 24 24' fill='{_TW_ICON_FILL}'%3E"
    "%3Cpath d='M11.571 4.714h1.715v5.143H11.57zm4.715 0H18v5.143h-1.714zM6 0L1.714 4.286v15.428h5.143V24l4.286-4.286h3.428L22.286 12V0zm14.571 11.143l-3.428 3.428h-3.429l-3 3v-3H6.857V1.714h13.714Z'/%3E%3C/svg%3E"
)
_YT_SVG_URI = (
    f"data:image/svg+xml,%3Csvg xmlns='{_SVG_NS}' viewBox='0 0 24 24' fill='{_YT_ICON_FILL}'%3E"
    "%3Cpath d='M23.498 6.186a3.016 3.016 0 0 0-2.122-2.136C19.505 3.545 12 3.545 12 3.545s-7.505 0-9.377.505A3.017 3.017 0 0 0 .502 6.186C0 8.07 0 12 0 12s0 3.93.502 5.814a3.016 3.016 0 0 0 2.122 2.136c1.871.505 9.376.505 9.376.505s7.505 0 9.377-.505a3.015 3.015 0 0 0 2.122-2.136C24 15.93 24 12 24 12s0-3.93-.502-5.814zM9.545 15.568V8.432L15.818 12l-6.273 3.568z'/%3E%3C/svg%3E"
)

# 取得済みチャンネルのバナーがある場合はページ全体の背景に薄く投影する
_saved_result = st.session_state.get("result") or {}
_saved_ch = _saved_result.get("channel_info") or {}
_bg_banner_url = sanitize_image_url(_saved_ch.get("banner_url", ""))
_bg_banner_css = ""
if _bg_banner_url:
    _safe_bg = html.escape(_bg_banner_url, quote=True)
    _bg_banner_css = f"""
    .stApp::before {{
        content: "";
        position: fixed;
        inset: 0;
        background-image: url("{_safe_bg}");
        background-size: cover;
        background-position: center top;
        background-repeat: no-repeat;
        opacity: 0.11;
        pointer-events: none;
        z-index: 0;
        mask-image: linear-gradient(to bottom, rgba(0,0,0,0.85) 0%, rgba(0,0,0,0.35) 55%, rgba(0,0,0,0.08) 100%);
        -webkit-mask-image: linear-gradient(to bottom, rgba(0,0,0,0.85) 0%, rgba(0,0,0,0.35) 55%, rgba(0,0,0,0.08) 100%);
    }}
    """

# 全体デザイン・家電スイッチ・数値入力+-非表示・レスポンシブ対応のカスタムCSS
st.markdown(f"""
<style>
{_bg_banner_css}

.block-container {{
    padding-top: 4.2rem;
    padding-bottom: 3rem;
    max-width: 1200px;
    position: relative;
    z-index: 1;
}}

/* ヘッダーエリア */
.app-header {{
    border-left: 4px solid {active_color};
    padding-left: 14px;
    margin-bottom: 1.5rem;
}}
.app-title {{
    font-size: 1.65rem;
    font-weight: 700;
    margin: 0;
    line-height: 1.35;
    letter-spacing: -0.01em;
}}
.app-subtitle {{
    font-size: 0.88rem;
    opacity: 0.75;
    margin-top: 4px;
    margin-bottom: 0;
}}

/* 家電スイッチ風ボタン・アクションボタン共通 */
div.stButton > button {{
    height: 2.95em;
    font-weight: 700;
    font-size: 0.98rem;
    border-radius: 8px;
    transition: all 0.18s ease;
}}
div.stButton > button[kind="primary"] {{
    background-color: {active_color};
    border-color: {active_color};
    color: #FFFFFF;
    box-shadow: 0 3px 10px rgba(0, 0, 0, 0.14);
}}
div.stButton > button[kind="primary"]:hover {{
    background-color: {active_hover};
    border-color: {active_hover};
    color: #FFFFFF;
}}
div.stButton > button[kind="secondary"] {{
    opacity: 0.65;
    border: 1px solid rgba(128, 128, 128, 0.35);
}}
div.stButton > button[kind="secondary"]:hover {{
    opacity: 0.92;
    border-color: {active_color};
}}
div.stButton > button[kind="secondary"]:hover {{
    opacity: 0.92;
    border-color: {active_color};
}}
.st-key-btn_twitch button[kind="secondary"]:hover {{
    border-color: #9146FF !important;
}}
.st-key-btn_youtube button[kind="secondary"]:hover {{
    border-color: #FF0000 !important;
}}

/* プラットフォーム切り替えボタン内のSVGアイコン配置（pタグ1箇所のみに限定） */
.st-key-btn_twitch button p::before,
.st-key-btn_youtube button p::before {{
    content: "";
    display: inline-block;
    width: 1.15em;
    height: 1.15em;
    margin-right: 0.48em;
    vertical-align: -0.18em;
    background-size: contain;
    background-repeat: no-repeat;
    background-position: center;
}}
.st-key-btn_twitch button p::before {{
    background-image: url("{_TW_SVG_URI}");
}}
.st-key-btn_youtube button p::before {{
    background-image: url("{_YT_SVG_URI}");
}}

/* 数値入力の +- ステッパーボタンを非表示にする */
button[data-testid="stNumberInputStepUp"],
button[data-testid="stNumberInputStepDown"] {{
    display: none !important;
}}

/* 認証ステータスカード */
.auth-card {{
    background-color: var(--secondary-background-color);
    border: 1px solid rgba(128, 128, 128, 0.22);
    border-radius: 10px;
    padding: 12px 16px;
    margin-top: 10px;
    margin-bottom: 6px;
}}

/* チャンネルプロフィールカード（ブラウザの Light / Dark / System テーマに自動追従） */
.channel-card {{
    position: relative;
    border-radius: 12px;
    overflow: hidden;
    border: 1px solid rgba(128, 128, 128, 0.28);
    background-color: #FFFFFF;
    color: #1F2328;
    margin-top: 8px;
    margin-bottom: 16px;
    box-shadow: 0 4px 14px rgba(0, 0, 0, 0.10);
}}
.channel-banner {{
    height: 115px;
    width: 100%;
    background-size: cover;
    background-position: center;
    background-color: {active_color};
}}
.channel-body {{
    display: flex;
    align-items: center;
    gap: 14px;
    padding: 12px 18px 14px 18px;
    background-color: #FFFFFF;
}}
.channel-avatar {{
    width: 62px;
    height: 62px;
    border-radius: 50%;
    object-fit: cover;
    border: 3px solid #FFFFFF;
    margin-top: -36px;
    background-color: #F0F2F6;
    flex-shrink: 0;
}}
.channel-meta {{
    min-width: 0;
    flex: 1;
}}
.channel-name {{
    font-size: 1.12rem;
    font-weight: 700;
    margin: 0;
    line-height: 1.3;
    text-decoration: none;
    color: #1F2328 !important;
}}
.channel-name:hover {{
    color: {active_color} !important;
    text-decoration: underline;
}}
.channel-handle {{
    font-size: 0.84rem;
    color: #59636E;
    margin-left: 6px;
}}
.channel-desc {{
    font-size: 0.84rem;
    color: #424A53;
    margin: 4px 0 0 0;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
}}

/* ブラウザ・OSがダークモード（System含む）のときの配色 */
@media (prefers-color-scheme: dark) {{
    .channel-card,
    .channel-body {{
        background-color: #1E1E24;
        color: #F0F2F6;
    }}
    .channel-avatar {{
        border-color: #1E1E24;
        background-color: #2B2B33;
    }}
    .channel-name {{
        color: #FFFFFF !important;
    }}
    .channel-handle {{
        color: #A0A8B4;
    }}
    .channel-desc {{
        color: #C2C8D0;
    }}
}}
.channel-banner {{
    height: 115px;
    width: 100%;
    background-size: cover;
    background-position: center;
    background-color: {active_color};
    opacity: 0.92;
}}
.channel-body {{
    display: flex;
    align-items: center;
    gap: 14px;
    padding: 12px 18px 14px 18px;
}}
.channel-avatar {{
    width: 62px;
    height: 62px;
    border-radius: 50%;
    object-fit: cover;
    border: 2px solid rgba(128, 128, 128, 0.25);
    margin-top: 0;
    background-color: #F0F2F6;
    flex-shrink: 0;
}}
.channel-meta {{
    min-width: 0;
    flex: 1;
}}
.channel-name {{
    font-size: 1.12rem;
    font-weight: 700;
    margin: 0;
    line-height: 1.3;
    text-decoration: none;
    color: var(--text-color);
}}
.channel-name:hover {{
    color: {active_color};
    text-decoration: underline;
}}
.channel-handle {{
    font-size: 0.84rem;
    opacity: 0.72;
    margin-left: 6px;
}}
.channel-desc {{
    font-size: 0.84rem;
    opacity: 0.8;
    margin: 4px 0 0 0;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
}}

/* スマホ画面（768px以下）での最適化 */
@media (max-width: 768px) {{
    .block-container {{
        padding-top: 3.6rem;
        padding-left: 1rem;
        padding-right: 1rem;
    }}
    .app-title {{
        font-size: 1.35rem;
    }}
    .channel-banner {{
        height: 86px;
    }}
    .channel-avatar {{
        width: 52px;
        height: 52px;
        margin-top: 0;
    }}
    /* データフレームの全画面（FullScreen）表示時に上部ツールバーと重ならないよう余白を確保 */
    div[data-testid="stFullScreenFrame"] > div,
    div[data-testid="stElementToolbar"] ~ div[style*="position: fixed"] {{
        padding-top: 3.8rem !important;
        box-sizing: border-box !important;
    }}
    /* データフレーム全画面（FullScreen）表示時の上部バー重なり防止 */
    div[data-testid="stFullScreenFrame"],
    div[data-testid="stDataFrameResizable"][style*="position: fixed"],
    div[style*="position: fixed"][style*="inset: 0"] {{
        padding-top: 3.8rem !important;
        box-sizing: border-box !important;
    }}
}}
</style>
""", unsafe_allow_html=True)

st.markdown("""
<div class="app-header">
    <p class="app-title">配信データ取得ツール</p>
    <p class="app-subtitle">Twitch・YouTubeの配信アーカイブや動画一覧を安全に取得・出力</p>
</div>
""", unsafe_allow_html=True)

if oauth_config_error:
    st.warning(oauth_config_error)

def render_login(provider: str, label: str, missing_msg: str) -> None:
    '''新規タブ（target="_blank"）で認可画面を開くログインリンクを表示する'''
    creds = oauth_creds.get(provider)
    if creds is None:
        st.warning(missing_msg)
        return
    try:
        url = cached_auth_url(provider, creds, binding=binding)
    except (RuntimeError, ValueError) as exc:
        logger.error("認可URLの生成に失敗: %s", type(exc).__name__)
        st.error("サーバーの認証設定に問題があります。管理者にご連絡ください。")
        return

    safe_url = html.escape(url, quote=True)
    safe_label = html.escape(label)
    hover_color = "#9146FF" if provider == "twitch" else "#FF0000"
    st.markdown(
        f"""
        <a href="{safe_url}" target="_blank" rel="noopener noreferrer" style="
            display: inline-block;
            padding: 0.55em 1.2em;
            background-color: #ffffff;
            color: #31333F;
            border: 1px solid rgba(49, 51, 63, 0.25);
            border-radius: 8px;
            text-decoration: none;
            font-weight: 600;
            font-size: 0.95rem;
            transition: all 0.2s ease;
        " onmouseover="this.style.borderColor='{hover_color}'; this.style.color='{hover_color}';"
           onmouseout="this.style.borderColor='rgba(49, 51, 63, 0.25)'; this.style.color='#31333F';">
            {safe_label}
        </a>
        """,
        unsafe_allow_html=True,
    )
    st.caption("別のタブで認証を完了すると、この画面が自動的にログイン済み表示に切り替わります。")
    if st.button("ログインリンクを更新", key=f"btn_refresh_login_{provider}"):
        discard_cached_auth(provider)
        st.rerun()


@st.fragment(run_every=2)
def poll_oauth_handoff() -> None:
    '''元タブ: 2秒ごとに「引き渡しストア」だけを軽量に確認し、回収できたらアプリ全体を再実行する。'''
    for p in oauth_creds:
        if load_tokens(p) is None and claim_handed_off_tokens(p) is not None:
            st.session_state["_oauth_just_claimed"] = p
            st.rerun()


def client_key() -> str:
    '''レート制限用のクライアント識別子。'''
    try:
        xff = st.context.headers.get("X-Forwarded-For", "")
    except Exception:
        return "unknown"
    parts = [p.strip() for p in xff.split(",") if p.strip()]
    return parts[-1][:64] if parts else "direct"


# 5. プラットフォーム切り替えスイッチ
col_tw, col_yt = st.columns(2)
with col_tw:
    tw_type = "primary" if st.session_state.platform == "Twitch" else "secondary"
    if st.button("Twitch", key="btn_twitch", type=tw_type, use_container_width=True):
        st.session_state.platform = "Twitch"
        st.rerun()
with col_yt:
    yt_type = "primary" if st.session_state.platform == "YouTube" else "secondary"
    if st.button("YouTube", key="btn_youtube", type=yt_type, use_container_width=True):
        st.session_state.platform = "YouTube"
        st.rerun()

platform = st.session_state.platform

# 選択中プラットフォームのすぐ下にログインボタン（または認証済み表示）を配置
if platform == "Twitch":
    if load_tokens("twitch") is not None:
        c_status, c_out = st.columns(2)
        with c_status:
            st.success("Twitch ログイン済み")
        with c_out:
            if st.button("ログアウト", key="btn_tw_logout", use_container_width=True) and "twitch" in oauth_creds:
                logout("twitch", oauth_creds["twitch"])
                st.rerun()
    else:
        render_login(
            "twitch",
            "Twitchアカウントでログイン",
            "OAuth認証を利用するには、サーバー側のSecretsにTwitchキーを設定してください。",
        )
else:
    if load_tokens("google") is not None:
        c_status, c_out = st.columns(2)
        with c_status:
            st.success("Google ログイン済み")
        with c_out:
            if st.button("ログアウト", key="btn_gg_logout", use_container_width=True) and "google" in oauth_creds:
                logout("google", oauth_creds["google"])
                st.rerun()
    else:
        render_login(
            "google",
            "Googleアカウントでログイン",
            "Google OAuthを利用するには、サーバー側のSecretsにGoogleキーを設定してください。",
        )

if any(load_tokens(p) is None and has_pending_handoff(p) for p in oauth_creds):
    poll_oauth_handoff()

st.divider()

# 6. プラットフォームごとの入力エリア
client_id_input = ""
client_secret_input = ""
youtube_api_key_input = ""
cap_note = f"（安全のため最大 {HARD_MAX_RESULTS} 件）"


def render_limit_selector(presets: tuple, default_val: int, key_prefix: str) -> tuple[int, bool]:
    '''プリセットプルダウン + 自由入力（+-ボタンなし） + 上限なしチェックボックスを描画する。'''
    fetch_all = st.checkbox(f"上限なし（全件取得）{cap_note}", key=f"{key_prefix}_all")
    options = tuple(f"{n} 件" for n in presets) + ("任意の件数を直接入力",)
    default_label = f"{default_val} 件" if default_val in presets else options[-1]
    selected = st.selectbox(
        "最大取得件数",
        options=options,
        index=options.index(default_label),
        disabled=fetch_all,
        key=f"{key_prefix}_preset",
    )
    if selected == "任意の件数を直接入力":
        val = st.number_input(
            f"取得件数を入力（1〜{HARD_MAX_RESULTS}件）",
            min_value=1,
            max_value=HARD_MAX_RESULTS,
            value=default_val,
            step=1,
            disabled=fetch_all,
            key=f"{key_prefix}_custom_num",
        )
        return int(val), fetch_all
    num_str = next(iter(selected.split()), str(default_val))
    return int(num_str), fetch_all


if platform == "Twitch":
    col_type, col_limit = st.columns(2)
    with col_type:
        target_type = st.radio("取得対象", ("アーカイブ", "クリップ"), horizontal=True)
    with col_limit:
        if target_type == "アーカイブ":
            max_results, fetch_all = render_limit_selector((10, 50, 100), 100, "tw_arc")
        else:
            max_results, fetch_all = render_limit_selector((50, 100), 50, "tw_clip")

    channel_url = st.text_input("取得先チャンネルURL", placeholder="https://twitch.tv")

    with st.expander("詳細設定（独自のTwitch APIキーを使う場合）", expanded=False):
        st.caption("両方入力した場合のみ有効です。この場合、OAuthログインは使用せず、入力したキー単独で取得します。")
        c1, c2 = st.columns(2)
        with c1:
            client_id_input = st.text_input(
                "Twitch Client ID（[Twitch Developer Console](https://twitch.tv)）", type="password")
        with c2:
            client_secret_input = st.text_input(
                "Twitch Client Secret（[Twitch Developer Console](https://twitch.tv)）", type="password")

else:  # YouTube
    col_type, col_limit = st.columns(2)
    with col_type:
        target_type = st.radio("取得対象", ("動画", "ショート"), horizontal=True)
    with col_limit:
        max_results, fetch_all = render_limit_selector((50, 100, 150), 50, f"yt_{target_type}")

    channel_url = st.text_input("取得先チャンネルURL", placeholder="https://youtube.com")

    with st.expander("詳細設定（独自のYouTube APIキーを使う場合）", expanded=False):
        youtube_api_key_input = st.text_input(
            "YouTube Data API Key（[Google Cloud Console](https://google.com)）",
            type="password",
        )

# 7. Googleスプレッドシート保存設定（OAuth連携）
with st.expander("Googleスプレッドシート保存設定（任意）", expanded=False):
    save_to_sheet = st.checkbox("取得と同時にスプレッドシートへ書き込む", value=False)
    sheet_url = ""
    sheet_name = "シート1"
    if save_to_sheet:
        if load_tokens("google") is None:
            st.caption("書き込むには、上の「YouTube」切り替えからGoogleアカウントでログインしてください。")
        sheet_url = st.text_input("保存先スプレッドシートURL", placeholder="https://google.com...")
        sheet_name = st.text_input("書き込み先のシート名", value="シート1")

st.write("")

# 8. 取得ボタン
_, col_btn, _ = st.columns(3)
with col_btn:
    submit_btn = st.button("取得を実行する", key="btn_submit", type="primary", use_container_width=True)


# 9. 実行処理
def demo_records(channel_ref) -> list:
    today = datetime.now()
    return [
        {"配信日": today.strftime("%Y-%m-%d"), "タイトル": f"【デモ/{platform}】サンプル配信タイトル #1",
         "カテゴリ": "雑談 / Just Chatting", "URL": channel_ref.canonical_url, "プラットフォーム": platform},
        {"配信日": (today - timedelta(days=1)).strftime("%Y-%m-%d"), "タイトル": f"【デモ/{platform}】サンプル配信タイトル #2",
         "カテゴリ": "ゲーム実況", "URL": channel_ref.canonical_url, "プラットフォーム": platform},
    ]


def demo_channel_info(channel_ref) -> dict:
    return {
        "platform": platform,
        "name": f"{channel_ref.identifier}（デモ表示）",
        "handle": channel_ref.identifier if channel_ref.identifier.startswith("@") else f"@{channel_ref.identifier}",
        "description": "APIキー未設定のためデモ用チャンネル情報を表示しています。",
        "avatar_url": "",
        "banner_url": "",
        "channel_url": channel_ref.canonical_url,
    }


def write_to_sheet(records: list) -> tuple[str, str]:
    '''(レベル, メッセージ)。書き込みの失敗は取得結果の表示を妨げない。'''
    if not sheet_url:
        return "warning", "保存先スプレッドシートURLが未入力のため、書き込みをスキップしました。"
    if load_tokens("google") is None or "google" not in oauth_creds:
        return "warning", "Googleアカウントでログインしていないため、書き込みをスキップしました。"
    try:
        token = get_valid_access_token("google", oauth_creds["google"])
        n = append_records_to_sheet(sheet_url, sheet_name, records, token)
        return "success", f"スプレッドシートに **{n} 件** 書き込みました。"
    except AuthError as e:
        return "error", f"{e}"
    except ApiUnauthorized:
        clear_tokens("google")
        return "error", "Googleの認証が無効になりました。再ログインしてください。"
    except (ApiError, ValueError) as e:
        return "error", f"スプレッドシートへの書き込みに失敗しました: {e}"
    except Exception as e:
        logger.error("sheet write unexpected: %s", type(e).__name__)
        return "error", "スプレッドシートへの書き込み中に予期しないエラーが発生しました。"


def handle_submit() -> None:
    # (a) セッション単位のクールダウン（連打防止）
    now = time.time()
    if now - st.session_state.last_fetch_time < 3.0:
        st.warning("連続実行を制限しています。数秒おいてから再度お試しください。")
        return
    st.session_state.last_fetch_time = now

    # (b) URL検証＆ID抽出
    channel_ref = parse_channel_url(channel_url, platform)
    if channel_ref is None:
        st.error(f"有効な {platform} のチャンネルまたは動画URLを入力してください。")
        return

    # (c) 資格情報の決定（Twitchは「独自キー」と「サーバーOAuth/アプリ」を混在させない）
    byo = False
    tw_kwargs: dict = {}
    yt_key = ""
    if platform == "Twitch":
        byo_id, byo_secret = client_id_input.strip(), client_secret_input.strip()
        if bool(byo_id) != bool(byo_secret):
            st.error("Client ID と Client Secret は両方入力してください。")
            return
        if byo_id:
            byo = True
            tw_kwargs = {"client_id": byo_id, "client_secret": byo_secret, "user_access_token": "", "cache_app_token": False}
        else:
            server_id, server_secret = get_secret("TWITCH_CLIENT_ID"), get_secret("TWITCH_CLIENT_SECRET")
            logged_in = load_tokens("twitch") is not None and "twitch" in oauth_creds
            if server_id and (server_secret or logged_in):
                tw_kwargs = {"client_id": server_id, "client_secret": server_secret, "user_access_token": "",
                             "cache_app_token": True}
    else:
        key_in = youtube_api_key_input.strip()
        byo = bool(key_in)
        yt_key = key_in or get_secret("YOUTUBE_API_KEY")

    demo = not (tw_kwargs if platform == "Twitch" else yt_key)

    # (d) クライアント単位 / サーバー全体のレート制限（サーバー資格情報の濫用対策）
    if not demo:
        wait = IP_FETCH_LIMITER.acquire(client_key())
        if not wait and not byo:
            wait = GLOBAL_FETCH_LIMITER.acquire("global")
        if wait:
            st.warning(f"混み合っています。約 {int(wait) + 1} 秒後に再度お試しください。")
            return

    status_text = st.empty()

    def update_progress(count: int) -> None:
        status_text.info(f"データを分割取得中... 現在 **{count} 件** 取得完了")

    st.session_state.pop("result", None)
    try:
        if demo:
            fetched = FetchResult(
                demo_records(channel_ref),
                "APIキーが設定されていないため、デモ用のサンプルデータを表示しています。",
                channel_info=demo_channel_info(channel_ref),
            )
        elif platform == "Twitch":
            if not byo and load_tokens("twitch") is not None and "twitch" in oauth_creds:
                tw_kwargs["user_access_token"] = get_valid_access_token("twitch", oauth_creds["twitch"])
            fetched = fetch_twitch_data(
                channel_ref=channel_ref, target_type=target_type, max_results=max_results, fetch_all=fetch_all,
                progress_callback=update_progress, **tw_kwargs,
            )
        else:
            fetched = fetch_youtube_data(
                channel_ref=channel_ref, target_type=target_type, api_key=yt_key, max_results=max_results,
                fetch_all=fetch_all, progress_callback=update_progress,
            )
        status_text.empty()

        sheet_status = None
        if fetched.records and save_to_sheet and not demo:
            sheet_status = write_to_sheet(fetched.records)

        st.session_state["result"] = {
            "records": fetched.records,
            "note": fetched.note,
            "platform": platform,
            "target_type": target_type,
            "demo": demo,
            "sheet_status": sheet_status,
            "channel_info": fetched.channel_info,
        }
        st.session_state["_scroll_to_result"] = True
        # ページ上部CSSの背景バナー（.stApp::before）を即座に反映させるため再実行する
        st.rerun()
    except AuthError as e:
        status_text.empty()
        st.error(f"認証エラー: {e}")
    except ApiUnauthorized:
        status_text.empty()
        if platform == "Twitch":
            clear_tokens("twitch")
        st.error("認証が無効です。再ログインするか、APIキーを確認してください。")
    except ApiError as e:
        status_text.empty()
        st.error(f"{e}")
    except Exception as e:
        status_text.empty()
        logger.error("fetch unexpected: %s", type(e).__name__)
        st.error("予期しないエラーが発生しました。時間をおいて再度お試しください。")


if submit_btn:
    handle_submit()


# 10. 結果表示（取得直後も、その後の再実行でも表示される）
def sanitize_frame(df: pd.DataFrame) -> pd.DataFrame:
    return df.apply(lambda col: col.map(sanitize_cell_value))


def render_channel_card(ch_info: dict) -> None:
    '''取得結果プレビューとデータ一覧の間にチャンネルのバナー・アイコン・名前カードを描画する。'''
    if not isinstance(ch_info, dict) or not ch_info:
        return
    name = html.escape(str(ch_info.get("name") or "チャンネル"))
    handle = html.escape(str(ch_info.get("handle") or ""))
    desc = html.escape(str(ch_info.get("description") or ""))
    ch_url_raw = str(ch_info.get("channel_url") or "")
    ch_url = html.escape(ch_url_raw, quote=True) if ch_url_raw.startswith("https://") else "#"

    avatar_url = sanitize_image_url(ch_info.get("avatar_url", ""))
    banner_url = sanitize_image_url(ch_info.get("banner_url", ""))

    banner_style = (
        f"background-image: url('{html.escape(banner_url, quote=True)}');"
        if banner_url
        else ""
    )
    if avatar_url:
        avatar_html = f'<img class="channel-avatar" src="{html.escape(avatar_url, quote=True)}" alt="icon">'
    else:
        initial = html.escape((str(ch_info.get("name") or "C")[:1]).upper())
        avatar_html = (
            f'<div class="channel-avatar" style="display:flex;align-items:center;justify-content:center;'
            f'font-weight:700;font-size:1.3rem;">{initial}</div>'
        )

    handle_html = f'<span class="channel-handle">{handle}</span>' if handle else ""
    desc_html = f'<p class="channel-desc">{desc}</p>' if desc else ""

    card_html = (
        f'<div class="channel-card">'
        f'<div class="channel-banner" style="{banner_style}"></div>'
        f'<div class="channel-body">{avatar_html}'
        f'<div class="channel-meta"><div>'
        f'<a class="channel-name" href="{ch_url}" target="_blank" rel="noopener noreferrer">{name}</a>'
        f'{handle_html}</div>{desc_html}</div></div></div>'
    )
    st.markdown(card_html, unsafe_allow_html=True)



def sync_banner_fade_and_scroll(should_scroll: bool) -> None:
    '''横線（result-divider-anchor）の位置を計測して背景バナーのフェード境界を更新し、必要ならスクロールする。'''
    scroll_js = """
        const anchor = doc.getElementById("result-preview-anchor");
        if (anchor) {
            anchor.scrollIntoView({ behavior: "smooth", block: "start" });
        }
    """ if should_scroll else ""
    script = f"""
    <script>
    (function() {{
        const doc = window.parent ? window.parent.document : document;
        const win = window.parent || window;
        function updateFade() {{
            const app = doc.querySelector(".stApp");
            const marker = doc.getElementById("result-divider-anchor");
            if (app && marker) {{
                const rect = marker.getBoundingClientRect();
                const topPx = Math.max(0, Math.round(rect.top - 140));
                const bottomPx = Math.max(topPx + 60, Math.round(rect.top + 40));
                app.style.setProperty("--banner-fade-top", topPx + "px");
                app.style.setProperty("--banner-fade-bottom", bottomPx + "px");
            }}
        }}
        updateFade();
        win.addEventListener("scroll", updateFade, {{ passive: true }});
        win.addEventListener("resize", updateFade, {{ passive: true }});
        setTimeout(updateFade, 200);
        {scroll_js}
    }})();
    </script>
    """
    try:
        st.html(script, unsafe_allow_javascript=True)
    except TypeError:
        import streamlit.components.v1 as components
        components.html(script, height=0)

def scroll_to_result_anchor() -> None:
    '''取得完了直後のみ、取得結果プレビュー位置まで自動スクロールする。'''
    script = """
    <script>
    (function() {
        function go() {
            const doc = window.parent ? window.parent.document : document;
            const el = doc.getElementById("result-preview-anchor");
            if (el) {
                el.scrollIntoView({ behavior: "smooth", block: "start" });
            }
        }
        setTimeout(go, 150);
    })();
    </script>
    """
    try:
        st.html(script, unsafe_allow_javascript=True)
    except TypeError:
        import streamlit.components.v1 as components
        components.html(script, height=0)

result = st.session_state.get("result")
if result:
    st.divider()
    st.markdown('<div id="result-preview-anchor"></div>', unsafe_allow_html=True)
    st.subheader("取得結果プレビュー")

    # 取得先チャンネルのアイコン・バナー・アカウント名を表示
    render_channel_card(result.get("channel_info") or {})

    if result["note"]:
        (st.warning if result["demo"] else st.info)(result["note"])
    records = result["records"]
    if records:
        if not result["demo"]:
            st.success(f"{result['platform']}から **{len(records)} 件** のデータを取得しました。")
        df = pd.DataFrame(records)[RECORD_COLUMNS]

        # 画面プレビュー用は複数カテゴリを「、」区切りで見やすく表示（CSV/シート用はセル内改行のまま維持）
        display_df = df.copy()
        display_df["カテゴリ"] = display_df["カテゴリ"].astype(str).str.replace("\n", "、", regex=False)

        st.dataframe(
            display_df,
            column_config={
                "配信日": st.column_config.TextColumn("配信日", width="small"),
                "タイトル": st.column_config.TextColumn("タイトル", width="large"),
                "カテゴリ": st.column_config.TextColumn("カテゴリ", width="medium"),
                "URL": st.column_config.LinkColumn("動画URL", width="medium"),
                "プラットフォーム": st.column_config.TextColumn("プラットフォーム", width="small"),
            },
            use_container_width=True,
            hide_index=True,
        )
        if result["sheet_status"]:
            level, msg = result["sheet_status"]
            getattr(st, level)(msg)
        csv = sanitize_frame(df).to_csv(index=False).encode("utf-8-sig")
        st.download_button(
            label="CSVファイルとしてダウンロード",
            data=csv,
            file_name=f"{result['platform']}_{result['target_type']}_list.csv",
            mime="text/csv",
        )
    else:
        st.info("条件に一致するデータが見つかりませんでした。")

    if st.session_state.pop("_scroll_to_result", False):
        scroll_to_result_anchor()
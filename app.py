from __future__ import annotations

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

import html

logger = logging.getLogger("app")

# 1. ページ設定とログマスキング（install_log_redaction は冪等）
st.set_page_config(page_title="配信アーカイブ・クリップ取得ツール", layout="centered")
install_log_redaction()


# 2. OAuth認証情報の構築
def build_oauth_credentials() -> tuple[dict, str]:
    """(認証情報, 設定エラーメッセージ)。APP_REDIRECT_URI 未設定や不正値では OAuth を無効化する。"""
    redirect_uri = get_secret("APP_REDIRECT_URI")
    candidates = {
        "twitch": (get_secret("TWITCH_CLIENT_ID"), get_secret("TWITCH_CLIENT_SECRET")),
        "google": (get_secret("GOOGLE_CLIENT_ID"), get_secret("GOOGLE_CLIENT_SECRET")),
    }
    configured = {k: v for k, v in candidates.items() if v[0] and v[1]}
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
    """新規タブ自身を閉じる試行。ブラウザが許可しない場合は何も起きない（案内文で補う）。

    Community Cloud ではアプリ自体が iframe 内なので top も閉じる対象にする。
    """
    script = (
        "<script>(function(){"
        "try{window.top.close();}catch(e){}"
        "try{window.close();}catch(e){}"
        "})();</script>"
    )
    try:
        st.html(script, unsafe_allow_javascript=True)  # 新しい Streamlit
    except TypeError:
        import streamlit.components.v1 as components  # 旧バージョン向けフォールバック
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
    st.stop()  # 新規タブ側ではここで描画を止める（トークンは元タブが回収する）

# 4. セッション状態の初期化
st.session_state.setdefault("platform", "Twitch")
st.session_state.setdefault("last_fetch_time", 0.0)

# 元タブ: 新規タブから引き渡されたトークンを回収した直後の通知
claimed_provider = st.session_state.pop("_oauth_just_claimed", None)
if claimed_provider in ("twitch", "google"):
    st.toast(f"{claimed_provider.capitalize()} のOAuth認証が完了しました。")

# 家電スイッチ風ボタンのカスタムCSS
st.markdown("""
<style>
div.stButton > button {
    height: 3.0em;
    font-weight: bold;
    font-size: 1.0rem;
    border-radius: 8px;
    transition: all 0.2s ease;
}
div.stButton > button[kind="secondary"] {
    opacity: 0.45;
    background-color: #f0f2f6;
    color: #555555;
    border: 1px solid #dcdcdc;
}
div.stButton > button[kind="secondary"]:hover {
    opacity: 0.75;
}
</style>
""", unsafe_allow_html=True)

active_color = "#9146FF" if st.session_state.platform == "Twitch" else "#FF0000"
st.markdown(f"""
<style>
div.stButton > button[kind="primary"] {{
    background-color: {active_color};
    border-color: {active_color};
    color: white;
    box-shadow: 0 4px 10px rgba(0, 0, 0, 0.15);
}}
div.stButton > button[kind="primary"]:hover {{
    background-color: {active_color};
    border-color: {active_color};
    opacity: 0.9;
}}
</style>
""", unsafe_allow_html=True)

st.title("配信データ取得ツール")
if oauth_config_error:
    st.warning(oauth_config_error)


def render_login(provider: str, label: str, missing_msg: str) -> None:
    """新規タブ（target="_blank"）で認可画面を開くログインリンクを表示する"""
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
        " onmouseover="this.style.borderColor='#9146FF'; this.style.color='#9146FF';"
           onmouseout="this.style.borderColor='rgba(49, 51, 63, 0.25)'; this.style.color='#31333F';">
            {safe_label}
        </a>
        """,
        unsafe_allow_html=True,
    )
    st.caption("別のタブで認証を完了すると、この画面が自動的にログイン済み表示に切り替わります。")
    if st.button("ログインリンクを更新", key=f"btn_refresh_login_{provider}"):
        discard_cached_auth(provider)  # 新しい state / nonce を発行させる
        st.rerun()


@st.fragment(run_every=2)
def poll_oauth_handoff() -> None:
    """元タブ: 2秒ごとに「引き渡しストア」だけを軽量に確認し、回収できたらアプリ全体を再実行する。"""
    for p in oauth_creds:
        if load_tokens(p) is None and claim_handed_off_tokens(p) is not None:
            st.session_state["_oauth_just_claimed"] = p
            st.rerun()  # 既定の scope="app" でアプリ全体を再実行 -> ログイン済み表示へ


def client_key() -> str:
    """レート制限用のクライアント識別子。"""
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

# どちらかのプロバイダで「認可リンクを発行済み かつ 未ログイン」の間だけポーリングする。
# 表示中のプラットフォームと無関係に確認するので、待機中にタブを切り替えても取りこぼさない。
if any(load_tokens(p) is None and has_pending_handoff(p) for p in oauth_creds):
    poll_oauth_handoff()

st.divider()

# 6. プラットフォームごとの入力エリア
client_id_input = ""
client_secret_input = ""
youtube_api_key_input = ""
cap_note = f"（安全のため最大 {HARD_MAX_RESULTS} 件）"

if platform == "Twitch":
    col_type, col_limit = st.columns(2)
    with col_type:
        target_type = st.radio("取得対象", ["アーカイブ", "クリップ"], horizontal=True)
    with col_limit:
        rec_text = "推奨: 100件以内（1回最大100件）" if target_type == "アーカイブ" else "推奨: 100〜500件"
        fetch_all = st.checkbox(f"上限なし（全件取得）{cap_note}", key="tw_all")
        max_results = st.number_input(
            f"最大取得件数（{rec_text}）", min_value=1, max_value=HARD_MAX_RESULTS, value=100, disabled=fetch_all,
        )

    channel_url = st.text_input("取得先チャンネルURL", placeholder="https://twitch.tv")

    with st.expander("詳細設定（独自のTwitch APIキーを使う場合）", expanded=False):
        st.caption("両方入力した場合のみ有効です。この場合、OAuthログインは使用せず、入力したキー単独で取得します。")
        c1, c2 = st.columns(2)
        with c1:
            client_id_input = st.text_input(
                "Twitch Client ID（[ココから確認](https://twitch.tv)）", type="password")
        with c2:
            client_secret_input = st.text_input(
                "Twitch Client Secret（[ココから確認](https://twitch.tv)）", type="password")

else:  # YouTube
    col_type, col_limit = st.columns(2)
    with col_type:
        target_type = st.radio("取得対象", ["動画", "ショート"], horizontal=True)
    with col_limit:
        rec_text = "推奨: 50〜500件" if target_type == "動画" else "推奨: 50〜300件（判定処理あり）"
        fetch_all = st.checkbox(f"上限なし（全件取得）{cap_note}", key="yt_all")
        max_results = st.number_input(
            f"最大取得件数（{rec_text}）", min_value=1, max_value=HARD_MAX_RESULTS, value=50, disabled=fetch_all,
        )

    channel_url = st.text_input("取得先チャンネルURL", placeholder="https://youtube.com")

    with st.expander("詳細設定（独自のYouTube APIキーを使う場合）", expanded=False):
        youtube_api_key_input = st.text_input(
            "YouTube Data API Key（[ココから確認](https://google.com)）",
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


def write_to_sheet(records: list) -> tuple[str, str]:
    """(レベル, メッセージ)。書き込みの失敗は取得結果の表示を妨げない。"""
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
            fetched = FetchResult(demo_records(channel_ref), "APIキーが設定されていないため、デモ用のサンプルデータを表示しています。")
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
            "records": fetched.records, "note": fetched.note, "platform": platform,
            "target_type": target_type, "demo": demo, "sheet_status": sheet_status,
        }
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


result = st.session_state.get("result")
if result:
    st.divider()
    st.subheader("取得結果プレビュー")
    if result["note"]:
        (st.warning if result["demo"] else st.info)(result["note"])
    records = result["records"]
    if records:
        if not result["demo"]:
            st.success(f"{result['platform']}から **{len(records)} 件** のデータを取得しました。")
        df = pd.DataFrame(records)[RECORD_COLUMNS]
        st.dataframe(
            df,
            column_config={"URL": st.column_config.LinkColumn("動画URL")},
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
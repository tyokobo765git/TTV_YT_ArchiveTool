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
    clear_tokens,
    get_browser_binding,
    get_secret,
    get_valid_access_token,
    handle_oauth_callback,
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

# ブラウザ紐づけ値（ログインCSRF対策）。OAuthが有効なときだけ用意する。
binding = ""
if oauth_creds:
    secure_cookie = next(iter(oauth_creds.values())).redirect_uri.startswith("https://")
    binding = get_browser_binding(secure=secure_cookie)

# 3. OAuthコールバック（?code=...&state=...）の処理
try:
    new_tokens = handle_oauth_callback(oauth_creds, binding=binding)
    if new_tokens is not None:
        st.toast(f"✅ {new_tokens.provider.capitalize()} のOAuth認証が完了しました！")
except AuthError as e:
    st.error(f"🔐 認証エラー: {e}")
except RuntimeError as e:  # 署名鍵未設定など、サーバー設定の問題
    logger.error("OAuth設定エラー: %s", type(e).__name__)
    st.error("サーバーの認証設定に問題があります。管理者にご連絡ください。")

# 4. セッション状態の初期化
st.session_state.setdefault("platform", "Twitch")
st.session_state.setdefault("last_fetch_time", 0.0)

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

active_color = "#9146FF" if st.session_state.platform == "Twitch" else "#FF0000"  # 固定値のみ（ユーザー入力は入れない）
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
    """ログイン用リンクを表示する。URLはセッション内に保持し、再実行ごとに生成しない。"""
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
    st.link_button(label, url)
    st.caption("※ 認証画面が別タブで開く場合があります。その場合、認証後は開いたタブでご利用ください。")


def client_key() -> str:
    """レート制限用のクライアント識別子。

    X-Forwarded-For の末尾（信頼できるプロキシが付与した値）を使う。プロキシ構成によっては
    全員が同じ値になるが、その場合でもサーバー全体の枠（GLOBAL_FETCH_LIMITER）が効く。
    """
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

    channel_url = st.text_input("取得先チャンネルURL", placeholder="https://www.twitch.tv/ユーザー名")

    # Twitch OAuthログイン連携
    # 注意: 取得できる範囲はスコープとTwitch側の仕様に依存する。user:read:subscriptions は
    # 「ユーザーが購読しているか」の確認用で、サブスク限定アーカイブの閲覧権限ではない可能性がある（要確認）。
    sub_only = st.checkbox("Twitchアカウントでログインして取得する（OAuth）")
    if sub_only:
        if load_tokens("twitch") is not None:
            st.success("✅ Twitchアカウント認証済み")
            if st.button("Twitchの認証を解除（ログアウト）", key="btn_tw_logout") and "twitch" in oauth_creds:
                logout("twitch", oauth_creds["twitch"])
                st.rerun()
        else:
            render_login("twitch", "🔑 Twitchアカウントでログインして認証",
                         "OAuth認証を利用するには、サーバー側のSecretsにTwitchキーを設定してください。")

    with st.expander("詳細設定（独自のTwitch APIキーを使う場合）", expanded=False):
        st.caption("両方入力した場合のみ有効です。この場合、OAuthログインは使用せず、入力したキー単独で取得します。")
        c1, c2 = st.columns(2)
        with c1:
            client_id_input = st.text_input(
                "Twitch Client ID（[ココから確認](https://dev.twitch.tv/console)）", type="password")
        with c2:
            client_secret_input = st.text_input(
                "Twitch Client Secret（[ココから確認](https://dev.twitch.tv/console)）", type="password")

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

    channel_url = st.text_input("取得先チャンネルURL", placeholder="https://www.youtube.com/@ハンドル")

    with st.expander("詳細設定（独自のYouTube APIキーを使う場合）", expanded=False):
        youtube_api_key_input = st.text_input(
            "YouTube Data API Key（[ココから確認](https://console.cloud.google.com/apis/credentials)）",
            type="password",
        )

# 7. Googleスプレッドシート保存設定（OAuth連携）
with st.expander("Googleスプレッドシート保存設定（任意）", expanded=False):
    save_to_sheet = st.checkbox("取得と同時にスプレッドシートへ書き込む", value=False)
    sheet_url = ""
    sheet_name = "シート1"
    if save_to_sheet:
        if load_tokens("google") is not None:
            st.success("✅ Googleアカウント認証済み（スプレッドシート書き込み可能）")
            if st.button("Googleの認証を解除（ログアウト）", key="btn_gg_logout") and "google" in oauth_creds:
                logout("google", oauth_creds["google"])
                st.rerun()
        else:
            render_login("google", "🔑 Googleアカウントでログインして認証",
                         "Google OAuthを利用するには、サーバー側のSecretsにGoogleキーを設定してください。")
        sheet_url = st.text_input("保存先スプレッドシートURL", placeholder="https://docs.google.com/spreadsheets/d/…")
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
        return "warning", "⚠️ 保存先スプレッドシートURLが未入力のため、書き込みをスキップしました。"
    if load_tokens("google") is None or "google" not in oauth_creds:
        return "warning", "⚠️ Googleアカウントでログインしていないため、書き込みをスキップしました。"
    try:
        token = get_valid_access_token("google", oauth_creds["google"])
        n = append_records_to_sheet(sheet_url, sheet_name, records, token)
        return "success", f"📊 スプレッドシートに **{n} 件** 書き込みました！"
    except AuthError as e:
        return "error", f"🔐 {e}"
    except ApiUnauthorized:
        clear_tokens("google")
        return "error", "🔐 Googleの認証が無効になりました。再ログインしてください。"
    except (ApiError, ValueError) as e:
        return "error", f"❌ スプレッドシートへの書き込みに失敗しました: {e}"
    except Exception as e:  # 想定外。詳細は画面に出さず、型だけ記録する
        logger.error("sheet write unexpected: %s", type(e).__name__)
        return "error", "❌ スプレッドシートへの書き込み中に予期しないエラーが発生しました。"


def handle_submit() -> None:
    # (a) セッション単位のクールダウン（連打防止）
    now = time.time()
    if now - st.session_state.last_fetch_time < 3.0:
        st.warning("⏳ 連続実行を制限しています。数秒おいてから再度お試しください。")
        return
    st.session_state.last_fetch_time = now

    # (b) URL検証＆ID抽出
    channel_ref = parse_channel_url(channel_url, platform)
    if channel_ref is None:
        st.error(f"⚠️ 有効な {platform} のチャンネルまたは動画URLを入力してください。")
        return

    # (c) 資格情報の決定（Twitchは「独自キー」と「サーバーOAuth/アプリ」を混在させない）
    byo = False
    tw_kwargs: dict = {}
    yt_key = ""
    if platform == "Twitch":
        byo_id, byo_secret = client_id_input.strip(), client_secret_input.strip()
        if bool(byo_id) != bool(byo_secret):
            st.error("⚠️ Client ID と Client Secret は両方入力してください。")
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
            st.warning(f"⏳ 混み合っています。約 {int(wait) + 1} 秒後に再度お試しください。")
            return

    status_text = st.empty()

    def update_progress(count: int) -> None:
        status_text.info(f"🔄 データを分割取得中... 現在 **{count} 件** 取得完了")

    st.session_state.pop("result", None)
    try:
        if demo:
            fetched = FetchResult(demo_records(channel_ref), "APIキーが設定されていないため、デモ用のサンプルデータを表示しています。")
        elif platform == "Twitch":
            # OAuthトークンはサーバーOAuth利用時のみ。Client-Id と発行元アプリを一致させるため独自キーとは併用しない。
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

        # 再実行（ダウンロードボタン等）でも結果が消えないよう session_state に保持する
        st.session_state["result"] = {
            "records": fetched.records, "note": fetched.note, "platform": platform,
            "target_type": target_type, "demo": demo, "sheet_status": sheet_status,
        }
    except AuthError as e:
        status_text.empty()
        st.error(f"🔐 認証エラー: {e}")
    except ApiUnauthorized:
        status_text.empty()
        if platform == "Twitch":
            clear_tokens("twitch")
        st.error("🔐 認証が無効です。再ログインするか、APIキーを確認してください。")
    except ApiError as e:  # メッセージはURL/鍵を含まない安全な文言のみ
        status_text.empty()
        st.error(f"❌ {e}")
    except Exception as e:
        status_text.empty()
        logger.error("fetch unexpected: %s", type(e).__name__)  # 詳細・メッセージは画面にもログにも出さない
        st.error("❌ 予期しないエラーが発生しました。時間をおいて再度お試しください。")


if submit_btn:
    handle_submit()

# 10. 結果表示（取得直後も、その後の再実行でも表示される）
def sanitize_frame(df: pd.DataFrame) -> pd.DataFrame:
    fn = df.map if hasattr(df, "map") else df.applymap  # pandas 2.1 未満との互換
    return fn(sanitize_cell_value)


result = st.session_state.get("result")
if result:
    st.divider()
    st.subheader("取得結果プレビュー")
    if result["note"]:
        (st.warning if result["demo"] else st.info)(f"ℹ️ {result['note']}")
    records = result["records"]
    if records:
        if not result["demo"]:
            st.success(f"✅ {result['platform']}から **{len(records)} 件** のデータを取得しました！")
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
        csv = sanitize_frame(df).to_csv(index=False).encode("utf-8-sig")  # 数式インジェクション対策済み
        st.download_button(
            label="CSVファイルとしてダウンロード",
            data=csv,
            file_name=f"{result['platform']}_{result['target_type']}_list.csv",
            mime="text/csv",
        )
    else:
        st.info("条件に一致するデータが見つかりませんでした。")

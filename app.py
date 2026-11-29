import time
import streamlit as st
import pandas as pd
from datetime import datetime, timedelta

from auth_security import (
    AuthError,
    OAuthCredentials,
    SecretStr,
    get_secret,
    install_log_redaction,
    begin_authorization,
    handle_oauth_callback,
    get_valid_access_token,
    load_tokens,
    logout,
    parse_channel_url,
)
from twitch_api import fetch_twitch_data
from youtube_api import fetch_youtube_data
from sheets_api import append_records_to_sheet, sanitize_cell_value

# 1. ページ設定とログマスキング有効化
st.set_page_config(page_title="配信アーカイブ・クリップ取得ツール", layout="centered")
install_log_redaction()

# 2. OAuth認証情報の構築（Secretsから安全に読み込み）
def build_oauth_credentials() -> dict[str, OAuthCredentials]:
    creds = {}
    redirect_uri = get_secret("APP_REDIRECT_URI", "http://localhost:8501")

    tw_id = get_secret("TWITCH_CLIENT_ID")
    tw_sec = get_secret("TWITCH_CLIENT_SECRET")
    if tw_id and tw_sec:
        creds["twitch"] = OAuthCredentials(
            client_id=tw_id,
            client_secret=SecretStr(tw_sec),
            redirect_uri=redirect_uri,
        )

    gg_id = get_secret("GOOGLE_CLIENT_ID")
    gg_sec = get_secret("GOOGLE_CLIENT_SECRET")
    if gg_id and gg_sec:
        creds["google"] = OAuthCredentials(
            client_id=gg_id,
            client_secret=SecretStr(gg_sec),
            redirect_uri=redirect_uri,
        )
    return creds

oauth_creds = build_oauth_credentials()

# 3. OAuthコールバック（?code=...&state=...）の自動処理
try:
    new_tokens = handle_oauth_callback(oauth_creds)
    if new_tokens is not None:
        st.toast(f"✅ {new_tokens.provider.capitalize()} のOAuth認証が完了しました！")
except AuthError as e:
    st.error(f"🔐 認証エラー: {e}")

# 4. セッション状態の初期化
if "platform" not in st.session_state:
    st.session_state.platform = "Twitch"
if "last_fetch_time" not in st.session_state:
    st.session_state.last_fetch_time = 0.0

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

# 5. 上部のプラットフォーム切り替えスイッチ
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

if platform == "Twitch":
    col_type, col_limit = st.columns(2)
    with col_type:
        target_type = st.radio("取得対象", ["アーカイブ", "クリップ"], horizontal=True)
    with col_limit:
        if target_type == "アーカイブ":
            rec_text = "推奨: 100件以内（1回最大100件）"
            default_val = 100
        else:
            rec_text = "推奨: 100〜500件 / 上限なし可"
            default_val = 100

        fetch_all = st.checkbox("上限なし（全件取得）", key="tw_all")
        max_results = st.number_input(
            f"最大取得件数（{rec_text}）",
            min_value=1,
            max_value=5000,
            value=default_val,
            disabled=fetch_all,
        )

    channel_url = st.text_input(
        "取得先チャンネルURL",
        placeholder="https://twitch.tv",
    )

    # Twitch OAuthログイン連携（サブスク限定等）
    sub_only = st.checkbox("サブスク限定アーカイブも取得する（Twitchログイン認証）")
    if sub_only:
        tw_tokens = load_tokens("twitch")
        if tw_tokens is not None:
            st.success("✅ Twitchアカウント認証済み")
            if st.button("Twitchの認証を解除（ログアウト）", key="btn_tw_logout"):
                if "twitch" in oauth_creds:
                    logout("twitch", oauth_creds["twitch"])
                st.rerun()
        elif "twitch" in oauth_creds:
            auth_url = begin_authorization("twitch", oauth_creds["twitch"])
            st.link_button("🔑 Twitchアカウントでログインして認証", auth_url)
        else:
            st.warning("OAuth認証を利用するには、サーバー側のSecretsにTwitchキーを設定してください。")

    with st.expander("詳細設定（独自のTwitch APIキーを使う場合）", expanded=False):
        c1, c2 = st.columns(2)
        with c1:
            client_id_input = st.text_input(
                "Twitch Client ID（[ココから確認](https://twitch.tv)）",
                type="password",
            )
        with c2:
            client_secret_input = st.text_input(
                "Twitch Client Secret（[ココから確認](https://twitch.tv)）",
                type="password",
            )

elif platform == "YouTube":
    col_type, col_limit = st.columns(2)
    with col_type:
        target_type = st.radio("取得対象", ["動画", "ショート"], horizontal=True)
    with col_limit:
        if target_type == "動画":
            rec_text = "推奨: 50〜500件 / 上限なし可"
            default_val = 50
        else:
            rec_text = "推奨: 50〜300件（判定処理あり）"
            default_val = 50

        fetch_all = st.checkbox("上限なし（全件取得）", key="yt_all")
        max_results = st.number_input(
            f"最大取得件数（{rec_text}）",
            min_value=1,
            max_value=5000,
            value=default_val,
            disabled=fetch_all,
        )

    channel_url = st.text_input(
        "取得先チャンネルURL",
        placeholder="https://youtube.com",
    )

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
        gg_tokens = load_tokens("google")
        if gg_tokens is not None:
            st.success("✅ Googleアカウント認証済み（スプレッドシート書き込み可能）")
            if st.button("Googleの認証を解除（ログアウト）", key="btn_gg_logout"):
                if "google" in oauth_creds:
                    logout("google", oauth_creds["google"])
                st.rerun()
        elif "google" in oauth_creds:
            gg_auth_url = begin_authorization("google", oauth_creds["google"])
            st.link_button("🔑 Googleアカウントでログインして認証", gg_auth_url)
        else:
            st.warning("Google OAuthを利用するには、サーバー側のSecretsにGoogleキーを設定してください。")

        sheet_url = st.text_input(
            "保存先スプレッドシートURL",
            placeholder="https://google.com...",
        )
        sheet_name = st.text_input("書き込み先のシート名", value="シート1")

st.write("")

# 8. 下部の「取得」ボタン
_, col_btn, _ = st.columns(3)
with col_btn:
    submit_btn = st.button("取得を実行する", key="btn_submit", type="primary", use_container_width=True)

# 9. 実行処理とプレビュー表示
if submit_btn:
    # 連打防止クールダウン（3秒）
    now = time.time()
    if now - st.session_state.last_fetch_time < 3.0:
        st.warning("⏳ 連続実行を制限しています。数秒おいてから再度お試しください。")
        st.stop()
    st.session_state.last_fetch_time = now

    # URL厳格検証＆ID抽出（SSRF・インジェクション対策）
    channel_ref = parse_channel_url(channel_url, platform)
    if channel_ref is None:
        st.error(f"⚠️ 有効な {platform} のチャンネルまたは動画URLを入力してください。")
        st.stop()

    st.divider()
    st.subheader("取得結果プレビュー")

    tw_id = client_id_input if client_id_input else get_secret("TWITCH_CLIENT_ID")
    tw_secret = client_secret_input if client_secret_input else get_secret("TWITCH_CLIENT_SECRET")
    yt_key = youtube_api_key_input if youtube_api_key_input else get_secret("YOUTUBE_API_KEY")

    status_text = st.empty()

    def update_progress(count: int):
        status_text.info(f"🔄 データを安全に分割取得中... 現在 **{count} 件** 取得完了")

    try:
        records = []
        if platform == "Twitch" and (tw_id and (tw_secret or load_tokens("twitch"))):
            user_token = ""
            if load_tokens("twitch") is not None and "twitch" in oauth_creds:
                user_token = get_valid_access_token("twitch", oauth_creds["twitch"])

            records = fetch_twitch_data(
                channel_ref=channel_ref,
                target_type=target_type,
                client_id=tw_id,
                client_secret=tw_secret,
                user_access_token=user_token,
                max_results=max_results,
                fetch_all=fetch_all,
                progress_callback=update_progress,
            )
            status_text.empty()
            st.success(f"✅ Twitchから **{len(records)} 件** のデータを取得しました！")

        elif platform == "YouTube" and yt_key:
            records = fetch_youtube_data(
                channel_ref=channel_ref,
                target_type=target_type,
                api_key=yt_key,
                max_results=max_results,
                fetch_all=fetch_all,
                progress_callback=update_progress,
            )
            status_text.empty()
            st.success(f"✅ YouTubeから **{len(records)} 件** のデータを取得しました！")

        else:
            st.warning("ℹ️ APIキーが設定されていないため、デモ用のサンプルデータを表示しています。")
            records = [
                {
                    "配信日": datetime.now().strftime("%Y-%m-%d"),
                    "タイトル": f"【デモ/{platform}】サンプル配信タイトル #1",
                    "カテゴリ": "雑談 / Just Chatting",
                    "URL": channel_ref.canonical_url,
                    "プラットフォーム": platform,
                },
                {
                    "配信日": (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"),
                    "タイトル": f"【デモ/{platform}】サンプル配信タイトル #2",
                    "カテゴリ": "ゲーム実況",
                    "URL": channel_ref.canonical_url,
                    "プラットフォーム": platform,
                },
            ]

        if records:
            df = pd.DataFrame(records)
            df = df[["配信日", "タイトル", "カテゴリ", "URL", "プラットフォーム"]]

            st.dataframe(
                df,
                column_config={"URL": st.column_config.LinkColumn("動画URL")},
                use_container_width=True,
                hide_index=True,
            )

            # スプレッドシートへの自動書き込み
            if save_to_sheet:
                if not sheet_url:
                    st.warning("⚠️ 保存先スプレッドシートURLが未入力のため、書き込みをスキップしました。")
                elif load_tokens("google") is None or "google" not in oauth_creds:
                    st.warning("⚠️ Googleアカウントでログインしていないため、書き込みをスキップしました。")
                else:
                    gg_token = get_valid_access_token("google", oauth_creds["google"])
                    written_count = append_records_to_sheet(sheet_url, sheet_name, records, gg_token)
                    st.success(f"📊 スプレッドシートに **{written_count} 件** 書き込みました！")

            # CSVダウンロード（数式インジェクション対策済みの値で出力）
            safe_df = df.map(sanitize_cell_value)
            csv = safe_df.to_csv(index=False).encode("utf-8-sig")
            st.download_button(
                label="CSVファイルとしてダウンロード",
                data=csv,
                file_name=f"{platform}_{target_type}_list.csv",
                mime="text/csv",
            )
        else:
            st.info("条件に一致するデータが見つかりませんでした。")

    except AuthError as e:
        status_text.empty()
        st.error(f"🔐 認証エラー: {e}")
    except Exception as e:
        status_text.empty()
        st.error(f"❌ 取得中にエラーが発生しました: {e}")
import streamlit as st
import pandas as pd
from datetime import datetime, timedelta
from twitch_api import fetch_twitch_data
from youtube_api import fetch_youtube_data

st.set_page_config(page_title="配信アーカイブ・クリップ取得ツール", layout="centered")

# 選択状態を保持する初期化（デフォルトはTwitch）
if "platform" not in st.session_state:
    st.session_state.platform = "Twitch"

# 家電スイッチ風の見た目を強調するためのカスタムCSS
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

# 1. 上部の家電スイッチ風プラットフォーム切り替え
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

# 2. プラットフォームごとのシンプル入力エリア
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
            help="APIの制限を回避するため、裏側で自動的に分割して安全に取得します"
        )

    channel_url = st.text_input(
        "取得先チャンネルURL",
        placeholder="https://twitch.tv"
    )

    sub_only = st.checkbox("サブスク限定アーカイブも取得する")
    if sub_only:
        st.info("サブスク限定動画の取得には、Twitchアカウントでのログイン認証が必要です。")
        if st.button("Twitchアカウントでログインして認証", key="btn_twitch_oauth"):
            st.warning("※OAuthログイン連携は裏側処理の実装ステップで繋ぎ込みます。")

    with st.expander("詳細設定（独自のTwitch APIキーを使う場合）", expanded=False):
        c1, c2 = st.columns(2)
        with c1:
            client_id = st.text_input(
                "Twitch Client ID（[ココから確認](https://twitch.tv)）",
                type="password",
                help="ログイン後、上部の「アプリケーション」→ 対象アプリの「管理」から確認できます"
            )
        with c2:
            client_secret = st.text_input(
                "Twitch Client Secret（[ココから確認](https://twitch.tv)）",
                type="password",
                help="管理画面の「新しいシークレット」から確認・再発行できます"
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
            help="YouTube APIの1日あたりの利用枠を節約する方式で安全に取得します"
        )

    channel_url = st.text_input(
        "取得先チャンネルURL",
        placeholder="https://youtube.com"
    )

    with st.expander("詳細設定（独自のYouTube APIキーを使う場合）", expanded=False):
        youtube_api_key = st.text_input(
            "YouTube Data API Key（[ココから確認](https://google.com)）",
            type="password",
            help="ログイン後、左メニューの「認証情報」→「APIキー」から確認できます"
        )

# 3. 共通の出力先設定
with st.expander("Googleスプレッドシート保存設定（任意）", expanded=False):
    save_to_sheet = st.checkbox("取得と同時にスプレッドシートへ書き込む", value=False)
    if save_to_sheet:
        sheet_url = st.text_input(
            "保存先スプレッドシートURL",
            placeholder="https://google.com..."
        )
        sheet_name = st.text_input("書き込み先のシート名", value="シート1")
        service_account_json = st.file_uploader(
            "Googleサービスアカウント認証キー（.json）",
            type=["json"]
        )

st.write("")

# 4. 下部の「取得」ボタン（中央配置）
_, col_btn, _ = st.columns(3)
with col_btn:
    submit_btn = st.button("取得を実行する", key="btn_submit", type="primary", use_container_width=True)

# 5. 取得結果のプレビュー表示エリア（本実装＋デモフォールバック対応）
if submit_btn:
    if not channel_url:
        st.error("⚠️ 取得先チャンネルURLを入力してください。")
    else:
        st.divider()
        st.subheader("取得結果プレビュー")

        # Streamlit Secrets（設定済みの場合）または画面の「詳細設定」からキーを取得
        tw_id = client_id if platform == "Twitch" and client_id else st.secrets.get("TWITCH_CLIENT_ID", "")
        tw_secret = client_secret if platform == "Twitch" and client_secret else st.secrets.get("TWITCH_CLIENT_SECRET", "")
        yt_key = youtube_api_key if platform == "YouTube" and youtube_api_key else st.secrets.get("YOUTUBE_API_KEY", "")

        status_text = st.empty()

        def update_progress(count):
            status_text.info(f"🔄 データを安全に分割取得中... 現在 **{count} 件** 取得完了")

        try:
            # Twitch の実データ取得
            if platform == "Twitch" and tw_id and tw_secret:
                records = fetch_twitch_data(
                    channel_url=channel_url,
                    target_type=target_type,
                    client_id=tw_id,
                    client_secret=tw_secret,
                    max_results=max_results,
                    fetch_all=fetch_all,
                    progress_callback=update_progress
                )
                status_text.empty()
                st.success(f"✅ Twitchから **{len(records)} 件** のデータを取得しました！")

            # YouTube の実データ取得
            elif platform == "YouTube" and yt_key:
                records = fetch_youtube_data(
                    channel_url=channel_url,
                    target_type=target_type,
                    api_key=yt_key,
                    max_results=max_results,
                    fetch_all=fetch_all,
                    progress_callback=update_progress
                )
                status_text.empty()
                st.success(f"✅ YouTubeから **{len(records)} 件** のデータを取得しました！")

            # APIキーが未入力の場合はエラーにせずデモデータを表示（面接官・初見ユーザー向け）
            else:
                st.warning("ℹ️ APIキーが設定されていないため、デモ用のサンプルデータを表示しています。（詳細設定からキーを入力すると実データを取得できます）")
                records = [
                    {
                        "配信日": datetime.now().strftime("%Y-%m-%d"),
                        "タイトル": f"【デモ/{platform}】サンプル配信タイトル #1",
                        "カテゴリ": "雑談 / Just Chatting",
                        "URL": channel_url,
                        "プラットフォーム": platform
                    },
                    {
                        "配信日": (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"),
                        "タイトル": f"【デモ/{platform}】サンプル配信タイトル #2",
                        "カテゴリ": "ゲーム実況",
                        "URL": channel_url,
                        "プラットフォーム": platform
                    }
                ]

            if records:
                df = pd.DataFrame(records)
                # 表示・CSV出力の列順を明示的に固定する
                df = df[["配信日", "タイトル", "カテゴリ", "URL", "プラットフォーム"]]
                
                st.dataframe(
                    df,
                    column_config={"URL": st.column_config.LinkColumn("動画URL")},
                    use_container_width=True,
                    hide_index=True
                )
                csv = df.to_csv(index=False).encode("utf-8-sig")
                st.download_button(
                    label="CSVファイルとしてダウンロード",
                    data=csv,
                    file_name=f"{platform}_{target_type}_list.csv",
                    mime="text/csv"
                )
            else:
                st.info("条件に一致するデータが見つかりませんでした。")

        except Exception as e:
            status_text.empty()
            st.error(f"❌ 取得中にエラーが発生しました：{e}")

        st.dataframe(
            sample_data,
            column_config={"URL": st.column_config.LinkColumn("動画URL")},
            use_container_width=True,
            hide_index=True
        )
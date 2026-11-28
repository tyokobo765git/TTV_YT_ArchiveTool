import streamlit as st
import pandas as pd
from datetime import datetime, timedelta

st.set_page_config(page_title="配信アーカイブ・クリップ取得ツール", layout="centered")

# 選択状態を保持する初期化（デフォルトはTwitch）
if "platform" not in st.session_state:
    st.session_state.platform = "Twitch"

# 家電スイッチ風の見た目を強調するためのカスタムCSS
st.markdown("""
<style>
/* ボタンの高さを少し大きくして押しやすくする */
div.stButton > button {
    height: 3.2em;
    font-weight: bold;
    font-size: 1.05rem;
    border-radius: 8px;
    transition: all 0.2s ease;
}
/* 未選択（secondary）ボタンを薄く・控えめにする */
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

# 選択中のプラットフォームに合わせてプライマリボタンの色（Twitch紫 / YouTube赤）を動的に変更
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

st.title("配信データ取得＆スプレッドシート連携ツール")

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

# 2. プラットフォームごとの動的入力エリア
if platform == "Twitch":
    #（左を2、右を1の幅で2分割する）
    col_type, col_limit = st.columns([2, 1])
    with col_type:
        target_type = st.radio(
            "取得対象",
            ["アーカイブ", "クリップ"],
            horizontal=True
        )
    with col_limit:
        max_results = st.number_input("最大取得件数", min_value=1, max_value=100, value=20)

    channel_url = st.text_input(
        "取得先チャンネルURL（必須）",
        placeholder="https://twitch.tv"
    )

    with st.expander("Twitch API・認証設定", expanded=True):
        # ラベルと「ココから確認」リンクを横に並べる（Markdown記法をラベル内で使用）
        c1, c2 = st.columns(2)
        with c1:
            client_id = st.text_input(
                "Twitch Client ID（[ココから確認](https://twitch.tv)）",
                type="password",
                help="Twitch Developersにログイン後、登録アプリの「管理」から確認できます"
            )
        with c2:
            client_secret = st.text_input(
                "Twitch Client Secret（[ココから確認](https://twitch.tv)）",
                type="password",
                help="Client IDと同じ画面の「新しいシークレット」から確認・発行できます"
            )
        
        sub_only = st.checkbox("サブスク限定アーカイブを含める（ユーザー認証が必要）")
        if sub_only:
            user_token = st.text_input(
                "ユーザーアクセストークン（[トークン生成ツール例](https://twitchtokengenerator.com)）",
                type="password"
            )

elif platform == "YouTube":
    #（左を2、右を1の幅で2分割する）
    col_type, col_limit = st.columns([2, 1])
    with col_type:
        target_type = st.radio(
            "取得対象",
            ["動画", "ショート"],
            horizontal=True
        )
    with col_limit:
        max_results = st.number_input("最大取得件数", min_value=1, max_value=100, value=20)

    channel_url = st.text_input(
        "取得先チャンネルURL（必須）",
        placeholder="https://youtube.com"
    )

    with st.expander("YouTube API設定", expanded=True):
        youtube_api_key = st.text_input(
            "YouTube Data API Key（[ココから確認](https://google.com)）",
            type="password",
            help="Google Cloud Consoleにログイン後、「認証情報」ページのAPIキーから確認できます"
        )

# 3. 共通の出力先設定（Googleスプレッドシート）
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
_, #（左右に1の余白、中央に2の幅でボタンを配置する）
_, col_btn, _ = st.columns([1, 2, 1])
with col_btn:
    submit_btn = st.button("取得を実行する", key="btn_submit", type="primary", use_container_width=True)

# 5. 取得結果のプレビュー表示エリア
if submit_btn:
    if not channel_url:
        st.error("⚠️ 取得先チャンネルURLを入力してください。")
    else:
        st.divider()
        st.subheader("取得結果プレビュー")
        st.success(f"【{platform} / {target_type}】からデータを取得しました！（※現在はUI確認用のサンプルデータです）")

        sample_data = pd.DataFrame([
            {
                "タイトル": f"【{platform}】サンプル配信タイトル #1",
                "配信日": datetime.now().strftime("%Y-%m-%d"),
                "カテゴリ": "雑談 / Just Chatting",
                "URL": channel_url,
                "プラットフォーム": platform
            },
            {
                "タイトル": f"【{platform}】サンプル配信タイトル #2",
                "配信日": (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"),
                "カテゴリ": "ゲーム実況",
                "URL": channel_url,
                "プラットフォーム": platform
            }
        ])

        st.dataframe(
            sample_data,
            column_config={"URL": st.column_config.LinkColumn("動画URL")},
            use_container_width=True,
            hide_index=True
        )
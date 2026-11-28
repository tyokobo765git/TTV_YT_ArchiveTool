import streamlit as st

st.set_page_config(page_title="配信データ取得ツール", layout="centered")
st.title("配信データ取得ツール")

# 1. 上部のプラットフォーム切り替えスイッチ（横並び）
platform = st.radio(
    "プラットフォーム選択",
    ["Twitch", "YouTube"],
    horizontal=True,
    label_visibility="collapsed"  # ラベル文字を隠してスイッチだけ見せる
)

st.divider()  # 区切り線

# 2. プラットフォームごとの動的切り替え
if platform == "Twitch":
    # Twitch用の取得対象スイッチ
    target_type = st.radio(
        "取得対象",
        ["アーカイブ", "クリップ"],
        horizontal=True
    )
    
    # 取得先チャンネルURL
    channel_url = st.text_input(
        "取得先チャンネルURL",
        placeholder="https://twitch.tv"
    )
    
    # Twitchに必要な認証情報（折りたたみメニュー内に配置すると画面がスッキリします）
    with st.expander("Twitch API・認証設定（必須）", expanded=True):
        client_id = st.text_input("Twitch Client ID", type="password")
        client_secret = st.text_input("Twitch Client Secret", type="password")
        sub_only = st.checkbox("サブスク限定アーカイブも取得する（OAuth認証）")
        if sub_only:
            st.text_input("自身のユーザーアクセストークン（または認証用URL）", type="password")

elif platform == "YouTube":
    # YouTube用の取得対象スイッチ
    target_type = st.radio(
        "取得対象",
        ["動画", "ショート"],
        horizontal=True
    )
    
    # 取得先チャンネルURL
    channel_url = st.text_input(
        "取得先チャンネルURL",
        placeholder="https://youtube.com"
    )
    
    # YouTubeに必要な認証情報
    with st.expander("YouTube API設定（必須）", expanded=True):
        youtube_api_key = st.text_input("YouTube Data API Key", type="password")

# 3. 共通の出力先設定（Googleスプレッドシート）
with st.expander("保存先スプレッドシート設定", expanded=False):
    sheet_url = st.text_input(
        "保存先スプレッドシートURL",
        placeholder="https://google.com..."
    )

st.write("")  # 余白調整

# 4. 下部の「取得」ボタン（中央寄せ・横幅広め）
col1, col2, col3 = st.columns([1, 2, 1])
with col2:
    submit_btn = st.button("取得", use_container_width=True, type="primary")

# ボタン押下時の動作確認（仮）
if submit_btn:
    if not channel_url:
        st.error("取得先チャンネルURLを入力してください。")
    else:
        st.success(f"【{platform} / {target_type}】の取得処理を開始します！（対象: {channel_url}）")
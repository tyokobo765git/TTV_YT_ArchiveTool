import streamlit as st

st.title("配信アーカイブ・クリップ取得ツール")
st.write("Hello World! ここからUIを作っていきます。")

platform = st.selectbox("プラットフォームを選択", ["Twitch", "YouTube"])
channel_url = st.text_input("チャンネルURLを入力してください", placeholder="https://twitch.tv...")

if st.button("取得テスト"):
    if channel_url:
        st.success(f"{platform} のURL「{channel_url}」を受け取りました！")
    else:
        st.warning("URLを入力してください。")
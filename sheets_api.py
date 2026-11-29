import re
import urllib.parse
import requests

HTTP_TIMEOUT = (3.05, 15)
_SHEET_ID_RE = re.compile(r"/spreadsheets/d/([a-zA-Z0-9-_]+)")

def extract_spreadsheet_id(sheet_url: str) -> str:
    """スプレッドシートのURLからIDを安全に抽出する"""
    if not isinstance(sheet_url, str):
        raise ValueError("スプレッドシートURLが不正です。")
    match = _SHEET_ID_RE.search(sheet_url.strip())
    if not match:
        raise ValueError("有効なGoogleスプレッドシートのURLを入力してください。")
    return match.group(1)

def sanitize_cell_value(value: object) -> str:
    """CSV / スプレッドシート数式インジェクション対策（先頭の =, +, -, @ 等を無害化）"""
    text = str(value) if value is not None else ""
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text

def append_records_to_sheet(
    sheet_url: str,
    sheet_name: str,
    records: list[dict],
    google_access_token: str,
) -> int:
    """Google OAuthアクセストークンを使い、スプレッドシートの末尾にデータを追記する"""
    if not records:
        return 0
    if not google_access_token:
        raise ValueError("Googleアカウントの認証トークンがありません。")

    spreadsheet_id = extract_spreadsheet_id(sheet_url)
    safe_sheet_name = sheet_name.strip() or "シート1"
    encoded_range = urllib.parse.quote(f"'{safe_sheet_name}'!A1", safe="")

    headers_row = ["配信日", "タイトル", "カテゴリ", "URL", "プラットフォーム"]
    rows = [headers_row]
    for rec in records:
        rows.append([sanitize_cell_value(rec.get(col, "")) for col in headers_row])

    url = (
        f"https://googleapis.com{spreadsheet_id}"
        f"/values/{encoded_range}:append"
    )
    params = {
        "valueInputOption": "USER_ENTERED",
        "insertDataOption": "INSERT_ROWS",
    }
    headers = {
        "Authorization": f"Bearer {google_access_token}",
        "Content-Type": "application/json",
    }

    res = requests.post(
        url,
        params=params,
        headers=headers,
        json={"values": rows},
        timeout=HTTP_TIMEOUT,
        allow_redirects=False,
    )
    if res.status_code in (401, 403):
        raise PermissionError("スプレッドシートへの書き込み権限がありません。Googleアカウントで再ログインしてください。")
    res.raise_for_status()
    return len(records)
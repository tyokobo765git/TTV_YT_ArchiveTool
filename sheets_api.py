"""sheets_api.py - Google Sheets への追記（OAuthアクセストークン使用）"""
from __future__ import annotations

import re
import urllib.parse

from api_common import RECORD_COLUMNS, ApiError, request_json

SHEETS_BASE = "https://sheets.googleapis.com/v4/spreadsheets"
_PATH_RE = re.compile(r"/spreadsheets(?:/u/\d+)?/d/([A-Za-z0-9_-]{20,100})(?:/|$)")
_SHEET_NAME_FORBIDDEN = re.compile(r"[\[\]*?:/\\\x00-\x1f\x7f]")
_MAX_CELL_CHARS = 50000


def extract_spreadsheet_id(sheet_url: str) -> str:
    """docs.google.com のスプレッドシートURLからIDだけを抽出する（ホストも検証）。"""
    invalid = ValueError("有効なGoogleスプレッドシートのURL（docs.google.com）を入力してください。")
    if not isinstance(sheet_url, str) or len(sheet_url) > 500:
        raise invalid
    try:
        parsed = urllib.parse.urlsplit(sheet_url.strip())
    except ValueError:
        raise invalid from None
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != "docs.google.com":
        raise invalid
    m = _PATH_RE.match(parsed.path)
    if not m:
        raise invalid
    return m.group(1)


def sanitize_cell_value(value: object) -> str:
    """CSV 用の数式インジェクション対策（先頭の = + - @ タブ CR を無害化）。

    Sheets への書き込みは valueInputOption=RAW で数式として解釈されないため、これは使わない。
    """
    text = str(value) if value is not None else ""
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def _quote_sheet_name(name: str) -> str:
    """A1 表記用にシート名を検証・エスケープする（' は '' に二重化）。"""
    name = (name or "").strip() or "シート1"
    if len(name) > 100 or _SHEET_NAME_FORBIDDEN.search(name):
        raise ValueError("シート名が不正です（100文字以内、[ ] * ? : / \\ は使用不可）。")
    return "'" + name.replace("'", "''") + "'"


def _range_path(quoted_sheet: str, cells: str) -> str:
    return urllib.parse.quote(f"{quoted_sheet}!{cells}", safe="")


def append_records_to_sheet(
    sheet_url: str,
    sheet_name: str,
    records: list,
    google_access_token: str,
) -> int:
    """スプレッドシート末尾にデータを追記する。ヘッダー行は A1:E1 が空のときだけ書く。

    例外は ValueError（入力不備）/ ApiError 系（ApiUnauthorized なら再ログイン）。
    """
    if not records:
        return 0
    if not google_access_token:
        raise ValueError("Googleアカウントの認証トークンがありません。")

    spreadsheet_id = extract_spreadsheet_id(sheet_url)
    sheet = _quote_sheet_name(sheet_name)
    headers = {"Authorization": f"Bearer {google_access_token}"}
    base = f"{SHEETS_BASE}/{spreadsheet_id}/values"

    # ヘッダー行が既にあるか確認（無ければ書く）。シート名の誤りもここで検出される。
    try:
        head = request_json(
            "GET", f"{base}/{_range_path(sheet, 'A1:E1')}",
            headers=headers, label="Googleスプレッドシート",
        )
    except ApiError as exc:
        if exc.status == 400:
            raise ApiError("Googleスプレッドシート: シート名が見つかりません。名前を確認してください。", 400) from None
        raise
    need_header = not head.get("values")

    rows = [list(RECORD_COLUMNS)] if need_header else []
    for rec in records:
        rows.append([str(rec.get(col, ""))[:_MAX_CELL_CHARS] for col in RECORD_COLUMNS])

    request_json(
        "POST", f"{base}/{_range_path(sheet, 'A1')}:append",
        params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
        headers=headers, json_body={"values": rows},
        label="Googleスプレッドシート",
    )
    return len(records)

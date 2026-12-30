
"""MarketMind AI - Separate Google Sheets Kite session storage.

This module does not modify or use the existing PostgreSQL token storage.
It stores exactly one shared Zerodha Kite session in a dedicated Google Sheet.
"""

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

import gspread
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials


BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env", override=False)

SHEET_ID_ENV = "KITE_SESSION_SHEET_ID"
WORKSHEET_NAME = "Kite Session"

HEADERS = [
    "key",
    "access_token",
    "user_id",
    "updated_at",
]

LOCK = threading.RLock()


def _credentials():
    """Load the existing Google service-account configuration."""

    load_dotenv(BASE_DIR / ".env", override=False)

    raw_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    credentials_file = os.getenv(
        "GOOGLE_SERVICE_ACCOUNT_FILE", ""
    ).strip()

    if raw_json:
        info = json.loads(raw_json)
        credentials = Credentials.from_service_account_info(
            info,
            scopes=[
                "https://www.googleapis.com/auth/spreadsheets",
                "https://www.googleapis.com/auth/drive",
            ],
        )

    elif credentials_file:
        credentials = Credentials.from_service_account_file(
            credentials_file,
            scopes=[
                "https://www.googleapis.com/auth/spreadsheets",
                "https://www.googleapis.com/auth/drive",
            ],
        )

    else:
        raise RuntimeError(
            "Google service-account configuration is missing."
        )

    return credentials


def _worksheet():
    """Open the dedicated Kite session worksheet."""

    load_dotenv(BASE_DIR / ".env", override=False)

    sheet_id = os.getenv(SHEET_ID_ENV, "").strip()

    if not sheet_id:
        raise RuntimeError(
            "KITE_SESSION_SHEET_ID is not configured."
        )

    client = gspread.authorize(_credentials())
    spreadsheet = client.open_by_key(sheet_id)

    try:
        worksheet = spreadsheet.worksheet(WORKSHEET_NAME)

    except gspread.WorksheetNotFound:
        try:
            worksheet = spreadsheet.worksheet("Sheet1")
            worksheet.update_title(WORKSHEET_NAME)

        except gspread.WorksheetNotFound:
            worksheet = spreadsheet.add_worksheet(
                title=WORKSHEET_NAME,
                rows=10,
                cols=4,
            )

    first_row = worksheet.row_values(1)

    if first_row != HEADERS:
        if first_row:
            raise RuntimeError(
                "Kite worksheet already contains unexpected data. "
                "No existing data was overwritten."
            )

        worksheet.update(
            range_name="A1:D1",
            values=[HEADERS],
        )

    return worksheet


def read_session():
    """Read the single active Kite session."""

    with LOCK:
        worksheet = _worksheet()
        records = worksheet.get_all_records()

        for record in records:
            if str(record.get("key", "")).strip() == "shared":
                token = str(
                    record.get("access_token", "")
                ).strip()

                return {
                    "access_token": token,
                    "user_id": str(
                        record.get("user_id", "")
                    ).strip(),
                    "updated_at": str(
                        record.get("updated_at", "")
                    ).strip(),
                }

        return None


def save_session(access_token, user_id):
    """Replace the single shared token after external verification."""

    token = str(access_token or "").strip()
    user = str(user_id or "").strip()

    if not token or not user:
        raise ValueError(
            "A valid access token and Kite user ID are required."
        )

    with LOCK:
        worksheet = _worksheet()

        values = [
            "shared",
            token,
            user,
            datetime.now(timezone.utc).isoformat(),
        ]

        # Only the shared-session row is replaced.
        existing = worksheet.get_all_values()

        if len(existing) >= 2:
            worksheet.update(
                range_name="A2:D2",
                values=[values],
            )

            if len(existing) > 2:
                worksheet.batch_clear(
                    [f"A3:D{len(existing)}"]
                )

        else:
            worksheet.append_row(
                values,
                value_input_option="RAW",
            )

        return True


def delete_session():
    """Delete only the shared-session row."""

    with LOCK:
        worksheet = _worksheet()
        existing = worksheet.get_all_values()

        if len(existing) >= 2:
            worksheet.batch_clear(
                [f"A2:D{len(existing)}"]
            )

        return True

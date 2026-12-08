"""One-time migration from backend/authentication/MarketMindAI_Users.xlsx.

Run locally after configuring GOOGLE_SHEET_ID and GOOGLE_SERVICE_ACCOUNT_JSON:
  python scripts/migrate_auth_excel_to_sheets.py

The script copies every existing worksheet's cell values, including password
HASHES (not plaintext passwords), IDs, OTP state and login history.
It refuses to overwrite a non-empty Google tab.
"""
import json
import os
from pathlib import Path
from datetime import datetime, date

import gspread
from google.oauth2.service_account import Credentials
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
XLSX = ROOT / "backend" / "authentication" / "MarketMindAI_Users.xlsx"
SHEET_NAMES = ["Registered Users", "Pending Registrations", "Login History", "Password Reset"]


def main():
    raw = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    sheet_id = os.getenv("GOOGLE_SHEET_ID", "").strip()
    if not raw or not sheet_id:
        raise SystemExit("Set GOOGLE_SHEET_ID and GOOGLE_SERVICE_ACCOUNT_JSON first.")
    if not XLSX.exists():
        raise SystemExit(f"Excel source not found: {XLSX}")
    creds = Credentials.from_service_account_info(
        json.loads(raw),
        scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )
    client = gspread.authorize(creds)
    book = client.open_by_key(sheet_id)
    wb = load_workbook(XLSX, data_only=False)
    try:
        for name in SHEET_NAMES:
            if name not in wb.sheetnames:
                print(f"SKIP missing Excel tab: {name}")
                continue
            source = wb[name]
            values = [
                [
                    cell.value.isoformat() if isinstance(cell.value, (datetime, date))
                    else cell.value
                    for cell in row
                ]
                for row in source.iter_rows()
            ]
            while values and all(v is None for v in values[-1]):
                values.pop()
            if not values:
                values = [list(source.values)[0]]
            try:
                target = book.worksheet(name)
            except gspread.WorksheetNotFound:
                target = book.add_worksheet(title=name, rows=max(1000, len(values)+20),
                                            cols=max(30, len(values[0]) if values else 20))
            existing = target.get_all_values()
            if existing:
                raise SystemExit(
                    f"STOP: Google tab '{name}' is not empty. Nothing was overwritten. "
                    "Check the tab manually before rerunning."
                )
            target.update(values=values, range_name="A1", value_input_option="USER_ENTERED")
            print(f"MIGRATED {name}: {max(0, len(values)-1)} data rows")
    finally:
        wb.close()
    print("Migration copy complete. Verify row counts and login before changing Render settings.")


if __name__ == "__main__":
    main()

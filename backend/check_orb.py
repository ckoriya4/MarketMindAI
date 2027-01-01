"""Check each step between login, Telegram and Google Sheets.

Run from the project folder (the one that contains "backend"):
    python -m backend.check_orb
    python -m backend.check_orb 9876543210   (also sends a test message)

Creates no trades. Prints no passwords or tokens.
"""

import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env", override=False)
IST = ZoneInfo("Asia/Kolkata")


def step(name, func):
    try:
        print(f"[OK]    {name}: {func()}")
    except Exception as exc:
        print(f"[ERROR] {name}: {type(exc).__name__}: {str(exc)[:300]}")


def new_files():
    marks = {
        "auto_paper_trading.py": "_active_breakout_id",
        "orb_login_replay.py": "build_today_summary",
        "orb_google_sheets.py": "def send_once",
        "trade_excel_recorder_service.py": "Auto Trade ITM Strike",
    }
    old = [
        name for name, mark in marks.items()
        if mark not in (BASE / "services" / name).read_text(encoding="utf-8")
    ]
    if old:
        raise RuntimeError("OLD file still in place: " + ", ".join(old))
    return "all 4 new files are in this folder"


def sheets():
    from .services import user_excel_store as store
    return f"{len(store._records('Registered Users', force=True))} users read"


def telegram_users():
    from .services import user_excel_store as store
    users = store.get_all_telegram_users()
    if not users:
        raise RuntimeError("No verified Telegram user found.")
    return ", ".join(
        f"user {u['id']} (auto trading "
        f"{'ON' if store.get_auto_paper_trading_enabled(u['id']) else 'OFF'})"
        for u in users
    )


def kite():
    from .services.kite_client import kite_manager
    if not kite_manager.is_connected:
        raise RuntimeError("Kite is NOT connected. Log in to Kite again.")
    quote = kite_manager.kite.quote(["NSE:NIFTY 50"])["NSE:NIFTY 50"]
    return f"connected, NIFTY {quote['last_price']}"


def today_sheet():
    from .services import orb_google_sheets as orb_sheet
    today = datetime.now(IST).date().isoformat()
    state = orb_sheet.get_state(today) or {}
    events = orb_sheet.get_orb_events(today)
    return (
        f"date {today}, ORB state: {state.get('ORB Cycle State') or 'NOT CREATED'}, "
        f"signals in history: {len(events)}"
    )


def test_message(phone):
    from .services import user_excel_store as store
    from .services.telegram_service import send_telegram_message
    for user in store.get_all_telegram_users():
        if user["phone"].endswith(phone[-10:]):
            send_telegram_message(
                int(user["telegram_chat_id"]), "MarketMind test message"
            )
            return "sent, check Telegram"
    raise RuntimeError("No verified Telegram user with this phone number.")


if __name__ == "__main__":
    step("Files", new_files)
    step("Google Sheets", sheets)
    step("Telegram users", telegram_users)
    step("Kite", kite)
    step("Today's ORB data", today_sheet)
    if len(sys.argv) > 1:
        step("Telegram test", lambda: test_message(sys.argv[1]))

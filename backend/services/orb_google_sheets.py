
"""Google Sheets storage for MarketMind AI ATM Option ORB.

ORB strategy state and Telegram event records are stored in Google Sheets.
No PostgreSQL is used by this module.

Existing user_excel_store.py connection, service-account credentials,
worksheet helpers and lock are reused.
"""

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from . import user_excel_store as store
from .user_excel_store import (
    LOCK,
    SHEETS,
    _ws,
    _records,
)
from .user_excel_store import get_all_telegram_users
from .telegram_service import send_telegram_message


log = logging.getLogger("marketmind.orb_google_sheets")
IST = ZoneInfo("Asia/Kolkata")

STATE_TAB = "NIFTY ATM ORB"
EVENT_TAB = "NIFTY ATM ORB Events"

STATE_HEADERS = [
    "Trading Date",
    "Symbol",
    "ATM Spot",
    "ATM Strike",
    "Expiry",
    "CE Symbol",
    "CE Token",
    "CE Exchange",
    "PE Symbol",
    "PE Token",
    "PE Exchange",
    "Opening Candle Start",
    "Opening Candle End",
    "CE Opening High",
    "CE Opening Low",
    "PE Opening High",
    "PE Opening Low",
    "CE Last Processed 5m Candle",
    "PE Last Processed 5m Candle",
    "Last Notified Signal",
    "CE Last LTP",
    "PE Last LTP",
    "State",
    "Updated At",
]

EVENT_HEADERS = [
    "Event ID",
    "Trading Date",
    "Action",
    "Option Type",
    "ATM Strike",
    "Expiry",
    "Trading Symbol",
    "Opening High",
    "Breakout Candle Time",
    "Breakout Candle Close",
    "Option LTP",
    "Spot",
    "Telegram Chat ID",
    "Message",
    "Status",
    "Attempts",
    "Last Error",
    "Created At",
    "Updated At",
]


def _now_ist():
    return datetime.now(IST).isoformat(timespec="seconds")


def initialize():
    """Register ORB worksheet schemas and create tabs lazily."""
    with LOCK:
        # _ws() reads the shared SHEETS dictionary.
        SHEETS[STATE_TAB] = STATE_HEADERS
        SHEETS[EVENT_TAB] = EVENT_HEADERS

        _ws(STATE_TAB)
        _ws(EVENT_TAB)

    log.info("Google Sheets ORB tabs are ready.")


def _row_number_for_date(records, trading_date):
    match = None

    for row_number, row in enumerate(records, start=2):
        if str(row.get("Trading Date", "")).strip() == trading_date:
            match = row_number

    return match


def get_state(trading_date):
    """Read the latest state row for one trading date."""
    with LOCK:
        records = _records(STATE_TAB)

        for row in reversed(records):
            if str(row.get("Trading Date", "")).strip() == trading_date:
                return dict(row)

    return None


def save_state(trading_date, values):
    """Insert or update the daily ORB state row."""
    if not isinstance(values, dict):
        raise ValueError("ORB state must be a dictionary.")

    with LOCK:
        ws = _ws(STATE_TAB)
        records = _records(STATE_TAB)
        row_number = _row_number_for_date(records, trading_date)

        payload = dict(values)
        payload["Trading Date"] = trading_date
        payload["Updated At"] = _now_ist()

        headers = ws.row_values(1)

        if row_number is None:
            ws.append_row(
                [payload.get(header, "") for header in headers],
                value_input_option="RAW",
            )
        else:
            old = ws.row_values(row_number)
            old += [""] * max(0, len(headers) - len(old))

            for key, value in payload.items():
                if key in headers:
                    old[headers.index(key)] = (
                        "" if value is None else value
                    )

            ws.update(
                values=[old[:len(headers)]],
                range_name=f"A{row_number}",
                value_input_option="RAW",
            )

    return True


def _event_exists(event_id, chat_id):
    for row in _records(EVENT_TAB):
        if (
            str(row.get("Event ID", "")) == str(event_id)
            and str(row.get("Telegram Chat ID", "")) == str(chat_id)
        ):
            return True

    return False


def queue_event(event_id, payload):
    """Create one pending Google Sheets event per verified recipient."""
    users = get_all_telegram_users()

    if not users:
        log.warning("No active verified Telegram recipients in Google Sheets.")
        return 0

    queued = 0

    with LOCK:
        ws = _ws(EVENT_TAB)
        headers = ws.row_values(1)

        for user in users:
            chat_id = str(user.get("telegram_chat_id") or "").strip()

            if not chat_id:
                continue

            if _event_exists(event_id, chat_id):
                continue

            row = {
                "Event ID": event_id,
                "Trading Date": payload.get("trading_date", ""),
                "Action": payload.get("action", ""),
                "Option Type": payload.get("option_type", ""),
                "ATM Strike": payload.get("atm_strike", ""),
                "Expiry": payload.get("expiry", ""),
                "Trading Symbol": payload.get("tradingsymbol", ""),
                "Opening High": payload.get("opening_high", ""),
                "Breakout Candle Time": payload.get("candle_time", ""),
                "Breakout Candle Close": payload.get("candle_close", ""),
                "Option LTP": payload.get("option_ltp", ""),
                "Spot": payload.get("spot", ""),
                "Telegram Chat ID": chat_id,
                "Message": payload.get("message", ""),
                "Status": "pending",
                "Attempts": 0,
                "Last Error": "",
                "Created At": _now_ist(),
                "Updated At": _now_ist(),
            }

            ws.append_row(
                [row.get(header, "") for header in headers],
                value_input_option="RAW",
            )
            queued += 1

    return queued


def deliver_pending_events(limit=20):
    """Deliver pending Telegram messages and persist each result in Sheets."""
    delivered = 0

    with LOCK:
        ws = _ws(EVENT_TAB)
        headers = ws.row_values(1)
        records = _records(EVENT_TAB)

        pending = [
            (row_number, row)
            for row_number, row in enumerate(records, start=2)
            if str(row.get("Status", "")).lower() in ("pending", "retry")
        ][:max(1, int(limit))]

    for row_number, row in pending:
        chat_id = str(row.get("Telegram Chat ID") or "").strip()
        message = str(row.get("Message") or "").strip()

        if not chat_id or not message:
            _update_event(
                row_number,
                {
                    "Status": "discarded",
                    "Last Error": "Missing Telegram chat ID or message.",
                },
            )
            continue

        attempts = int(float(row.get("Attempts") or 0)) + 1

        try:
            result = send_telegram_message(int(chat_id), message)

            if result is False:
                raise RuntimeError("Telegram service returned False.")

            _update_event(
                row_number,
                {
                    "Status": "sent",
                    "Attempts": attempts,
                    "Last Error": "",
                },
            )
            delivered += 1

            log.info(
                "ORB Telegram event delivered. EventID=%s ChatID=%s",
                row.get("Event ID"),
                chat_id,
            )

        except Exception as exc:
            _update_event(
                row_number,
                {
                    "Status": "retry",
                    "Attempts": attempts,
                    "Last Error": str(exc)[:500],
                },
            )
            log.exception(
                "ORB Telegram delivery failed. EventID=%s",
                row.get("Event ID"),
            )

    return delivered


def _update_event(row_number, values):
    with LOCK:
        ws = _ws(EVENT_TAB)
        headers = ws.row_values(1)
        old = ws.row_values(row_number)
        old += [""] * max(0, len(headers) - len(old))

        values = dict(values)
        values["Updated At"] = _now_ist()

        for key, value in values.items():
            if key in headers:
                old[headers.index(key)] = (
                    "" if value is None else value
                )

        ws.update(
            values=[old[:len(headers)]],
            range_name=f"A{row_number}",
            value_input_option="RAW",
        )

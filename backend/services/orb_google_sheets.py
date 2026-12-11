
"""Google Sheets storage for MarketMind AI ORB and WMA strategies.

No PostgreSQL is used by this module.
Telegram IDs are never stored in event or signal-history sheets.

Events are stored globally and broadcast to the current verified
Telegram recipients at delivery time.
"""

import json
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from .user_excel_store import (
    LOCK,
    SHEETS,
    _ws,
    _records,
    get_all_telegram_users,
)
from .telegram_service import send_telegram_message


log = logging.getLogger("marketmind.strategy_google_sheets")
IST = ZoneInfo("Asia/Kolkata")

STATE_TAB = "NIFTY ATM ORB"
EVENT_TAB = "NIFTY ATM ORB Events"
ORB_HISTORY_TAB = "ORB Signal History"
WMA_HISTORY_TAB = "WMA Signal History"
WMA_STATE_TAB = "WMA Signal State"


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
    "Opening Range Notification Sent",
]

EVENT_HEADERS = [
    "Event ID",
    "Event Type",
    "Trading Date",
    "Message",
    "Payload JSON",
    "Status",
    "Attempts",
    "Last Error",
    "Created At",
    "Updated At",
]

ORB_HISTORY_HEADERS = [
    "Event ID",
    "Trading Date",
    "Signal Time",
    "Action",
    "Option Type",
    "ATM Strike",
    "Expiry",
    "Trading Symbol",
    "Opening High",
    "Opening Low",
    "Breakout Candle Time",
    "Breakout Candle Close",
    "Option LTP",
    "NIFTY Spot",
]

WMA_HISTORY_HEADERS = [
    "Event ID",
    "Trading Date",
    "Signal Time",
    "Action",
    "Instrument",
    "Instrument Token",
    "Timeframe",
    "Candle Time",
    "Candle Close",
    "WMA8",
    "SMA8",
    "WMA8 - SMA8",
    "MACD Line",
    "MACD Signal",
    "MACD Line - Signal",
    "Volume",
]

WMA_STATE_HEADERS = [
    "Trading Date",
    "Last Processed 15m Candle",
    "Last Notified Signal",
    "Updated At",
]


def _now_ist():
    return datetime.now(IST).isoformat(timespec="seconds")


def _ensure_headers(tab, headers, clear_legacy_events=False):
    """Create or safely extend worksheet headers."""
    ws = _ws(tab)
    current = ws.row_values(1)

    if not current:
        ws.update(
            values=[headers],
            range_name="A1",
            value_input_option="RAW",
        )
        return ws

    if clear_legacy_events and "Telegram Chat ID" in current:
        # Old event rows contain personal Telegram IDs.
        # Clear them rather than retaining IDs in the new global queue.
        ws.clear()
        ws.update(
            values=[headers],
            range_name="A1",
            value_input_option="RAW",
        )
        log.warning(
            "Legacy ORB event queue cleared to remove stored Telegram IDs."
        )
        return ws

    missing = [header for header in headers if header not in current]

    if missing:
        updated = current + missing
        ws.update(
            values=[updated],
            range_name="A1",
            value_input_option="RAW",
        )

    return ws


def initialize():
    """Register and initialize all strategy worksheets."""
    with LOCK:
        SHEETS[STATE_TAB] = STATE_HEADERS
        SHEETS[EVENT_TAB] = EVENT_HEADERS
        SHEETS[ORB_HISTORY_TAB] = ORB_HISTORY_HEADERS
        SHEETS[WMA_HISTORY_TAB] = WMA_HISTORY_HEADERS
        SHEETS[WMA_STATE_TAB] = WMA_STATE_HEADERS

        _ensure_headers(STATE_TAB, STATE_HEADERS)
        _ensure_headers(
            EVENT_TAB,
            EVENT_HEADERS,
            clear_legacy_events=True,
        )
        _ensure_headers(ORB_HISTORY_TAB, ORB_HISTORY_HEADERS)
        _ensure_headers(WMA_HISTORY_TAB, WMA_HISTORY_HEADERS)
        _ensure_headers(WMA_STATE_TAB, WMA_STATE_HEADERS)

    log.info("ORB and WMA Google Sheets tabs are ready.")


def _row_number(records, key, value):
    found = None

    for number, row in enumerate(records, start=2):
        if str(row.get(key, "")).strip() == str(value).strip():
            found = number

    return found


def _upsert(tab, headers, key, value, payload):
    with LOCK:
        ws = _ensure_headers(tab, headers)
        records = _records(tab)
        row_number = _row_number(records, key, value)

        data = dict(payload)
        data[key] = value

        if "Updated At" in headers:
            data["Updated At"] = _now_ist()

        if row_number is None:
            ws.append_row(
                [data.get(h, "") for h in ws.row_values(1)],
                value_input_option="RAW",
            )
        else:
            actual_headers = ws.row_values(1)
            old = ws.row_values(row_number)
            old += [""] * max(0, len(actual_headers) - len(old))

            for name, item in data.items():
                if name in actual_headers:
                    old[actual_headers.index(name)] = (
                        "" if item is None else item
                    )

            ws.update(
                values=[old[:len(actual_headers)]],
                range_name=f"A{row_number}",
                value_input_option="RAW",
            )

    return True


def get_state(trading_date):
    with LOCK:
        records = _records(STATE_TAB)

        for row in reversed(records):
            if str(row.get("Trading Date", "")).strip() == str(trading_date):
                return dict(row)

    return None


def save_state(trading_date, values):
    if not isinstance(values, dict):
        raise ValueError("ORB state must be a dictionary.")

    return _upsert(
        STATE_TAB,
        STATE_HEADERS,
        "Trading Date",
        trading_date,
        values,
    )


def get_wma_state(trading_date):
    with LOCK:
        records = _records(WMA_STATE_TAB)

        for row in reversed(records):
            if str(row.get("Trading Date", "")).strip() == str(trading_date):
                return dict(row)

    return None


def save_wma_state(trading_date, values):
    if not isinstance(values, dict):
        raise ValueError("WMA state must be a dictionary.")

    return _upsert(
        WMA_STATE_TAB,
        WMA_STATE_HEADERS,
        "Trading Date",
        trading_date,
        values,
    )


def _find_event(event_id):
    for number, row in enumerate(_records(EVENT_TAB), start=2):
        if str(row.get("Event ID", "")).strip() == str(event_id):
            return number, row

    return None, None


def queue_event(event_id, payload):
    """Insert one global event. No recipient IDs are stored."""
    if not isinstance(payload, dict):
        raise ValueError("Event payload must be a dictionary.")

    event_id = str(event_id).strip()

    if not event_id:
        raise ValueError("Event ID cannot be empty.")

    with LOCK:
        ws = _ensure_headers(EVENT_TAB, EVENT_HEADERS)
        existing_number, _ = _find_event(event_id)

        if existing_number is not None:
            # Existing pending/sent event must not be duplicated.
            return 1

        message = str(payload.get("message") or "").strip()

        if not message:
            raise ValueError("Telegram event message is empty.")

        event_type = str(payload.get("event_type") or "ORB_SIGNAL")

        row = {
            "Event ID": event_id,
            "Event Type": event_type,
            "Trading Date": payload.get("trading_date", ""),
            "Message": message,
            "Payload JSON": json.dumps(
                payload,
                ensure_ascii=False,
                default=str,
            ),
            "Status": "pending",
            "Attempts": 0,
            "Last Error": "",
            "Created At": _now_ist(),
            "Updated At": _now_ist(),
        }

        headers = ws.row_values(1)
        ws.append_row(
            [row.get(header, "") for header in headers],
            value_input_option="RAW",
        )

    return 1


def _update_event(row_number, values):
    with LOCK:
        ws = _ensure_headers(EVENT_TAB, EVENT_HEADERS)
        headers = ws.row_values(1)
        old = ws.row_values(row_number)
        old += [""] * max(0, len(headers) - len(old))

        data = dict(values)
        data["Updated At"] = _now_ist()

        for key, value in data.items():
            if key in headers:
                old[headers.index(key)] = (
                    "" if value is None else value
                )

        ws.update(
            values=[old[:len(headers)]],
            range_name=f"A{row_number}",
            value_input_option="RAW",
        )


def _save_history_once(tab, headers, event_id, payload):
    """Append history only once per event ID."""
    with LOCK:
        ws = _ensure_headers(tab, headers)
        records = _records(tab)

        for row in records:
            if str(row.get("Event ID", "")).strip() == str(event_id):
                return False

        data = dict(payload)
        data["Event ID"] = event_id

        actual_headers = ws.row_values(1)

        ws.append_row(
            [data.get(header, "") for header in actual_headers],
            value_input_option="RAW",
        )

    return True


def _save_delivered_history(event_id, payload):
    event_type = str(payload.get("event_type") or "").upper()

    if event_type == "ORB_SIGNAL":
        return _save_history_once(
            ORB_HISTORY_TAB,
            ORB_HISTORY_HEADERS,
            event_id,
            payload.get("history", payload),
        )

    if event_type == "WMA_SIGNAL":
        return _save_history_once(
            WMA_HISTORY_TAB,
            WMA_HISTORY_HEADERS,
            event_id,
            payload.get("history", payload),
        )

    # Opening-range notification is not a breakout signal.
    return False


def deliver_pending_events(limit=20):
    """Broadcast pending events to current verified Telegram users.

    If only some recipients succeed, the event is retried globally.
    This can duplicate a message to recipients who already received it.
    Recipient IDs are deliberately not persisted.
    """
    delivered = 0

    with LOCK:
        _ensure_headers(EVENT_TAB, EVENT_HEADERS)
        records = _records(EVENT_TAB)

        pending = [
            (number, dict(row))
            for number, row in enumerate(records, start=2)
            if str(row.get("Status", "")).lower() in ("pending", "retry")
        ][:max(1, int(limit))]

    for row_number, row in pending:
        event_id = str(row.get("Event ID") or "").strip()
        message = str(row.get("Message") or "").strip()

        try:
            payload = json.loads(row.get("Payload JSON") or "{}")

            if not isinstance(payload, dict):
                raise ValueError("Invalid event payload JSON.")

            if not event_id or not message:
                raise ValueError("Missing event ID or message.")

            users = get_all_telegram_users() or []

            recipients = []

            for user in users:
                chat_id = str(
                    user.get("telegram_chat_id") or ""
                ).strip()

                if chat_id:
                    recipients.append(chat_id)

            if not recipients:
                raise RuntimeError(
                    "No verified Telegram recipients are currently available."
                )

            attempts = int(float(row.get("Attempts") or 0)) + 1
            failures = []

            for chat_id in recipients:
                try:
                    result = send_telegram_message(
                        int(chat_id),
                        message,
                    )

                    if result is False:
                        raise RuntimeError(
                            "Telegram service returned False."
                        )

                except Exception as exc:
                    failures.append(
                        f"Recipient delivery failed: {str(exc)[:250]}"
                    )
                    log.exception(
                        "Telegram broadcast failed for event %s.",
                        event_id,
                    )

            if failures:
                raise RuntimeError(
                    f"{len(failures)} of {len(recipients)} recipient deliveries failed. "
                    + " | ".join(failures[:3])
                )

            # History is saved only after the full broadcast succeeds.
            _save_delivered_history(event_id, payload)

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
                "Telegram broadcast completed. EventID=%s Recipients=%s",
                event_id,
                len(recipients),
            )

        except Exception as exc:
            try:
                attempts = int(float(row.get("Attempts") or 0)) + 1
            except (TypeError, ValueError):
                attempts = 1

            _update_event(
                row_number,
                {
                    "Status": "retry",
                    "Attempts": attempts,
                    "Last Error": str(exc)[:500],
                },
            )

            log.exception(
                "Telegram event delivery failed. EventID=%s",
                event_id,
            )

    return delivered

"""Google Sheets storage for MarketMind AI Index ORB and WMA strategies.

Storage rules:
- No PostgreSQL is used by this module.
- Telegram IDs are never stored in strategy queue or history sheets.
- New Telegram events are stored in Strategy Telegram Queue.
- NIFTY ATM ORB Events is retained but no new rows are written there.
- ORB Event History is retained but no new rows are written there.
- ORB BUY signals are saved immediately in ORB Signal History.
- Auto Paper Trading reads ORB Signal History.
- WMA storage and Telegram delivery compatibility is preserved.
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


# ---------------------------------------------------------------------
# GOOGLE SHEETS TABS
# ---------------------------------------------------------------------

STATE_TAB = "NIFTY ATM ORB"

# Legacy tabs retained for old data compatibility.
# IMPORTANT: This module does not write new rows to these tabs.
EVENT_TAB = "NIFTY ATM ORB Events"
ORB_EVENT_HISTORY_TAB = "ORB Event History"

# New Telegram queue.
TELEGRAM_QUEUE_TAB = "Strategy Telegram Queue"

ORB_HISTORY_TAB = "ORB Signal History"
WMA_HISTORY_TAB = "WMA Signal History"
WMA_STATE_TAB = "WMA Signal State"


ORB_EVENT_TYPES = {
    "ORB_SIGNAL",
    "RETURN_TO_RANGE",
    "ORB_RETURN_TO_RANGE",
    "OPENING_RANGE",
    "ORB_OPENING_RANGE",
    "OPENING_RANGE_NOTIFICATION",
}


# ---------------------------------------------------------------------
# ORB DAILY STATE HEADERS
# ---------------------------------------------------------------------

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

    # Original fields retained for compatibility.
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
    "CE Cycle State",
    "PE Cycle State",
    "CE Last Breakout Candle",
    "PE Last Breakout Candle",
    "CE Last Range Return Candle",
    "PE Last Range Return Candle",
    "CE Last Breakout Side",
    "PE Last Breakout Side",

    # NIFTY Index ORB fields.
    "Index Instrument",
    "Index Token",
    "Index Exchange",
    "NIFTY Opening High",
    "NIFTY Opening Low",
    "Opening Range Candle Time",
    "Last Index LTP",
    "Last Index Quote Time",
    "ORB Cycle State",
    "Last Breakout Side",
    "Last Breakout Time",
    "Last Breakout LTP",
    "Last Range Return Time",
    "Last Range Return LTP",
    "Last Processed Index Quote Time",
    "Last ORB Event ID",

    "State",
    "Updated At",
    "Opening Range Notification Sent",
]


# ---------------------------------------------------------------------
# TELEGRAM QUEUE HEADERS
# ---------------------------------------------------------------------

TELEGRAM_QUEUE_HEADERS = [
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


# ---------------------------------------------------------------------
# ORB BUY SIGNAL HISTORY HEADERS
# ---------------------------------------------------------------------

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
    "Breakout Side",
    "Breakout Candle Time",
    "Breakout Candle Close",
    "Buy Price",
    "Option LTP",
    "NIFTY Spot",
]


# ---------------------------------------------------------------------
# WMA HISTORY HEADERS
# ---------------------------------------------------------------------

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


# ---------------------------------------------------------------------
# TIME HELPERS
# ---------------------------------------------------------------------

def _now_ist():
    return datetime.now(IST).isoformat(timespec="seconds")


def _normalise_event_time(value):
    """Convert a datetime or timestamp string to IST ISO format."""
    if value is None or value == "":
        return _now_ist()

    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=IST)
        else:
            value = value.astimezone(IST)

        return value.isoformat(timespec="seconds")

    value = str(value).strip()

    if not value:
        return _now_ist()

    try:
        parsed = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=IST)
        else:
            parsed = parsed.astimezone(IST)

        return parsed.isoformat(timespec="seconds")

    except (TypeError, ValueError):
        return value


# ---------------------------------------------------------------------
# TELEGRAM ID SANITIZATION
# ---------------------------------------------------------------------

def _remove_telegram_ids(value):
    """Remove Telegram/chat ID fields before saving payload JSON."""
    if isinstance(value, dict):
        cleaned = {}

        for key, item in value.items():
            normalized = str(key).strip().lower().replace("-", "_").replace(" ", "_")

            if (
                "telegram_chat_id" in normalized
                or "telegram_id" in normalized
                or normalized in ("chat_id", "chatid")
            ):
                continue

            cleaned[key] = _remove_telegram_ids(item)

        return cleaned

    if isinstance(value, list):
        return [
            _remove_telegram_ids(item)
            for item in value
        ]

    return value


# ---------------------------------------------------------------------
# WORKSHEET HEADER MANAGEMENT
# ---------------------------------------------------------------------

def _ensure_headers(tab, headers):
    """Create a worksheet or safely append missing headers."""
    ws = _ws(tab)
    current = ws.row_values(1)

    if not current:
        ws.update(
            values=[headers],
            range_name="A1",
            value_input_option="RAW",
        )
        return ws

    missing = [
        header
        for header in headers
        if header not in current
    ]

    if missing:
        updated = current + missing

        ws.update(
            values=[updated],
            range_name="A1",
            value_input_option="RAW",
        )

    return ws


# ---------------------------------------------------------------------
# INITIALIZATION
# ---------------------------------------------------------------------

def initialize():
    """Initialize active tabs without modifying the two retired ORB tabs."""
    with LOCK:
        SHEETS[STATE_TAB] = STATE_HEADERS
        SHEETS[TELEGRAM_QUEUE_TAB] = TELEGRAM_QUEUE_HEADERS
        SHEETS[ORB_HISTORY_TAB] = ORB_HISTORY_HEADERS
        SHEETS[WMA_HISTORY_TAB] = WMA_HISTORY_HEADERS
        SHEETS[WMA_STATE_TAB] = WMA_STATE_HEADERS

        # Active tabs only.
        _ensure_headers(STATE_TAB, STATE_HEADERS)

        _ensure_headers(
            TELEGRAM_QUEUE_TAB,
            TELEGRAM_QUEUE_HEADERS,
        )

        _ensure_headers(
            ORB_HISTORY_TAB,
            ORB_HISTORY_HEADERS,
        )

        _ensure_headers(
            WMA_HISTORY_TAB,
            WMA_HISTORY_HEADERS,
        )

        _ensure_headers(
            WMA_STATE_TAB,
            WMA_STATE_HEADERS,
        )

    log.info(
        "Strategy Google Sheets initialized. "
        "Legacy ORB event tabs are read/write disabled."
    )


# ---------------------------------------------------------------------
# GENERAL SHEET HELPERS
# ---------------------------------------------------------------------

def _row_number(records, key, value):
    for number, row in enumerate(records, start=2):
        if (
            str(row.get(key, "")).strip()
            == str(value).strip()
        ):
            return number

    return None


def _upsert(tab, headers, key, value, payload):
    with LOCK:
        ws = _ensure_headers(tab, headers)
        records = _records(tab)

        row_number = _row_number(
            records,
            key,
            value,
        )

        data = dict(payload)
        data[key] = value

        if "Updated At" in headers:
            data["Updated At"] = _now_ist()

        actual_headers = ws.row_values(1)

        if row_number is None:
            ws.append_row(
                [
                    data.get(header, "")
                    for header in actual_headers
                ],
                value_input_option="RAW",
            )

        else:
            old = ws.row_values(row_number)

            old += [""] * max(
                0,
                len(actual_headers) - len(old),
            )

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


# ---------------------------------------------------------------------
# ORB STATE
# ---------------------------------------------------------------------

def get_state(trading_date):
    with LOCK:
        records = _records(STATE_TAB)

        for row in reversed(records):
            if (
                str(row.get("Trading Date", "")).strip()
                == str(trading_date).strip()
            ):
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


# ---------------------------------------------------------------------
# WMA STATE
# ---------------------------------------------------------------------

def get_wma_state(trading_date):
    with LOCK:
        records = _records(WMA_STATE_TAB)

        for row in reversed(records):
            if (
                str(row.get("Trading Date", "")).strip()
                == str(trading_date).strip()
            ):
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


# ---------------------------------------------------------------------
# TELEGRAM QUEUE HELPERS
# ---------------------------------------------------------------------

def _find_event(event_id):
    """Find an event only in the new Telegram queue."""
    for number, row in enumerate(
        _records(TELEGRAM_QUEUE_TAB),
        start=2,
    ):
        if (
            str(row.get("Event ID", "")).strip()
            == str(event_id).strip()
        ):
            return number, row

    return None, None


def _update_event(row_number, values):
    with LOCK:
        ws = _ensure_headers(
            TELEGRAM_QUEUE_TAB,
            TELEGRAM_QUEUE_HEADERS,
        )

        headers = ws.row_values(1)
        old = ws.row_values(row_number)

        old += [""] * max(
            0,
            len(headers) - len(old),
        )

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


# ---------------------------------------------------------------------
# HISTORY HELPERS
# ---------------------------------------------------------------------

def _save_history_once(tab, headers, event_id, payload):
    """Append a history row only once for each Event ID."""
    event_id = str(event_id).strip()

    if not event_id:
        raise ValueError("History Event ID cannot be empty.")

    with LOCK:
        ws = _ensure_headers(tab, headers)
        records = _records(tab)

        for row in records:
            if (
                str(row.get("Event ID", "")).strip()
                == event_id
            ):
                return False

        data = dict(payload)
        data["Event ID"] = event_id

        actual_headers = ws.row_values(1)

        ws.append_row(
            [
                data.get(header, "")
                for header in actual_headers
            ],
            value_input_option="RAW",
        )

    return True


# ---------------------------------------------------------------------
# ORB SIGNAL HISTORY MAPPING
# ---------------------------------------------------------------------

def _orb_signal_history_payload(event_id, payload):
    """Map an ORB signal to the existing ORB Signal History columns."""
    history = payload.get("history")

    if not isinstance(history, dict):
        history = {}

    merged = dict(payload)
    merged.update(history)

    def pick(*keys, default=""):
        for key in keys:
            value = merged.get(key)

            if value is not None and value != "":
                return value

        return default

    return {
        "Event ID": event_id,
        "Trading Date": pick(
            "Trading Date",
            "trading_date",
        ),
        "Signal Time": _normalise_event_time(
            pick(
                "Signal Time",
                "signal_time",
                "event_time",
                "signal_at",
                "breakout_time",
            )
        ),
        "Action": pick(
            "Action",
            "action",
        ),
        "Option Type": pick(
            "Option Type",
            "option_type",
            "instrument_type",
        ),
        "ATM Strike": pick(
            "ATM Strike",
            "atm_strike",
            "strike",
        ),
        "Expiry": pick(
            "Expiry",
            "expiry",
        ),
        "Trading Symbol": pick(
            "Trading Symbol",
            "trading_symbol",
            "option_symbol",
        ),
        "Opening High": pick(
            "Opening High",
            "opening_high",
            "nifty_opening_high",
        ),
        "Opening Low": pick(
            "Opening Low",
            "opening_low",
            "nifty_opening_low",
        ),
        "Breakout Side": pick(
            "Breakout Side",
            "breakout_side",
            "side",
        ),
        "Breakout Candle Time": pick(
            "Breakout Candle Time",
            "breakout_candle_time",
            "candle_time",
            "breakout_time",
        ),
        "Breakout Candle Close": pick(
            "Breakout Candle Close",
            "breakout_candle_close",
            "candle_close",
            "breakout_ltp",
        ),
        "Buy Price": pick(
            "Buy Price",
            "buy_price",
        ),
        "Option LTP": pick(
            "Option LTP",
            "option_ltp",
            "buy_price",
        ),
        "NIFTY Spot": pick(
            "NIFTY Spot",
            "nifty_spot",
            "index_ltp",
            "breakout_ltp",
        ),
    }


def _save_orb_signal_history(event_id, payload):
    row = _orb_signal_history_payload(
        event_id,
        payload,
    )

    return _save_history_once(
        ORB_HISTORY_TAB,
        ORB_HISTORY_HEADERS,
        event_id,
        row,
    )


# ---------------------------------------------------------------------
# QUEUE EVENT
# ---------------------------------------------------------------------

def queue_event(event_id, payload):
    """Queue an event for Telegram and save ORB BUY history immediately.

    All new Telegram events use Strategy Telegram Queue.
    No new rows are written to either legacy ORB event tab.

    ORB BUY signals are saved immediately to ORB Signal History,
    independently of Telegram delivery success.
    """
    if not isinstance(payload, dict):
        raise ValueError("Event payload must be a dictionary.")

    event_id = str(event_id).strip()

    if not event_id:
        raise ValueError("Event ID cannot be empty.")

    message = str(
        payload.get("message") or ""
    ).strip()

    if not message:
        raise ValueError("Telegram event message is empty.")

    event_type = str(
        payload.get("event_type") or "ORB_SIGNAL"
    ).strip().upper()

    safe_payload = _remove_telegram_ids(payload)

    now = _now_ist()

    # Save ORB BUY history immediately.
    # This is independent of Telegram queue/delivery.
    if event_type == "ORB_SIGNAL":
        _save_orb_signal_history(
            event_id,
            safe_payload,
        )

    # Queue Telegram event in the new tab.
    with LOCK:
        ws = _ensure_headers(
            TELEGRAM_QUEUE_TAB,
            TELEGRAM_QUEUE_HEADERS,
        )

        existing_number, _ = _find_event(event_id)

        if existing_number is None:
            row = {
                "Event ID": event_id,
                "Event Type": event_type,
                "Trading Date": safe_payload.get(
                    "trading_date",
                    "",
                ),
                "Message": message,
                "Payload JSON": json.dumps(
                    safe_payload,
                    ensure_ascii=False,
                    default=str,
                ),
                "Status": "pending",
                "Attempts": 0,
                "Last Error": "",
                "Created At": now,
                "Updated At": now,
            }

            headers = ws.row_values(1)

            ws.append_row(
                [
                    row.get(header, "")
                    for header in headers
                ],
                value_input_option="RAW",
            )

    return 1


# ---------------------------------------------------------------------
# DELIVERED HISTORY
# ---------------------------------------------------------------------

def _save_delivered_history(event_id, payload):
    event_type = str(
        payload.get("event_type") or ""
    ).strip().upper()

    if event_type == "WMA_SIGNAL":
        return _save_history_once(
            WMA_HISTORY_TAB,
            WMA_HISTORY_HEADERS,
            event_id,
            payload.get("history", payload),
        )

    if event_type == "ORB_SIGNAL":
        # Already saved when queued. This call repairs missing rows
        # without creating duplicates.
        return _save_orb_signal_history(
            event_id,
            payload,
        )

    # Opening range and return events are delivered through the queue.
    # They are intentionally not written to ORB Event History.
    return False


# ---------------------------------------------------------------------
# LATEST ORB EVENT
# ---------------------------------------------------------------------

def get_latest_orb_event(trading_date):
    """Return the latest ORB event from the new Telegram queue.

    The retired ORB Event History tab is not read or modified.
    """
    target_date = str(trading_date).strip()

    if not target_date:
        return None

    with LOCK:
        records = _records(TELEGRAM_QUEUE_TAB)

    for row in reversed(records):
        row_date = str(
            row.get("Trading Date", "")
        ).strip()

        if row_date != target_date:
            continue

        event_type = str(
            row.get("Event Type", "")
        ).strip().upper()

        if event_type not in ORB_EVENT_TYPES:
            continue

        try:
            payload = json.loads(
                row.get("Payload JSON") or "{}"
            )

            if not isinstance(payload, dict):
                payload = {}

        except (TypeError, ValueError, json.JSONDecodeError):
            payload = {}

        history = payload.get("history")

        if not isinstance(history, dict):
            history = {}

        merged = dict(payload)
        merged.update(history)

        event_time = (
            merged.get("Event Time")
            or merged.get("event_time")
            or merged.get("return_time")
            or merged.get("signal_time")
            or merged.get("breakout_time")
            or merged.get("opening_range_time")
            or merged.get("signal_at")
        )

        return {
            "event_id": row.get("Event ID", ""),
            "event_type": event_type,
            "trading_date": row_date,
            "event_time": _normalise_event_time(event_time),
            "action": (
                merged.get("Action")
                or merged.get("action")
                or ""
            ),
            "previous_signal": (
                merged.get("Previous Signal")
                or merged.get("previous_signal")
                or merged.get("last_notified_signal")
                or ""
            ),
            "underlying": (
                merged.get("Underlying")
                or merged.get("underlying")
                or merged.get("symbol")
                or "NIFTY"
            ),
            "index_instrument": (
                merged.get("Index Instrument")
                or merged.get("index_instrument")
                or "NSE:NIFTY 50"
            ),
            "nifty_spot": (
                merged.get("NIFTY Spot")
                or merged.get("nifty_spot")
                or merged.get("index_ltp")
                or merged.get("breakout_ltp")
                or ""
            ),
            "opening_high": (
                merged.get("Opening High")
                or merged.get("opening_high")
                or merged.get("nifty_opening_high")
                or ""
            ),
            "opening_low": (
                merged.get("Opening Low")
                or merged.get("opening_low")
                or merged.get("nifty_opening_low")
                or ""
            ),
            "breakout_side": (
                merged.get("Breakout Side")
                or merged.get("breakout_side")
                or merged.get("side")
                or ""
            ),
            "atm_strike": (
                merged.get("ATM Strike")
                or merged.get("atm_strike")
                or merged.get("strike")
                or ""
            ),
            "expiry": (
                merged.get("Expiry")
                or merged.get("expiry")
                or ""
            ),
            "option_type": (
                merged.get("Option Type")
                or merged.get("option_type")
                or merged.get("instrument_type")
                or ""
            ),
            "trading_symbol": (
                merged.get("Trading Symbol")
                or merged.get("trading_symbol")
                or merged.get("option_symbol")
                or ""
            ),
            "option_ltp": (
                merged.get("Option LTP")
                or merged.get("option_ltp")
                or merged.get("buy_price")
                or ""
            ),
            "message": row.get("Message", ""),
        }

    return None


# ---------------------------------------------------------------------
# TELEGRAM BROADCAST
# ---------------------------------------------------------------------

def deliver_pending_events(limit=20):
    """Broadcast pending Telegram events to verified Telegram users.

    Queue status is updated only in Strategy Telegram Queue.
    Telegram recipient IDs are fetched from the user store and are
    never written into strategy event/history sheets.
    """
    delivered = 0

    with LOCK:
        _ensure_headers(
            TELEGRAM_QUEUE_TAB,
            TELEGRAM_QUEUE_HEADERS,
        )

        records = _records(TELEGRAM_QUEUE_TAB)

        pending = [
            (number, dict(row))
            for number, row in enumerate(records, start=2)
            if str(
                row.get("Status", "")
            ).lower() in ("pending", "retry")
        ][:max(1, int(limit))]

    for row_number, row in pending:
        event_id = str(
            row.get("Event ID") or ""
        ).strip()

        message = str(
            row.get("Message") or ""
        ).strip()

        try:
            payload = json.loads(
                row.get("Payload JSON") or "{}"
            )

            if not isinstance(payload, dict):
                raise ValueError(
                    "Invalid event payload JSON."
                )

            if not event_id or not message:
                raise ValueError(
                    "Missing event ID or message."
                )

            users = get_all_telegram_users() or []

            recipients = []

            for user in users:
                chat_id = str(
                    user.get("telegram_chat_id") or ""
                ).strip()

                if chat_id:
                    recipients.append(chat_id)

            # Avoid duplicate deliveries if the same chat ID appears
            # more than once in the user worksheet.
            recipients = list(dict.fromkeys(recipients))

            if not recipients:
                raise RuntimeError(
                    "No verified Telegram recipients are currently available."
                )

            attempts = int(
                float(row.get("Attempts") or 0)
            ) + 1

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
                        "Recipient delivery failed: "
                        + str(exc)[:250]
                    )

                    log.exception(
                        "Telegram broadcast failed for event %s.",
                        event_id,
                    )

            if failures:
                raise RuntimeError(
                    f"{len(failures)} of {len(recipients)} recipient "
                    f"deliveries failed. "
                    + " | ".join(failures[:3])
                )

            # WMA history is saved after successful delivery.
            # ORB BUY history was saved at queue time.
            _save_delivered_history(
                event_id,
                payload,
            )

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
                "Telegram broadcast completed. "
                "EventID=%s Recipients=%s",
                event_id,
                len(recipients),
            )

        except Exception as exc:
            try:
                attempts = int(
                    float(row.get("Attempts") or 0)
                ) + 1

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


# ---------------------------------------------------------------------
# ORB EVENTS FOR AUTO PAPER TRADING
# ---------------------------------------------------------------------

def get_orb_signal_events(trading_date):
    """Return CALL BUY / PUT BUY ORB signals from ORB Signal History.

    ORB Event History is no longer used for new signals.
    """
    target_date = str(trading_date).strip()

    if not target_date:
        return []

    with LOCK:
        records = _records(ORB_HISTORY_TAB)

    events = []

    for row in records:
        if (
            str(row.get("Trading Date", "")).strip()
            != target_date
        ):
            continue

        action = str(
            row.get("Action", "")
        ).strip().upper()

        if action not in ("CALL BUY", "PUT BUY"):
            continue

        event_id = str(
            row.get("Event ID", "")
        ).strip()

        if not event_id:
            continue

        events.append({
            "event_id": event_id,
            "event_type": "ORB_SIGNAL",
            "trading_date": target_date,
            "event_time": row.get("Signal Time", ""),
            "action": action,
            "atm_strike": row.get("ATM Strike", ""),
            "expiry": row.get("Expiry", ""),
            "option_type": row.get("Option Type", ""),
            "trading_symbol": row.get("Trading Symbol", ""),
            "nifty_spot": row.get("NIFTY Spot", ""),
        })

    return events
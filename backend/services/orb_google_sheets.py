
"""Google Sheets storage for MarketMind AI Index ORB and WMA strategies.

- No PostgreSQL is used by this module.
- Telegram IDs are never stored in event or history sheets.
- ORB breakout is based on NIFTY Index LTP, not CE/PE candles.
- Opening range, breakout, and return events are stored in Google Sheets
  immediately when queued, before Telegram delivery.
- Events are broadcast to currently verified Telegram recipients.
- WMA storage and delivery compatibility is preserved.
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
ORB_EVENT_HISTORY_TAB = "ORB Event History"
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
# ORB DAILY STATE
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
# GLOBAL TELEGRAM EVENT QUEUE
# ---------------------------------------------------------------------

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


# ---------------------------------------------------------------------
# ORB BUY SIGNAL HISTORY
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
# ALL ORB EVENTS HISTORY
# ---------------------------------------------------------------------

ORB_EVENT_HISTORY_HEADERS = [
    "Event ID",
    "Event Type",
    "Trading Date",
    "Event Time",
    "Action",
    "Previous Signal",
    "Underlying",
    "Index Instrument",
    "NIFTY Spot",
    "Opening High",
    "Opening Low",
    "Breakout Side",
    "ATM Strike",
    "Expiry",
    "Option Type",
    "Trading Symbol",
    "Option LTP",
    "Message",
]


# ---------------------------------------------------------------------
# WMA HISTORY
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
# TIME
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
# WORKSHEET HEADER MANAGEMENT
# ---------------------------------------------------------------------

def _ensure_headers(tab, headers, clear_legacy_events=False):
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

    if clear_legacy_events and "Telegram Chat ID" in current:
        # Remove old recipient-specific event data.
        ws.clear()

        ws.update(
            values=[headers],
            range_name="A1",
            value_input_option="RAW",
        )

        log.warning(
            "Legacy event queue cleared to remove stored Telegram IDs."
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
    """Register and initialize all Google Sheets worksheets."""
    with LOCK:
        SHEETS[STATE_TAB] = STATE_HEADERS
        SHEETS[EVENT_TAB] = EVENT_HEADERS
        SHEETS[ORB_HISTORY_TAB] = ORB_HISTORY_HEADERS
        SHEETS[ORB_EVENT_HISTORY_TAB] = ORB_EVENT_HISTORY_HEADERS
        SHEETS[WMA_HISTORY_TAB] = WMA_HISTORY_HEADERS
        SHEETS[WMA_STATE_TAB] = WMA_STATE_HEADERS

        _ensure_headers(STATE_TAB, STATE_HEADERS)

        _ensure_headers(
            EVENT_TAB,
            EVENT_HEADERS,
            clear_legacy_events=True,
        )

        _ensure_headers(ORB_HISTORY_TAB, ORB_HISTORY_HEADERS)

        _ensure_headers(
            ORB_EVENT_HISTORY_TAB,
            ORB_EVENT_HISTORY_HEADERS,
        )

        _ensure_headers(WMA_HISTORY_TAB, WMA_HISTORY_HEADERS)
        _ensure_headers(WMA_STATE_TAB, WMA_STATE_HEADERS)

    log.info("Index ORB and WMA Google Sheets tabs are ready.")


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

        row_number = _row_number(records, key, value)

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
# EVENT QUEUE
# ---------------------------------------------------------------------

def _find_event(event_id):
    for number, row in enumerate(
        _records(EVENT_TAB),
        start=2,
    ):
        if (
            str(row.get("Event ID", "")).strip()
            == str(event_id).strip()
        ):
            return number, row

    return None, None


def queue_event(event_id, payload):
    """Queue one event and save ORB event history immediately.

    ORB history is written before Telegram delivery. This means an
    event remains visible in Google Sheets even if Telegram delivery
    fails or must be retried.

    Duplicate queue calls also attempt to repair missing ORB history.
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

    now = _now_ist()

    # Queue insertion and duplicate detection.
    with LOCK:
        ws = _ensure_headers(EVENT_TAB, EVENT_HEADERS)

        existing_number, _ = _find_event(event_id)

        if existing_number is None:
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

    # Save ORB event history outside the queue lock.
    # _save_history_once acquires LOCK itself.
    if event_type in ORB_EVENT_TYPES:
        try:
            _save_orb_event_history(event_id, payload)

        except Exception:
            log.exception(
                "Could not save ORB event history immediately. "
                "EventID=%s EventType=%s",
                event_id,
                event_type,
            )
            raise

    return 1


# ---------------------------------------------------------------------
# EVENT UPDATE
# ---------------------------------------------------------------------

def _update_event(row_number, values):
    with LOCK:
        ws = _ensure_headers(EVENT_TAB, EVENT_HEADERS)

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


def _event_history_payload(event_id, payload):
    """Map ORB event payload fields to event-history columns."""
    history = payload.get("history")

    if not isinstance(history, dict):
        history = {}

    merged = dict(payload)
    merged.update(history)

    event_type = str(
        payload.get("event_type") or ""
    ).strip().upper()

    event_time = (
        merged.get("event_time")
        or merged.get("return_time")
        or merged.get("signal_time")
        or merged.get("breakout_time")
        or merged.get("opening_range_time")
        or merged.get("signal_at")
    )

    action = str(
        merged.get("action") or ""
    ).strip()

    if event_type in (
        "RETURN_TO_RANGE",
        "ORB_RETURN_TO_RANGE",
    ) and not action:
        action = "RETURN TO RANGE"

    if event_type in (
        "OPENING_RANGE",
        "ORB_OPENING_RANGE",
        "OPENING_RANGE_NOTIFICATION",
    ) and not action:
        action = "OPENING RANGE"

    return {
        "Event ID": event_id,
        "Event Type": event_type,
        "Trading Date": merged.get("trading_date", ""),
        "Event Time": _normalise_event_time(event_time),
        "Action": action,
        "Previous Signal": merged.get(
            "previous_signal",
            merged.get("last_notified_signal", ""),
        ),
        "Underlying": merged.get(
            "underlying",
            merged.get("symbol", "NIFTY"),
        ),
        "Index Instrument": merged.get(
            "index_instrument",
            "NSE:NIFTY 50",
        ),
        "NIFTY Spot": merged.get(
            "nifty_spot",
            merged.get(
                "index_ltp",
                merged.get("breakout_ltp", ""),
            ),
        ),
        "Opening High": merged.get(
            "opening_high",
            merged.get("nifty_opening_high", ""),
        ),
        "Opening Low": merged.get(
            "opening_low",
            merged.get("nifty_opening_low", ""),
        ),
        "Breakout Side": merged.get(
            "breakout_side",
            merged.get("side", ""),
        ),
        "ATM Strike": merged.get(
            "atm_strike",
            merged.get("strike", ""),
        ),
        "Expiry": merged.get("expiry", ""),
        "Option Type": merged.get(
            "option_type",
            merged.get("instrument_type", ""),
        ),
        "Trading Symbol": merged.get(
            "trading_symbol",
            merged.get("option_symbol", ""),
        ),
        "Option LTP": merged.get(
            "option_ltp",
            merged.get("buy_price", ""),
        ),
        "Message": payload.get("message", ""),
    }


def _save_orb_event_history(event_id, payload):
    row = _event_history_payload(event_id, payload)

    return _save_history_once(
        ORB_EVENT_HISTORY_TAB,
        ORB_EVENT_HISTORY_HEADERS,
        event_id,
        row,
    )


# ---------------------------------------------------------------------
# LATEST ORB EVENT
# ---------------------------------------------------------------------

def get_latest_orb_event(trading_date):
    """Return the latest ORB event for a trading date.

    Returned keys are lowercase and suitable for the API response.
    Telegram recipient IDs are never read from or returned by this
    function.
    """
    target_date = str(trading_date).strip()

    if not target_date:
        return None

    with LOCK:
        records = _records(ORB_EVENT_HISTORY_TAB)

        for row in reversed(records):
            row_date = str(
                row.get("Trading Date", "")
            ).strip()

            if row_date != target_date:
                continue

            return {
                "event_id": row.get("Event ID", ""),
                "event_type": row.get("Event Type", ""),
                "trading_date": row.get("Trading Date", ""),
                "event_time": row.get("Event Time", ""),
                "action": row.get("Action", ""),
                "previous_signal": row.get("Previous Signal", ""),
                "underlying": row.get("Underlying", ""),
                "index_instrument": row.get("Index Instrument", ""),
                "nifty_spot": row.get("NIFTY Spot", ""),
                "opening_high": row.get("Opening High", ""),
                "opening_low": row.get("Opening Low", ""),
                "breakout_side": row.get("Breakout Side", ""),
                "atm_strike": row.get("ATM Strike", ""),
                "expiry": row.get("Expiry", ""),
                "option_type": row.get("Option Type", ""),
                "trading_symbol": row.get("Trading Symbol", ""),
                "option_ltp": row.get("Option LTP", ""),
                "message": row.get("Message", ""),
            }

    return None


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
        # Existing BUY signal history remains delivery-based.
        saved = _save_history_once(
            ORB_HISTORY_TAB,
            ORB_HISTORY_HEADERS,
            event_id,
            payload.get("history", payload),
        )

        # ORB Event History was already saved when queued.
        # Calling again is safe because Event ID is unique.
        _save_orb_event_history(event_id, payload)

        return saved

    if event_type in (
        "RETURN_TO_RANGE",
        "ORB_RETURN_TO_RANGE",
        "OPENING_RANGE",
        "ORB_OPENING_RANGE",
        "OPENING_RANGE_NOTIFICATION",
    ):
        # Repair missing history if necessary.
        return _save_orb_event_history(event_id, payload)

    return False


# ---------------------------------------------------------------------
# TELEGRAM BROADCAST
# ---------------------------------------------------------------------

def deliver_pending_events(limit=20):
    """Broadcast pending events to current verified Telegram users.

    Telegram recipient IDs are never persisted in event or history rows.
    An event is marked sent only after all recipients receive it.
    """
    delivered = 0

    with LOCK:
        _ensure_headers(EVENT_TAB, EVENT_HEADERS)

        records = _records(EVENT_TAB)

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

            # WMA history and existing ORB BUY history are saved
            # after successful broadcast. ORB Event History is also
            # checked here to repair any missing record.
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
# ALL ORB EVENTS FOR AUTO PAPER TRADING
# ---------------------------------------------------------------------

def get_orb_signal_events(trading_date):
    """
    Return all CALL BUY / PUT BUY ORB events for a trading date.
    RETURN_TO_RANGE and opening-range notifications are excluded.
    """
    target_date = str(trading_date).strip()

    if not target_date:
        return []

    with LOCK:
        records = _records(ORB_EVENT_HISTORY_TAB)

    events = []

    for row in records:
        if str(row.get("Trading Date", "")).strip() != target_date:
            continue

        event_type = str(row.get("Event Type", "")).strip().upper()
        action = str(row.get("Action", "")).strip().upper()

        if event_type != "ORB_SIGNAL":
            continue

        if action not in ("CALL BUY", "PUT BUY"):
            continue

        event_id = str(row.get("Event ID", "")).strip()

        if not event_id:
            continue

        events.append({
            "event_id": event_id,
            "event_type": event_type,
            "trading_date": target_date,
            "event_time": row.get("Event Time", ""),
            "action": action,
            "atm_strike": row.get("ATM Strike", ""),
            "expiry": row.get("Expiry", ""),
            "option_type": row.get("Option Type", ""),
            "trading_symbol": row.get("Trading Symbol", ""),
            "nifty_spot": row.get("NIFTY Spot", ""),
        })

    return events
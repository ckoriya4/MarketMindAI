
"""Google Sheets storage for MarketMind AI Index ORB and WMA strategies.

Google Sheets is the source of truth.
Telegram chat IDs are never written to strategy sheets.
"""

import json
import logging
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

from . import user_excel_store as store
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
TELEGRAM_QUEUE_TAB = "Strategy Telegram Queue"
ORB_HISTORY_TAB = "ORB Signal History"
WMA_HISTORY_TAB = "WMA Signal History"
WMA_STATE_TAB = "WMA Signal State"
TELEGRAM_DELIVERY_TAB = "Strategy Telegram Delivery"

# Compatibility alias for older modules.
ORB_EVENT_HISTORY_TAB = ORB_HISTORY_TAB

ORB_EVENT_TYPES = {
    "ORB_SIGNAL",
    "RETURN_TO_RANGE",
    "ORB_RETURN_TO_RANGE",
    "OPENING_RANGE",
    "ORB_OPENING_RANGE",
    "OPENING_RANGE_NOTIFICATION",
}
ORB_SIGNAL_ACTIONS = {"CALL BUY", "PUT BUY"}

STATE_HEADERS = [
    "Trading Date", "Symbol", "ATM Spot", "ATM Strike", "Expiry",
    "CE Symbol", "CE Token", "CE Exchange", "PE Symbol", "PE Token",
    "PE Exchange", "Opening Candle Start", "Opening Candle End",
    "CE Opening High", "CE Opening Low", "PE Opening High",
    "PE Opening Low", "CE Last Processed 5m Candle",
    "PE Last Processed 5m Candle", "Last Notified Signal",
    "CE Last LTP", "PE Last LTP", "CE Cycle State", "PE Cycle State",
    "CE Last Breakout Candle", "PE Last Breakout Candle",
    "CE Last Range Return Candle", "PE Last Range Return Candle",
    "CE Last Breakout Side", "PE Last Breakout Side",
    "Index Instrument", "Index Token", "Index Exchange",
    "NIFTY Opening High", "NIFTY Opening Low",
    "Opening Range Candle Time", "Last Index LTP",
    "Last Index Quote Time", "ORB Cycle State", "Last Breakout Side",
    "Last Breakout Time", "Last Breakout LTP", "Last Range Return Time",
    "Last Range Return LTP", "Last Range Return Option LTP",
    "Last Processed Index Quote Time", "Last Processed Index 5m Candle",
    "Last ORB Event ID", "State", "Updated At",
    "Opening Range Notification Sent",
]

TELEGRAM_QUEUE_HEADERS = [
    "Event ID", "Event Type", "Trading Date", "Message", "Payload JSON",
    "Status", "Attempts", "Last Error", "Created At", "Updated At",
]

ORB_HISTORY_HEADERS = [
    "Event ID", "Trading Date", "Signal Time", "Action", "Option Type",
    "ATM Strike", "Expiry", "Trading Symbol", "Opening High", "Opening Low",
    "Breakout Side", "Breakout Candle Time", "Breakout Candle Close",
    "Buy Price", "Option LTP", "NIFTY Spot", "Event Type", "Event Time",
    "Return Candle Time", "Return Candle Close", "Return Option LTP",
    "Option Quote Time", "Previous Signal", "Breakout Event ID",
    "Underlying", "Index Instrument", "Opening Range Candle Time", "Message",
]

WMA_HISTORY_HEADERS = [
    "Event ID", "Trading Date", "Signal Time", "Action", "Instrument",
    "Instrument Token", "Timeframe", "Candle Time", "Candle Close",
    "WMA8", "SMA8", "WMA8 - SMA8", "MACD Line", "MACD Signal",
    "MACD Line - Signal", "Volume",
]

WMA_STATE_HEADERS = [
    "Trading Date", "Last Processed 15m Candle",
    "Last Notified Signal", "Updated At",
]

DELIVERY_HEADERS = [
    "Event ID", "User ID", "Status", "Attempts", "Last Error",
    "Created At", "Updated At",
]

_HEADER_LOCK = threading.RLock()
_DELIVERY_LOCK = threading.RLock()
_SEND_LOCK = threading.Lock()
_SENDING = set()
_SENT = set()


# =====================================================
# COMMON HELPERS
# =====================================================

def _now_ist():
    return datetime.now(IST).isoformat(timespec="seconds")


def _normalise_event_time(value):
    if value is None or value == "":
        return ""

    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(
                str(value).strip().replace("Z", "+00:00")
            )
        except (TypeError, ValueError):
            return str(value).strip()

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    else:
        parsed = parsed.astimezone(IST)

    return parsed.isoformat(timespec="seconds")


def _remove_telegram_ids(value):
    """Remove chat identifiers recursively before persisting strategy data."""
    if isinstance(value, dict):
        result = {}

        for key, item in value.items():
            normalized = (
                str(key).strip().lower()
                .replace("-", "_")
                .replace(" ", "_")
            )

            if (
                "telegram_chat_id" in normalized
                or "telegram_id" in normalized
                or normalized in {"chat_id", "chatid"}
            ):
                continue

            result[key] = _remove_telegram_ids(item)

        return result

    if isinstance(value, list):
        return [_remove_telegram_ids(item) for item in value]

    return value


def _invalidate_records(tab):
    store._invalidate(tab)


def _ensure_headers(tab, headers):
    """Use the shared store header cache; avoid a second row_values request."""
    with _HEADER_LOCK:
        if tab not in SHEETS:
            SHEETS[tab] = list(headers)

        else:
            for header in headers:
                if header not in SHEETS[tab]:
                    SHEETS[tab].append(header)

        # _ws performs header reconciliation through the shared store cache.
        ws = _ws(tab)

        # The shared header list is authoritative for this process.
        actual = store._headers(tab)

        missing = [header for header in headers if header not in actual]
        if missing:
            updated = actual + missing
            ws.update(
                values=[updated],
                range_name="A1",
                value_input_option="RAW",
            )
            store._headers_cache[tab] = updated
            _invalidate_records(tab)

        return ws


def _headers(tab):
    return store._headers(tab)


def initialize():
    """Initialize all strategy tabs and reconcile their headers."""
    with LOCK:
        definitions = (
            (STATE_TAB, STATE_HEADERS),
            (TELEGRAM_QUEUE_TAB, TELEGRAM_QUEUE_HEADERS),
            (ORB_HISTORY_TAB, ORB_HISTORY_HEADERS),
            (WMA_HISTORY_TAB, WMA_HISTORY_HEADERS),
            (WMA_STATE_TAB, WMA_STATE_HEADERS),
            (TELEGRAM_DELIVERY_TAB, DELIVERY_HEADERS),
        )

        for tab, headers in definitions:
            SHEETS[tab] = list(headers)

        for tab, headers in definitions:
            _ensure_headers(tab, headers)

    log.info("Strategy Google Sheets initialized.")


def _row_number(records, key, value):
    target = str(value).strip()

    for number, row in enumerate(records, start=2):
        if str(row.get(key, "")).strip() == target:
            return number

    return None


def _append_row(tab, headers, data):
    ws = _ensure_headers(tab, headers)
    actual_headers = _headers(tab)

    safe_data = _remove_telegram_ids(dict(data or {}))

    ws.append_row(
        [
            "" if safe_data.get(header) is None
            else safe_data.get(header, "")
            for header in actual_headers
        ],
        value_input_option="RAW",
    )

    _invalidate_records(tab)


def _update_row(tab, headers, row_number, values):
    """Update using the shared store cache, without an extra row read."""
    if row_number < 2:
        raise ValueError("Invalid Google Sheets row number.")

    _ensure_headers(tab, headers)

    data = _remove_telegram_ids(dict(values or {}))

    if "Updated At" in _headers(tab):
        data["Updated At"] = _now_ist()

    # The store's update helper uses the shared cached record snapshot.
    # It performs a fresh read only if the requested row is outside it.
    store._update(tab, row_number, data)


def _upsert(tab, headers, key, value, payload):
    with LOCK:
        _ensure_headers(tab, headers)

        records = _records(tab)
        row_number = _row_number(records, key, value)

        data = dict(payload or {})
        data[key] = value

        if "Updated At" in headers:
            data["Updated At"] = _now_ist()

        if row_number is None:
            _append_row(tab, headers, data)
        else:
            _update_row(tab, headers, row_number, data)

    return True


# =====================================================
# ORB AND WMA STATE
# =====================================================

def get_state(trading_date):
    target = str(trading_date).strip()

    with LOCK:
        for row in reversed(_records(STATE_TAB)):
            if str(row.get("Trading Date", "")).strip() == target:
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
    target = str(trading_date).strip()

    with LOCK:
        for row in reversed(_records(WMA_STATE_TAB)):
            if str(row.get("Trading Date", "")).strip() == target:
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


# =====================================================
# HISTORY PAYLOADS
# =====================================================

def _pick(merged, *keys, default=""):
    for key in keys:
        value = merged.get(key)

        if value is not None and value != "":
            return value

    return default


def _merge_event_payload(payload):
    merged = dict(payload or {})
    history = merged.get("history")

    if isinstance(history, dict):
        merged.update(history)

    return merged


def _orb_event_history_payload(event_id, payload):
    merged = _merge_event_payload(payload)

    event_type = str(
        _pick(
            merged,
            "Event Type",
            "event_type",
            default="ORB_SIGNAL",
        )
    ).strip().upper()

    event_time = _pick(
        merged,
        "Event Time",
        "event_time",
        "Signal Time",
        "signal_time",
        "return_time",
        "breakout_time",
        "opening_range_time",
        "signal_at",
    )

    signal_time = _pick(
        merged,
        "Signal Time",
        "signal_time",
        default=event_time,
    )

    return {
        "Event ID": event_id,
        "Trading Date": _pick(merged, "Trading Date", "trading_date"),
        "Signal Time": _normalise_event_time(signal_time),
        "Action": _pick(merged, "Action", "action"),
        "Option Type": _pick(
            merged,
            "Option Type",
            "option_type",
            "instrument_type",
        ),
        "ATM Strike": _pick(
            merged,
            "ATM Strike",
            "atm_strike",
            "strike",
        ),
        "Expiry": _pick(merged, "Expiry", "expiry"),
        "Trading Symbol": _pick(
            merged,
            "Trading Symbol",
            "trading_symbol",
            "option_symbol",
        ),
        "Opening High": _pick(
            merged,
            "Opening High",
            "opening_high",
            "nifty_opening_high",
        ),
        "Opening Low": _pick(
            merged,
            "Opening Low",
            "opening_low",
            "nifty_opening_low",
        ),
        "Breakout Side": _pick(
            merged,
            "Breakout Side",
            "breakout_side",
            "side",
        ),
        "Breakout Candle Time": _normalise_event_time(
            _pick(
                merged,
                "Breakout Candle Time",
                "breakout_candle_time",
                "candle_time",
                "breakout_time",
            )
        ),
        "Breakout Candle Close": _pick(
            merged,
            "Breakout Candle Close",
            "breakout_candle_close",
            "candle_close",
            "breakout_ltp",
        ),
        "Buy Price": _pick(merged, "Buy Price", "buy_price"),
        "Option LTP": _pick(
            merged,
            "Option LTP",
            "option_ltp",
            "buy_price",
        ),
        "NIFTY Spot": _pick(
            merged,
            "NIFTY Spot",
            "nifty_spot",
            "index_ltp",
            "breakout_ltp",
        ),
        "Event Type": event_type,
        "Event Time": _normalise_event_time(event_time),
        "Return Candle Time": _normalise_event_time(
            _pick(
                merged,
                "Return Candle Time",
                "return_candle_time",
                "candle_time",
                "return_time",
            )
        ),
        "Return Candle Close": _pick(
            merged,
            "Return Candle Close",
            "return_candle_close",
            "candle_close",
        ),
        "Return Option LTP": _pick(
            merged,
            "Return Option LTP",
            "return_option_ltp",
            "option_ltp",
        ),
        "Option Quote Time": _normalise_event_time(
            _pick(
                merged,
                "Option Quote Time",
                "option_quote_time",
                "quote_time",
                "ltp_time",
            )
        ),
        "Previous Signal": _pick(
            merged,
            "Previous Signal",
            "previous_signal",
            "last_notified_signal",
        ),
        "Breakout Event ID": _pick(
            merged,
            "Breakout Event ID",
            "breakout_event_id",
            "related_breakout_event_id",
        ),
        "Underlying": _pick(
            merged,
            "Underlying",
            "underlying",
            "symbol",
            default="NIFTY",
        ),
        "Index Instrument": _pick(
            merged,
            "Index Instrument",
            "index_instrument",
            default="NSE:NIFTY 50",
        ),
        "Opening Range Candle Time": _normalise_event_time(
            _pick(
                merged,
                "Opening Range Candle Time",
                "opening_range_candle_time",
                "opening_range_time",
            )
        ),
        "Message": _pick(merged, "Message", "message"),
    }


def _save_history_once(tab, headers, event_id, payload):
    event_id = str(event_id).strip()

    if not event_id:
        raise ValueError("History Event ID cannot be empty.")

    with LOCK:
        _ensure_headers(tab, headers)
        records = _records(tab)

        if any(
            str(row.get("Event ID", "")).strip() == event_id
            for row in records
        ):
            return False

        data = _remove_telegram_ids(dict(payload or {}))
        data["Event ID"] = event_id

        _append_row(tab, headers, data)

    return True


def _save_orb_event_history(event_id, payload):
    return _save_history_once(
        ORB_HISTORY_TAB,
        ORB_HISTORY_HEADERS,
        event_id,
        _orb_event_history_payload(event_id, payload),
    )


def _save_wma_event_history(event_id, payload):
    merged = _merge_event_payload(payload)

    mapping = {
        "Trading Date": ("Trading Date", "trading_date"),
        "Signal Time": ("Signal Time", "signal_time", "event_time"),
        "Action": ("Action", "action"),
        "Instrument": ("Instrument", "instrument", "symbol"),
        "Instrument Token": (
            "Instrument Token",
            "instrument_token",
            "token",
        ),
        "Timeframe": ("Timeframe", "timeframe"),
        "Candle Time": ("Candle Time", "candle_time"),
        "Candle Close": ("Candle Close", "candle_close"),
        "WMA8": ("WMA8", "wma8"),
        "SMA8": ("SMA8", "sma8"),
        "WMA8 - SMA8": ("WMA8 - SMA8", "wma8_sma8_diff"),
        "MACD Line": ("MACD Line", "macd_line"),
        "MACD Signal": ("MACD Signal", "macd_signal"),
        "MACD Line - Signal": (
            "MACD Line - Signal",
            "macd_histogram",
            "macd_diff",
        ),
        "Volume": ("Volume", "volume"),
    }

    history = {"Event ID": event_id}

    for column, aliases in mapping.items():
        history[column] = _pick(merged, *aliases)

    for column in ("Signal Time", "Candle Time"):
        history[column] = _normalise_event_time(history[column])

    return _save_history_once(
        WMA_HISTORY_TAB,
        WMA_HISTORY_HEADERS,
        event_id,
        history,
    )


def _save_orb_signal_history(event_id, payload):
    """Backward-compatible alias."""
    return _save_orb_event_history(event_id, payload)


# =====================================================
# TELEGRAM QUEUE
# =====================================================

def _find_event(event_id, records=None):
    if records is None:
        records = _records(TELEGRAM_QUEUE_TAB)

    target = str(event_id).strip()

    for number, row in enumerate(records, start=2):
        if str(row.get("Event ID", "")).strip() == target:
            return number, row

    return None, None


def _update_event(row_number, values):
    with LOCK:
        _update_row(
            TELEGRAM_QUEUE_TAB,
            TELEGRAM_QUEUE_HEADERS,
            row_number,
            values,
        )


def queue_event(event_id, payload):
    """Save history and queue event once using a stable Event ID."""
    if not isinstance(payload, dict):
        raise ValueError("Event payload must be a dictionary.")

    event_id = str(event_id).strip()

    if not event_id:
        raise ValueError("Event ID cannot be empty.")

    message = str(
        payload.get("message")
        or payload.get("Message")
        or ""
    ).strip()

    if not message:
        raise ValueError("Telegram event message is empty.")

    event_type = str(
        payload.get("event_type")
        or payload.get("Event Type")
        or "ORB_SIGNAL"
    ).strip().upper()

    safe_payload = _remove_telegram_ids(payload)
    safe_payload["event_type"] = event_type

    # History is written independently of Telegram delivery.
    if event_type in ORB_EVENT_TYPES:
        _save_orb_event_history(event_id, safe_payload)

    elif event_type == "WMA_SIGNAL":
        _save_wma_event_history(event_id, safe_payload)

    with LOCK:
        _ensure_headers(
            TELEGRAM_QUEUE_TAB,
            TELEGRAM_QUEUE_HEADERS,
        )

        records = _records(TELEGRAM_QUEUE_TAB)
        existing_number, _ = _find_event(event_id, records)

        if existing_number is None:
            now = _now_ist()

            _append_row(
                TELEGRAM_QUEUE_TAB,
                TELEGRAM_QUEUE_HEADERS,
                {
                    "Event ID": event_id,
                    "Event Type": event_type,
                    "Trading Date": safe_payload.get(
                        "trading_date",
                        safe_payload.get("Trading Date", ""),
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
                },
            )

    return 1


def _save_delivered_history(event_id, payload):
    """Compatibility function; history is saved when queue_event is called."""
    event_type = str(
        payload.get("event_type")
        or payload.get("Event Type")
        or ""
    ).strip().upper()

    if event_type == "WMA_SIGNAL":
        return _save_wma_event_history(event_id, payload)

    if event_type in ORB_EVENT_TYPES:
        return _save_orb_event_history(event_id, payload)

    return False


def get_latest_orb_event(trading_date):
    target_date = str(trading_date).strip()

    if not target_date:
        return None

    with LOCK:
        records = _records(TELEGRAM_QUEUE_TAB)

    for row in reversed(records):
        row_date = str(row.get("Trading Date", "")).strip()
        event_type = str(row.get("Event Type", "")).strip().upper()

        if row_date != target_date or event_type not in ORB_EVENT_TYPES:
            continue

        try:
            payload = json.loads(row.get("Payload JSON") or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except (TypeError, ValueError):
            payload = {}

        merged = _merge_event_payload(payload)

        event_time = _pick(
            merged,
            "Event Time",
            "event_time",
            "return_time",
            "signal_time",
            "breakout_time",
            "opening_range_time",
            "signal_at",
        )

        return {
            "event_id": row.get("Event ID", ""),
            "event_type": event_type,
            "trading_date": row_date,
            "event_time": _normalise_event_time(event_time),
            "action": _pick(merged, "Action", "action"),
            "previous_signal": _pick(
                merged,
                "Previous Signal",
                "previous_signal",
                "last_notified_signal",
            ),
            "underlying": _pick(
                merged,
                "Underlying",
                "underlying",
                "symbol",
                default="NIFTY",
            ),
            "index_instrument": _pick(
                merged,
                "Index Instrument",
                "index_instrument",
                default="NSE:NIFTY 50",
            ),
            "nifty_spot": _pick(
                merged,
                "NIFTY Spot",
                "nifty_spot",
                "index_ltp",
                "breakout_ltp",
            ),
            "opening_high": _pick(
                merged,
                "Opening High",
                "opening_high",
                "nifty_opening_high",
            ),
            "opening_low": _pick(
                merged,
                "Opening Low",
                "opening_low",
                "nifty_opening_low",
            ),
            "breakout_side": _pick(
                merged,
                "Breakout Side",
                "breakout_side",
                "side",
            ),
            "atm_strike": _pick(
                merged,
                "ATM Strike",
                "atm_strike",
                "strike",
            ),
            "expiry": _pick(merged, "Expiry", "expiry"),
            "option_type": _pick(
                merged,
                "Option Type",
                "option_type",
                "instrument_type",
            ),
            "trading_symbol": _pick(
                merged,
                "Trading Symbol",
                "trading_symbol",
                "option_symbol",
            ),
            "option_ltp": _pick(
                merged,
                "Option LTP",
                "option_ltp",
                "buy_price",
            ),
            "message": row.get("Message", ""),
        }

    return None


# =====================================================
# USER AND TELEGRAM DELIVERY
# =====================================================

def _user_id(user):
    """Return application user ID, never Telegram chat ID."""
    if not isinstance(user, dict):
        return ""

    for key in ("user_id", "User ID", "id", "ID"):
        value = user.get(key)

        if value is not None and str(value).strip():
            return str(value).strip()

    return ""


def _chat_id(user):
    if not isinstance(user, dict):
        return ""

    return str(
        user.get("telegram_chat_id")
        or user.get("Telegram Chat ID")
        or ""
    ).strip()


def _delivery_record(event_id, user_id, records=None):
    if records is None:
        records = _records(TELEGRAM_DELIVERY_TAB)

    for number, row in enumerate(records, start=2):
        if (
            str(row.get("Event ID", "")).strip() == event_id
            and str(row.get("User ID", "")).strip() == user_id
        ):
            return number, row

    return None, None


def _set_delivery(
    event_id,
    user_id,
    status,
    attempts,
    error="",
    records=None,
):
    """Update one delivery record using its known row number.

    The in-memory snapshot is updated after every write. No row_values()
    request is made for delivery status changes.
    """
    event_id = str(event_id).strip()
    user_id = str(user_id).strip()

    if not event_id or not user_id:
        raise ValueError("Event ID and application User ID are required.")

    with _DELIVERY_LOCK:
        _ensure_headers(
            TELEGRAM_DELIVERY_TAB,
            DELIVERY_HEADERS,
        )

        if records is None:
            records = _records(TELEGRAM_DELIVERY_TAB)

        row_number, existing = _delivery_record(
            event_id,
            user_id,
            records,
        )

        now = _now_ist()

        data = {
            "Event ID": event_id,
            "User ID": user_id,
            "Status": status,
            "Attempts": attempts,
            "Last Error": str(error or "")[:500],
            "Created At": (
                (existing or {}).get("Created At") or now
            ),
            "Updated At": now,
        }

        if row_number is None:
            # Appending creates the next logical row. Keep the batch snapshot
            # in sync so subsequent users do not reuse a stale row number.
            _append_row(
                TELEGRAM_DELIVERY_TAB,
                DELIVERY_HEADERS,
                data,
            )
            records.append(dict(data))

        else:
            _update_row(
                TELEGRAM_DELIVERY_TAB,
                DELIVERY_HEADERS,
                row_number,
                data,
            )
            existing.update(data)


def _delivery_statuses(event_id, records=None):
    if records is None:
        records = _records(TELEGRAM_DELIVERY_TAB)

    result = {}

    for row in records:
        if str(row.get("Event ID", "")).strip() != event_id:
            continue

        uid = str(row.get("User ID", "")).strip()

        if uid:
            try:
                attempts = int(float(row.get("Attempts") or 0))
            except (TypeError, ValueError):
                attempts = 0

            result[uid] = {
                "status": str(
                    row.get("Status", "")
                ).strip().lower(),
                "attempts": attempts,
            }

    return result


def send_once(event_id, chat_id, message):
    """Send one event to one chat only once in this server process.

    Returns True when the chat has the message (sent now or earlier) and
    False while another thread is still sending it.
    """
    key = (str(event_id), str(chat_id))
    with _SEND_LOCK:
        if key in _SENT:
            return True
        if key in _SENDING:
            return False
        _SENDING.add(key)
    try:
        if send_telegram_message(int(chat_id), message) is False:
            raise RuntimeError("Telegram service returned False.")
        with _SEND_LOCK:
            _SENT.add(key)
        return True
    finally:
        with _SEND_LOCK:
            _SENDING.discard(key)


def sent_event_ids(chat_id):
    """Event IDs the delivery ledger already shows as sent to this chat."""
    user_ids = {
        _user_id(user) for user in get_all_telegram_users() or []
        if _chat_id(user) == str(chat_id)
    }
    with LOCK:
        _ensure_headers(TELEGRAM_DELIVERY_TAB, DELIVERY_HEADERS)
        records = _records(TELEGRAM_DELIVERY_TAB)
    return {
        str(row.get("Event ID", "")).strip()
        for row in records
        if str(row.get("User ID", "")).strip() in user_ids
        and str(row.get("Status", "")).strip().lower() == "sent"
    }


def mark_event_sent(event_id, chat_id):
    for user in get_all_telegram_users() or []:
        if _chat_id(user) == str(chat_id):
            _set_delivery(event_id, _user_id(user), "sent", 1)
            return


def deliver_pending_events(limit=20):
    """Deliver queued events with per-user persistent delivery tracking."""
    delivered_events = 0

    try:
        users = get_all_telegram_users() or []
    except Exception:
        log.exception(
            "Could not read Telegram users from Google Sheets."
        )
        return 0

    recipients = []
    seen_users = set()
    seen_chats = set()

    for user in users:
        uid = _user_id(user)
        chat = _chat_id(user)

        if not uid or not chat or uid in seen_users or chat in seen_chats:
            continue

        seen_users.add(uid)
        seen_chats.add(chat)
        recipients.append((uid, chat))

    try:
        with LOCK:
            _ensure_headers(
                TELEGRAM_QUEUE_TAB,
                TELEGRAM_QUEUE_HEADERS,
            )
            queue_records = _records(TELEGRAM_QUEUE_TAB)

            pending = [
                (number, dict(row))
                for number, row in enumerate(queue_records, start=2)
                if str(row.get("Status", "")).strip().lower()
                in {"pending", "retry"}
            ][:max(1, int(limit))]

            _ensure_headers(
                TELEGRAM_DELIVERY_TAB,
                DELIVERY_HEADERS,
            )

            delivery_records = _records(TELEGRAM_DELIVERY_TAB)

    except Exception:
        log.exception("Could not read Telegram queue or delivery ledger.")
        return 0

    for row_number, row in pending:
        event_id = str(row.get("Event ID") or "").strip()
        message = str(row.get("Message") or "").strip()

        if not event_id or not message:
            try:
                _update_event(
                    row_number,
                    {
                        "Status": "failed",
                        "Last Error": "Missing Event ID or Message",
                    },
                )
            except Exception:
                log.exception("Could not mark invalid queue row.")
            continue

        try:
            payload = json.loads(row.get("Payload JSON") or "{}")

            if not isinstance(payload, dict):
                raise ValueError("Invalid event payload JSON.")

        except (TypeError, ValueError):
            try:
                _update_event(
                    row_number,
                    {
                        "Status": "failed",
                        "Last Error": "Invalid event payload JSON",
                    },
                )
            except Exception:
                log.exception("Could not mark invalid payload row.")
            continue

        if not recipients:
            try:
                _update_event(
                    row_number,
                    {
                        "Status": "retry",
                        "Last Error": (
                            "No verified Telegram recipients with "
                            "application user IDs."
                        ),
                    },
                )
            except Exception:
                log.exception("Could not update empty-recipient queue row.")
            continue

        statuses = _delivery_statuses(
            event_id,
            records=delivery_records,
        )

        failures = []

        for uid, chat in recipients:
            previous = statuses.get(
                uid,
                {"status": "", "attempts": 0},
            )

            if previous["status"] == "sent":
                continue

            attempt_number = previous["attempts"] + 1

            try:
                _set_delivery(
                    event_id,
                    uid,
                    "sending",
                    attempt_number,
                    records=delivery_records,
                )

                if not send_once(event_id, chat, message):
                    raise RuntimeError("Message is already being sent.")

                _set_delivery(
                    event_id,
                    uid,
                    "sent",
                    attempt_number,
                    records=delivery_records,
                )

                statuses[uid] = {
                    "status": "sent",
                    "attempts": attempt_number,
                }

            except Exception as exc:
                error = str(exc)[:450]

                try:
                    _set_delivery(
                        event_id,
                        uid,
                        "retry",
                        attempt_number,
                        error,
                        records=delivery_records,
                    )
                except Exception:
                    log.exception(
                        "Could not save Telegram retry state."
                    )

                statuses[uid] = {
                    "status": "retry",
                    "attempts": attempt_number,
                }

                failures.append(f"user {uid}: {error}")

                log.exception(
                    "Telegram delivery failed. EventID=%s UserID=%s",
                    event_id,
                    uid,
                )

        attempts = int(float(row.get("Attempts") or 0)) + 1

        all_sent = all(
            statuses.get(uid, {}).get("status") == "sent"
            for uid, _ in recipients
        )

        try:
            if all_sent and not failures:
                _update_event(
                    row_number,
                    {
                        "Status": "sent",
                        "Attempts": attempts,
                        "Last Error": "",
                    },
                )

                delivered_events += 1

                log.info(
                    "Telegram event delivered. EventID=%s Recipients=%s",
                    event_id,
                    len(recipients),
                )

            else:
                _update_event(
                    row_number,
                    {
                        "Status": "retry",
                        "Attempts": attempts,
                        "Last Error": (
                            " | ".join(failures[:5])
                            or "Some recipients are not marked sent."
                        ),
                    },
                )

        except Exception:
            log.exception(
                "Could not finalize Telegram queue event %s.",
                event_id,
            )

    return delivered_events


# =====================================================
# ORB HISTORY READ
# =====================================================

def get_orb_events(trading_date):
    """Return all ORB history events for the date in chronological order."""
    target_date = str(trading_date).strip()

    if not target_date:
        return []

    with LOCK:
        records = _records(ORB_HISTORY_TAB)

    events = []

    for row in records:
        if str(row.get("Trading Date", "")).strip() != target_date:
            continue

        event_id = str(row.get("Event ID", "")).strip()

        if not event_id:
            continue

        event_type = str(
            row.get("Event Type") or "ORB_SIGNAL"
        ).strip().upper()

        if event_type not in ORB_EVENT_TYPES:
            continue

        event_time = (
            row.get("Event Time")
            or row.get("Signal Time")
            or row.get("Breakout Candle Time")
            or row.get("Return Candle Time")
            or row.get("Opening Range Candle Time")
            or ""
        )

        events.append({
            "event_id": event_id,
            "event_type": event_type,
            "trading_date": target_date,
            "event_time": _normalise_event_time(event_time),
            "signal_time": _normalise_event_time(
                row.get("Signal Time", "")
            ),
            "action": row.get("Action", ""),
            "option_type": row.get("Option Type", ""),
            "atm_strike": row.get("ATM Strike", ""),
            "expiry": row.get("Expiry", ""),
            "trading_symbol": row.get("Trading Symbol", ""),
            "opening_high": row.get("Opening High", ""),
            "opening_low": row.get("Opening Low", ""),
            "breakout_side": row.get("Breakout Side", ""),
            "breakout_candle_time": _normalise_event_time(
                row.get("Breakout Candle Time", "")
            ),
            "breakout_candle_close": row.get(
                "Breakout Candle Close", ""
            ),
            "return_candle_time": _normalise_event_time(
                row.get("Return Candle Time", "")
            ),
            "return_candle_close": row.get(
                "Return Candle Close", ""
            ),
            "buy_price": row.get("Buy Price", ""),
            "option_ltp": row.get("Option LTP", ""),
            "return_option_ltp": row.get(
                "Return Option LTP", ""
            ),
            "option_quote_time": _normalise_event_time(
                row.get("Option Quote Time", "")
            ),
            "nifty_spot": row.get("NIFTY Spot", ""),
            "previous_signal": row.get("Previous Signal", ""),
            "breakout_event_id": row.get(
                "Breakout Event ID", ""
            ),
            "underlying": row.get("Underlying", "NIFTY"),
            "index_instrument": row.get(
                "Index Instrument",
                "NSE:NIFTY 50",
            ),
            "opening_range_candle_time": _normalise_event_time(
                row.get("Opening Range Candle Time", "")
            ),
            "message": row.get("Message", ""),
        })

    events.sort(
        key=lambda item: (
            item.get("event_time") or "",
            item.get("event_id") or "",
        )
    )

    return events


def get_orb_signal_events(trading_date):
    """Return CALL BUY and PUT BUY ORB events only."""
    return [
        {
            "event_id": event["event_id"],
            "event_type": event["event_type"],
            "trading_date": event["trading_date"],
            "event_time": event["event_time"],
            "action": event["action"],
            "atm_strike": event["atm_strike"],
            "expiry": event["expiry"],
            "option_type": event["option_type"],
            "trading_symbol": event["trading_symbol"],
            "nifty_spot": event["nifty_spot"],
            "opening_high": event["opening_high"],
            "opening_low": event["opening_low"],
            "breakout_side": event["breakout_side"],
            "breakout_candle_time": event["breakout_candle_time"],
            "breakout_candle_close": event["breakout_candle_close"],
            "buy_price": event["buy_price"],
            "option_ltp": event["option_ltp"],
            "option_quote_time": event["option_quote_time"],
        }
        for event in get_orb_events(trading_date)
        if event.get("event_type") == "ORB_SIGNAL"
        and str(event.get("action", "")).strip().upper()
        in ORB_SIGNAL_ACTIONS
    ]


# =====================================================
# WMA HISTORY READ
# =====================================================

def get_wma_events(trading_date):
    """Return today's WMA events chronologically for login replay."""
    target_date = str(trading_date).strip()

    if not target_date:
        return []

    with LOCK:
        records = _records(WMA_HISTORY_TAB)

    events = []

    for row in records:
        if str(row.get("Trading Date", "")).strip() != target_date:
            continue

        event_id = str(row.get("Event ID", "")).strip()

        if not event_id:
            continue

        event_time = (
            row.get("Signal Time")
            or row.get("Candle Time")
            or ""
        )

        events.append({
            "event_id": event_id,
            "event_type": "WMA_SIGNAL",
            "trading_date": target_date,
            "event_time": _normalise_event_time(event_time),
            "signal_time": _normalise_event_time(
                row.get("Signal Time", "")
            ),
            "action": row.get("Action", ""),
            "instrument": row.get("Instrument", ""),
            "instrument_token": row.get("Instrument Token", ""),
            "timeframe": row.get("Timeframe", ""),
            "candle_time": _normalise_event_time(
                row.get("Candle Time", "")
            ),
            "candle_close": row.get("Candle Close", ""),
            "wma8": row.get("WMA8", ""),
            "sma8": row.get("SMA8", ""),
            "wma8_sma8_diff": row.get("WMA8 - SMA8", ""),
            "macd_line": row.get("MACD Line", ""),
            "macd_signal": row.get("MACD Signal", ""),
            "macd_diff": row.get("MACD Line - Signal", ""),
            "volume": row.get("Volume", ""),
        })

    events.sort(
        key=lambda item: (
            item.get("event_time") or "",
            item.get("event_id") or "",
        )
    )

    return events

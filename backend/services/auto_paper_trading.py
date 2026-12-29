
"""MarketMind AI - Separate automatic ORB paper trading.

Storage:
- Auto trades: Auto Paper Trading sheet.
- User settings: Auto Paper Trading Settings sheet.
- Never reads or writes Manual Paper Trading records.

Rules:
- Auto Trading is OFF by default for every user.
- Only users who enable Auto Trading receive new automatic entries.
- CALL BUY -> NIFTY ATM + 50 CE.
- PUT BUY -> NIFTY ATM - 50 PE.
- Exactly one Kite lot per user per ORB event.
- Entry at actual Kite best Ask.
- Exit at actual Kite best Bid:
  - Target: entry + 5 points.
  - Stop Loss: entry - 10 points.
- One entry per user per ORB event.
- One BUY -> one SELL -> CLOSED.
- Turning Auto Trading OFF prevents new entries.
- Existing OPEN trades continue to be monitored for exit.
- Paper trading only. No real Zerodha orders.
"""

import json
import logging
import threading
import time
import uuid

from datetime import date, datetime, timezone, timedelta

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from .kite_client import kite_manager
from . import user_excel_store as store
from . import orb_google_sheets as orb_sheet
from ..auth.router import current_user


logger = logging.getLogger("marketmind.auto_paper_trading")

IST = timezone(timedelta(hours=5, minutes=30), name="IST")

SHEET_NAME = "Auto Paper Trading"
SETTINGS_SHEET_NAME = "Auto Paper Trading Settings"
AUTO_STRATEGY_NAME = "ORB AUTO"

AUTO_TARGET_POINTS = 5.0
AUTO_STOP_LOSS_POINTS = 10.0
AUTO_STRIKE_OFFSET = 50.0
AUTO_SCAN_SECONDS = 6

QUOTE_MAX_AGE_SECONDS = 180
QUOTE_FUTURE_TOLERANCE_SECONDS = 30

HEADERS = [
    "Trade ID",
    "User ID",
    "Phone",
    "Date",
    "Entry Time",
    "Exit Time",
    "Index",
    "Expiry",
    "Trading Symbol",
    "Exchange",
    "Strike",
    "Option Type",
    "Lot Size",
    "Lots",
    "Quantity",
    "Buy Price",
    "Entry Value",
    "Sell Price",
    "Exit Value",
    "Gross P&L",
    "Status",
    "Stop Loss",
    "Target",
    "Exit Reason",
    "Position Side",
    "Remaining Lots",
    "Remaining Quantity",
    "Realized P&L",
    "Exit Records",
    "Auto Strategy",
    "ORB Event ID",
]

SETTINGS_HEADERS = [
    "User ID",
    "Auto Enabled",
    "Updated At",
]

# Register both schemas. Worksheet creation is lazy through store._ws().
store.SHEETS[SHEET_NAME] = HEADERS
store.SHEETS[SETTINGS_SHEET_NAME] = SETTINGS_HEADERS

router = APIRouter(
    prefix="/api/auto-paper-trading",
    tags=["Auto Paper Trading"],
)

_WORKER_LOCK = threading.RLock()
_INSTRUMENT_LOCK = threading.RLock()

_LAST_RUN = 0.0

_INSTRUMENT_CACHE = None
_INSTRUMENT_CACHE_TIME = 0.0
_INSTRUMENT_CACHE_TTL = 900

_USERS_CACHE = []
_USERS_CACHE_TIME = 0.0
_USERS_CACHE_TTL = 30

_EVENTS_CACHE = []
_EVENTS_CACHE_DATE = ""
_EVENTS_CACHE_TIME = 0.0
_EVENTS_CACHE_TTL = 6


class AutoTradingSettingRequest(BaseModel):
    enabled: bool


# =========================================================
# BASIC HELPERS
# =========================================================

def _now():
    return datetime.now(IST)


def _today():
    return _now().strftime("%Y-%m-%d")


def _time_text():
    return _now().strftime("%Y-%m-%d %H:%M:%S")


def _number(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _expiry_date(value):
    if isinstance(value, datetime):
        return value.date()

    if isinstance(value, date):
        return value

    if not value:
        return None

    value = str(value).strip()

    for fmt in (
        "%Y-%m-%d",
        "%d-%b-%Y",
        "%d-%B-%Y",
        "%d-%m-%Y",
        "%d/%m/%Y",
    ):
        try:
            return datetime.strptime(value[:11], fmt).date()
        except ValueError:
            pass

    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


# =========================================================
# GOOGLE SHEETS STORAGE
# =========================================================

def _worksheet():
    worksheet = store._ws(SHEET_NAME)
    headers = store._headers(SHEET_NAME)

    if headers != HEADERS:
        raise RuntimeError(
            "Auto Paper Trading sheet headers do not match schema."
        )

    return worksheet


def _settings_worksheet():
    worksheet = store._ws(SETTINGS_SHEET_NAME)
    headers = store._headers(SETTINGS_SHEET_NAME)

    if headers != SETTINGS_HEADERS:
        raise RuntimeError(
            "Auto Paper Trading Settings sheet headers do not match schema."
        )

    return worksheet


def _read_records(force=False):
    _worksheet()
    return store._records(SHEET_NAME, force=force)


def _read_settings(force=False):
    _settings_worksheet()
    return store._records(SETTINGS_SHEET_NAME, force=force)


def _append_trade(row):
    _worksheet()

    store._append(
        SHEET_NAME,
        {header: row.get(header, "") for header in HEADERS},
    )

    return True


def _update_trade(row_number, updates):
    _worksheet()
    store._update(SHEET_NAME, row_number, updates)
    return True


# =========================================================
# PER-USER AUTO TRADING SETTINGS
# =========================================================

def _get_user_auto_enabled(user_id):
    """Return True only when this user explicitly enabled Auto Trading."""
    user_id = str(user_id)

    with store.LOCK:
        settings = _read_settings()

    for row in settings:
        if str(row.get("User ID") or "") != user_id:
            continue

        value = str(
            row.get("Auto Enabled") or ""
        ).strip().lower()

        return value in ("true", "1", "yes", "on")

    # No setting means OFF.
    return False


def _set_user_auto_enabled(user_id, enabled):
    """Save one user's Auto Trading preference."""
    global _USERS_CACHE_TIME

    user_id = str(user_id)
    enabled = bool(enabled)

    with store.LOCK:
        settings = _read_settings(force=True)

        matching_row = None

        for row_number, row in enumerate(settings, start=2):
            if str(row.get("User ID") or "") == user_id:
                matching_row = row_number
                break

        data = {
            "User ID": user_id,
            "Auto Enabled": "TRUE" if enabled else "FALSE",
            "Updated At": _time_text(),
        }

        if matching_row is not None:
            store._update(
                SETTINGS_SHEET_NAME,
                matching_row,
                data,
            )
        else:
            store._append(
                SETTINGS_SHEET_NAME,
                data,
            )

    # Refresh the user eligibility cache immediately.
    _USERS_CACHE_TIME = 0.0

    logger.info(
        "Auto Trading setting updated: user=%s enabled=%s",
        user_id,
        enabled,
    )

    return enabled


@router.get("/settings")
def get_auto_trading_settings(user=Depends(current_user)):
    enabled = _get_user_auto_enabled(user["id"])

    return {
        "success": True,
        "enabled": enabled,
    }


@router.post("/settings")
def update_auto_trading_settings(
    payload: AutoTradingSettingRequest,
    user=Depends(current_user),
):
    enabled = _set_user_auto_enabled(
        user["id"],
        payload.enabled,
    )

    return {
        "success": True,
        "enabled": enabled,
        "message": (
            "Auto Trading enabled."
            if enabled
            else "Auto Trading disabled. Existing open trades remain monitored."
        ),
    }


# =========================================================
# KITE CONNECTION
# =========================================================

def _kite():
    lock = getattr(kite_manager, "_lock", _INSTRUMENT_LOCK)

    with lock:
        if not kite_manager.is_connected or not kite_manager.kite:
            raise RuntimeError(
                "Kite is not connected. Auto paper trading paused."
            )

        return kite_manager.kite


def _load_nfo_instruments(kite):
    global _INSTRUMENT_CACHE, _INSTRUMENT_CACHE_TIME

    now = time.monotonic()

    with _INSTRUMENT_LOCK:
        if (
            _INSTRUMENT_CACHE is not None
            and now - _INSTRUMENT_CACHE_TIME < _INSTRUMENT_CACHE_TTL
        ):
            return _INSTRUMENT_CACHE

        instruments = kite.instruments("NFO")

        if not isinstance(instruments, list):
            raise RuntimeError("Invalid Kite instrument response.")

        _INSTRUMENT_CACHE = instruments
        _INSTRUMENT_CACHE_TIME = time.monotonic()

        return instruments


# =========================================================
# LIVE QUOTE VALIDATION
# =========================================================

def _quote_timestamp(quote):
    value = quote.get("timestamp") or quote.get("last_trade_time")

    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=IST)

        return value.astimezone(IST)

    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(
                value.strip().replace("Z", "+00:00")
            )

            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=IST)

            return parsed.astimezone(IST)

        except ValueError:
            return None

    return None


def _validate_timestamp(quote):
    stamp = _quote_timestamp(quote)

    if stamp is None:
        raise ValueError("Kite quote timestamp is missing.")

    age = (_now() - stamp).total_seconds()

    if age > QUOTE_MAX_AGE_SECONDS:
        raise ValueError("Kite quote is stale.")

    if age < -QUOTE_FUTURE_TOLERANCE_SECONDS:
        raise ValueError("Kite quote timestamp is in the future.")

    return stamp


def _best_price(quote, action):
    depth = quote.get("depth") or {}

    if action == "BUY":
        levels = depth.get("sell") or []
    else:
        levels = depth.get("buy") or []

    if not levels:
        raise ValueError("Kite market depth is unavailable.")

    level = levels[0]

    price = _number(level.get("price"))
    quantity = int(_number(level.get("quantity")))

    if price <= 0 or quantity <= 0:
        raise ValueError("Invalid Kite best bid/ask.")

    return price, quantity


def _get_live_quote(kite, symbol, action):
    key = f"NFO:{symbol}"

    try:
        response = kite.quote([key]) or {}
        quote = response.get(key)

        if not quote:
            raise ValueError("Kite returned no option quote.")

        stamp = _validate_timestamp(quote)
        price, available = _best_price(quote, action)

        return {
            "price": price,
            "available": available,
            "quote": quote,
            "timestamp": stamp.isoformat(),
        }

    except Exception as exc:
        raise ValueError(str(exc)) from None


def _batch_exit_quotes(kite, positions):
    keys = list(dict.fromkeys(
        f"NFO:{row.get('Trading Symbol')}"
        for row in positions
        if row.get("Trading Symbol")
    ))

    if not keys:
        return {}

    try:
        response = kite.quote(keys) or {}

        if not isinstance(response, dict):
            return {}

    except Exception:
        logger.exception("Auto exit Kite batch quote failed.")
        return {}

    result = {}

    for key in keys:
        quote = response.get(key)

        if not quote:
            continue

        try:
            stamp = _validate_timestamp(quote)
            price, available = _best_price(quote, "SELL")

            result[key] = {
                "price": price,
                "available": available,
                "timestamp": stamp.isoformat(),
            }

        except ValueError:
            continue

    return result


# =========================================================
# MARKET SESSION
# =========================================================

def _market_open(kite):
    now = _now()

    if now.weekday() >= 5:
        return False

    start = now.replace(
        hour=9, minute=15, second=0, microsecond=0
    )
    end = now.replace(
        hour=15, minute=30, second=0, microsecond=0
    )

    if not start <= now <= end:
        return False

    try:
        quote = (
            kite.quote(["NSE:NIFTY 50"]) or {}
        ).get("NSE:NIFTY 50") or {}

        _validate_timestamp(quote)

        return _number(quote.get("last_price")) > 0

    except Exception:
        logger.warning("Auto trading cannot verify live NIFTY quote.")
        return False


# =========================================================
# ACTIVE USERS - ONLY USERS WHO ENABLED AUTO
# =========================================================

def _active_users():
    global _USERS_CACHE, _USERS_CACHE_TIME

    now = time.monotonic()

    if now - _USERS_CACHE_TIME < _USERS_CACHE_TTL:
        return list(_USERS_CACHE)

    try:
        users = store.get_all_active_users()

        valid = [
            user for user in users
            if isinstance(user, dict)
            and user.get("id") is not None
            and user.get("is_active")
            and _get_user_auto_enabled(user["id"])
        ]

        _USERS_CACHE = valid
        _USERS_CACHE_TIME = now

        return list(valid)

    except Exception:
        logger.exception("Unable to load enabled Auto Trading users.")
        return list(_USERS_CACHE)


# =========================================================
# ORB SIGNAL EVENTS
# =========================================================

def _orb_events():
    global _EVENTS_CACHE
    global _EVENTS_CACHE_DATE
    global _EVENTS_CACHE_TIME

    today = _today()
    now = time.monotonic()

    if (
        _EVENTS_CACHE_DATE == today
        and now - _EVENTS_CACHE_TIME < _EVENTS_CACHE_TTL
    ):
        return list(_EVENTS_CACHE)

    try:
        events = orb_sheet.get_orb_signal_events(today) or []

        valid = []

        for event in events:
            action = str(
                event.get("action") or ""
            ).strip().upper()

            event_id = str(
                event.get("event_id") or ""
            ).strip()

            if action not in ("CALL BUY", "PUT BUY"):
                continue

            if not event_id:
                continue

            valid.append(event)

        _EVENTS_CACHE = valid
        _EVENTS_CACHE_DATE = today
        _EVENTS_CACHE_TIME = now

        return list(valid)

    except Exception:
        logger.exception("Unable to read ORB signal events.")
        return list(_EVENTS_CACHE)


# =========================================================
# SELECT EXACT NIFTY OPTION CONTRACT
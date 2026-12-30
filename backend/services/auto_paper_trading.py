"""MarketMind AI - Automatic ORB Paper Trading.

Paper trading only. No real orders.
One trade per user per ORB event.
"""

import logging
import threading
import time

from datetime import date, datetime, timezone, timedelta

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from .kite_client import kite_manager
from . import user_excel_store as store
from . import orb_google_sheets as orb_sheet
from ..auth.router import current_user


logger = logging.getLogger("marketmind.auto_paper_trading")

IST = timezone(timedelta(hours=5, minutes=30))

SHEET_NAME = "Auto Paper Trading"

AUTO_TARGET_POINTS = 5.0
AUTO_STOP_LOSS_POINTS = 10.0
AUTO_STRIKE_OFFSET = 50

AUTO_SCAN_SECONDS = 6
QUOTE_MAX_AGE_SECONDS = 180
QUOTE_FUTURE_TOLERANCE_SECONDS = 30

router = APIRouter(
    prefix="/api/auto-paper-trading",
    tags=["Auto Paper Trading"],
)

_WORKER_LOCK = threading.Lock()
_INSTRUMENT_LOCK = threading.Lock()

_LAST_RUN = 0.0
_INSTRUMENT_CACHE = []
_INSTRUMENT_CACHE_TIME = 0.0

HEADERS = [
    "Record Type",
    "User ID",
    "Enabled",
    "Event ID",
    "Trading Date",
    "Signal Time",
    "Action",
    "Trading Symbol",
    "Option Type",
    "Strike",
    "Expiry",
    "Lot Size",
    "Buy Price",
    "Buy Time",
    "Sell Price",
    "Sell Time",
    "Quantity",
    "P&L",
    "Status",
    "Updated At",
]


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


def _text(value):
    return str(value if value is not None else "").strip()


def _bool(value):
    return _text(value).lower() in (
        "true", "1", "yes", "on"
    )


def _expiry_date(value):
    if isinstance(value, datetime):
        return value.date()

    if isinstance(value, date):
        return value

    value = _text(value)

    for fmt in (
        "%Y-%m-%d",
        "%d-%b-%Y",
        "%d-%B-%Y",
        "%d-%m-%Y",
        "%d/%m/%Y",
    ):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue

    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


# =========================================================
# GOOGLE SHEET STORAGE
# =========================================================

def _read_records(force=False):
    return store._records(SHEET_NAME, force=force)


def _append_trade(row):
    data = {
        header: row.get(header, "")
        for header in HEADERS
    }

    store._append(SHEET_NAME, data)


def _update_trade(row_number, updates):
    store._update(
        SHEET_NAME,
        row_number,
        updates,
    )


# =========================================================
# PER-USER SETTINGS
# =========================================================

def _get_user_auto_enabled(user_id):
    return store.get_auto_paper_trading_enabled(
        user_id
    )


def _set_user_auto_enabled(user_id, enabled):
    return store.set_auto_paper_trading_enabled(
        user_id,
        enabled,
    )


@router.get("/settings")
def get_auto_trading_settings(
    user=Depends(current_user),
):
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
    _set_user_auto_enabled(
        user["id"],
        payload.enabled,
    )

    return {
        "success": True,
        "enabled": payload.enabled,
        "message": (
            "Auto Trading enabled."
            if payload.enabled
            else "Auto Trading disabled."
        ),
    }


# =========================================================
# KITE CONNECTION
# =========================================================

def _kite():
    lock = getattr(
        kite_manager,
        "_lock",
        _INSTRUMENT_LOCK,
    )

    with lock:
        if (
            not kite_manager.is_connected
            or not kite_manager.kite
        ):
            raise RuntimeError(
                "Kite is not connected."
            )

        return kite_manager.kite


def _load_nfo_instruments(kite):
    global _INSTRUMENT_CACHE
    global _INSTRUMENT_CACHE_TIME

    now = time.monotonic()

    with _INSTRUMENT_LOCK:
        if (
            _INSTRUMENT_CACHE
            and now - _INSTRUMENT_CACHE_TIME < 900
        ):
            return _INSTRUMENT_CACHE

        instruments = kite.instruments("NFO")

        if not isinstance(instruments, list):
            raise RuntimeError(
                "Invalid instrument response."
            )

        _INSTRUMENT_CACHE = instruments
        _INSTRUMENT_CACHE_TIME = now

        return instruments


# =========================================================
# QUOTE VALIDATION
# =========================================================

def _quote_timestamp(quote):
    value = (
        quote.get("timestamp")
        or quote.get("last_trade_time")
    )

    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=IST)

        return value.astimezone(IST)

    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(
                value.replace("Z", "+00:00")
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
        raise ValueError("Quote timestamp missing.")

    age = (_now() - stamp).total_seconds()

    if age > QUOTE_MAX_AGE_SECONDS:
        raise ValueError("Stale quote.")

    if age < -QUOTE_FUTURE_TOLERANCE_SECONDS:
        raise ValueError("Future quote timestamp.")

    return stamp


def _best_price(quote, action):
    depth = quote.get("depth") or {}

    side = "sell" if action == "BUY" else "buy"

    levels = depth.get(side) or []

    if not levels:
        raise ValueError("Market depth unavailable.")

    price = _number(levels[0].get("price"))
    quantity = int(
        _number(levels[0].get("quantity"))
    )

    if price <= 0 or quantity <= 0:
        raise ValueError("Invalid bid/ask.")

    return price, quantity


def _get_live_quote(kite, symbol, action):
    key = f"NFO:{symbol}"

    response = kite.quote([key]) or {}
    quote = response.get(key)

    if not quote:
        raise ValueError("Option quote unavailable.")

    stamp = _validate_timestamp(quote)
    price, available = _best_price(quote, action)

    return {
        "price": price,
        "available": available,
        "timestamp": stamp.isoformat(),
    }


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
        key = "NSE:NIFTY 50"
        quote = (kite.quote([key]) or {}).get(key) or {}

        _validate_timestamp(quote)

        return _number(quote.get("last_price")) > 0

    except Exception:
        return False


# =========================================================
# ORB SIGNALS
# =========================================================

def _orb_events():
    events = orb_sheet.get_orb_signal_events(
        _today()
    ) or []

    valid = []

    for event in events:
        action = _text(
            event.get("action")
        ).upper()

        event_id = _text(
            event.get("event_id")
        )

        if action not in ("CALL BUY", "PUT BUY"):
            continue

        if not event_id:
            continue

        valid.append(event)

    return valid


# =========================================================
# SELECT EXACT NIFTY OPTION CONTRACT
# =========================================================

def _select_contract(kite, event):
    action = _text(
        event.get("action")
    ).upper()

    atm = _number(event.get("atm_strike"))

    if atm <= 0:
        raise ValueError("Invalid ATM strike.")

    if action == "CALL BUY":
        option_type = "CE"
        strike = atm + AUTO_STRIKE_OFFSET

    elif action == "PUT BUY":
        option_type = "PE"
        strike = atm - AUTO_STRIKE_OFFSET

    else:
        raise ValueError("Invalid ORB action.")

    expiry = _expiry_date(event.get("expiry"))

    if expiry is None:
        raise ValueError("Invalid signal expiry.")

    if expiry < _now().date():
        raise ValueError("Expired contract.")

    matches = []

    for instrument in _load_nfo_instruments(kite):
        if instrument.get("name") != "NIFTY":
            continue

        if instrument.get("instrument_type") != option_type:
            continue

        if _expiry_date(instrument.get("expiry")) != expiry:
            continue

        if _number(instrument.get("strike")) != strike:
            continue

        matches.append(instrument)

    if len(matches) != 1:
        raise ValueError(
            "Exact NIFTY option contract not found."
        )

    instrument = matches[0]

    lot_size = int(
        _number(instrument.get("lot_size"))
    )

    symbol = _text(
        instrument.get("tradingsymbol")
    )

    if lot_size <= 0 or not symbol:
        raise ValueError("Invalid contract details.")

    return {
        "symbol": symbol,
        "option_type": option_type,
        "strike": strike,
        "expiry": expiry.isoformat(),
        "lot_size": lot_size,
    }


# =========================================================
# OPEN TRADE MONITORING
# =========================================================

def _monitor_open_trades(kite, rows):
    for row_number, row in enumerate(rows, start=2):
        if _text(
            row.get("Record Type")
        ).upper() != "TRADE":
            continue

        if _text(row.get("Status")).upper() != "OPEN":
            continue

        symbol = _text(row.get("Trading Symbol"))
        buy_price = _number(row.get("Buy Price"))
        quantity = int(_number(row.get("Quantity")))

        if not symbol or buy_price <= 0 or quantity <= 0:
            continue

        try:
            quote = _get_live_quote(
                kite, symbol, "SELL"
            )

            sell_price = quote["price"]

            if quote["available"] < quantity:
                continue

            target = buy_price + AUTO_TARGET_POINTS
            stop_loss = buy_price - AUTO_STOP_LOSS_POINTS

            reason = None

            if sell_price >= target:
                reason = "TARGET"

            elif sell_price <= stop_loss:
                reason = "STOP LOSS"

            if reason is None:
                continue

            pnl = round(
                (sell_price - buy_price) * quantity,
                2,
            )

            _update_trade(
                row_number,
                {
                    "Sell Price": sell_price,
                    "Sell Time": _time_text(),
                    "P&L": pnl,
                    "Status": "CLOSED",
                    "Updated At": _time_text(),
                },
            )

            logger.info(
                "Auto trade closed: %s reason=%s pnl=%s",
                symbol,
                reason,
                pnl,
            )

        except Exception:
            logger.exception(
                "Unable to monitor trade %s",
                symbol,
            )


# =========================================================
# AUTOMATIC ENTRY
# =========================================================

def _open_new_trades(kite, rows):
    events = _orb_events()

    if not events:
        return

    users = store.get_all_active_users()

    existing = set()

    for row in rows:
        if _text(
            row.get("Record Type")
        ).upper() != "TRADE":
            continue

        existing.add((
            _text(row.get("User ID")),
            _text(row.get("Event ID")),
        ))

    for user in users:
        if not isinstance(user, dict):
            continue

        if not user.get("is_active"):
            continue

        user_id = user.get("id")

        if user_id is None:
            continue

        if not _get_user_auto_enabled(user_id):
            continue

        for event in events:
            event_id = _text(event.get("event_id"))
            key = (_text(user_id), event_id)

            if key in existing:
                continue

            try:
                contract = _select_contract(kite, event)

                quote = _get_live_quote(
                    kite,
                    contract["symbol"],
                    "BUY",
                )

                quantity = contract["lot_size"]

                if quote["available"] < quantity:
                    continue

                # Recheck setting before creating entry.
                if not _get_user_auto_enabled(user_id):
                    break

                trade = {
                    "Record Type": "TRADE",
                    "User ID": user_id,
                    "Event ID": event_id,
                    "Trading Date": _today(),
                    "Signal Time": event.get(
                        "event_time", ""
                    ),
                    "Action": event.get("action", ""),
                    "Trading Symbol": contract["symbol"],
                    "Option Type": contract["option_type"],
                    "Strike": contract["strike"],
                    "Expiry": contract["expiry"],
                    "Lot Size": contract["lot_size"],
                    "Buy Price": quote["price"],
                    "Buy Time": _time_text(),
                    "Quantity": quantity,
                    "P&L": 0,
                    "Status": "OPEN",
                    "Updated At": _time_text(),
                }

                _append_trade(trade)
                existing.add(key)

                logger.info(
                    "Auto trade opened: user=%s symbol=%s",
                    user_id,
                    contract["symbol"],
                )

            except Exception:
                logger.exception(
                    "Auto entry failed: user=%s event=%s",
                    user_id,
                    event_id,
                )


# =========================================================
# BACKGROUND WORKER
# =========================================================

def process_auto_paper_trading():
    global _LAST_RUN

    now = time.monotonic()

    if now - _LAST_RUN < AUTO_SCAN_SECONDS:
        return

    if not _WORKER_LOCK.acquire(blocking=False):
        return

    try:
        _LAST_RUN = now

        kite = _kite()

        if not _market_open(kite):
            return

        rows = _read_records(force=True)

        # Monitor existing positions even if auto is OFF.
        _monitor_open_trades(kite, rows)

        # Create entries only for enabled users.
        _open_new_trades(kite, rows)

    except Exception:
        logger.exception(
            "Auto paper trading worker failed."
        )

    finally:
        _WORKER_LOCK.release()


# =========================================================
# STATUS API
# =========================================================

@router.get("/status")
def get_auto_trading_status(
    user=Depends(current_user),
):
    user_id = _text(user["id"])
    today = _today()

    rows = _read_records(force=True)

    trades = []

    for row in rows:
        if _text(
            row.get("Record Type")
        ).upper() != "TRADE":
            continue

        if _text(row.get("User ID")) != user_id:
            continue

        trades.append(dict(row))

    closed_pnl = 0.0
    open_pnl = 0.0

    for trade in trades:
        if _text(trade.get("Trading Date")) != today:
            continue

        if _text(
            trade.get("Status")
        ).upper() == "CLOSED":
            closed_pnl += _number(
                trade.get("P&L")
            )

    return {
        "success": True,
        "auto_enabled": _get_user_auto_enabled(
            user["id"]
        ),
        "trades": trades,
        "today_closed_pnl": round(closed_pnl, 2),
        "today_open_pnl": round(open_pnl, 2),
        "today_total_pnl": round(
            closed_pnl + open_pnl, 2
        ),
    }
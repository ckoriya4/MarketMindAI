
"""MarketMind AI - Automatic ORB Paper Trading.

Paper trading only. No real orders.

Live rules:
- One trade per user per ORB event.
- Exactly one Kite lot per automatic entry.
- User-specific Auto Trading setting.
- Live target: +5 points.
- Live stop loss: -10 points.

Historical login backfill:
- Only runs for the logging-in user when Auto Trading is enabled.
- Uses actual Kite historical option 5-minute candles.
- Entry: Open of the first completed option candle after the
  underlying breakout candle.
- Exit: Close of the option candle matching the underlying
  Return-to-Range candle.
- Historical trades are labelled SIMULATED HISTORICAL FILL.
- Never substitutes current LTP/bid/ask for historical prices.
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

HISTORICAL_FILL_LABEL = "SIMULATED HISTORICAL FILL"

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
    "Fill Type",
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


def _parse_datetime(value):
    """Parse a Kite/Sheets timestamp and return an IST datetime."""

    if isinstance(value, datetime):
        parsed = value

    elif isinstance(value, date):
        parsed = datetime.combine(
            value,
            datetime.min.time(),
        )

    else:
        raw = _text(value)

        if not raw:
            return None

        parsed = None

        candidates = (
            raw,
            raw.replace("Z", "+00:00"),
        )

        for candidate in candidates:
            try:
                parsed = datetime.fromisoformat(candidate)
                break
            except ValueError:
                continue

        if parsed is None:
            for fmt in (
                "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%d %H:%M",
                "%d-%m-%Y %H:%M:%S",
                "%d-%m-%Y %H:%M",
                "%d/%m/%Y %H:%M:%S",
                "%d/%m/%Y %H:%M",
            ):
                try:
                    parsed = datetime.strptime(raw, fmt)
                    break
                except ValueError:
                    continue

        if parsed is None:
            return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)

    return parsed.astimezone(IST)


def _event_value(event, *names):
    """Read an event field from either API-style or Sheet-style keys."""

    if not isinstance(event, dict):
        return ""

    for name in names:
        value = event.get(name)

        if value not in (None, ""):
            return value

    # Support case-insensitive keys and spaces/underscores.
    normalised = {
        _text(key).lower().replace(" ", "_"): value
        for key, value in event.items()
    }

    for name in names:
        key = _text(name).lower().replace(" ", "_")

        value = normalised.get(key)

        if value not in (None, ""):
            return value

    return ""


def _event_id(event):
    return _text(
        _event_value(
            event,
            "event_id",
            "Event ID",
        )
    )


def _event_action(event):
    return _text(
        _event_value(
            event,
            "action",
            "Action",
        )
    ).upper()


def _event_time(event):
    return _parse_datetime(
        _event_value(
            event,
            "event_time",
            "Event Time",
            "signal_time",
            "Signal Time",
        )
    )


def _event_breakout_time(event):
    return _parse_datetime(
        _event_value(
            event,
            "breakout_candle_time",
            "Breakout Candle Time",
            "event_time",
            "Event Time",
            "signal_time",
            "Signal Time",
        )
    )


def _event_return_time(event):
    return _parse_datetime(
        _event_value(
            event,
            "return_candle_time",
            "Return Candle Time",
            "event_time",
            "Event Time",
            "signal_time",
            "Signal Time",
        )
    )


def _event_breakout_link(event):
    return _text(
        _event_value(
            event,
            "breakout_event_id",
            "Breakout Event ID",
        )
    )


def _is_return_event(event):
    action = _event_action(event)

    event_type = _text(
        _event_value(
            event,
            "event_type",
            "Event Type",
        )
    ).upper()

    return (
        "RETURN" in action
        or "RETURN" in event_type
    )


# =========================================================
# GOOGLE SHEET STORAGE
# =========================================================

def _read_records(force=False):
    return store._records(
        SHEET_NAME,
        force=force,
    )


def _append_trade(row):
    data = {
        header: row.get(header, "")
        for header in HEADERS
    }

    store._append(
        SHEET_NAME,
        data,
    )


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
    enabled = _get_user_auto_enabled(
        user["id"]
    )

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
        raise ValueError(
            "Quote timestamp missing."
        )

    age = (
        _now() - stamp
    ).total_seconds()

    if age > QUOTE_MAX_AGE_SECONDS:
        raise ValueError("Stale quote.")

    if age < -QUOTE_FUTURE_TOLERANCE_SECONDS:
        raise ValueError(
            "Future quote timestamp."
        )

    return stamp


def _best_price(quote, action):
    depth = quote.get("depth") or {}

    side = (
        "sell"
        if action == "BUY"
        else "buy"
    )

    levels = depth.get(side) or []

    if not levels:
        raise ValueError(
            "Market depth unavailable."
        )

    price = _number(
        levels[0].get("price")
    )

    quantity = int(
        _number(levels[0].get("quantity"))
    )

    if price <= 0 or quantity <= 0:
        raise ValueError(
            "Invalid bid/ask."
        )

    return price, quantity


def _get_live_quote(kite, symbol, action):
    key = f"NFO:{symbol}"

    response = kite.quote([key]) or {}
    quote = response.get(key)

    if not quote:
        raise ValueError(
            "Option quote unavailable."
        )

    stamp = _validate_timestamp(quote)

    price, available = _best_price(
        quote,
        action,
    )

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
        hour=9,
        minute=15,
        second=0,
        microsecond=0,
    )

    end = now.replace(
        hour=15,
        minute=30,
        second=0,
        microsecond=0,
    )

    if not start <= now <= end:
        return False

    try:
        key = "NSE:NIFTY 50"

        quote = (
            kite.quote([key]) or {}
        ).get(key) or {}

        _validate_timestamp(quote)

        return (
            _number(
                quote.get("last_price")
            ) > 0
        )

    except Exception:
        return False


# =========================================================
# ORB SIGNALS
# =========================================================

def _orb_events():
    events = (
        orb_sheet.get_orb_signal_events(
            _today()
        ) or []
    )

    valid = []

    for event in events:
        action = _event_action(event)
        event_id = _event_id(event)

        if action not in (
            "CALL BUY",
            "PUT BUY",
        ):
            continue

        if not event_id:
            continue

        valid.append(event)

    return valid


def _all_orb_events(trading_date):
    """Read all ORB history, including Return-to-Range events."""

    getter = getattr(
        orb_sheet,
        "get_orb_events",
        None,
    )

    if not callable(getter):
        raise RuntimeError(
            "ORB history reader get_orb_events() is unavailable."
        )

    events = getter(trading_date) or []

    return [
        event
        for event in events
        if isinstance(event, dict)
    ]


# =========================================================
# SELECT EXACT NIFTY OPTION CONTRACT
# =========================================================

def _select_contract(kite, event):
    action = _event_action(event)

    atm = _number(
        _event_value(
            event,
            "atm_strike",
            "ATM Strike",
        )
    )

    if atm <= 0:
        raise ValueError(
            "Invalid ATM strike."
        )

    if action == "CALL BUY":
        option_type = "CE"
        strike = atm + AUTO_STRIKE_OFFSET

    elif action == "PUT BUY":
        option_type = "PE"
        strike = atm - AUTO_STRIKE_OFFSET

    else:
        raise ValueError(
            "Invalid ORB action."
        )

    expiry = _expiry_date(
        _event_value(
            event,
            "expiry",
            "Expiry",
        )
    )

    if expiry is None:
        raise ValueError(
            "Invalid signal expiry."
        )

    if expiry < _now().date():
        raise ValueError(
            "Expired contract."
        )

    matches = []

    for instrument in _load_nfo_instruments(kite):
        if instrument.get("name") != "NIFTY":
            continue

        if (
            instrument.get("instrument_type")
            != option_type
        ):
            continue

        if (
            _expiry_date(
                instrument.get("expiry")
            )
            != expiry
        ):
            continue

        if (
            _number(
                instrument.get("strike")
            )
            != strike
        ):
            continue

        matches.append(instrument)

    if len(matches) != 1:
        raise ValueError(
            "Exact NIFTY option contract not found."
        )

    instrument = matches[0]

    lot_size = int(
        _number(
            instrument.get("lot_size")
        )
    )

    symbol = _text(
        instrument.get("tradingsymbol")
    )

    instrument_token = int(
        _number(
            instrument.get("instrument_token")
        )
    )

    if (
        lot_size <= 0
        or not symbol
        or instrument_token <= 0
    ):
        raise ValueError(
            "Invalid contract details."
        )

    return {
        "symbol": symbol,
        "option_type": option_type,
        "strike": strike,
        "expiry": expiry.isoformat(),
        "lot_size": lot_size,
        "instrument_token": instrument_token,
    }


# =========================================================
# HISTORICAL OPTION CANDLES
# =========================================================

def _historical_option_candles(
    kite,
    contract,
    start_time,
    end_time,
):
    """
    Fetch actual Kite historical option 5-minute candles.

    No quote/LTP fallback is allowed here.
    """

    if not start_time or not end_time:
        return []

    if end_time <= start_time:
        return []

    token = contract.get(
        "instrument_token"
    )

    if not token:
        return []

    candles = kite.historical_data(
        token,
        start_time,
        end_time,
        "5minute",
        continuous=False,
        oi=False,
    )

    if not isinstance(candles, list):
        return []

    result = []

    for candle in candles:
        if not isinstance(candle, dict):
            continue

        stamp = _parse_datetime(
            candle.get("date")
        )

        if stamp is None:
            continue

        open_price = _number(
            candle.get("open")
        )

        close_price = _number(
            candle.get("close")
        )

        if open_price <= 0 or close_price <= 0:
            continue

        result.append({
            "time": stamp,
            "open": open_price,
            "close": close_price,
        })

    result.sort(
        key=lambda item: item["time"]
    )

    return result


def _find_entry_candle(
    candles,
    breakout_candle_time,
    login_time,
):
    """
    Entry uses the Open of the first completed option candle
    after the underlying breakout candle.
    """

    if breakout_candle_time is None:
        return None

    minimum_time = (
        breakout_candle_time
        + timedelta(minutes=5)
    )

    for candle in candles:
        candle_time = candle["time"]

        # A candle is completed only after its 5-minute period.
        candle_completed_at = (
            candle_time
            + timedelta(minutes=5)
        )

        if candle_time < minimum_time:
            continue

        if candle_completed_at > login_time:
            continue

        if candle["open"] <= 0:
            continue

        return candle

    return None


def _find_return_candle(
    candles,
    return_candle_time,
    login_time,
):
    """
    Match the option candle to the underlying return candle time.
    """

    if return_candle_time is None:
        return None

    target = return_candle_time.replace(
        second=0,
        microsecond=0,
    )

    for candle in candles:
        candle_time = candle["time"].replace(
            second=0,
            microsecond=0,
        )

        completed_at = (
            candle["time"]
            + timedelta(minutes=5)
        )

        if candle_time == target:
            if completed_at > login_time:
                return None

            if candle["close"] > 0:
                return candle

    return None


# =========================================================
# HISTORICAL EVENT PAIRING
# =========================================================

def _pair_return_event(
    breakout_event,
    all_events,
):
    """
    Find the return event linked to this breakout.

    Prefer Breakout Event ID. If older history rows do not have
    that field, use the first return event after this breakout
    and before the next breakout.
    """

    breakout_id = _event_id(
        breakout_event
    )

    breakout_time = _event_breakout_time(
        breakout_event
    )

    if breakout_time is None:
        return None

    linked = []

    for event in all_events:
        if not _is_return_event(event):
            continue

        if (
            _event_breakout_link(event)
            == breakout_id
        ):
            linked.append(event)

    if linked:
        linked.sort(
            key=lambda item: (
                _event_return_time(item)
                or datetime.max.replace(tzinfo=IST)
            )
        )

        return linked[0]

    later_breakouts = []

    for event in all_events:
        if _event_action(event) not in (
            "CALL BUY",
            "PUT BUY",
        ):
            continue

        event_time = _event_breakout_time(
            event
        )

        if (
            event_time
            and event_time > breakout_time
        ):
            later_breakouts.append(
                event_time
            )

    next_breakout_time = (
        min(later_breakouts)
        if later_breakouts
        else None
    )

    candidates = []

    for event in all_events:
        if not _is_return_event(event):
            continue

        return_time = _event_return_time(
            event
        )

        if not return_time:
            continue

        if return_time <= breakout_time:
            continue

        if (
            next_breakout_time
            and return_time >= next_breakout_time
        ):
            continue

        candidates.append(event)

    if not candidates:
        return None

    candidates.sort(
        key=lambda item: (
            _event_return_time(item)
            or datetime.max.replace(tzinfo=IST)
        )
    )

    return candidates[0]


# =========================================================
# HISTORICAL AUTO TRADING BACKFILL
# =========================================================

def backfill_auto_paper_trading_for_user(
    user_id,
    login_time=None,
):
    """
    Backfill today's historical ORB trades for one user only.

    Call this from successful login after ORB history backfill
    has completed and before Telegram event replay.

    No other user's records are created.
    """

    user_id = _text(user_id)

    if not user_id:
        return {
            "success": False,
            "created": 0,
            "message": "User ID missing.",
        }

    login_time = (
        _parse_datetime(login_time)
        if login_time
        else _now()
    )

    if login_time is None:
        login_time = _now()

    # Never create historical trades for a disabled user.
    if not _get_user_auto_enabled(user_id):
        return {
            "success": True,
            "created": 0,
            "message": "Auto Trading is disabled for this user.",
        }

    # Prevent the live worker and login backfill from creating
    # duplicate trades at the same time.
    with _WORKER_LOCK:
        if not _get_user_auto_enabled(user_id):
            return {
                "success": True,
                "created": 0,
                "message": "Auto Trading was disabled.",
            }

        trading_date = login_time.strftime(
            "%Y-%m-%d"
        )

        if login_time.weekday() >= 5:
            return {
                "success": True,
                "created": 0,
                "message": "No weekday trading session.",
            }

        market_start = login_time.replace(
            hour=9,
            minute=15,
            second=0,
            microsecond=0,
        )

        market_end = login_time.replace(
            hour=15,
            minute=30,
            second=0,
            microsecond=0,
        )

        effective_end = min(
            login_time,
            market_end,
        )

        if effective_end <= market_start:
            return {
                "success": True,
                "created": 0,
                "message": "No completed market candles yet.",
            }

        try:
            kite = _kite()

            all_events = _all_orb_events(
                trading_date
            )

            breakout_events = [
                event
                for event in all_events
                if (
                    _event_action(event)
                    in ("CALL BUY", "PUT BUY")
                    and _event_id(event)
                )
            ]

            breakout_events.sort(
                key=lambda event: (
                    _event_breakout_time(event)
                    or datetime.max.replace(
                        tzinfo=IST
                    )
                )
            )

            rows = _read_records(
                force=True
            )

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

            created = 0
            skipped = 0

            for event in breakout_events:
                event_id = _event_id(event)

                key = (
                    user_id,
                    event_id,
                )

                if key in existing:
                    continue

                breakout_time = (
                    _event_breakout_time(event)
                )

                if (
                    breakout_time is None
                    or breakout_time < market_start
                    or breakout_time > effective_end
                ):
                    skipped += 1
                    continue

                return_event = _pair_return_event(
                    event,
                    all_events,
                )

                return_time = (
                    _event_return_time(
                        return_event
                    )
                    if return_event
                    else None
                )

                # Do not process a return beyond login time.
                if (
                    return_time
                    and return_time > effective_end
                ):
                    return_event = None
                    return_time = None

                try:
                    contract = _select_contract(
                        kite,
                        event,
                    )

                    # Fetch only actual historical option candles.
                    # No live quote or LTP is used in this function.
                    history_end = (
                        return_time
                        if return_time
                        else effective_end
                    )

                    candles = _historical_option_candles(
                        kite,
                        contract,
                        breakout_time,
                        history_end,
                    )

                    entry_candle = _find_entry_candle(
                        candles,
                        breakout_time,
                        effective_end,
                    )

                    if entry_candle is None:
                        logger.warning(
                            "Historical auto trade skipped: "
                            "no completed option entry candle "
                            "user=%s event=%s symbol=%s",
                            user_id,
                            event_id,
                            contract["symbol"],
                        )
                        skipped += 1
                        continue

                    exit_candle = None

                    if return_event and return_time:
                        exit_candle = _find_return_candle(
                            candles,
                            return_time,
                            effective_end,
                        )

                        # A return exists, but the matching option
                        # candle is missing. Do not invent an exit.
                        if exit_candle is None:
                            logger.warning(
                                "Historical auto trade skipped: "
                                "return option candle unavailable "
                                "user=%s event=%s symbol=%s",
                                user_id,
                                event_id,
                                contract["symbol"],
                            )
                            skipped += 1
                            continue

                    quantity = int(
                        contract["lot_size"]
                    )

                    if quantity <= 0:
                        skipped += 1
                        continue

                    buy_price = round(
                        entry_candle["open"],
                        2,
                    )

                    buy_time = entry_candle[
                        "time"
                    ].strftime(
                        "%Y-%m-%d %H:%M:%S"
                    )

                    trade = {
                        "Record Type": "TRADE",
                        "User ID": user_id,
                        "Enabled": True,
                        "Event ID": event_id,
                        "Trading Date": trading_date,
                        "Signal Time": (
                            breakout_time.strftime(
                                "%Y-%m-%d %H:%M:%S"
                            )
                        ),
                        "Action": _event_action(event),
                        "Trading Symbol": contract["symbol"],
                        "Option Type": contract["option_type"],
                        "Strike": contract["strike"],
                        "Expiry": contract["expiry"],
                        "Lot Size": quantity,
                        "Buy Price": buy_price,
                        "Buy Time": buy_time,
                        "Sell Price": "",
                        "Sell Time": "",
                        "Quantity": quantity,
                        "P&L": 0,
                        "Status": "OPEN",
                        "Updated At": _time_text(),
                        "Fill Type": HISTORICAL_FILL_LABEL,
                    }

                    if exit_candle is not None:
                        sell_price = round(
                            exit_candle["close"],
                            2,
                        )

                        sell_time = exit_candle[
                            "time"
                        ].strftime(
                            "%Y-%m-%d %H:%M:%S"
                        )

                        pnl = round(
                            (
                                sell_price
                                - buy_price
                            ) * quantity,
                            2,
                        )

                        trade.update({
                            "Sell Price": sell_price,
                            "Sell Time": sell_time,
                            "P&L": pnl,
                            "Status": "CLOSED",
                        })

                    # Recheck immediately before appending.
                    if not _get_user_auto_enabled(
                        user_id
                    ):
                        break

                    _append_trade(trade)

                    existing.add(key)
                    created += 1

                    logger.info(
                        "Historical auto trade created: "
                        "user=%s event=%s symbol=%s "
                        "buy=%s sell=%s status=%s",
                        user_id,
                        event_id,
                        contract["symbol"],
                        trade["Buy Price"],
                        trade["Sell Price"],
                        trade["Status"],
                    )

                except Exception:
                    skipped += 1

                    logger.exception(
                        "Historical auto trade failed: "
                        "user=%s event=%s",
                        user_id,
                        event_id,
                    )

            return {
                "success": True,
                "created": created,
                "skipped": skipped,
                "message": (
                    "Historical Auto Trading backfill completed."
                ),
            }

        except Exception as exc:
            logger.exception(
                "Auto Trading historical backfill failed "
                "for user %s",
                user_id,
            )

            return {
                "success": False,
                "created": 0,
                "message": str(exc),
            }


# =========================================================
# OPEN TRADE MONITORING
# =========================================================

def _monitor_open_trades(kite, rows):
    for row_number, row in enumerate(
        rows,
        start=2,
    ):
        if _text(
            row.get("Record Type")
        ).upper() != "TRADE":
            continue

        if _text(
            row.get("Status")
        ).upper() != "OPEN":
            continue

        symbol = _text(
            row.get("Trading Symbol")
        )

        buy_price = _number(
            row.get("Buy Price")
        )

        quantity = int(
            _number(
                row.get("Quantity")
            )
        )

        if (
            not symbol
            or buy_price <= 0
            or quantity <= 0
        ):
            continue

        try:
            quote = _get_live_quote(
                kite,
                symbol,
                "SELL",
            )

            sell_price = quote["price"]

            if quote["available"] < quantity:
                continue

            target = (
                buy_price
                + AUTO_TARGET_POINTS
            )

            stop_loss = (
                buy_price
                - AUTO_STOP_LOSS_POINTS
            )

            reason = None

            if sell_price >= target:
                reason = "TARGET"

            elif sell_price <= stop_loss:
                reason = "STOP LOSS"

            if reason is None:
                continue

            pnl = round(
                (
                    sell_price
                    - buy_price
                ) * quantity,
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
# AUTOMATIC LIVE ENTRY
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
            event_id = _event_id(event)

            key = (
                _text(user_id),
                event_id,
            )

            if key in existing:
                continue

            try:
                contract = _select_contract(
                    kite,
                    event,
                )

                quote = _get_live_quote(
                    kite,
                    contract["symbol"],
                    "BUY",
                )

                quantity = contract["lot_size"]

                if quote["available"] < quantity:
                    continue

                # Recheck setting before creating entry.
                if not _get_user_auto_enabled(
                    user_id
                ):
                    break

                trade = {
                    "Record Type": "TRADE",
                    "User ID": user_id,
                    "Enabled": True,
                    "Event ID": event_id,
                    "Trading Date": _today(),
                    "Signal Time": _event_value(
                        event,
                        "event_time",
                        "Event Time",
                        "signal_time",
                        "Signal Time",
                    ),
                    "Action": _event_action(event),
                    "Trading Symbol": contract["symbol"],
                    "Option Type": contract["option_type"],
                    "Strike": contract["strike"],
                    "Expiry": contract["expiry"],
                    "Lot Size": contract["lot_size"],
                    "Buy Price": quote["price"],
                    "Buy Time": _time_text(),
                    "Sell Price": "",
                    "Sell Time": "",
                    "Quantity": quantity,
                    "P&L": 0,
                    "Status": "OPEN",
                    "Updated At": _time_text(),
                    "Fill Type": "LIVE SIMULATED FILL",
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

    if not _WORKER_LOCK.acquire(
        blocking=False
    ):
        return

    try:
        _LAST_RUN = now

        kite = _kite()

        if not _market_open(kite):
            return

        rows = _read_records(
            force=True
        )

        # Monitor existing positions even if Auto Trading is OFF.
        _monitor_open_trades(
            kite,
            rows,
        )

        # Create live entries only for enabled users.
        _open_new_trades(
            kite,
            rows,
        )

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
    user_id = _text(
        user["id"]
    )

    today = _today()

    rows = _read_records(
        force=True
    )

    trades = []

    for row in rows:
        if _text(
            row.get("Record Type")
        ).upper() != "TRADE":
            continue

        if _text(
            row.get("User ID")
        ) != user_id:
            continue

        trades.append(
            dict(row)
        )

    closed_pnl = 0.0
    open_pnl = 0.0

    for trade in trades:
        if _text(
            trade.get("Trading Date")
        ) != today:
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
        "today_closed_pnl": round(
            closed_pnl,
            2,
        ),
        "today_open_pnl": round(
            open_pnl,
            2,
        ),
        "today_total_pnl": round(
            closed_pnl + open_pnl,
            2,
        ),
    }

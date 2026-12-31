
"""MarketMind AI NIFTY Index ORB + WMA signal monitor.

ORB:
- Actual NSE:NIFTY 50 Index data from Kite.
- Opening range: completed 09:15-09:30 NIFTY Index 15-minute candle.
- Breakout and return detection: completed NIFTY Index 5-minute candle CLOSE.
- CALL BUY above opening high; PUT BUY below opening low.
- One RETURN TO RANGE per breakout cycle.
- Historical login backfill uses actual Kite option 5-minute OHLC.
- Historical events are saved to ORB history only, never broadcast.
- Historical option fills are labelled SIMULATED HISTORICAL FILL.

WMA:
- Actual NIFTY front-month futures completed 15-minute candles.
- WMA8/SMA8 and MACD(6,26,9) from chart_indicators.enrich().
- Volume minimum: 2,000,000.

Legacy TradeExcelRecorder name retained for compatibility.
No Excel files or PostgreSQL strategy storage.
"""

import logging
import math
import threading

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException

from . import oi_signal as shared
from .option_chain import INDEX, OPTION_EXCHANGE, listed
from . import orb_google_sheets as orb_sheet


log = logging.getLogger("marketmind.strategy_recorder")

IST = ZoneInfo("Asia/Kolkata")

SYMBOL = "NIFTY"
EXCHANGE = OPTION_EXCHANGE[SYMBOL]
SPOT_KEY = INDEX[SYMBOL]

POLL_SECONDS = 3
OPEN_TIME = time(9, 15)
OPENING_END = time(9, 30)
MARKET_CLOSE = time(15, 30)

OPENING_CANDLE_SECONDS = 15 * 60
ORB_CANDLE_SECONDS = 5 * 60

WMA_SYMBOL = "NIFTY_FUT"
WMA_TIMEFRAME = "15m"
WMA_CANDLE_SECONDS = 15 * 60
WMA_VOLUME_MINIMUM = 2_000_000

_config_lock = threading.RLock()

# Serializes login backfill with the background recorder.
_orb_process_lock = threading.RLock()


class RecorderConfig:
    def __init__(self, enabled=True, poll_seconds=POLL_SECONDS):
        self.enabled = bool(enabled)
        self.poll_seconds = max(3, min(30, int(poll_seconds)))


_config = RecorderConfig()


# =====================================================================
# GENERAL HELPERS
# =====================================================================

def _numeric(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _now():
    return datetime.now(IST)


def _date_key(now=None):
    return (now or _now()).date().isoformat()


def _as_ist(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime):
        raise ValueError("Invalid Kite timestamp.")
    if value.tzinfo is None:
        return value.replace(tzinfo=IST)
    return value.astimezone(IST)


def _valid_quote_time(quote):
    try:
        timestamp = shared.provider_time(
            quote.get("timestamp") or quote.get("last_trade_time")
        )
        if timestamp is None:
            return None
        age = _now().timestamp() - float(timestamp)
        if age < -5 or age > 90:
            return None
        return float(timestamp)
    except Exception:
        return None


def _format_option_name(underlying, expiry, strike, option_type):
    expiry_text = str(expiry).strip()
    try:
        expiry_date = datetime.fromisoformat(
            expiry_text.replace("Z", "+00:00")
        )
    except ValueError:
        expiry_date = datetime.strptime(expiry_text[:10], "%d-%m-%Y")

    option_label = {"CE": "CALL", "PE": "PUT"}.get(
        str(option_type).strip().upper()
    )
    if option_label is None:
        raise ValueError(f"Invalid option type: {option_type}")

    strike_value = float(strike)
    strike_text = (
        str(int(strike_value))
        if strike_value.is_integer()
        else str(strike_value)
    )
    return (
        f"{underlying} - {expiry_date.strftime('%d %b %Y')} "
        f"- {strike_text} - {option_label}"
    )


def _opening_datetime(now):
    return datetime.combine(now.date(), OPEN_TIME).replace(tzinfo=IST)


def _opening_end_datetime(now):
    return datetime.combine(now.date(), OPENING_END).replace(tzinfo=IST)


def _event_time(timestamp=None):
    value = _now() if timestamp is None else datetime.fromtimestamp(
        float(timestamp), IST
    )
    return value.astimezone(IST).isoformat()


def _login_datetime(value):
    if value is None:
        return _now()
    return _as_ist(value)


# =====================================================================
# KITE INDEX DATA
# =====================================================================

def _get_nifty_index_token(kite):
    """Find the actual NSE NIFTY 50 index instrument token."""
    rows = kite.instruments("NSE")
    for row in rows:
        trading_symbol = str(row.get("tradingsymbol") or "").strip().upper()
        name = str(row.get("name") or "").strip().upper()
        instrument_type = str(
            row.get("instrument_type") or ""
        ).strip().upper()
        if (
            trading_symbol == "NIFTY 50"
            or (name == "NIFTY 50" and instrument_type == "INDICES")
        ):
            token = row.get("instrument_token")
            if token:
                return int(token)
    raise RuntimeError(
        "NIFTY 50 index token not found in Kite NSE instruments."
    )


def _get_live_spot(kite):
    """Get fresh actual NIFTY 50 Index LTP."""
    response = kite.quote([SPOT_KEY])
    quote = response.get(SPOT_KEY, {})
    spot = quote.get("last_price")
    quote_time = _valid_quote_time(quote)
    if not _numeric(spot) or spot <= 0 or quote_time is None:
        raise RuntimeError("Fresh actual NIFTY Index LTP is unavailable.")
    return float(spot), quote_time


def _get_opening_spot(kite, now):
    """Recover actual 09:15 NIFTY Index candle open."""
    token = _get_nifty_index_token(kite)
    start = _opening_datetime(now)
    candles = kite.historical_data(
        token, start, start + timedelta(minutes=1), "minute"
    )
    for candle in candles or []:
        candle_time = _as_ist(candle.get("date"))
        if candle_time.hour == 9 and candle_time.minute == 15:
            opening = candle.get("open")
            if _numeric(opening) and opening > 0:
                return float(opening)
    raise RuntimeError(
        "Actual NIFTY 09:15 opening spot candle is unavailable."
    )


def _get_index_opening_range(kite, now):
    """Get the actual completed 09:15-09:30 NIFTY Index candle."""
    token = _get_nifty_index_token(kite)
    candles = kite.historical_data(
        token,
        _opening_datetime(now),
        _opening_end_datetime(now),
        "15minute",
    )
    for candle in candles or []:
        candle_time = _as_ist(candle.get("date"))
        if candle_time.hour != 9 or candle_time.minute != 15:
            continue
        high, low = candle.get("high"), candle.get("low")
        opening, close = candle.get("open"), candle.get("close")
        if not all(_numeric(v) for v in (high, low, opening, close)):
            continue
        if (
            high <= 0 or low <= 0 or opening <= 0 or close <= 0
            or high < low
        ):
            continue
        return {
            "time": candle_time.isoformat(),
            "high": float(high),
            "low": float(low),
            "open": float(opening),
            "close": float(close),
            "token": token,
        }
    return None


def _get_completed_index_5m_candles(kite, state, now):
    """Return actual completed 5-minute NIFTY Index candles after 09:30."""
    token = int(state.get("Index Token") or _get_nifty_index_token(kite))
    start = _opening_end_datetime(now)
    candles = kite.historical_data(
        token,
        start,
        now,
        "5minute",
    )
    completed = []
    now_epoch = now.timestamp()

    for candle in candles or []:
        candle_time = _as_ist(candle.get("date"))
        if candle_time < start:
            continue

        candle_epoch = int(candle_time.timestamp())
        if candle_epoch + ORB_CANDLE_SECONDS > now_epoch:
            continue

        open_price = candle.get("open")
        high = candle.get("high")
        low = candle.get("low")
        close = candle.get("close")
        if not all(_numeric(v) for v in (open_price, high, low, close)):
            continue
        if (
            open_price <= 0 or high <= 0 or low <= 0 or close <= 0
            or high < max(open_price, close, low)
            or low > min(open_price, close)
        ):
            continue

        completed.append({
            "time": candle_epoch,
            "time_iso": candle_time.isoformat(),
            "open": float(open_price),
            "high": float(high),
            "low": float(low),
            "close": float(close),
        })

    unique = {c["time"]: c for c in completed}
    return [unique[key] for key in sorted(unique)]


# =====================================================================
# ACTUAL ATM CONTRACT SELECTION
# =====================================================================

def _select_atm_contracts(kite, now, spot):
    """Select actual listed paired CE/PE contracts nearest to spot."""
    rows = listed(kite, SYMBOL, now)
    expiries = sorted({
        shared.expiry_date(row["expiry"])
        for row in rows if row.get("expiry")
    })
    if not expiries:
        raise RuntimeError("No active NIFTY option expiry returned by Kite.")

    selected_expiry = expiries[0]
    contracts = {}
    for row in rows:
        if shared.expiry_date(row["expiry"]) != selected_expiry:
            continue
        option_type = str(row.get("instrument_type") or "").upper()
        if option_type not in ("CE", "PE"):
            continue
        strike = float(row["strike"])
        contracts.setdefault(strike, {})[option_type] = row

    paired_strikes = [
        strike for strike, pair in contracts.items()
        if "CE" in pair and "PE" in pair
    ]
    if not paired_strikes:
        raise RuntimeError("No paired CE/PE ATM contracts are listed by Kite.")

    atm_strike = min(
        paired_strikes, key=lambda strike: (abs(strike - spot), -strike)
    )
    ce, pe = contracts[atm_strike]["CE"], contracts[atm_strike]["PE"]
    return {
        "ATM Spot": float(spot),
        "ATM Strike": atm_strike,
        "Expiry": selected_expiry.isoformat(),
        "CE Symbol": ce["tradingsymbol"],
        "CE Token": int(ce["instrument_token"]),
        "CE Exchange": ce.get("exchange") or EXCHANGE,
        "PE Symbol": pe["tradingsymbol"],
        "PE Token": int(pe["instrument_token"]),
        "PE Exchange": pe.get("exchange") or EXCHANGE,
    }


# =====================================================================
# ORB GOOGLE SHEETS STATE
# =====================================================================

def _ensure_daily_state(kite, now, historical=False):
    """Create daily state using actual Kite data."""
    trading_date = _date_key(now)
    state = orb_sheet.get_state(trading_date)
    if state:
        return state
    if now.time() < OPENING_END:
        return None

    # Historical login backfill must not depend on a fresh live quote.
    if historical:
        spot = _get_opening_spot(kite, now)
        quote_time = _opening_datetime(now).timestamp()
    else:
        spot, quote_time = _get_live_spot(kite)

    contracts = _select_atm_contracts(kite, now, spot)
    index_token = _get_nifty_index_token(kite)
    opening = _get_index_opening_range(kite, now)
    if not opening:
        raise RuntimeError(
            "Actual completed NIFTY 09:15-09:30 Index candle is unavailable."
        )

    state_data = {
        "Trading Date": trading_date,
        "Symbol": SYMBOL,
        "ATM Spot": contracts["ATM Spot"],
        "ATM Strike": contracts["ATM Strike"],
        "Expiry": contracts["Expiry"],
        "CE Symbol": contracts["CE Symbol"],
        "CE Token": contracts["CE Token"],
        "CE Exchange": contracts["CE Exchange"],
        "PE Symbol": contracts["PE Symbol"],
        "PE Token": contracts["PE Token"],
        "PE Exchange": contracts["PE Exchange"],
        "Index Instrument": SPOT_KEY,
        "Index Token": index_token,
        "Index Exchange": "NSE",
        "NIFTY Opening High": opening["high"],
        "NIFTY Opening Low": opening["low"],
        "Opening Range Candle Time": opening["time"],
        "Last Index LTP": spot,
        "Last Index Quote Time": quote_time,
        "ORB Cycle State": "WAITING_FOR_BREAKOUT",
        "Last Breakout Side": "",
        "Last Breakout Time": "",
        "Last Breakout LTP": "",
        "Last Range Return Time": "",
        "Last Range Return LTP": "",
        "Last Processed Index 5m Candle": (
            int(_opening_end_datetime(now).timestamp()) - 1
        ),
        "Last Notified Signal": "",
        "Last ORB Event ID": "",
        "Opening Range Notification Sent": "FALSE",
        "State": "READY",
        "Updated At": _now().isoformat(),
    }
    orb_sheet.save_state(trading_date, state_data)
    log.info(
        "NIFTY Index ORB state created. Date=%s Spot=%.2f ATM=%s "
        "Expiry=%s OpeningHigh=%.2f OpeningLow=%.2f",
        trading_date, spot, contracts["ATM Strike"], contracts["Expiry"],
        opening["high"], opening["low"],
    )
    return orb_sheet.get_state(trading_date) or state_data


def _make_opening_range_message(state, now):
    return (
        "📊 MARKETMIND AI — NIFTY INDEX OPENING RANGE\n\n"
        f"Date: {now.strftime('%d-%m-%Y')}\n"
        f"Underlying: {SYMBOL}\n"
        f"Index: {state.get('Index Instrument', SPOT_KEY)}\n"
        f"NIFTY Spot at setup: {float(state['ATM Spot']):.2f}\n\n"
        f"ATM Strike: {state['ATM Strike']}\n"
        f"Expiry: {state['Expiry']}\n\n"
        f"Opening 15m High: {float(state['NIFTY Opening High']):.2f}\n"
        f"Opening 15m Low: {float(state['NIFTY Opening Low']):.2f}\n\n"
        f"CALL Option: {state['CE Symbol']}\n"
        f"PUT Option: {state['PE Symbol']}\n\n"
        "Opening range source: Actual NSE NIFTY 50 Index 09:15-09:30 "
        "15-minute Kite candle.\n"
        "Breakout/return source: Completed actual NIFTY Index 5-minute "
        "candle CLOSE."
    )


def _save_history_only(event_id, payload):
    """Save an event to history without adding it to broadcast queue."""
    saver = getattr(orb_sheet, "_save_orb_event_history", None)
    if not callable(saver):
        raise RuntimeError(
            "ORB history-only save function is unavailable. "
            "Refusing to broadcast historical events."
        )
    saver(event_id, payload)


def _ensure_opening_notification(state, now, historical=False):
    sent_flag = str(
        state.get("Opening Range Notification Sent") or ""
    ).strip().upper()
    if sent_flag in ("TRUE", "YES", "1", "SENT"):
        return state

    trading_date = _date_key(now)
    event_id = f"NIFTY-INDEX-ORB-OPENING-RANGE-{trading_date}"
    message = _make_opening_range_message(state, now)

    # Opening range is complete at 09:30, not at the login time.
    opening_event_time = _opening_end_datetime(now).isoformat()

    payload = {
        "event_type": "OPENING_RANGE_NOTIFICATION",
        "trading_date": trading_date,
        "event_time": opening_event_time,
        "underlying": SYMBOL,
        "index_instrument": SPOT_KEY,
        "nifty_spot": state.get("ATM Spot"),
        "opening_high": state.get("NIFTY Opening High"),
        "opening_low": state.get("NIFTY Opening Low"),
        "atm_strike": state.get("ATM Strike"),
        "expiry": state.get("Expiry"),
        "message": message,
        "history": {
            "Event ID": event_id,
            "Trading Date": trading_date,
            "Signal Time": opening_event_time,
            "Action": "OPENING RANGE",
            "ATM Strike": state.get("ATM Strike"),
            "Expiry": state.get("Expiry"),
            "Opening High": state.get("NIFTY Opening High"),
            "Opening Low": state.get("NIFTY Opening Low"),
            "Underlying": SYMBOL,
            "Index Instrument": SPOT_KEY,
            "Opening Range Candle Time": state.get(
                "Opening Range Candle Time"
            ),
            "Message": message,
        },
    }

    if historical:
        _save_history_only(event_id, payload)
    else:
        orb_sheet.queue_event(event_id, payload)

    orb_sheet.save_state(
        trading_date,
        {
            "Opening Range Notification Sent": "TRUE",
            "Last ORB Event ID": event_id,
            "Updated At": _now().isoformat(),
        },
    )
    state["Opening Range Notification Sent"] = "TRUE"
    return state


# =====================================================================
# OPTION PREMIUM
# =====================================================================

def _option_quote(kite, state, option_type):
    """Fetch fresh actual Kite LTP for the selected CE or PE contract."""
    prefix = "CE" if option_type == "CE" else "PE"
    exchange = state[f"{prefix} Exchange"]
    symbol = state[f"{prefix} Symbol"]
    key = f"{exchange}:{symbol}"
    quote = kite.quote([key]).get(key, {})
    ltp = quote.get("last_price")
    quote_time = _valid_quote_time(quote)
    if not _numeric(ltp) or ltp <= 0 or quote_time is None:
        raise RuntimeError(
            f"Fresh actual Kite option LTP unavailable for {symbol}."
        )
    return float(ltp), quote_time


def _get_historical_option_candles(kite, state, option_type, start, end):
    """Fetch actual historical option 5-minute OHLC from Kite."""
    prefix = "CE" if option_type == "CE" else "PE"
    token = state.get(f"{prefix} Token")
    symbol = state.get(f"{prefix} Symbol")
    if not token or not symbol:
        raise RuntimeError(
            f"Selected {option_type} contract token is unavailable."
        )

    rows = kite.historical_data(
        int(token),
        start,
        end,
        "5minute",
    )
    result = {}
    for candle in rows or []:
        candle_time = _as_ist(candle.get("date"))
        epoch = int(candle_time.timestamp())
        values = (
            candle.get("open"),
            candle.get("high"),
            candle.get("low"),
            candle.get("close"),
        )
        if not all(_numeric(value) for value in values):
            continue
        open_price, high, low, close = map(float, values)
        if (
            min(open_price, high, low, close) <= 0
            or high < max(open_price, close, low)
            or low > min(open_price, close)
        ):
            continue
        result[epoch] = {
            "time": epoch,
            "time_iso": candle_time.isoformat(),
            "open": open_price,
            "high": high,
            "low": low,
            "close": close,
        }
    return result


# =====================================================================
# ORB TELEGRAM MESSAGES
# =====================================================================

def _make_orb_message(
    action, option_type, state, opening_high, opening_low,
    option_ltp, spot, signal_time, historical=False,
):
    option_name = _format_option_name(
        SYMBOL, state["Expiry"], state["ATM Strike"], option_type
    )
    if historical:
        price_label = "Simulated Historical Entry Price"
        source_text = (
            "Historical option price: actual Kite 5-minute candle OPEN. "
            "SIMULATED HISTORICAL FILL — not an actual bid/ask execution."
        )
    else:
        price_label = "Option Buy Price"
        source_text = (
            "Source: Actual Kite NIFTY Index completed 5-minute candle "
            "and actual listed option LTP."
        )

    return (
        "🚨 MARKETMIND AI — NIFTY INDEX ORB SIGNAL\n\n"
        f"Signal: {action}\n"
        f"Underlying: {SYMBOL}\n"
        f"Index: {SPOT_KEY}\n"
        f"Buy Strike: {state['ATM Strike']}\n"
        f"Option: {option_name}\n"
        f"Option Symbol: {state[f'{option_type} Symbol']}\n"
        f"Type: {'CALL' if option_type == 'CE' else 'PUT'}\n"
        f"Expiry: {state['Expiry']}\n\n"
        f"NIFTY Opening 15m High: {opening_high:.2f}\n"
        f"NIFTY Opening 15m Low: {opening_low:.2f}\n"
        f"Breakout 5m Candle Close: {spot:.2f}\n"
        f"{price_label}: ₹{option_ltp:.2f}\n"
        f"Signal Time: {signal_time.strftime('%d-%m-%Y %H:%M:%S IST')}\n\n"
        f"{source_text}"
    )


def _make_range_return_message(
    state, previous_signal, option_type, spot, opening_high,
    opening_low, option_ltp, candle_time, historical=False,
):
    event_time_ist = _as_ist(candle_time)
    option_name = _format_option_name(
        SYMBOL, state["Expiry"], state["ATM Strike"], option_type
    )

    if historical:
        premium_text = (
            f"Simulated Historical Exit Price: ₹{option_ltp:.2f}\n\n"
            "Exit price source: actual Kite option 5-minute candle CLOSE.\n"
            "SIMULATED HISTORICAL FILL — not an actual bid/ask execution."
        )
    else:
        premium_text = (
            f"Current ATM Option Premium: ₹{option_ltp:.2f}\n\n"
            "Premium is the actual Kite option LTP captured when the "
            "return was detected."
        )

    return (
        "🔄 MARKETMIND AI — RETURN TO RANGE\n\n"
        "Signal: RETURN TO RANGE\n"
        f"Previous Signal: {previous_signal}\n"
        f"Underlying: {SYMBOL}\n"
        f"Index: {SPOT_KEY}\n"
        f"ATM Strike: {state['ATM Strike']}\n"
        f"Expiry: {state['Expiry']}\n"
        f"Option: {option_name}\n"
        f"Option Symbol: {state[f'{option_type} Symbol']}\n"
        f"Option Type: {'CALL' if option_type == 'CE' else 'PUT'}\n"
        f"{premium_text}\n\n"
        f"NIFTY 5m Candle Close: {spot:.2f}\n"
        f"Opening 15m High: {opening_high:.2f}\n"
        f"Opening 15m Low: {opening_low:.2f}\n\n"
        f"Return Candle Time: "
        f"{event_time_ist.strftime('%d-%m-%Y %H:%M:%S IST')}\n\n"
        "NIFTY Index completed a 5-minute candle close back inside the "
        "morning opening range."
    )


# =====================================================================
# ORB 5-MINUTE CANDLE STATE MACHINE
# =====================================================================

def _process_index_5m_candles(
    kite, state, now, historical=False
):
    """Process each completed Index 5m candle once."""
    candles = _get_completed_index_5m_candles(kite, state, now)
    if not candles:
        return False

    trading_date = _date_key(now)
    opening_high = float(state["NIFTY Opening High"])
    opening_low = float(state["NIFTY Opening Low"])
    if opening_high <= opening_low:
        raise RuntimeError("Invalid NIFTY Index opening range.")

    try:
        last_processed = int(float(
            state.get("Last Processed Index 5m Candle") or 0
        ))
    except (TypeError, ValueError):
        last_processed = 0

    # New state starts before the first 09:30-09:35 candle.
    # For an old state without cursor, start from 09:30 rather than
    # skipping all historical candles.
    if last_processed <= 0:
        last_processed = int(_opening_end_datetime(now).timestamp()) - 1

    cycle_state = str(
        state.get("ORB Cycle State") or "WAITING_FOR_BREAKOUT"
    ).strip().upper()
    if cycle_state not in ("WAITING_FOR_BREAKOUT", "BREAKOUT_ACTIVE"):
        cycle_state = "WAITING_FOR_BREAKOUT"

    processed_any = False

    # Historical option OHLC is fetched once per selected option side.
    historical_option_cache = {}

    def historical_option_candle(option_type, epoch):
        if option_type not in historical_option_cache:
            start = _opening_end_datetime(now)
            end = now
            historical_option_cache[option_type] = (
                _get_historical_option_candles(
                    kite, state, option_type, start, end
                )
            )
        return historical_option_cache[option_type].get(epoch)

    for candle in candles:
        candle_epoch = candle["time"]
        if candle_epoch <= last_processed:
            continue

        close = candle["close"]
        candle_dt = datetime.fromtimestamp(candle_epoch, IST)
        updates = {
            "Last Processed Index 5m Candle": candle_epoch,
            "Last Index LTP": close,
            "Last Index Quote Time": candle_epoch + ORB_CANDLE_SECONDS,
            "Updated At": _now().isoformat(),
        }

        if cycle_state == "WAITING_FOR_BREAKOUT":
            breakout_side = None
            option_type = None
            action = None

            if close > opening_high:
                breakout_side = "MORNING_HIGH"
                option_type = "CE"
                action = "CALL BUY"
            elif close < opening_low:
                breakout_side = "MORNING_LOW"
                option_type = "PE"
                action = "PUT BUY"

            if breakout_side:
                event_id = (
                    f"NIFTY-INDEX-ORB-{trading_date}-"
                    f"{candle_epoch}-{breakout_side}"
                )

                if historical:
                    # User-approved rule: option candle immediately
                    # following the underlying breakout candle; use OPEN.
                    option_candle = historical_option_candle(
                        option_type,
                        candle_epoch + ORB_CANDLE_SECONDS,
                    )
                    if option_candle is None:
                        raise RuntimeError(
                            "Historical option candle unavailable for "
                            f"{state[f'{option_type} Symbol']} at "
                            f"{datetime.fromtimestamp(candle_epoch + ORB_CANDLE_SECONDS, IST)}. "
                            "Historical breakout was not recorded because "
                            "a valid simulated entry price is unavailable."
                        )
                    option_ltp = option_candle["open"]
                    option_quote_time = option_candle["time"]
                else:
                    option_ltp, option_quote_time = _option_quote(
                        kite, state, option_type
                    )

                message = _make_orb_message(
                    action, option_type, state, opening_high, opening_low,
                    option_ltp, close, candle_dt, historical=historical,
                )
                history = {
                    "Event ID": event_id,
                    "Trading Date": trading_date,
                    "Signal Time": candle_dt.isoformat(),
                    "Action": action,
                    "Option Type": option_type,
                    "ATM Strike": state["ATM Strike"],
                    "Expiry": state["Expiry"],
                    "Trading Symbol": state[f"{option_type} Symbol"],
                    "Opening High": opening_high,
                    "Opening Low": opening_low,
                    "Breakout Side": breakout_side,
                    "Breakout Candle Time": candle_dt.isoformat(),
                    "Breakout Candle Close": close,
                    "Buy Price": option_ltp,
                    "Option LTP": option_ltp,
                    "NIFTY Spot": close,
                    "Option Quote Time": _event_time(option_quote_time),
                    "Fill Type": (
                        "SIMULATED HISTORICAL FILL"
                        if historical else "LIVE KITE LTP"
                    ),
                }
                payload = {
                    "event_type": "ORB_SIGNAL",
                    "trading_date": trading_date,
                    "event_time": candle_dt.isoformat(),
                    "action": action,
                    "underlying": SYMBOL,
                    "index_instrument": SPOT_KEY,
                    "buy_strike": state["ATM Strike"],
                    "option_type": option_type,
                    "expiry": state["Expiry"],
                    "trading_symbol": state[f"{option_type} Symbol"],
                    "opening_high": opening_high,
                    "opening_low": opening_low,
                    "breakout_side": breakout_side,
                    "nifty_spot": close,
                    "option_ltp": option_ltp,
                    "option_quote_time": _event_time(option_quote_time),
                    "breakout_candle_time": candle_dt.isoformat(),
                    "breakout_candle_close": close,
                    "fill_type": (
                        "SIMULATED HISTORICAL FILL"
                        if historical else "LIVE KITE LTP"
                    ),
                    "message": message,
                    "history": history,
                }

                if historical:
                    _save_history_only(event_id, payload)
                else:
                    orb_sheet.queue_event(event_id, payload)

                cycle_state = "BREAKOUT_ACTIVE"
                updates.update({
                    "ORB Cycle State": cycle_state,
                    "Last Breakout Side": breakout_side,
                    "Last Breakout Time": candle_dt.isoformat(),
                    "Last Breakout LTP": close,
                    "Last Notified Signal": action,
                    "Last ORB Event ID": event_id,
                    "State": "BREAKOUT_ACTIVE",
                })
                log.info(
                    "%s NIFTY Index breakout. Action=%s Close=%.2f "
                    "Option=%s Premium=%.2f",
                    "Historical" if historical else "Live",
                    action, close, state[f"{option_type} Symbol"], option_ltp,
                )

        elif cycle_state == "BREAKOUT_ACTIVE":
            if opening_low <= close <= opening_high:
                previous_side = str(
                    state.get("Last Breakout Side") or ""
                ).strip().upper()
                if previous_side not in ("MORNING_HIGH", "MORNING_LOW"):
                    raise RuntimeError(
                        "Cannot identify the previous ORB option side for return."
                    )

                option_type = "CE" if previous_side == "MORNING_HIGH" else "PE"
                previous_signal = "CALL BUY" if option_type == "CE" else "PUT BUY"

                event_id = (
                    f"NIFTY-INDEX-ORB-RETURN-{trading_date}-"
                    f"{candle_epoch}-{previous_side}"
                )

                if historical:
                    # User-approved rule: corresponding option candle CLOSE.
                    option_candle = historical_option_candle(
                        option_type, candle_epoch
                    )
                    if option_candle is None:
                        raise RuntimeError(
                            "Historical option return candle unavailable for "
                            f"{state[f'{option_type} Symbol']} at {candle_dt}. "
                            "Historical return was not recorded because "
                            "a valid simulated exit price is unavailable."
                        )
                    option_ltp = option_candle["close"]
                    option_quote_time = option_candle["time"]
                else:
                    option_ltp, option_quote_time = _option_quote(
                        kite, state, option_type
                    )

                message = _make_range_return_message(
                    state, previous_signal, option_type, close,
                    opening_high, opening_low, option_ltp, candle_dt,
                    historical=historical,
                )
                payload = {
                    "event_type": "RETURN_TO_RANGE",
                    "trading_date": trading_date,
                    "event_time": candle_dt.isoformat(),
                    "previous_signal": previous_signal,
                    "underlying": SYMBOL,
                    "index_instrument": SPOT_KEY,
                    "nifty_spot": close,
                    "opening_high": opening_high,
                    "opening_low": opening_low,
                    "atm_strike": state["ATM Strike"],
                    "expiry": state["Expiry"],
                    "option_type": option_type,
                    "trading_symbol": state[f"{option_type} Symbol"],
                    "option_ltp": option_ltp,
                    "option_quote_time": _event_time(option_quote_time),
                    "return_candle_time": candle_dt.isoformat(),
                    "return_candle_close": close,
                    "fill_type": (
                        "SIMULATED HISTORICAL FILL"
                        if historical else "LIVE KITE LTP"
                    ),
                    "message": message,
                    "history": {
                        "Event ID": event_id,
                        "Trading Date": trading_date,
                        "Signal Time": candle_dt.isoformat(),
                        "Action": "RETURN TO RANGE",
                        "Previous Signal": previous_signal,
                        "Option Type": option_type,
                        "ATM Strike": state["ATM Strike"],
                        "Expiry": state["Expiry"],
                        "Trading Symbol": state[f"{option_type} Symbol"],
                        "Option LTP": option_ltp,
                        "NIFTY Spot": close,
                        "Opening High": opening_high,
                        "Opening Low": opening_low,
                        "Return Candle Time": candle_dt.isoformat(),
                        "Breakout Event ID": state.get("Last ORB Event ID", ""),
                        "Fill Type": (
                            "SIMULATED HISTORICAL FILL"
                            if historical else "LIVE KITE LTP"
                        ),
                    },
                }

                if historical:
                    _save_history_only(event_id, payload)
                else:
                    orb_sheet.queue_event(event_id, payload)

                cycle_state = "WAITING_FOR_BREAKOUT"
                updates.update({
                    "ORB Cycle State": cycle_state,
                    "Last Range Return Time": candle_dt.isoformat(),
                    "Last Range Return LTP": close,
                    "Last Range Return Option LTP": option_ltp,
                    "Last Notified Signal": "RETURN TO RANGE",
                    "Last ORB Event ID": event_id,
                    "State": "READY",
                })
                log.info(
                    "%s NIFTY Index returned inside opening range. "
                    "Close=%.2f Option=%s Premium=%.2f",
                    "Historical" if historical else "Live",
                    close, state[f"{option_type} Symbol"], option_ltp,
                )

        orb_sheet.save_state(trading_date, updates)
        state.update(updates)
        state["ORB Cycle State"] = cycle_state
        last_processed = candle_epoch
        processed_any = True

    return processed_any


# =====================================================================
# LOGIN BACKFILL ENTRY POINT
# =====================================================================

def backfill_today_orb_events(login_time=None):
    """Backfill today's completed ORB candles before login replay.

    This function:
    - Processes only today's completed 5-minute NIFTY index candles.
    - Uses actual Kite historical option OHLC for historical prices.
    - Writes events to ORB history only (no global Telegram queue).
    - Updates the ORB candle cursor so the live worker continues afterward.
    - Does not replay WMA signals.
    """
    now = _login_datetime(login_time)

    if now.weekday() >= 5:
        return {
            "success": True,
            "processed": False,
            "reason": "Weekend; no NIFTY ORB session.",
            "trading_date": _date_key(now),
        }

    if now.time() < OPENING_END:
        return {
            "success": True,
            "processed": False,
            "reason": "Opening range is not complete yet.",
            "trading_date": _date_key(now),
        }

    # Do not request candles beyond the actual market close.
    cutoff = min(
        now,
        datetime.combine(now.date(), MARKET_CLOSE).replace(tzinfo=IST),
    )

    with _orb_process_lock:
        kite = shared.kite_client()
        if not kite:
            raise RuntimeError("Kite client is unavailable for ORB backfill.")

        state = _ensure_daily_state(kite, cutoff, historical=True)
        if not state:
            return {
                "success": True,
                "processed": False,
                "reason": "ORB state is not ready.",
                "trading_date": _date_key(cutoff),
            }

        state = _ensure_opening_notification(
            state, cutoff, historical=True
        )

        changed = _process_index_5m_candles(
            kite,
            state,
            cutoff,
            historical=True,
        )

        return {
            "success": True,
            "processed": bool(changed),
            "trading_date": _date_key(cutoff),
            "processed_through": cutoff.isoformat(),
            "last_processed_candle": state.get(
                "Last Processed Index 5m Candle"
            ),
            "cycle_state": state.get("ORB Cycle State"),
            "historical_fill_type": "SIMULATED HISTORICAL FILL",
        }


# =====================================================================
# WMA HELPERS - KEPT INDEPENDENT FROM ORB
# =====================================================================

def _completed_15m_candles(now):
    """Fetch actual NIFTY_FUT chart candles and retain completed bars."""
    from .services.chart_service import get_chart_data

    chart = get_chart_data(
        symbol=WMA_SYMBOL,
        timeframe=WMA_TIMEFRAME,
        count=500,
        session=False,
    )
    if not isinstance(chart, dict):
        raise RuntimeError("NIFTY futures chart response is invalid.")
    if chart.get("source") != "kite":
        raise RuntimeError("WMA source is not actual Kite data.")

    instrument_token = chart.get("instrument_token")
    if not instrument_token:
        raise RuntimeError("Actual NIFTY futures instrument token is missing.")

    instrument = str(chart.get("instrument") or "")
    if "NFO" not in instrument.upper():
        raise RuntimeError(f"Unexpected WMA futures instrument: {instrument}")

    raw_candles = chart.get("candles")
    if not isinstance(raw_candles, list):
        raise RuntimeError("NIFTY futures candles are unavailable.")

    completed = []
    for candle in raw_candles:
        candle_time = candle.get("time")
        if not _numeric(candle_time):
            continue
        candle_epoch = int(candle_time)
        if candle_epoch + WMA_CANDLE_SECONDS > now.timestamp():
            continue

        close = candle.get("close")
        high = candle.get("high")
        low = candle.get("low")
        open_price = candle.get("open")
        volume = candle.get("volume")
        if not all(_numeric(v) for v in (
            open_price, high, low, close, volume
        )):
            continue
        if (
            open_price <= 0 or high <= 0 or low <= 0 or close <= 0
            or volume < 0
            or high < max(open_price, close, low)
            or low > min(open_price, close)
        ):
            continue
        completed.append({
            "time": candle_epoch,
            "open": float(open_price),
            "high": float(high),
            "low": float(low),
            "close": float(close),
            "volume": float(volume),
        })

    unique = {c["time"]: c for c in completed}
    return (
        [unique[key] for key in sorted(unique)],
        int(instrument_token),
        instrument,
    )


def _indicator_value(enriched, *names):
    """Read an indicator from the existing chart_indicators result."""
    sources = []
    if isinstance(enriched, dict):
        sources.extend([
            enriched.get("indicators"),
            enriched.get("latest_tick"),
            enriched,
        ])
    for source in sources:
        if not isinstance(source, dict):
            continue
        for name in names:
            value = source.get(name)
            if _numeric(value):
                return float(value)
    return None


def _calculate_completed_wma_indicators(candles):
    """Use existing chart_indicators.enrich() calculation."""
    from .chart_indicators import enrich

    result = enrich(
        {
            "symbol": WMA_SYMBOL,
            "timeframe": WMA_TIMEFRAME,
            "source": "kite",
            "candles": candles,
        },
        volume_supported=True,
    )
    wma8 = _indicator_value(result, "wma8", "WMA8")
    sma8 = _indicator_value(result, "ma8", "sma8", "SMA8")
    macd_line = _indicator_value(
        result, "macd", "macd_line", "macdLine", "MACD"
    )
    macd_signal = _indicator_value(
        result, "macd_signal", "macdSignal", "signal", "MACD Signal"
    )
    if any(v is None for v in (wma8, sma8, macd_line, macd_signal)):
        raise RuntimeError(
            "Completed-candle WMA/MACD indicator values are unavailable. "
            "Check chart_indicators.enrich() output keys and warm-up history."
        )
    return {
        "wma8": wma8,
        "sma8": sma8,
        "macd_line": macd_line,
        "macd_signal": macd_signal,
    }


def _wma_action(values, volume):
    """All directional conditions must be true together."""
    wma_gap = values["wma8"] - values["sma8"]
    macd_gap = values["macd_line"] - values["macd_signal"]
    if volume < WMA_VOLUME_MINIMUM:
        return None
    if wma_gap >= 2 and macd_gap >= 2:
        return "CALL BUY"
    if wma_gap <= -2 and macd_gap <= -2:
        return "PUT BUY"
    return None


def _make_wma_message(action, candle, values, instrument):
    wma_gap = values["wma8"] - values["sma8"]
    macd_gap = values["macd_line"] - values["macd_signal"]
    candle_time = datetime.fromtimestamp(candle["time"], IST)
    return (
        "🚨 MARKETMIND AI — NIFTY FUT WMA SIGNAL\n\n"
        f"Signal: {action}\n"
        f"Instrument: {instrument}\n"
        "Timeframe: 15 minutes\n\n"
        f"WMA8: {values['wma8']:.2f}\n"
        f"SMA8: {values['sma8']:.2f}\n"
        f"WMA8 - SMA8: {wma_gap:.2f}\n\n"
        f"MACD Line (6,26,9): {values['macd_line']:.2f}\n"
        f"MACD Signal: {values['macd_signal']:.2f}\n"
        f"MACD Line - Signal: {macd_gap:.2f}\n\n"
        f"Completed Candle Close: {candle['close']:.2f}\n"
        f"Volume: {candle['volume']:,.0f}\n"
        f"Candle Time: {candle_time.strftime('%d-%m-%Y %H:%M:%S IST')}\n\n"
        "All WMA, MACD and volume conditions matched.\n"
        "Source: Actual Kite NIFTY futures completed candles."
    )


def _process_wma(now):
    trading_date = _date_key(now)
    candles, instrument_token, instrument = _completed_15m_candles(now)
    if len(candles) < 34:
        log.info(
            "WMA waiting for indicator warm-up. Completed candles=%s",
            len(candles),
        )
        return False

    state = orb_sheet.get_wma_state(trading_date) or {}
    last_processed = state.get("Last Processed 15m Candle")
    try:
        last_processed = int(float(last_processed))
    except (TypeError, ValueError):
        last_processed = 0

    previous_signal = str(
        state.get("Last Notified Signal") or ""
    ).strip().upper()
    processed = False

    for index, candle in enumerate(candles):
        candle_epoch = candle["time"]
        if candle_epoch <= last_processed:
            continue
        history_candles = candles[:index + 1]
        if len(history_candles) < 34:
            last_processed = candle_epoch
            processed = True
            continue

        indicator_values = _calculate_completed_wma_indicators(
            history_candles
        )
        action = _wma_action(indicator_values, candle["volume"])

        if action and action != previous_signal:
            event_id = (
                f"NIFTY-FUT-WMA-{trading_date}-"
                f"{candle_epoch}-{action.replace(' ', '-')}"
            )
            wma_gap = indicator_values["wma8"] - indicator_values["sma8"]
            macd_gap = (
                indicator_values["macd_line"]
                - indicator_values["macd_signal"]
            )
            candle_time = datetime.fromtimestamp(candle_epoch, IST)
            history = {
                "Event ID": event_id,
                "Trading Date": trading_date,
                "Signal Time": candle_time.isoformat(),
                "Action": action,
                "Instrument": instrument,
                "Instrument Token": instrument_token,
                "Timeframe": WMA_TIMEFRAME,
                "Candle Time": candle_time.isoformat(),
                "Candle Close": candle["close"],
                "WMA8": indicator_values["wma8"],
                "SMA8": indicator_values["sma8"],
                "WMA8 - SMA8": wma_gap,
                "MACD Line": indicator_values["macd_line"],
                "MACD Signal": indicator_values["macd_signal"],
                "MACD Line - Signal": macd_gap,
                "Volume": candle["volume"],
            }
            payload = {
                "event_type": "WMA_SIGNAL",
                "trading_date": trading_date,
                "message": _make_wma_message(
                    action, candle, indicator_values, instrument
                ),
                "history": history,
            }
            orb_sheet.queue_event(event_id, payload)
            previous_signal = action
            log.info(
                "WMA signal event created. Action=%s Candle=%s",
                action, candle_epoch,
            )

        last_processed = candle_epoch
        processed = True
        orb_sheet.save_wma_state(
            trading_date,
            {
                "Last Processed 15m Candle": last_processed,
                "Last Notified Signal": previous_signal,
            },
        )

    if processed:
        orb_sheet.save_wma_state(
            trading_date,
            {
                "Last Processed 15m Candle": last_processed,
                "Last Notified Signal": previous_signal,
            },
        )
    return processed


# =====================================================================
# STATUS AND CONFIGURATION
# =====================================================================

def get_orb_status():
    now = _now()
    trading_date = _date_key(now)
    state = orb_sheet.get_state(trading_date)
    if not state:
        return {
            "strategy": "NIFTY_INDEX_ORB",
            "status": (
                "WAITING_FOR_OPENING_RANGE"
                if now.time() < OPENING_END else "WAITING_FOR_SETUP"
            ),
            "trading_date": trading_date,
            "underlying": SYMBOL,
            "opening_high": None,
            "opening_low": None,
            "last_index_ltp": None,
            "last_notified_signal": None,
            "last_breakout_side": None,
            "last_breakout_time": None,
            "last_range_return_time": None,
            "latest_event": None,
            "source": "actual Kite NIFTY 50 Index",
            "breakout_source": "completed NIFTY Index 5-minute candle close",
            "storage": "Google Sheets",
        }

    latest_event = orb_sheet.get_latest_orb_event(trading_date)
    return {
        "strategy": "NIFTY_INDEX_ORB",
        "status": state.get("State") or "INITIALIZING",
        "trading_date": state.get("Trading Date"),
        "underlying": SYMBOL,
        "index_instrument": state.get("Index Instrument", SPOT_KEY),
        "index_token": state.get("Index Token"),
        "atm_spot": state.get("ATM Spot"),
        "atm_strike": state.get("ATM Strike"),
        "expiry": state.get("Expiry"),
        "ce_symbol": state.get("CE Symbol"),
        "pe_symbol": state.get("PE Symbol"),
        "opening_high": state.get("NIFTY Opening High"),
        "opening_low": state.get("NIFTY Opening Low"),
        "last_index_ltp": state.get("Last Index LTP"),
        "last_index_quote_time": state.get("Last Index Quote Time"),
        "last_processed_5m_candle": state.get(
            "Last Processed Index 5m Candle"
        ),
        "cycle_state": state.get("ORB Cycle State"),
        "last_breakout_side": state.get("Last Breakout Side"),
        "last_breakout_time": state.get("Last Breakout Time"),
        "last_breakout_ltp": state.get("Last Breakout LTP"),
        "last_range_return_time": state.get("Last Range Return Time"),
        "last_range_return_ltp": state.get("Last Range Return LTP"),
        "last_range_return_option_ltp": state.get(
            "Last Range Return Option LTP"
        ),
        "last_notified_signal": state.get("Last Notified Signal"),
        "opening_range_notification_sent": state.get(
            "Opening Range Notification Sent"
        ),
        "latest_event": latest_event,
        "source": "actual Kite NIFTY 50 Index",
        "breakout_source": "completed NIFTY Index 5-minute candle close",
        "storage": "Google Sheets",
    }


def get_wma_status():
    now = _now()
    state = orb_sheet.get_wma_state(_date_key(now)) or {}
    return {
        "strategy": "NIFTY_FUT_WMA_MACD_VOLUME",
        "status": (
            "ACTIVE" if state.get("Last Processed 15m Candle")
            else "WAITING_FOR_COMPLETED_CANDLES"
        ),
        "trading_date": _date_key(now),
        "instrument": WMA_SYMBOL,
        "timeframe": WMA_TIMEFRAME,
        "volume_minimum": WMA_VOLUME_MINIMUM,
        "last_processed_candle": state.get("Last Processed 15m Candle"),
        "last_notified_signal": state.get("Last Notified Signal"),
        "source": "actual Kite NIFTY futures candles",
        "storage": "Google Sheets",
    }


def initialize_db():
    """Legacy function name; initializes Google Sheets only."""
    orb_sheet.initialize()
    return True


def read_config():
    with _config_lock:
        return {
            "enabled": _config.enabled,
            "poll_seconds": _config.poll_seconds,
            "instrument": SYMBOL,
            "timeframe": "NIFTY Index completed 5m candle close",
            "mode": "NIFTY_INDEX_ORB_AND_NIFTY_FUT_WMA",
            "opening_time": "09:15",
            "opening_range_end": "09:30",
            "orb_breakout_source": "NIFTY Index completed 5-minute candle close",
            "orb_poll_seconds": _config.poll_seconds,
            "wma_instrument": WMA_SYMBOL,
            "wma_timeframe": WMA_TIMEFRAME,
            "wma_volume_minimum": WMA_VOLUME_MINIMUM,
            "excel_enabled": False,
            "postgresql_enabled": False,
            "storage": "Google Sheets",
        }


def save_config(data):
    global _config
    if not isinstance(data, dict):
        raise ValueError("Configuration must be a dictionary.")
    with _config_lock:
        _config = RecorderConfig(
            enabled=data.get("enabled", _config.enabled),
            poll_seconds=data.get("poll_seconds", _config.poll_seconds),
        )
        return read_config()


def save_expiry_only(expiry):
    return read_config()


# =====================================================================
# MONITOR
# =====================================================================

class TradeExcelRecorder:
    """Legacy class name retained for main.py compatibility."""

    def __init__(self):
        self._stop = threading.Event()
        self._thread = None
        self._last_error_log = {}

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        try:
            initialize_db()
        except Exception:
            log.exception("Unable to initialize strategy Google Sheets tabs.")
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="mm-orb-wma-recorder",
            daemon=True,
        )
        self._thread.start()
        log.info("MarketMind NIFTY Index ORB + WMA monitor started.")

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)
        log.info("MarketMind ORB + WMA monitor stopped.")

    def _run_orb(self, now):
        if now.time() < OPENING_END or now.time() >= MARKET_CLOSE:
            return False

        with _orb_process_lock:
            kite = shared.kite_client()
            state = _ensure_daily_state(kite, now)
            if not state:
                return False
            if not all(
                state.get(key) not in (None, "")
                for key in (
                    "NIFTY Opening High", "NIFTY Opening Low",
                    "ATM Strike", "Expiry",
                )
            ):
                return False
            state = _ensure_opening_notification(state, now)
            return _process_index_5m_candles(kite, state, now)

    def _run_wma(self, now):
        if now.time() < OPEN_TIME or now.time() >= MARKET_CLOSE:
            return False
        return _process_wma(now)

    def record_once(self):
        now = _now()
        if now.weekday() >= 5:
            return False
        if now.time() < OPEN_TIME or now.time() >= MARKET_CLOSE:
            return False

        worked = False
        try:
            worked = self._run_orb(now) or worked
            self._last_error_log.pop("orb", None)
        except Exception as exc:
            error_key = str(exc)
            if error_key != self._last_error_log.get("orb"):
                log.exception("NIFTY Index ORB cycle failed.")
                self._last_error_log["orb"] = error_key

        try:
            worked = self._run_wma(now) or worked
            self._last_error_log.pop("wma", None)
        except Exception as exc:
            error_key = str(exc)
            if error_key != self._last_error_log.get("wma"):
                log.exception("NIFTY futures WMA cycle failed.")
                self._last_error_log["wma"] = error_key

        try:
            orb_sheet.deliver_pending_events(limit=20)
            self._last_error_log.pop("delivery", None)
        except Exception as exc:
            error_key = str(exc)
            if error_key != self._last_error_log.get("delivery"):
                log.exception("Strategy Telegram event delivery failed.")
                self._last_error_log["delivery"] = error_key
        return worked

    def _run(self):
        while not self._stop.is_set():
            with _config_lock:
                enabled = _config.enabled
                poll_seconds = _config.poll_seconds
            if enabled:
                self.record_once()
            self._stop.wait(poll_seconds)


# =====================================================================
# SINGLETON + ROUTER COMPATIBILITY
# =====================================================================

trade_excel_recorder = TradeExcelRecorder()
router = APIRouter()


@router.get("/recorder-config")
def get_recorder_config():
    return read_config()


@router.post("/recorder-config")
def update_recorder_config(payload: dict):
    try:
        return save_config(payload)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.put("/recorder-config")
def replace_recorder_config(payload: dict):
    try:
        return save_config(payload)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/api/signals/atm-option-orb")
def atm_option_orb_status():
    try:
        return get_orb_status()
    except Exception:
        log.exception("Unable to read ORB status from Google Sheets.")
        raise HTTPException(
            status_code=503,
            detail="Google Sheets ORB status is temporarily unavailable.",
        ) from None


@router.get("/api/signals/wma")
def wma_signal_status():
    try:
        return get_wma_status()
    except Exception:
        log.exception("Unable to read WMA status from Google Sheets.")
        raise HTTPException(
            status_code=503,
            detail="Google Sheets WMA status is temporarily unavailable.",
        ) from None


def start_trade_excel_recorder():
    trade_excel_recorder.start()


def stop_trade_excel_recorder():
    trade_excel_recorder.stop()

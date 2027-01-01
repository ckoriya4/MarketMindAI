"""MarketMind AI NIFTY Index ORB + WMA signal monitor.

ORB:
- Actual NSE:NIFTY 50 Index data from Zerodha Kite.
- Opening range: completed 09:15-09:30 Index 15-minute candle.
- Breakout/return: completed Index 5-minute candle CLOSE only.
- CALL BUY above opening high; PUT BUY below opening low.
- One RETURN TO RANGE after each breakout; another breakout can follow.
- Actual listed ATM CE/PE contracts and actual Kite option prices.
- ORB state, events, and Telegram queue are stored in Google Sheets.

WMA:
- Actual NIFTY front-month futures completed 15-minute candles.
- WMA8/SMA8 and MACD(6,26,9) from chart_indicators.enrich().
- Both directional indicator conditions and volume >= 2,000,000 required.
- Previous candles are indicator warm-up only; only today's completed candles
  can create new WMA events.

Google Sheets is the strategy source of truth. No Excel/PostgreSQL strategy
storage and no synthetic market data.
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

ORB_CANDLE_SECONDS = 300
WMA_SYMBOL = "NIFTY_FUT"
WMA_TIMEFRAME = "15m"
WMA_CANDLE_SECONDS = 900
WMA_VOLUME_MINIMUM = 2_000_000

_config_lock = threading.RLock()
_instrument_lock = threading.RLock()
_nifty_index_token_cache = None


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


def _candle_is_valid(candle, include_volume=False):
    keys = ["open", "high", "low", "close"]
    if include_volume:
        keys.append("volume")
    if not all(_numeric(candle.get(key)) for key in keys):
        return False

    op = float(candle["open"])
    high = float(candle["high"])
    low = float(candle["low"])
    close = float(candle["close"])

    if min(op, high, low, close) <= 0:
        return False
    if high < max(op, close, low) or low > min(op, close):
        return False
    if include_volume and float(candle["volume"]) < 0:
        return False
    return True


# =====================================================================
# KITE INDEX DATA
# =====================================================================

def _get_nifty_index_token(kite):
    """Find and cache the actual NSE NIFTY 50 Index instrument token."""
    global _nifty_index_token_cache

    with _instrument_lock:
        if _nifty_index_token_cache:
            return int(_nifty_index_token_cache)

        rows = kite.instruments("NSE")
        for row in rows:
            trading_symbol = str(
                row.get("tradingsymbol") or ""
            ).strip().upper()
            name = str(row.get("name") or "").strip().upper()
            instrument_type = str(
                row.get("instrument_type") or ""
            ).strip().upper()

            if trading_symbol == "NIFTY 50" or (
                name == "NIFTY 50" and instrument_type == "INDICES"
            ):
                token = row.get("instrument_token")
                if token:
                    _nifty_index_token_cache = int(token)
                    return int(token)

    raise RuntimeError(
        "NIFTY 50 index token not found in Kite NSE instruments."
    )


def _get_live_spot(kite):
    """Get fresh actual NIFTY 50 Index LTP."""
    quote = kite.quote([SPOT_KEY]).get(SPOT_KEY, {})
    spot = quote.get("last_price")
    quote_time = _valid_quote_time(quote)

    if not _numeric(spot) or spot <= 0 or quote_time is None:
        raise RuntimeError("Fresh actual NIFTY Index LTP is unavailable.")
    return float(spot), quote_time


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
        if not _candle_is_valid(candle):
            continue

        return {
            "time": candle_time.isoformat(),
            "high": float(candle["high"]),
            "low": float(candle["low"]),
            "open": float(candle["open"]),
            "close": float(candle["close"]),
            "token": token,
        }
    return None


def _get_completed_index_5m_candles(kite, state, now):
    """Return actual completed Index 5m candles after 09:30."""
    token = int(state.get("Index Token") or _get_nifty_index_token(kite))
    start = _opening_end_datetime(now)

    candles = kite.historical_data(token, start, now, "5minute")
    now_epoch = now.timestamp()
    completed = []

    for candle in candles or []:
        candle_time = _as_ist(candle.get("date"))
        if candle_time < start:
            continue

        candle_epoch = int(candle_time.timestamp())
        # Kite candle timestamps are candle-start times. Exclude forming bars.
        if candle_epoch + ORB_CANDLE_SECONDS > now_epoch:
            continue
        if not _candle_is_valid(candle):
            continue

        completed.append({
            "time": candle_epoch,
            "time_iso": candle_time.isoformat(),
            "open": float(candle["open"]),
            "high": float(candle["high"]),
            "low": float(candle["low"]),
            "close": float(candle["close"]),
        })

    unique = {item["time"]: item for item in completed}
    return [unique[key] for key in sorted(unique)]


# =====================================================================
# ACTUAL ATM CONTRACT SELECTION
# =====================================================================

def _select_atm_contracts(kite, now, spot):
    """Select actual listed paired CE/PE contracts nearest to live spot."""
    rows = listed(kite, SYMBOL, now)
    expiries = sorted({
        shared.expiry_date(row["expiry"])
        for row in rows
        if row.get("expiry")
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

    paired = [
        strike for strike, pair in contracts.items()
        if "CE" in pair and "PE" in pair
    ]
    if not paired:
        raise RuntimeError("No paired CE/PE ATM contracts are listed by Kite.")

    atm_strike = min(paired, key=lambda strike: (abs(strike - spot), -strike))
    ce = contracts[atm_strike]["CE"]
    pe = contracts[atm_strike]["PE"]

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

def _ensure_daily_state(kite, now):
    """Create today's state only after the actual opening range is complete."""
    trading_date = _date_key(now)
    state = orb_sheet.get_state(trading_date)
    if state:
        return state
    if now.time() < OPENING_END:
        return None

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
        "Last Range Return Option LTP": "",
        # New state starts immediately before first eligible 5m candle.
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
        "NIFTY ORB state created. Date=%s Spot=%.2f ATM=%s "
        "Expiry=%s OpeningHigh=%.2f OpeningLow=%.2f",
        trading_date, spot, contracts["ATM Strike"],
        contracts["Expiry"], opening["high"], opening["low"],
    )
    return orb_sheet.get_state(trading_date) or state_data


def _make_opening_range_message(state, now, opening):
    return (
        "📊 MARKETMIND AI — NIFTY INDEX OPENING RANGE\n\n"
        f"Date: {now.strftime('%d-%m-%Y')}\n"
        f"Underlying: {SYMBOL}\n"
        f"Index: {state.get('Index Instrument', SPOT_KEY)}\n"
        f"NIFTY Spot at setup: {float(state['ATM Spot']):.2f}\n\n"
        f"ATM Strike: {state['ATM Strike']}\n"
        f"Expiry: {state['Expiry']}\n\n"
        f"Opening 15m Open: {opening['open']:.2f}\n"
        f"Opening 15m High: {float(state['NIFTY Opening High']):.2f}\n"
        f"Opening 15m Low: {float(state['NIFTY Opening Low']):.2f}\n"
        f"Opening 15m Close: {opening['close']:.2f}\n\n"
        f"CALL Option: {state['CE Symbol']}\n"
        f"PUT Option: {state['PE Symbol']}\n\n"
        "Opening range: actual NSE NIFTY 50 Index 09:15-09:30 "
        "15-minute Kite candle.\n"
        "Breakout/return: completed actual NIFTY Index 5-minute candle CLOSE."
    )


def _ensure_opening_notification(kite, state, now):
    flag = str(
        state.get("Opening Range Notification Sent") or ""
    ).strip().upper()
    if flag in ("TRUE", "YES", "1", "SENT"):
        return state

    opening = _get_index_opening_range(kite, now)
    if not opening:
        return state

    trading_date = _date_key(now)
    event_id = f"NIFTY-INDEX-ORB-OPENING-RANGE-{trading_date}"
    payload = {
        "event_type": "OPENING_RANGE_NOTIFICATION",
        "trading_date": trading_date,
        "event_time": _now().isoformat(),
        "underlying": SYMBOL,
        "index_instrument": SPOT_KEY,
        "nifty_spot": state.get("ATM Spot"),
        "opening_high": state.get("NIFTY Opening High"),
        "opening_low": state.get("NIFTY Opening Low"),
        "atm_strike": state.get("ATM Strike"),
        "expiry": state.get("Expiry"),
        "message": _make_opening_range_message(state, now, opening),
    }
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
# OPTION PRICING — LIVE QUOTE FOR CURRENT SIGNAL, HISTORICAL KITE CANDLE
# FOR A DELAYED/BACKLOGGED SIGNAL. NEVER USE TODAY'S LTP FOR AN OLD CANDLE.
# =====================================================================

def _option_quote(kite, state, option_type):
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


def _historical_option_candle_close(kite, state, option_type, candle_epoch):
    """Return the close of the matching actual Kite 5m option candle."""
    prefix = "CE" if option_type == "CE" else "PE"
    token = int(state[f"{prefix} Token"])
    candle_start = datetime.fromtimestamp(int(candle_epoch), IST)
    candle_end = candle_start + timedelta(seconds=ORB_CANDLE_SECONDS)

    rows = kite.historical_data(
        token, candle_start, candle_end, "5minute"
    )
    for row in rows or []:
        row_time = int(_as_ist(row.get("date")).timestamp())
        if row_time != int(candle_epoch):
            continue
        close = row.get("close")
        if _numeric(close) and close > 0:
            return float(close)
    raise RuntimeError(
        f"Historical Kite option candle unavailable for "
        f"{state[f'{prefix} Symbol']} at "
        f"{candle_start.strftime('%H:%M:%S')} IST; event will retry."
    )


def _option_price_for_signal(kite, state, option_type, candle_epoch, now):
    """Never substitute a current quote for an older completed signal."""
    candle_end_epoch = int(candle_epoch) + ORB_CANDLE_SECONDS
    signal_age = now.timestamp() - candle_end_epoch

    if -1 <= signal_age <= 90:
        try:
            price, quote_time = _option_quote(kite, state, option_type)
            return price, quote_time, "LIVE_KITE_LTP"
        except Exception:
            log.warning(
                "Fresh option quote unavailable for recent ORB event; "
                "trying matching historical Kite candle.",
                exc_info=True,
            )

    price = _historical_option_candle_close(
        kite, state, option_type, candle_epoch
    )
    return price, candle_end_epoch, "HISTORICAL_KITE_5M_CLOSE"


# =====================================================================
# ORB TELEGRAM MESSAGES
# =====================================================================

def _make_orb_message(
    action, option_type, state, opening_high, opening_low,
    option_ltp, spot, signal_time, price_source,
):
    option_name = _format_option_name(
        SYMBOL, state["Expiry"], state["ATM Strike"], option_type
    )
    source_text = (
        "Actual Kite option LTP"
        if price_source == "LIVE_KITE_LTP"
        else "Actual Kite historical option 5-minute candle close"
    )
    # Same rule as auto_paper_trading: one strike ITM at the breakout close.
    atm_now = int(spot / 50 + 0.5) * 50
    itm_strike = atm_now - 50 if option_type == "CE" else atm_now + 50
    return (
        "🚨 MARKETMIND AI — NIFTY INDEX ORB SIGNAL\n\n"
        f"Signal: {action}\n"
        f"Underlying: {SYMBOL}\n"
        f"Index: {SPOT_KEY}\n"
        f"Reference ATM Strike: {state['ATM Strike']}\n"
        f"Auto Trade ITM Strike: {itm_strike} {option_type}\n"
        f"Option: {option_name}\n"
        f"Option Symbol: {state[f'{option_type} Symbol']}\n"
        f"Type: {'CALL' if option_type == 'CE' else 'PUT'}\n"
        f"Expiry: {state['Expiry']}\n\n"
        f"NIFTY Opening 15m High: {opening_high:.2f}\n"
        f"NIFTY Opening 15m Low: {opening_low:.2f}\n"
        f"Breakout 5m Candle Close: {spot:.2f}\n"
        f"Option Premium: ₹{option_ltp:.2f}\n"
        f"Option Price Source: {source_text}\n"
        f"Signal Candle Time: {signal_time.strftime('%d-%m-%Y %H:%M:%S IST')}\n\n"
        "Signal rule: completed NIFTY Index 5-minute candle CLOSE outside "
        "the 09:15-09:30 opening range."
    )


def _make_range_return_message(
    state, previous_signal, option_type, spot,
    opening_high, opening_low, option_ltp, candle_time, price_source,
):
    event_time_ist = _as_ist(candle_time)
    option_name = _format_option_name(
        SYMBOL, state["Expiry"], state["ATM Strike"], option_type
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
        f"Option Premium at Return: ₹{option_ltp:.2f}\n"
        f"Option Price Source: {price_source}\n\n"
        f"NIFTY 5m Candle Close: {spot:.2f}\n"
        f"Opening 15m High: {opening_high:.2f}\n"
        f"Opening 15m Low: {opening_low:.2f}\n\n"
        f"Return Candle Time: {event_time_ist.strftime('%d-%m-%Y %H:%M:%S IST')}\n\n"
        "A completed NIFTY Index 5-minute candle closed back inside "
        "the morning opening range."
    )


# =====================================================================
# ORB 5-MINUTE CANDLE STATE MACHINE
# =====================================================================

def _process_index_5m_candles(kite, state, now):
    """Process every completed Index 5m candle once, in chronological order."""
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

    # Migration for an existing state with a missing cursor: start from
    # 09:30, not from the latest candle, so today's missed events can replay.
    if last_processed <= 0:
        last_processed = int(_opening_end_datetime(now).timestamp()) - 1

    cycle_state = str(
        state.get("ORB Cycle State") or "WAITING_FOR_BREAKOUT"
    ).strip().upper()
    if cycle_state not in ("WAITING_FOR_BREAKOUT", "BREAKOUT_ACTIVE"):
        cycle_state = "WAITING_FOR_BREAKOUT"

    processed_any = False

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
            if close > opening_high:
                breakout_side, option_type, action = (
                    "MORNING_HIGH", "CE", "CALL BUY"
                )
            elif close < opening_low:
                breakout_side, option_type, action = (
                    "MORNING_LOW", "PE", "PUT BUY"
                )
            else:
                breakout_side = option_type = action = None

            if breakout_side:
                option_price, option_price_time, price_source = (
                    _option_price_for_signal(
                        kite, state, option_type, candle_epoch, now
                    )
                )
                event_id = (
                    f"NIFTY-INDEX-ORB-{trading_date}-"
                    f"{candle_epoch}-{breakout_side}"
                )
                message = _make_orb_message(
                    action, option_type, state, opening_high, opening_low,
                    option_price, close, candle_dt, price_source,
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
                    "Buy Price": option_price,
                    "Option LTP": option_price,
                    "Option Price Source": price_source,
                    "NIFTY Spot": close,
                    "Option Quote Time": _event_time(option_price_time),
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
                    "option_ltp": option_price,
                    "option_price_source": price_source,
                    "option_quote_time": _event_time(option_price_time),
                    "breakout_candle_time": candle_dt.isoformat(),
                    "breakout_candle_close": close,
                    "message": message,
                    "history": history,
                }

                # Queue first. The event ID makes retries idempotent.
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
                    "NIFTY 5m breakout queued: %s close=%.2f "
                    "opening_high=%.2f opening_low=%.2f option=%s "
                    "premium=%.2f price_source=%s event_id=%s",
                    action, close, opening_high, opening_low,
                    state[f"{option_type} Symbol"], option_price,
                    price_source, event_id,
                )

        elif cycle_state == "BREAKOUT_ACTIVE":
            # Inclusive range: close exactly at either boundary is a return.
            if opening_low <= close <= opening_high:
                previous_side = str(
                    state.get("Last Breakout Side") or ""
                ).strip().upper()
                if previous_side not in ("MORNING_HIGH", "MORNING_LOW"):
                    raise RuntimeError(
                        "Cannot identify previous ORB option side for return."
                    )

                option_type = "CE" if previous_side == "MORNING_HIGH" else "PE"
                previous_signal = "CALL BUY" if option_type == "CE" else "PUT BUY"
                breakout_event_id = str(
                    state.get("Last ORB Event ID") or ""
                ).strip()

                option_price, option_price_time, price_source = (
                    _option_price_for_signal(
                        kite, state, option_type, candle_epoch, now
                    )
                )
                event_id = (
                    f"NIFTY-INDEX-ORB-RETURN-{trading_date}-"
                    f"{candle_epoch}-{previous_side}"
                )
                message = _make_range_return_message(
                    state, previous_signal, option_type, close,
                    opening_high, opening_low, option_price,
                    candle_dt, price_source,
                )
                history = {
                    "Event ID": event_id,
                    "Breakout Event ID": breakout_event_id,
                    "Trading Date": trading_date,
                    "Signal Time": candle_dt.isoformat(),
                    "Action": "RETURN TO RANGE",
                    "Previous Signal": previous_signal,
                    "Option Type": option_type,
                    "ATM Strike": state["ATM Strike"],
                    "Expiry": state["Expiry"],
                    "Trading Symbol": state[f"{option_type} Symbol"],
                    "Option LTP": option_price,
                    "Option Price Source": price_source,
                    "NIFTY Spot": close,
                    "Opening High": opening_high,
                    "Opening Low": opening_low,
                    "Return Candle Time": candle_dt.isoformat(),
                    "Option Quote Time": _event_time(option_price_time),
                }
                payload = {
                    "event_type": "RETURN_TO_RANGE",
                    "trading_date": trading_date,
                    "event_time": candle_dt.isoformat(),
                    "previous_signal": previous_signal,
                    "breakout_event_id": breakout_event_id,
                    "underlying": SYMBOL,
                    "index_instrument": SPOT_KEY,
                    "nifty_spot": close,
                    "opening_high": opening_high,
                    "opening_low": opening_low,
                    "atm_strike": state["ATM Strike"],
                    "expiry": state["Expiry"],
                    "option_type": option_type,
                    "trading_symbol": state[f"{option_type} Symbol"],
                    "option_ltp": option_price,
                    "option_price_source": price_source,
                    "option_quote_time": _event_time(option_price_time),
                    "return_candle_time": candle_dt.isoformat(),
                    "return_candle_close": close,
                    "message": message,
                    "history": history,
                }
                orb_sheet.queue_event(event_id, payload)

                cycle_state = "WAITING_FOR_BREAKOUT"
                updates.update({
                    "ORB Cycle State": cycle_state,
                    "Last Range Return Time": candle_dt.isoformat(),
                    "Last Range Return LTP": close,
                    "Last Range Return Option LTP": option_price,
                    "Last Notified Signal": "RETURN TO RANGE",
                    "Last ORB Event ID": event_id,
                    "State": "READY",
                })
                log.info(
                    "NIFTY returned inside range: close=%.2f option=%s "
                    "premium=%.2f source=%s event_id=%s breakout_event_id=%s",
                    close, state[f"{option_type} Symbol"], option_price,
                    price_source, event_id, breakout_event_id,
                )

        # Commit cursor/state only after the required event has been queued.
        orb_sheet.save_state(trading_date, updates)
        state.update(updates)
        state["ORB Cycle State"] = cycle_state
        last_processed = candle_epoch
        processed_any = True

    return processed_any


# =====================================================================
# WMA HELPERS
# =====================================================================

def _completed_15m_candles(now):
    """Fetch actual NIFTY_FUT chart candles and retain completed bars."""
    from .chart_service import get_chart_data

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
    now_epoch = now.timestamp()
    for candle in raw_candles:
        candle_epoch = candle.get("time")
        if not _numeric(candle_epoch):
            continue
        candle_epoch = int(candle_epoch)
        if candle_epoch + WMA_CANDLE_SECONDS > now_epoch:
            continue
        if not _candle_is_valid(candle, include_volume=True):
            continue

        completed.append({
            "time": candle_epoch,
            "open": float(candle["open"]),
            "high": float(candle["high"]),
            "low": float(candle["low"]),
            "close": float(candle["close"]),
            "volume": float(candle["volume"]),
        })

    unique = {item["time"]: item for item in completed}
    return [unique[key] for key in sorted(unique)], int(instrument_token), instrument


def _indicator_value(enriched, *names):
    if not isinstance(enriched, dict):
        return None
    sources = [
        enriched.get("indicators"),
        enriched.get("latest_tick"),
        enriched,
    ]
    for source in sources:
        if not isinstance(source, dict):
            continue
        for name in names:
            value = source.get(name)
            if _numeric(value):
                return float(value)
    return None


def _calculate_completed_wma_indicators(candles):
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

    # macd is a descriptive label in chart_indicators; macd_value is numeric.
    values = {
        "wma8": _indicator_value(result, "wma8"),
        "sma8": _indicator_value(result, "ma8"),
        "macd_line": _indicator_value(result, "macd_value"),
        "macd_signal": _indicator_value(result, "macd_signal"),
    }
    if any(value is None for value in values.values()):
        raise RuntimeError(
            "Completed-candle WMA/MACD values unavailable; "
            "actual Kite warm-up history may be insufficient."
        )
    return values


def _wma_action(values, volume):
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
    """Use previous candles for warm-up; process today's completed bars only."""
    trading_date = _date_key(now)
    candles, instrument_token, instrument = _completed_15m_candles(now)

    if len(candles) < 34:
        log.info(
            "WMA waiting for indicator warm-up. Completed candles=%s",
            len(candles),
        )
        return False

    today_candles = [
        candle for candle in candles
        if datetime.fromtimestamp(candle["time"], IST).date() == now.date()
    ]
    if not today_candles:
        return False

    state = orb_sheet.get_wma_state(trading_date) or {}
    try:
        last_processed = int(float(
            state.get("Last Processed 15m Candle") or 0
        ))
    except (TypeError, ValueError):
        last_processed = 0

    # Existing state with no cursor: today's earlier bars are deliberately
    # treated as warm-up/initialization, not replayed as new alerts.
    if last_processed <= 0:
        last_processed = today_candles[0]["time"] - 1

    previous_signal = str(
        state.get("Last Notified Signal") or ""
    ).strip().upper()
    processed = False

    for candle in today_candles:
        candle_epoch = candle["time"]
        if candle_epoch <= last_processed:
            continue

        history_candles = [
            item for item in candles if item["time"] <= candle_epoch
        ]
        if len(history_candles) < 34:
            last_processed = candle_epoch
            orb_sheet.save_wma_state(
                trading_date,
                {
                    "Last Processed 15m Candle": last_processed,
                    "Last Notified Signal": previous_signal,
                },
            )
            processed = True
            continue

        values = _calculate_completed_wma_indicators(history_candles)
        action = _wma_action(values, candle["volume"])

        if action and action != previous_signal:
            event_id = (
                f"NIFTY-FUT-WMA-{trading_date}-"
                f"{candle_epoch}-{action.replace(' ', '-')}"
            )
            candle_time = datetime.fromtimestamp(candle_epoch, IST)
            wma_gap = values["wma8"] - values["sma8"]
            macd_gap = values["macd_line"] - values["macd_signal"]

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
                "WMA8": values["wma8"],
                "SMA8": values["sma8"],
                "WMA8 - SMA8": wma_gap,
                "MACD Line": values["macd_line"],
                "MACD Signal": values["macd_signal"],
                "MACD Line - Signal": macd_gap,
                "Volume": candle["volume"],
            }
            payload = {
                "event_type": "WMA_SIGNAL",
                "trading_date": trading_date,
                "event_time": candle_time.isoformat(),
                "action": action,
                "instrument": instrument,
                "instrument_token": instrument_token,
                "message": _make_wma_message(
                    action, candle, values, instrument
                ),
                "history": history,
            }

            orb_sheet.queue_event(event_id, payload)
            previous_signal = action
            log.info(
                "WMA signal queued. Action=%s Candle=%s EventID=%s",
                action, candle_epoch, event_id,
            )

        last_processed = candle_epoch
        orb_sheet.save_wma_state(
            trading_date,
            {
                "Last Processed 15m Candle": last_processed,
                "Last Notified Signal": previous_signal,
            },
        )
        processed = True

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
        "latest_event": orb_sheet.get_latest_orb_event(trading_date),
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
            "orb_breakout_source": (
                "NIFTY Index completed 5-minute candle close"
            ),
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
    # Expiry is automatically selected from actual Kite contracts.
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
        kite = shared.kite_client()
        state = _ensure_daily_state(kite, now)
        if not state:
            return False

        required = (
            "NIFTY Opening High", "NIFTY Opening Low",
            "ATM Strike", "Expiry", "CE Token", "PE Token",
        )
        if not all(state.get(key) not in (None, "") for key in required):
            return False

        state = _ensure_opening_notification(kite, state, now)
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

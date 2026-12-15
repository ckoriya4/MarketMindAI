"""MarketMind AI ORB + WMA completed-candle signal monitor.

Legacy TradeExcelRecorder name retained for main.py compatibility.
No Excel files are created or modified.
No PostgreSQL is used for ORB/WMA strategy state.

ORB:
- Actual NIFTY 09:15 opening spot.
- Actual listed paired ATM CE/PE contracts.
- Actual 09:15-09:30 option opening candles.
- One daily opening-range notification.
- Completed 5-minute option candles only.
- CE and PE independently track breakout/return cycles.
- A close above opening high OR below opening low is a breakout.
- CE breakout => CALL BUY; PE breakout => PUT BUY.
- A later completed candle closing inside the opening range sends RETURN TO RANGE.
- Further breakouts after a return can trigger fresh signals.

WMA:
- Actual NIFTY front-month futures.
- Actual completed 15-minute Kite candles only.
- WMA8/SMA8 and MACD(6,26,9) from chart_indicators.enrich().
- CALL and PUT require all confirmed conditions together.
- Volume must be at least 2,000,000.
- Separate Google Sheets state and history.

Telegram event delivery and strategy history use Google Sheets.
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
SIGNAL_CANDLE_SECONDS = 5 * 60
WMA_CANDLE_SECONDS = 15 * 60

WMA_SYMBOL = "NIFTY_FUT"
WMA_TIMEFRAME = "15m"
WMA_VOLUME_MINIMUM = 2_000_000

_config_lock = threading.RLock()


class RecorderConfig:
    def __init__(self, enabled=True, poll_seconds=POLL_SECONDS):
        self.enabled = bool(enabled)
        self.poll_seconds = max(3, min(30, int(poll_seconds)))


_config = RecorderConfig()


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


def _format_option_name(underlying, expiry, strike, option_type):
    """Return a readable option name for Telegram messages and sheet history."""
    expiry_text = str(expiry).strip()
    try:
        expiry_date = datetime.fromisoformat(
            expiry_text.replace("Z", "+00:00")
        )
    except ValueError:
        expiry_date = datetime.strptime(expiry_text[:10], "%d-%m-%Y")

    option_label = {
        "CE": "CALL",
        "PE": "PUT",
    }.get(str(option_type).strip().upper())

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


def _as_ist(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))

    if not isinstance(value, datetime):
        raise ValueError("Invalid Kite candle timestamp.")

    if value.tzinfo is None:
        return value.replace(tzinfo=IST)

    return value.astimezone(IST)


def _epoch(value):
    return int(_as_ist(value).timestamp())


def _valid_quote_time(quote):
    try:
        timestamp = shared.provider_time(quote.get("timestamp"))

        if timestamp is None:
            return None

        age = _now().timestamp() - float(timestamp)

        if age < -5 or age > 90:
            return None

        return float(timestamp)

    except Exception:
        return None


# =====================================================================
# ORB HELPERS
# =====================================================================

def _get_live_spot(kite):
    response = kite.quote([SPOT_KEY])
    quote = response.get(SPOT_KEY, {})

    spot = quote.get("last_price")
    quote_time = _valid_quote_time(quote)

    if not _numeric(spot) or spot <= 0 or quote_time is None:
        raise RuntimeError("Fresh actual NIFTY spot quote is unavailable.")

    return float(spot), quote_time


def _get_nifty_index_token(kite):
    rows = kite.instruments("NSE")

    for row in rows:
        trading_symbol = str(
            row.get("tradingsymbol") or ""
        ).strip().upper()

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


def _get_opening_spot(kite, now):
    """Recover actual 09:15 NIFTY spot candle open."""
    token = _get_nifty_index_token(kite)

    start = datetime.combine(
        now.date(),
        OPEN_TIME,
    ).replace(tzinfo=IST)

    end = start + timedelta(minutes=1)

    candles = kite.historical_data(
        token,
        start,
        end,
        "minute",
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


def _select_atm_contracts(kite, now, opening_spot):
    """Select actual paired CE/PE contracts for nearest expiry."""
    rows = listed(kite, SYMBOL, now)

    expiries = sorted({
        shared.expiry_date(row["expiry"])
        for row in rows
        if row.get("expiry")
    })

    if not expiries:
        raise RuntimeError(
            "No active NIFTY option expiry returned by Kite."
        )

    selected_expiry = expiries[0]
    contracts = {}

    for row in rows:
        if shared.expiry_date(row["expiry"]) != selected_expiry:
            continue

        if row.get("instrument_type") not in ("CE", "PE"):
            continue

        strike = float(row["strike"])
        contracts.setdefault(strike, {})[
            row["instrument_type"]
        ] = row

    paired_strikes = [
        strike
        for strike, pair in contracts.items()
        if "CE" in pair and "PE" in pair
    ]

    if not paired_strikes:
        raise RuntimeError(
            "No paired CE/PE ATM contracts are listed by Kite."
        )

    atm_strike = min(
        paired_strikes,
        key=lambda strike: (abs(strike - opening_spot), -strike),
    )

    ce = contracts[atm_strike]["CE"]
    pe = contracts[atm_strike]["PE"]

    return {
        "Symbol": SYMBOL,
        "ATM Spot": opening_spot,
        "ATM Strike": atm_strike,
        "Expiry": selected_expiry.isoformat(),
        "CE Symbol": ce["tradingsymbol"],
        "CE Token": int(ce["instrument_token"]),
        "CE Exchange": ce.get("exchange") or EXCHANGE,
        "PE Symbol": pe["tradingsymbol"],
        "PE Token": int(pe["instrument_token"]),
        "PE Exchange": pe.get("exchange") or EXCHANGE,
        "Opening Candle Start": datetime.combine(
            now.date(), OPEN_TIME
        ).replace(tzinfo=IST).isoformat(),
        "Opening Candle End": datetime.combine(
            now.date(), OPENING_END
        ).replace(tzinfo=IST).isoformat(),
        "State": "WAITING_FOR_OPENING_CANDLES",
    }


def _historical(kite, token, start, end, interval):
    candles = kite.historical_data(
        int(token),
        start,
        end,
        interval,
    )

    if not isinstance(candles, list):
        raise RuntimeError(
            "Kite historical candle response is invalid."
        )

    return candles


def _find_opening_candle(kite, token, now):
    start = datetime.combine(
        now.date(), OPEN_TIME
    ).replace(tzinfo=IST)

    end = datetime.combine(
        now.date(), OPENING_END
    ).replace(tzinfo=IST)

    candles = _historical(
        kite,
        token,
        start,
        end,
        "15minute",
    )

    for candle in candles:
        candle_time = _as_ist(candle.get("date"))

        if candle_time.hour == 9 and candle_time.minute == 15:
            high = candle.get("high")
            low = candle.get("low")

            if (
                _numeric(high)
                and _numeric(low)
                and high > 0
                and low > 0
                and high >= low
            ):
                return {
                    "time": candle_time.isoformat(),
                    "high": float(high),
                    "low": float(low),
                }

    return None


def _ensure_daily_state(kite, now):
    trading_date = _date_key(now)
    state = orb_sheet.get_state(trading_date)

    if state:
        return state

    if now.time() < OPEN_TIME:
        return None

    opening_spot = _get_opening_spot(kite, now)

    contracts = _select_atm_contracts(
        kite,
        now,
        opening_spot,
    )

    orb_sheet.save_state(trading_date, contracts)

    log.info(
        "ORB contracts selected. Date=%s Spot=%.2f Strike=%s Expiry=%s",
        trading_date,
        opening_spot,
        contracts["ATM Strike"],
        contracts["Expiry"],
    )

    return orb_sheet.get_state(trading_date)


def _make_opening_range_message(state, now):
    return (
        "📊 MARKETMIND AI — NIFTY ATM OPENING RANGE\n\n"
        f"Date: {now.strftime('%d-%m-%Y')}\n"
        f"ATM Spot at 09:15: {float(state['ATM Spot']):.2f}\n"
        f"ATM Strike: {state['ATM Strike']}\n"
        f"Expiry: {state['Expiry']}\n\n"
        f"CE: {_format_option_name(SYMBOL, state['Expiry'], state['ATM Strike'], 'CE')}\n"
        f"CE Opening High: {float(state['CE Opening High']):.2f}\n"
        f"CE Opening Low: {float(state['CE Opening Low']):.2f}\n\n"
        f"PE: {_format_option_name(SYMBOL, state['Expiry'], state['ATM Strike'], 'PE')}\n"
        f"PE Opening High: {float(state['PE Opening High']):.2f}\n"
        f"PE Opening Low: {float(state['PE Opening Low']):.2f}\n\n"
        "Opening range: Actual Kite 09:15–09:30 option candles.\n"
        "Breakout monitoring: Completed 5-minute candles only."
    )


def _ensure_opening_boundaries(kite, now, state):
    if (
        state.get("CE Opening High")
        and state.get("CE Opening Low")
        and state.get("PE Opening High")
        and state.get("PE Opening Low")
    ):
        updated_state = state
    else:
        if now.time() < OPENING_END:
            return state

        ce_open = _find_opening_candle(
            kite,
            state["CE Token"],
            now,
        )

        pe_open = _find_opening_candle(
            kite,
            state["PE Token"],
            now,
        )

        if not ce_open or not pe_open:
            log.warning(
                "ORB opening candles unavailable. CE=%s PE=%s",
                bool(ce_open),
                bool(pe_open),
            )
            return state

        trading_date = _date_key(now)

        updates = {
            "CE Opening High": ce_open["high"],
            "CE Opening Low": ce_open["low"],
            "PE Opening High": pe_open["high"],
            "PE Opening Low": pe_open["low"],
            "State": "READY",
        }

        orb_sheet.save_state(trading_date, updates)

        log.info(
            "ORB opening range saved. CE %.2f/%.2f PE %.2f/%.2f",
            ce_open["high"],
            ce_open["low"],
            pe_open["high"],
            pe_open["low"],
        )

        updated_state = orb_sheet.get_state(trading_date) or {
            **state,
            **updates,
        }

    sent_flag = str(
        updated_state.get("Opening Range Notification Sent") or ""
    ).strip().upper()

    if sent_flag not in ("TRUE", "YES", "1", "SENT"):
        event_id = f"NIFTY-ATM-ORB-OPENING-RANGE-{_date_key(now)}"

        payload = {
            "event_type": "OPENING_RANGE",
            "trading_date": _date_key(now),
            "message": _make_opening_range_message(
                updated_state,
                now,
            ),
        }

        orb_sheet.queue_event(event_id, payload)

        orb_sheet.save_state(
            _date_key(now),
            {"Opening Range Notification Sent": "TRUE"},
        )

        updated_state["Opening Range Notification Sent"] = "TRUE"

    return updated_state


def _option_quote(kite, state, option_type):
    prefix = "CE" if option_type == "CE" else "PE"
    exchange = state[f"{prefix} Exchange"]
    tradingsymbol = state[f"{prefix} Symbol"]
    key = f"{exchange}:{tradingsymbol}"

    quote = kite.quote([key]).get(key, {})
    ltp = quote.get("last_price")
    quote_time = _valid_quote_time(quote)

    if not _numeric(ltp) or ltp <= 0 or quote_time is None:
        raise RuntimeError(
            f"Fresh actual Kite LTP unavailable for {tradingsymbol}."
        )

    return float(ltp), quote_time


def _completed_5m_candles(kite, token, now):
    start = datetime.combine(
        now.date(), OPENING_END
    ).replace(tzinfo=IST)

    candles = _historical(
        kite,
        token,
        start,
        now,
        "5minute",
    )

    completed = []

    for candle in candles:
        candle_time = _as_ist(candle.get("date"))
        candle_epoch = int(candle_time.timestamp())

        close = candle.get("close")
        high = candle.get("high")
        low = candle.get("low")

        if not all(_numeric(v) for v in (close, high, low)):
            continue

        if close <= 0 or high <= 0 or low <= 0 or high < low:
            continue

        if candle_epoch + SIGNAL_CANDLE_SECONDS > now.timestamp():
            continue

        completed.append({
            "time": candle_epoch,
            "time_ist": candle_time,
            "close": float(close),
            "high": float(high),
            "low": float(low),
        })

    unique = {item["time"]: item for item in completed}

    return [unique[key] for key in sorted(unique)]


def _make_orb_message(
    action,
    option_type,
    state,
    candle,
    opening_high,
    opening_low,
    option_ltp,
    spot,
):
    return (
        "🚨 MARKETMIND AI — ATM OPTION ORB\n\n"
        f"Signal: {action}\n"
        f"Underlying: {SYMBOL}\n"
        f"Buy Strike: {state['ATM Strike']}\n"
        f"Option: {_format_option_name(SYMBOL, state['Expiry'], state['ATM Strike'], option_type)}\n"
        f"Type: {'CALL' if option_type == 'CE' else 'PUT'}\n"
        f"Expiry: {state['Expiry']}\n\n"
        f"Opening 15m High: {opening_high:.2f}\n"
        f"Opening 15m Low: {opening_low:.2f}\n"
        f"Breakout 5m Close: {candle['close']:.2f}\n"
        f"Buy Price: {option_ltp:.2f}\n"
        f"NIFTY Spot: {spot:.2f}\n"
        f"Candle Time: {candle['time_ist'].strftime('%d-%m-%Y %H:%M:%S IST')}"
    )


def _make_range_return_message(
    option_type,
    state,
    candle,
    opening_high,
    opening_low,
):
    option_name = _format_option_name(
        SYMBOL,
        state["Expiry"],
        state["ATM Strike"],
        option_type,
    )

    return (
        "🔄 MARKETMIND AI — RETURN TO RANGE\n\n"
        "Signal: RETURN TO RANGE\n"
        "Underlying: NIFTY\n"
        f"Buy Strike: {state['ATM Strike']}\n"
        f"Option: {option_name}\n"
        f"Type: {'CALL' if option_type == 'CE' else 'PUT'}\n"
        f"Expiry: {state['Expiry']}\n\n"
        f"Morning Opening High: {opening_high:.2f}\n"
        f"Morning Opening Low: {opening_low:.2f}\n"
        f"5m Candle Close: {candle['close']:.2f}\n\n"
        "Market has returned to the morning opening range."
    )


def _process_option(kite, state, option_type, now):
    prefix = "CE" if option_type == "CE" else "PE"
    token = int(state[f"{prefix} Token"])

    opening_high = float(state[f"{prefix} Opening High"])
    opening_low = float(state[f"{prefix} Opening Low"])

    if opening_high <= opening_low:
        raise RuntimeError(
            f"Invalid {option_type} opening range."
        )

    candles = _completed_5m_candles(kite, token, now)

    last_key = f"{prefix} Last Processed 5m Candle"
    cycle_key = f"{prefix} Cycle State"
    breakout_key = f"{prefix} Last Breakout Candle"
    return_key = f"{prefix} Last Range Return Candle"
    side_key = f"{prefix} Last Breakout Side"
    ltp_key = f"{prefix} Last LTP"

    last_processed = state.get(last_key)

    try:
        last_processed = int(float(last_processed))
    except (TypeError, ValueError):
        last_processed = 0

    cycle_state = str(
        state.get(cycle_key) or "WAITING_FOR_BREAKOUT"
    ).strip().upper()

    if cycle_state not in (
        "WAITING_FOR_BREAKOUT",
        "BREAKOUT_ACTIVE",
    ):
        cycle_state = "WAITING_FOR_BREAKOUT"

    trading_date = _date_key(now)

    for candle in candles:
        candle_epoch = candle["time"]

        if candle_epoch <= last_processed:
            continue

        close = candle["close"]

        updates = {
            last_key: candle_epoch,
        }

        if cycle_state == "BREAKOUT_ACTIVE":
            returned_inside = (
                opening_low <= close <= opening_high
            )

            if returned_inside:
                event_id = (
                    f"NIFTY-ATM-ORB-RETURN-"
                    f"{trading_date}-{option_type}-{candle_epoch}"
                )

                message = _make_range_return_message(
                    option_type,
                    state,
                    candle,
                    opening_high,
                    opening_low,
                )

                payload = {
                    "event_type": "ORB_RANGE_RETURN",
                    "trading_date": trading_date,
                    "message": message,
                    "history": {
                        "Event ID": event_id,
                        "Trading Date": trading_date,
                        "Option Type": option_type,
                        "ATM Strike": state["ATM Strike"],
                        "Expiry": state["Expiry"],
                        "Return Candle Time": (
                            candle["time_ist"].isoformat()
                        ),
                        "Return Candle Close": close,
                        "Opening High": opening_high,
                        "Opening Low": opening_low,
                    },
                }

                orb_sheet.queue_event(
                    event_id,
                    payload,
                )

                cycle_state = "WAITING_FOR_BREAKOUT"

                updates[cycle_key] = cycle_state
                updates[return_key] = candle_epoch

                log.info(
                    "ORB returned to range. Option=%s Candle=%s",
                    option_type,
                    candle_epoch,
                )

        else:
            breakout_side = None

            if close > opening_high:
                breakout_side = "MORNING_HIGH"
            elif close < opening_low:
                breakout_side = "MORNING_LOW"

            if breakout_side:
                action = (
                    "CALL BUY"
                    if option_type == "CE"
                    else "PUT BUY"
                )

                option_ltp, _ = _option_quote(
                    kite,
                    state,
                    option_type,
                )

                spot, _ = _get_live_spot(kite)

                event_id = (
                    f"NIFTY-ATM-ORB-{trading_date}-"
                    f"{option_type}-{candle_epoch}-"
                    f"{breakout_side}-{action.replace(' ', '-')}"
                )

                message = _make_orb_message(
                    action,
                    option_type,
                    state,
                    candle,
                    opening_high,
                    opening_low,
                    option_ltp,
                    spot,
                )

                option_name = _format_option_name(
                    SYMBOL,
                    state["Expiry"],
                    state["ATM Strike"],
                    option_type,
                )

                history = {
                    "Event ID": event_id,
                    "Trading Date": trading_date,
                    "Signal Time": _now().isoformat(),
                    "Action": action,
                    "Option Type": option_type,
                    "ATM Strike": state["ATM Strike"],
                    "Expiry": state["Expiry"],
                    "Trading Symbol": option_name,
                    "Opening High": opening_high,
                    "Opening Low": opening_low,
                    "Breakout Side": breakout_side,
                    "Breakout Candle Time": candle["time_ist"].isoformat(),
                    "Breakout Candle Close": close,
                    "Buy Price": option_ltp,
                    "Option LTP": option_ltp,
                    "NIFTY Spot": spot,
                }

                payload = {
                    "event_type": "ORB_SIGNAL",
                    "trading_date": trading_date,
                    "message": message,
                    "history": history,
                }

                orb_sheet.queue_event(event_id, payload)

                cycle_state = "BREAKOUT_ACTIVE"

                updates.update({
                    cycle_key: cycle_state,
                    breakout_key: candle_epoch,
                    side_key: breakout_side,
                    ltp_key: option_ltp,
                    "Last Notified Signal": action,
                })

                log.info(
                    "ORB breakout event created. Action=%s Option=%s "
                    "Side=%s Candle=%s",
                    action,
                    option_type,
                    breakout_side,
                    candle_epoch,
                )

        updates[cycle_key] = cycle_state

        orb_sheet.save_state(
            trading_date,
            updates,
        )

        state.update(updates)
        last_processed = candle_epoch

    return True


# =====================================================================
# WMA HELPERS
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
        raise RuntimeError(
            f"Unexpected WMA futures instrument: {instrument}"
        )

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

        if not all(
            _numeric(v)
            for v in (open_price, high, low, close, volume)
        ):
            continue

        if (
            open_price <= 0
            or high <= 0
            or low <= 0
            or close <= 0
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

    unique = {candle["time"]: candle for candle in completed}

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
    """Use the existing chart_indicators.enrich calculation."""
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
        result,
        "macd",
        "macd_line",
        "macdLine",
        "MACD",
    )

    macd_signal = _indicator_value(
        result,
        "macd_signal",
        "macdSignal",
        "signal",
        "MACD Signal",
    )

    if any(
        value is None
        for value in (wma8, sma8, macd_line, macd_signal)
    ):
        raise RuntimeError(
            "Completed-candle WMA/MACD indicator values are not available. "
            "Check chart_indicators.enrich() output keys and warm-up history."
        )

    return {
        "wma8": wma8,
        "sma8": sma8,
        "macd_line": macd_line,
        "macd_signal": macd_signal,
    }


def _make_wma_message(action, candle, values, instrument):
    wma_gap = values["wma8"] - values["sma8"]
    macd_gap = values["macd_line"] - values["macd_signal"]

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
        f"Candle Time: "
        f"{datetime.fromtimestamp(candle['time'], IST).strftime('%d-%m-%Y %H:%M:%S IST')}\n\n"
        "All WMA, MACD and volume conditions matched.\n"
        "Source: Actual Kite NIFTY futures completed candles."
    )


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

        action = _wma_action(
            indicator_values,
            candle["volume"],
        )

        if action and action != previous_signal:
            event_id = (
                f"NIFTY-FUT-WMA-{trading_date}-"
                f"{candle_epoch}-{action.replace(' ', '-')}"
            )

            wma_gap = (
                indicator_values["wma8"] - indicator_values["sma8"]
            )

            macd_gap = (
                indicator_values["macd_line"]
                - indicator_values["macd_signal"]
            )

            candle_time = datetime.fromtimestamp(
                candle_epoch,
                IST,
            )

            history = {
                "Event ID": event_id,
                "Trading Date": trading_date,
                "Signal Time": _now().isoformat(),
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
                    action,
                    candle,
                    indicator_values,
                    instrument,
                ),
                "history": history,
            }

            orb_sheet.queue_event(event_id, payload)
            previous_signal = action

            log.info(
                "WMA signal event created. Action=%s Candle=%s",
                action,
                candle_epoch,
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
# STATUS AND COMPATIBILITY
# =====================================================================

def get_orb_status():
    now = _now()
    state = orb_sheet.get_state(_date_key(now))

    if not state:
        return {
            "strategy": "NIFTY_ATM_OPTION_ORB",
            "status": "WAITING_FOR_MARKET_OPEN",
            "trading_date": _date_key(now),
            "source": "kite",
            "storage": "Google Sheets",
        }

    return {
        "strategy": "NIFTY_ATM_OPTION_ORB",
        "status": state.get("State") or "INITIALIZING",
        "trading_date": state.get("Trading Date"),
        "atm_spot": state.get("ATM Spot"),
        "atm_strike": state.get("ATM Strike"),
        "expiry": state.get("Expiry"),
        "ce_symbol": state.get("CE Symbol"),
        "pe_symbol": state.get("PE Symbol"),
        "ce_opening_high": state.get("CE Opening High"),
        "ce_opening_low": state.get("CE Opening Low"),
        "pe_opening_high": state.get("PE Opening High"),
        "pe_opening_low": state.get("PE Opening Low"),
        "ce_cycle_state": state.get("CE Cycle State"),
        "pe_cycle_state": state.get("PE Cycle State"),
        "ce_last_breakout_side": state.get("CE Last Breakout Side"),
        "pe_last_breakout_side": state.get("PE Last Breakout Side"),
        "opening_range_notification_sent": (
            state.get("Opening Range Notification Sent")
        ),
        "last_notified_signal": state.get("Last Notified Signal"),
        "source": "kite",
        "storage": "Google Sheets",
    }


def get_wma_status():
    now = _now()
    state = orb_sheet.get_wma_state(_date_key(now)) or {}

    return {
        "strategy": "NIFTY_FUT_WMA_MACD_VOLUME",
        "status": (
            "ACTIVE"
            if state.get("Last Processed 15m Candle")
            else "WAITING_FOR_COMPLETED_CANDLES"
        ),
        "trading_date": _date_key(now),
        "instrument": WMA_SYMBOL,
        "timeframe": WMA_TIMEFRAME,
        "volume_minimum": WMA_VOLUME_MINIMUM,
        "last_processed_candle": state.get(
            "Last Processed 15m Candle"
        ),
        "last_notified_signal": state.get(
            "Last Notified Signal"
        ),
        "source": "actual Kite NIFTY futures candles",
        "storage": "Google Sheets",
    }


def initialize_db():
    """Legacy name retained; all strategy state is in Google Sheets."""
    orb_sheet.initialize()
    return True


def read_config():
    with _config_lock:
        return {
            "enabled": _config.enabled,
            "poll_seconds": _config.poll_seconds,
            "instrument": SYMBOL,
            "timeframe": "5minute",
            "mode": "ATM_OPTION_ORB_AND_NIFTY_FUT_WMA",
            "opening_time": "09:15",
            "opening_range_end": "09:30",
            "wma_instrument": WMA_SYMBOL,
            "wma_timeframe": WMA_TIMEFRAME,
            "wma_volume_minimum": WMA_VOLUME_MINIMUM,
            "excel_enabled": False,
            "storage": "Google Sheets",
        }


def save_config(data):
    global _config

    if not isinstance(data, dict):
        raise ValueError("Configuration must be a dictionary.")

    with _config_lock:
        _config = RecorderConfig(
            enabled=data.get("enabled", _config.enabled),
            poll_seconds=data.get(
                "poll_seconds",
                _config.poll_seconds,
            ),
        )

        return read_config()


def save_expiry_only(expiry):
    # ORB expiry remains automatically selected from actual Kite contracts.
    return read_config()


# =====================================================================
# MONITOR
# =====================================================================

class TradeExcelRecorder:
    """Legacy class name; runs independent ORB and WMA monitors."""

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
            log.exception(
                "Unable to initialize strategy Google Sheets tabs."
            )

        self._stop.clear()

        self._thread = threading.Thread(
            target=self._run,
            name="mm-orb-wma-recorder",
            daemon=True,
        )

        self._thread.start()

        log.info("MarketMind ORB + WMA monitor started.")

    def stop(self):
        self._stop.set()

        if self._thread:
            self._thread.join(timeout=10)

        log.info("MarketMind ORB + WMA monitor stopped.")

    def _run_orb(self, now):
        if now.time() < OPEN_TIME or now.time() >= MARKET_CLOSE:
            return False

        kite = shared.kite_client()

        state = _ensure_daily_state(kite, now)

        if not state:
            return False

        state = _ensure_opening_boundaries(
            kite,
            now,
            state,
        )

        if not all(
            state.get(key)
            for key in (
                "CE Opening High",
                "CE Opening Low",
                "PE Opening High",
                "PE Opening Low",
            )
        ):
            return False

        if now.time() < OPENING_END:
            return False

        _process_option(kite, state, "CE", now)

        state = orb_sheet.get_state(_date_key(now)) or state

        _process_option(kite, state, "PE", now)

        return True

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
                log.exception("ATM Option ORB cycle failed.")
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
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )


@router.put("/recorder-config")
def replace_recorder_config(payload: dict):
    try:
        return save_config(payload)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )


@router.get("/api/signals/atm-option-orb")
def atm_option_orb_status():
    try:
        return get_orb_status()

    except Exception:
        log.exception(
            "Unable to read ORB status from Google Sheets."
        )

        raise HTTPException(
            status_code=503,
            detail="Google Sheets ORB status is temporarily unavailable.",
        ) from None


@router.get("/api/signals/wma")
def wma_signal_status():
    try:
        return get_wma_status()

    except Exception:
        log.exception(
            "Unable to read WMA status from Google Sheets."
        )

        raise HTTPException(
            status_code=503,
            detail="Google Sheets WMA status is temporarily unavailable.",
        ) from None


def start_trade_excel_recorder():
    trade_excel_recorder.start()


def stop_trade_excel_recorder():
    trade_excel_recorder.stop()

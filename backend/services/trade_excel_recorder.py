
"""MarketMind AI ATM Option Chain Opening Range Breakout monitor.

Legacy TradeExcelRecorder name retained for main.py compatibility.
No Excel files are created or modified.

Strategy:
    1. Determine NIFTY ATM from actual 09:15 opening spot.
    2. Select actual listed CE and PE contracts for the same expiry/strike.
    3. Save separate 09:15-09:30 option opening candle High/Low.
    4. After 09:30, inspect completed 5-minute option candles.
    5. CE close > CE opening high -> CALL BUY.
    6. PE close > PE opening high -> PUT BUY.

All ORB state and Telegram event records are stored in Google Sheets.
No PostgreSQL is used for this ORB workflow.
"""

import logging
import math
import threading

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException

from . import oi_signal as shared
from .option_chain import (
    INDEX,
    OPTION_EXCHANGE,
    listed,
)
from . import orb_google_sheets as orb_sheet


log = logging.getLogger("marketmind.atm_option_orb")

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


def _get_live_spot(kite):
    response = kite.quote([SPOT_KEY])
    quote = response.get(SPOT_KEY, {})

    spot = quote.get("last_price")
    quote_time = _valid_quote_time(quote)

    if not _numeric(spot) or spot <= 0 or quote_time is None:
        raise RuntimeError("Fresh actual NIFTY spot quote is unavailable.")

    return float(spot), quote_time


def _get_nifty_index_token(kite):
    """Find NIFTY 50 index token from Kite's actual NSE instrument dump."""
    rows = kite.instruments("NSE")

    for row in rows:
        trading_symbol = str(row.get("tradingsymbol") or "").strip().upper()
        name = str(row.get("name") or "").strip().upper()
        instrument_type = str(row.get("instrument_type") or "").strip().upper()

        if (
            trading_symbol == "NIFTY 50"
            or (name == "NIFTY 50" and instrument_type == "INDICES")
        ):
            token = row.get("instrument_token")
            if token:
                return int(token)

    raise RuntimeError("NIFTY 50 index token not found in Kite NSE instruments.")


def _get_opening_spot(kite, now):
    """Use the actual NIFTY 09:15 one-minute candle open.

    This permits a Render restart after 09:15 to recover the opening spot,
    provided Kite returns the historical index candle.
    """
    token = _get_nifty_index_token(kite)

    start = datetime.combine(now.date(), OPEN_TIME).replace(tzinfo=IST)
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
        "Actual NIFTY 09:15 opening spot candle is unavailable from Kite."
    )


def _select_atm_contracts(kite, now, opening_spot):
    """Select paired actual CE/PE contracts for nearest listed expiry."""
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

        if row.get("instrument_type") not in ("CE", "PE"):
            continue

        strike = float(row["strike"])
        contracts.setdefault(strike, {})[row["instrument_type"]] = row

    paired_strikes = [
        strike
        for strike, pair in contracts.items()
        if "CE" in pair and "PE" in pair
    ]

    if not paired_strikes:
        raise RuntimeError("No paired CE/PE ATM contracts are listed by Kite.")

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
        raise RuntimeError("Kite historical candle response is invalid.")

    return candles


def _find_opening_candle(kite, token, now):
    start = datetime.combine(now.date(), OPEN_TIME).replace(tzinfo=IST)
    end = datetime.combine(now.date(), OPENING_END).replace(tzinfo=IST)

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

    # Do not use current spot as a substitute for the 09:15 opening spot.
    opening_spot = _get_opening_spot(kite, now)

    contracts = _select_atm_contracts(
        kite,
        now,
        opening_spot,
    )

    orb_sheet.save_state(trading_date, contracts)

    log.info(
        "ORB ATM contracts selected. Date=%s Spot=%.2f Strike=%s Expiry=%s",
        trading_date,
        opening_spot,
        contracts["ATM Strike"],
        contracts["Expiry"],
    )

    return orb_sheet.get_state(trading_date)


def _ensure_opening_boundaries(kite, now, state):
    if state.get("CE Opening High") and state.get("PE Opening High"):
        return state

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

    # Both actual option opening candles are mandatory.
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
        "ORB opening range saved. CE High/Low=%.2f/%.2f PE High/Low=%.2f/%.2f",
        ce_open["high"],
        ce_open["low"],
        pe_open["high"],
        pe_open["low"],
    )

    return orb_sheet.get_state(trading_date)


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
    start = datetime.combine(now.date(), OPENING_END).replace(tzinfo=IST)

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

        if not all(_numeric(value) for value in (close, high, low)):
            continue

        if close <= 0 or high <= 0 or low <= 0:
            continue

        if high < low:
            continue

        # Kite timestamps each candle at its start.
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


def _make_message(
    action,
    option_type,
    state,
    candle,
    opening_high,
    option_ltp,
    spot,
):
    return (
        "🚨 MARKETMIND AI — ATM OPTION ORB\n\n"
        f"Signal: {action}\n"
        f"Underlying: {SYMBOL}\n"
        f"ATM Strike: {state['ATM Strike']}\n"
        f"Option: {state[option_type + ' Symbol']}\n"
        f"Type: {option_type}\n"
        f"Expiry: {state['Expiry']}\n\n"
        f"Opening 15m High: {float(opening_high):.2f}\n"
        f"Breakout 5m Close: {candle['close']:.2f}\n"
        f"Option LTP: {option_ltp:.2f}\n"
        f"NIFTY Spot: {spot:.2f}\n"
        f"Candle Time: {candle['time_ist'].strftime('%d-%m-%Y %H:%M:%S IST')}\n\n"
        "Source: Actual Kite option candles and live quote.\n"
        "Signal is a breakout alert, not a guaranteed trade."
    )


def _process_option(kite, state, option_type, now):
    prefix = "CE" if option_type == "CE" else "PE"
    token = int(state[f"{prefix} Token"])
    opening_high = float(state[f"{prefix} Opening High"])

    candles = _completed_5m_candles(kite, token, now)

    last_key = f"{prefix} Last Processed 5m Candle"
    last_processed = state.get(last_key)

    try:
        last_processed = int(float(last_processed))
    except (TypeError, ValueError):
        last_processed = 0

    trading_date = _date_key(now)
    processed_any = False

    for candle in candles:
        candle_epoch = candle["time"]

        if candle_epoch <= last_processed:
            continue

        # Only completed candles are considered.
        action = None

        if candle["close"] > opening_high:
            action = "CALL BUY" if option_type == "CE" else "PUT BUY"

        updates = {
            last_key: candle_epoch,
        }

        if action:
            # A valid breakout must also have a fresh actual option quote.
            option_ltp, _ = _option_quote(
                kite,
                state,
                option_type,
            )

            spot, _ = _get_live_spot(kite)

            previous_signal = str(
                state.get("Last Notified Signal") or ""
            ).strip().upper()

            if previous_signal != action:
                event_id = (
                    f"NIFTY-ATM-ORB-{trading_date}-"
                    f"{option_type}-{candle_epoch}-{action.replace(' ', '-')}"
                )

                message = _make_message(
                    action,
                    option_type,
                    state,
                    candle,
                    opening_high,
                    option_ltp,
                    spot,
                )

                payload = {
                    "trading_date": trading_date,
                    "action": action,
                    "option_type": option_type,
                    "atm_strike": state["ATM Strike"],
                    "expiry": state["Expiry"],
                    "tradingsymbol": state[f"{prefix} Symbol"],
                    "opening_high": opening_high,
                    "candle_time": candle["time_ist"].isoformat(),
                    "candle_close": candle["close"],
                    "option_ltp": option_ltp,
                    "spot": spot,
                    "message": message,
                }

                queued = orb_sheet.queue_event(
                    event_id,
                    payload,
                )

                if queued:
                    updates["Last Notified Signal"] = action

                    log.info(
                        "ORB signal queued. Action=%s Option=%s Candle=%s",
                        action,
                        option_type,
                        candle_epoch,
                    )

            updates[
                "CE Last LTP" if option_type == "CE" else "PE Last LTP"
            ] = option_ltp

        orb_sheet.save_state(trading_date, updates)

        state.update(updates)
        last_processed = candle_epoch
        processed_any = True

    return processed_any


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
        "last_notified_signal": state.get("Last Notified Signal"),
        "source": "kite",
        "storage": "Google Sheets",
    }


# ---------------------------------------------------------------------
# COMPATIBILITY CONFIGURATION
# ---------------------------------------------------------------------

def initialize_db():
    """Legacy name retained. ORB state is stored in Google Sheets."""
    orb_sheet.initialize()
    return True


def read_config():
    with _config_lock:
        return {
            "enabled": _config.enabled,
            "poll_seconds": _config.poll_seconds,
            "instrument": SYMBOL,
            "timeframe": "5minute",
            "mode": "ATM_OPTION_OPENING_RANGE_BREAKOUT",
            "opening_time": "09:15",
            "opening_range_end": "09:30",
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
            poll_seconds=data.get("poll_seconds", _config.poll_seconds),
        )
        return read_config()


def save_expiry_only(expiry):
    # ORB expiry is selected automatically from actual listed Kite contracts.
    return read_config()


# ---------------------------------------------------------------------
# MONITOR
# ---------------------------------------------------------------------

class TradeExcelRecorder:
    """Legacy class name; runs the NIFTY ATM option ORB monitor."""

    def __init__(self):
        self._stop = threading.Event()
        self._thread = None
        self._last_error_log = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return

        try:
            initialize_db()
        except Exception:
            log.exception("Unable to initialize Google Sheets ORB tabs.")

        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="mm-nifty-atm-option-orb",
            daemon=True,
        )
        self._thread.start()

        log.info("NIFTY ATM Option ORB monitor started.")

    def stop(self):
        self._stop.set()

        if self._thread:
            self._thread.join(timeout=10)

        log.info("NIFTY ATM Option ORB monitor stopped.")

    def record_once(self):
        now = _now()

        if now.weekday() >= 5:
            return False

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

        if not state.get("CE Opening High") or not state.get("PE Opening High"):
            return False

        if now.time() < OPENING_END:
            return False

        # Process each option independently.
        _process_option(
            kite,
            state,
            "CE",
            now,
        )

        # Refresh the state after CE processing before PE processing.
        state = orb_sheet.get_state(_date_key(now)) or state

        _process_option(
            kite,
            state,
            "PE",
            now,
        )

        # Deliver any pending Google Sheets Telegram events.
        orb_sheet.deliver_pending_events(limit=20)

        return True

    def _run(self):
        while not self._stop.is_set():
            with _config_lock:
                enabled = _config.enabled
                poll_seconds = _config.poll_seconds

            if enabled:
                try:
                    self.record_once()
                    self._last_error_log = None

                except Exception as exc:
                    error_key = str(exc)

                    if error_key != self._last_error_log:
                        log.exception("ATM Option ORB cycle failed.")
                        self._last_error_log = error_key

            self._stop.wait(poll_seconds)


# ---------------------------------------------------------------------
# SINGLETON + ROUTER COMPATIBILITY
# ---------------------------------------------------------------------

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


def start_trade_excel_recorder():
    trade_excel_recorder.start()


def stop_trade_excel_recorder():
    trade_excel_recorder.stop()

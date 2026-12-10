
"""MarketMind AI completed-candle WMA + MACD + Volume monitor.

Legacy TradeExcelRecorder name retained for import compatibility.
No Excel files are created or modified.

Signal source: actual Kite NIFTY_FUT 15-minute candles only.

CALL BUY:
    WMA8 - SMA8 >= 2
    MACD(6,26,9) line - signal >= 2
    Volume >= 2,000,000

PUT BUY:
    SMA8 - WMA8 >= 2
    MACD(6,26,9) signal - line >= 2
    Volume >= 2,000,000

All conditions must be true on the same completed candle.
Telegram is notified only on the first valid direction and when
the direction changes. HOLD does not reset the last notified direction.
"""

import logging
import math
import threading

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException

from .chart_service import get_chart_data
from . import oi_signal as shared
from .option_chain import (
    INDEX,
    OPTION_EXCHANGE,
    listed,
    expiry_label,
    quote_time,
)

log = logging.getLogger("marketmind.wma_macd_volume")

IST = ZoneInfo("Asia/Kolkata")

SYMBOL = "NIFTY_FUT"
TIMEFRAME = "15m"
CANDLE_SECONDS = 900

POLL_SECONDS = 3

MA_PERIOD = 8
WMA_PERIOD = 8

MACD_FAST = 6
MACD_SLOW = 26
MACD_SIGNAL = 9

MIN_MA_GAP = 2.0
MIN_MACD_GAP = 2.0
MIN_VOLUME = 2_000_000

OPTION_SYMBOL = "NIFTY"
OPTION_MAX_AGE_SECONDS = 90


# ---------------------------------------------------------------------
# CONFIGURATION COMPATIBILITY
# ---------------------------------------------------------------------

class RecorderConfig:
    def __init__(self, enabled=True, poll_seconds=POLL_SECONDS):
        self.enabled = bool(enabled)
        self.poll_seconds = max(3, int(poll_seconds))


_config_lock = threading.RLock()
_config = RecorderConfig()


def initialize_db():
    # PostgreSQL notification state is managed by notification_service.
    return True


def read_config():
    with _config_lock:
        return {
            "enabled": _config.enabled,
            "poll_seconds": _config.poll_seconds,
            "instrument": SYMBOL,
            "timeframe": TIMEFRAME,
            "mode": "WMA_MACD_VOLUME_GAP",
            "ma_period": MA_PERIOD,
            "macd": "6,26,9",
            "minimum_ma_gap": MIN_MA_GAP,
            "minimum_macd_gap": MIN_MACD_GAP,
            "minimum_volume": MIN_VOLUME,
            "option_selection": "CLOSEST_ITM",
            "excel_enabled": False,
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
    # Expiry is selected dynamically from actual Kite listings.
    return read_config()


# ---------------------------------------------------------------------
# NUMERIC / CANDLE HELPERS
# ---------------------------------------------------------------------

def _numeric(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _completed_candles(candles):
    now_epoch = datetime.now(IST).timestamp()
    completed = []

    if not isinstance(candles, list):
        return completed

    for candle in candles:
        if not isinstance(candle, dict):
            continue

        candle_time = candle.get("time")
        close = candle.get("close")
        volume = candle.get("volume")

        if not all(_numeric(v) for v in (
            candle_time,
            close,
            volume,
        )):
            continue

        if close <= 0 or volume < 0:
            continue

        if float(candle_time) + CANDLE_SECONDS <= now_epoch:
            completed.append({
                "time": float(candle_time),
                "close": float(close),
                "volume": float(volume),
            })

    unique = {item["time"]: item for item in completed}
    return [unique[key] for key in sorted(unique)]


# ---------------------------------------------------------------------
# INDICATORS
# ---------------------------------------------------------------------

def _ema(values, period):
    if not values or len(values) < period:
        return []

    alpha = 2.0 / (period + 1.0)
    output = [float(values[0])]

    for value in values[1:]:
        output.append(
            output[-1] + alpha * (float(value) - output[-1])
        )

    return output


def _sma_wma8(values):
    if len(values) < MA_PERIOD:
        return None, None

    recent = [float(value) for value in values[-MA_PERIOD:]]

    sma = sum(recent) / MA_PERIOD

    # Oldest candle weight 1; newest candle weight 8.
    denominator = MA_PERIOD * (MA_PERIOD + 1) / 2

    wma = sum(
        value * weight
        for value, weight in zip(
            recent,
            range(1, MA_PERIOD + 1),
        )
    ) / denominator

    return sma, wma


def _macd(values):
    """MACD(6,26,9), using the same first-value EMA seed."""

    if len(values) < MACD_SLOW + MACD_SIGNAL:
        return [], []

    fast = _ema(values, MACD_FAST)
    slow = _ema(values, MACD_SLOW)

    if not fast or not slow or len(fast) != len(slow):
        return [], []

    line = [
        fast_value - slow_value
        for fast_value, slow_value in zip(fast, slow)
    ]

    signal = _ema(line, MACD_SIGNAL)

    if len(signal) != len(line):
        return [], []

    return line, signal


# ---------------------------------------------------------------------
# CLOSEST ITM OPTION FROM ACTUAL KITE CONTRACTS
# ---------------------------------------------------------------------

def _get_itm_option(action):
    """Return the closest listed ITM NIFTY option and its actual Kite LTP."""

    if action not in ("CALL BUY", "PUT BUY"):
        raise ValueError("Unsupported option direction.")

    now = datetime.now(IST)
    kite = shared.kite_client()

    # Actual listed contracts from Kite.
    rows = listed(kite, OPTION_SYMBOL, now)

    expiries = sorted({
        shared.expiry_date(row["expiry"])
        for row in rows
    })

    if not expiries:
        raise ValueError("No upcoming NIFTY option expiry is listed.")

    expiry = expiries[0]

    # Actual NIFTY spot quote, not a calculated or fallback spot.
    spot_key = INDEX[OPTION_SYMBOL]
    spot_quote = kite.quote([spot_key]).get(spot_key, {})

    spot = spot_quote.get("last_price")
    spot_timestamp = quote_time(spot_quote)

    if not _numeric(spot) or spot <= 0 or spot_timestamp is None:
        raise ValueError("Actual Kite NIFTY spot quote is unavailable.")

    spot_age = now.timestamp() - spot_timestamp

    if not -5 <= spot_age <= OPTION_MAX_AGE_SECONDS:
        raise ValueError("Kite NIFTY spot quote is stale.")

    option_type = "CE" if action == "CALL BUY" else "PE"

    eligible = [
        row for row in rows
        if shared.expiry_date(row["expiry"]) == expiry
        and row.get("instrument_type") == option_type
        and _numeric(row.get("strike"))
        and (
            float(row["strike"]) < float(spot)
            if option_type == "CE"
            else float(row["strike"]) > float(spot)
        )
    ]

    if not eligible:
        raise ValueError(
            f"No listed ITM {option_type} contract found for NIFTY."
        )

    # CALL: highest strike below spot.
    # PUT: lowest strike above spot.
    if option_type == "CE":
        selected = max(eligible, key=lambda row: float(row["strike"]))
    else:
        selected = min(eligible, key=lambda row: float(row["strike"]))

    exchange = selected.get("exchange") or OPTION_EXCHANGE[OPTION_SYMBOL]
    trading_symbol = selected["tradingsymbol"]
    quote_key = f"{exchange}:{trading_symbol}"

    # Actual Kite option quote.
    option_quote = kite.quote([quote_key]).get(quote_key, {})

    option_ltp = option_quote.get("last_price")
    option_timestamp = quote_time(option_quote)

    if (
        not _numeric(option_ltp)
        or option_ltp <= 0
        or option_timestamp is None
    ):
        raise ValueError("Actual Kite ITM option LTP is unavailable.")

    option_age = now.timestamp() - option_timestamp

    if not -5 <= option_age <= OPTION_MAX_AGE_SECONDS:
        raise ValueError("Kite ITM option quote is stale.")

    return {
        "symbol": OPTION_SYMBOL,
        "exchange": exchange,
        "tradingsymbol": trading_symbol,
        "instrument_type": option_type,
        "strike": float(selected["strike"]),
        "expiry": expiry_label(expiry),
        "ltp": float(option_ltp),
        "quote_time": int(option_timestamp),
        "spot": float(spot),
        "spot_quote_time": int(spot_timestamp),
        "selection": "CLOSEST_ITM",
    }


# ---------------------------------------------------------------------
# SIGNAL SNAPSHOT
# ---------------------------------------------------------------------

def get_wma_snapshot():
    chart = get_chart_data(
        symbol=SYMBOL,
        timeframe=TIMEFRAME,
        count=500,
        session=False,
    )

    if not isinstance(chart, dict):
        raise ValueError("Kite chart response is unavailable.")

    if chart.get("source") != "kite":
        raise ValueError("Chart source is not actual Kite data.")

    if chart.get("symbol") != SYMBOL:
        raise ValueError("Chart symbol is not NIFTY_FUT.")

    candles = _completed_candles(chart.get("candles"))

    minimum = max(
        MACD_SLOW + MACD_SIGNAL,
        MA_PERIOD,
    )

    if len(candles) < minimum:
        raise ValueError(
            f"At least {minimum} completed Kite candles are required."
        )

    closes = [item["close"] for item in candles]
    volumes = [item["volume"] for item in candles]

    sma8, wma8 = _sma_wma8(closes)

    if sma8 is None or wma8 is None:
        raise ValueError("Unable to calculate MA8/WMA8.")

    ma_gap = wma8 - sma8

    macd_line, macd_signal = _macd(closes)

    if not macd_line or not macd_signal:
        raise ValueError("Unable to calculate MACD(6,26,9).")

    current_macd = macd_line[-1]
    current_signal = macd_signal[-1]
    macd_gap = current_macd - current_signal

    current_volume = volumes[-1]

    call_conditions = (
        ma_gap >= MIN_MA_GAP
        and macd_gap >= MIN_MACD_GAP
        and current_volume >= MIN_VOLUME
    )

    put_conditions = (
        ma_gap <= -MIN_MA_GAP
        and macd_gap <= -MIN_MACD_GAP
        and current_volume >= MIN_VOLUME
    )

    if call_conditions:
        action = "CALL BUY"
    elif put_conditions:
        action = "PUT BUY"
    else:
        action = "HOLD"

    latest = candles[-1]
    candle_epoch = int(latest["time"])

    snapshot = {
        "notification_type": "WMA_MACD_VOLUME",
        "source": "kite",
        "instrument": SYMBOL,
        "timeframe": TIMEFRAME,

        "candle_time": candle_epoch,
        "signal_time": datetime.fromtimestamp(
            candle_epoch,
            tz=IST,
        ).isoformat(),

        "sma8": float(sma8),
        "wma8": float(wma8),
        "ma_gap": float(ma_gap),

        "macd_periods": "6,26,9",
        "macd": float(current_macd),
        "macd_signal": float(current_signal),
        "macd_gap": float(macd_gap),

        "volume": float(current_volume),
        "minimum_volume": MIN_VOLUME,

        "ma_gap_confirmed": (
            abs(ma_gap) >= MIN_MA_GAP
        ),
        "macd_gap_confirmed": (
            abs(macd_gap) >= MIN_MACD_GAP
        ),
        "volume_confirmed": (
            current_volume >= MIN_VOLUME
        ),

        "action": action,
        "unique_id": f"{SYMBOL}-{TIMEFRAME}-{candle_epoch}",
    }

    # Do not request an option quote unless all signal conditions pass.
    if action in ("CALL BUY", "PUT BUY"):
        snapshot["option_contract"] = _get_itm_option(action)

    return snapshot


# ---------------------------------------------------------------------
# MONITOR
# ---------------------------------------------------------------------

class TradeExcelRecorder:
    """Legacy name retained; this class only monitors and queues signals."""

    def __init__(self):
        self._stop = threading.Event()
        self._thread = None
        self._last_log_key = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return

        self._stop.clear()

        self._thread = threading.Thread(
            target=self._run,
            name="mm-wma-macd-volume-monitor",
            daemon=True,
        )
        self._thread.start()

        log.info(
            "WMA/MACD/Volume monitor started: %s %s, poll=%ss",
            SYMBOL,
            TIMEFRAME,
            POLL_SECONDS,
        )

    def stop(self):
        self._stop.set()

        if self._thread:
            self._thread.join(timeout=10)

        log.info("WMA/MACD/Volume monitor stopped.")

    def record_once(self):
        try:
            snapshot = get_wma_snapshot()
            action = snapshot["action"]

            log_key = (
                snapshot["candle_time"],
                action,
                round(snapshot["ma_gap"], 4),
                round(snapshot["macd_gap"], 4),
                snapshot["volume"],
            )

            if log_key != self._last_log_key:
                log.info(
                    "Completed 15m signal: action=%s "
                    "WMA8=%.4f SMA8=%.4f MA_GAP=%.4f "
                    "MACD=%.4f SIGNAL=%.4f MACD_GAP=%.4f "
                    "VOLUME=%.0f",
                    action,
                    snapshot["wma8"],
                    snapshot["sma8"],
                    snapshot["ma_gap"],
                    snapshot["macd"],
                    snapshot["macd_signal"],
                    snapshot["macd_gap"],
                    snapshot["volume"],
                )
                self._last_log_key = log_key

            if action not in ("CALL BUY", "PUT BUY"):
                return False

            from .notification_service import (
                enqueue_wma_macd_volume_notification,
            )

            queued = enqueue_wma_macd_volume_notification(snapshot)

            if queued:
                log.info(
                    "Directional transition queued: action=%s candle=%s",
                    action,
                    snapshot["candle_time"],
                )

            return bool(queued)

        except Exception:
            log.exception("WMA/MACD/Volume monitor cycle failed.")
            return False

    def _run(self):
        while not self._stop.is_set():
            with _config_lock:
                enabled = _config.enabled
                poll_seconds = _config.poll_seconds

            if enabled:
                self.record_once()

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


def start_trade_excel_recorder():
    trade_excel_recorder.start()


def stop_trade_excel_recorder():
    trade_excel_recorder.stop()

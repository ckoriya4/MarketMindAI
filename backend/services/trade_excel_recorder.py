
"""MarketMind AI WMA + MACD + Volume crossover monitor.

Legacy TradeExcelRecorder name retained for import compatibility.
No Excel files are created or modified.

Signal source:
    Actual Kite NIFTY_FUT candles
    Completed 15-minute candles only

CALL BUY:
    WMA8 crosses above SMA8
    MACD line crosses above MACD signal line
    Latest volume > average volume of previous 20 candles

PUT BUY:
    WMA8 crosses below SMA8
    MACD line crosses below MACD signal line
    Latest volume > average volume of previous 20 candles

All three conditions must occur on the same completed candle.
"""

import logging
import math
import threading

from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter

from .chart_service import get_chart_data


log = logging.getLogger("marketmind.wma_macd_volume")

IST = ZoneInfo("Asia/Kolkata")

SYMBOL = "NIFTY_FUT"
TIMEFRAME = "15m"
CANDLE_SECONDS = 15 * 60

POLL_SECONDS = 10
MACD_FAST = 12
MACD_SLOW = 26
MACD_SIGNAL = 9
VOLUME_LOOKBACK = 20


# ---------------------------------------------------------------------
# CONFIG COMPATIBILITY
# ---------------------------------------------------------------------

class RecorderConfig:
    def __init__(self, enabled=True, poll_seconds=POLL_SECONDS):
        self.enabled = bool(enabled)
        self.poll_seconds = max(5, int(poll_seconds))


_config_lock = threading.RLock()
_config = RecorderConfig()


def initialize_db():
    """Retained for compatibility. No local SQLite/Excel database used."""
    return True


def read_config():
    with _config_lock:
        return {
            "enabled": _config.enabled,
            "poll_seconds": _config.poll_seconds,
            "instrument": SYMBOL,
            "timeframe": TIMEFRAME,
            "mode": "WMA_MACD_VOLUME_CROSSOVER",
            "macd": "12,26,9",
            "volume_average_candles": VOLUME_LOOKBACK,
            "excel_enabled": False,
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


# ---------------------------------------------------------------------
# NUMERIC + CANDLE HELPERS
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

        if not all(_numeric(v) for v in (candle_time, close, volume)):
            continue

        if float(close) <= 0 or float(volume) < 0:
            continue

        if float(candle_time) + CANDLE_SECONDS <= now_epoch:
            completed.append({
                "time": float(candle_time),
                "close": float(close),
                "volume": float(volume),
            })

    # Remove duplicate timestamps and sort chronologically.
    unique = {item["time"]: item for item in completed}
    return [unique[key] for key in sorted(unique)]


# ---------------------------------------------------------------------
# INDICATOR CALCULATIONS
# ---------------------------------------------------------------------

def _ema(values, period):
    """EMA using the first input value as its initial seed."""
    if len(values) < period:
        return []

    alpha = 2.0 / (period + 1.0)
    output = [float(values[0])]

    for value in values[1:]:
        output.append(
            output[-1] + alpha * (float(value) - output[-1])
        )

    return output


def _sma_wma8(values):
    if len(values) < 8:
        return None, None

    last = [float(value) for value in values[-8:]]
    sma = sum(last) / 8.0

    # Oldest value weight 1; newest value weight 8.
    wma = sum(
        value * weight
        for value, weight in zip(last, range(1, 9))
    ) / 36.0

    return sma, wma


def _macd(values):
    """Return MACD line and signal line arrays using 12,26,9."""
    if len(values) < MACD_SLOW + MACD_SIGNAL:
        return [], []

    fast = _ema(values, MACD_FAST)
    slow = _ema(values, MACD_SLOW)

    if not fast or not slow or len(fast) != len(slow):
        return [], []

    macd_line = [
        fast_value - slow_value
        for fast_value, slow_value in zip(fast, slow)
    ]

    signal_line = _ema(macd_line, MACD_SIGNAL)

    if len(signal_line) != len(macd_line):
        return [], []

    return macd_line, signal_line


# ---------------------------------------------------------------------
# CROSSOVER SNAPSHOT
# ---------------------------------------------------------------------

def get_wma_snapshot():
    """Calculate all three conditions from actual completed Kite candles."""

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

    minimum = max(30, VOLUME_LOOKBACK + 1)

    if len(candles) < minimum:
        raise ValueError(
            f"At least {minimum} completed candles with volume are required."
        )

    closes = [item["close"] for item in candles]
    volumes = [item["volume"] for item in candles]

    # WMA8/SMA8 crossover: previous completed candle vs latest.
    previous_sma8, previous_wma8 = _sma_wma8(closes[:-1])
    current_sma8, current_wma8 = _sma_wma8(closes)

    if None in (
        previous_sma8,
        previous_wma8,
        current_sma8,
        current_wma8,
    ):
        raise ValueError("Unable to calculate WMA8/SMA8.")

    wma_bullish = (
        previous_wma8 <= previous_sma8
        and current_wma8 > current_sma8
    )
    wma_bearish = (
        previous_wma8 >= previous_sma8
        and current_wma8 < current_sma8
    )

    # MACD crossover: previous completed candle vs latest.
    macd_line, macd_signal = _macd(closes)

    if len(macd_line) < 2 or len(macd_signal) < 2:
        raise ValueError("Insufficient data for MACD(12,26,9).")

    previous_macd = macd_line[-2]
    current_macd = macd_line[-1]
    previous_macd_signal = macd_signal[-2]
    current_macd_signal = macd_signal[-1]

    macd_bullish = (
        previous_macd <= previous_macd_signal
        and current_macd > current_macd_signal
    )
    macd_bearish = (
        previous_macd >= previous_macd_signal
        and current_macd < current_macd_signal
    )

    # Latest candle volume compared with the preceding 20 candles.
    previous_volumes = volumes[-(VOLUME_LOOKBACK + 1):-1]

    if len(previous_volumes) != VOLUME_LOOKBACK:
        raise ValueError("Insufficient candles for average volume.")

    average_volume = sum(previous_volumes) / VOLUME_LOOKBACK
    current_volume = volumes[-1]

    volume_confirmed = current_volume > average_volume

    bullish = wma_bullish and macd_bullish and volume_confirmed
    bearish = wma_bearish and macd_bearish and volume_confirmed

    if bullish:
        action = "CALL BUY"
    elif bearish:
        action = "PUT BUY"
    else:
        action = "HOLD"

    latest = candles[-1]
    previous = candles[-2]

    candle_epoch = int(latest["time"])

    return {
        "notification_type": "WMA_MACD_VOLUME",
        "source": "kite",
        "instrument": SYMBOL,
        "timeframe": TIMEFRAME,

        "candle_time": candle_epoch,
        "signal_time": datetime.fromtimestamp(
            candle_epoch,
            tz=IST,
        ).isoformat(),

        "previous_candle_time": int(previous["time"]),

        "previous_sma8": previous_sma8,
        "previous_wma8": previous_wma8,
        "sma8": current_sma8,
        "wma8": current_wma8,

        "previous_macd": previous_macd,
        "previous_macd_signal": previous_macd_signal,
        "macd": current_macd,
        "macd_signal": current_macd_signal,

        "volume": current_volume,
        "average_volume": average_volume,
        "volume_lookback": VOLUME_LOOKBACK,

        "wma_bullish_cross": wma_bullish,
        "wma_bearish_cross": wma_bearish,
        "macd_bullish_cross": macd_bullish,
        "macd_bearish_cross": macd_bearish,
        "volume_confirmed": volume_confirmed,

        "action": action,
        "unique_id": f"{SYMBOL}-{TIMEFRAME}-{candle_epoch}",
    }


# ---------------------------------------------------------------------
# MONITOR
# ---------------------------------------------------------------------

class TradeExcelRecorder:
    """Legacy class name retained; monitors crossover events only."""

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
            "WMA+MACD+Volume monitor started. Symbol=%s Timeframe=%s",
            SYMBOL,
            TIMEFRAME,
        )

    def stop(self):
        self._stop.set()

        if self._thread:
            self._thread.join(timeout=10)

        log.info("WMA+MACD+Volume monitor stopped.")

    def record_once(self):
        try:
            snapshot = get_wma_snapshot()
            action = snapshot["action"]

            log_key = (
                snapshot["candle_time"],
                action,
                snapshot["wma_bullish_cross"],
                snapshot["wma_bearish_cross"],
                snapshot["macd_bullish_cross"],
                snapshot["macd_bearish_cross"],
                snapshot["volume_confirmed"],
            )

            if log_key != self._last_log_key:
                log.info(
                    "15m crossover check: action=%s WMA=%.4f SMA=%.4f "
                    "MACD=%.5f MACD_SIGNAL=%.5f VOL=%.0f AVG_VOL=%.0f",
                    action,
                    snapshot["wma8"],
                    snapshot["sma8"],
                    snapshot["macd"],
                    snapshot["macd_signal"],
                    snapshot["volume"],
                    snapshot["average_volume"],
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
                    "WMA+MACD+Volume event queued. Action=%s Candle=%s",
                    action,
                    snapshot["candle_time"],
                )

            return bool(queued)

        except Exception:
            log.exception("WMA+MACD+Volume monitor cycle failed.")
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
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=str(exc))


@router.put("/recorder-config")
def replace_recorder_config(payload: dict):
    try:
        return save_config(payload)
    except (TypeError, ValueError) as exc:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=str(exc))


def start_trade_excel_recorder():
    trade_excel_recorder.start()


def stop_trade_excel_recorder():
    trade_excel_recorder.stop()

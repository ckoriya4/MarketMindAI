
"""MarketMind AI WMA direction monitor.

The legacy TradeExcelRecorder name is retained for import compatibility.
No Excel files are created or modified.

Signal source:
    Actual Kite NIFTY_FUT candles
    Completed 15-minute candles only

Rules:
    WMA8 - MA8 >= 5  -> CALL BUY
    WMA8 - MA8 <= -5 -> PUT BUY
    Otherwise         -> HOLD

The PostgreSQL state in notification_service.py controls baseline
and direction-change notifications.
"""

import logging
import math
import threading
import time
import uuid

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter

from .chart_service import get_chart_data


log = logging.getLogger("marketmind.wma_recorder")

IST = ZoneInfo("Asia/Kolkata")

SYMBOL = "NIFTY_FUT"
TIMEFRAME = "15m"
CANDLE_SECONDS = 15 * 60

POLL_SECONDS = 10


# ---------------------------------------------------------------------
# CONFIG COMPATIBILITY
# ---------------------------------------------------------------------

class RecorderConfig:
    """Compatibility configuration; expiry/risk budget are not used."""

    def __init__(self, enabled=True, poll_seconds=POLL_SECONDS):
        self.enabled = bool(enabled)
        self.poll_seconds = max(5, int(poll_seconds))


_config_lock = threading.RLock()
_config = RecorderConfig()


def initialize_db():
    """Compatibility function retained for existing startup imports.

    This WMA monitor does not need a SQLite database.
    Direction state is stored in PostgreSQL by notification_service.
    """
    return True


def read_config():
    with _config_lock:
        return {
            "enabled": _config.enabled,
            "poll_seconds": _config.poll_seconds,
            "instrument": SYMBOL,
            "timeframe": TIMEFRAME,
            "mode": "WMA_DIRECTION_ONLY",
            "excel_enabled": False,
        }


def save_config(data):
    global _config

    if not isinstance(data, dict):
        raise ValueError("Configuration must be a dictionary.")

    with _config_lock:
        enabled = data.get("enabled", _config.enabled)
        poll_seconds = data.get(
            "poll_seconds",
            _config.poll_seconds,
        )

        _config = RecorderConfig(
            enabled=enabled,
            poll_seconds=poll_seconds,
        )

        return read_config()


def save_expiry_only(expiry):
    """Legacy compatibility; expiry is not used by WMA monitoring."""
    return read_config()


# ---------------------------------------------------------------------
# WMA CALCULATION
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

        if not _numeric(candle_time) or not _numeric(close):
            continue

        if float(candle_time) + CANDLE_SECONDS <= now_epoch:
            completed.append(candle)

    completed.sort(key=lambda item: float(item["time"]))
    return completed


def _calculate_ma8_wma8(candles):
    """Calculate SMA8 and linearly weighted WMA8 from completed closes."""

    if len(candles) < 8:
        return None, None

    closes = [float(candle["close"]) for candle in candles[-8:]]

    if not all(math.isfinite(value) for value in closes):
        return None, None

    ma8 = sum(closes) / 8.0

    # Oldest close has weight 1; newest close has weight 8.
    weights = range(1, 9)
    weighted_sum = sum(
        close * weight
        for close, weight in zip(closes, weights)
    )
    wma8 = weighted_sum / sum(weights)

    return ma8, wma8


def _classify_gap(gap):
    if not _numeric(gap):
        return "WAITING"

    if abs(float(gap)) < 0.000001:
        return "EQUAL"

    if gap >= 5:
        return "CALL BUY"

    if gap <= -5:
        return "PUT BUY"

    return "HOLD"


# ---------------------------------------------------------------------
# KITE DATA
# ---------------------------------------------------------------------

def get_wma_snapshot():
    """Read actual Kite futures candles and calculate the current WMA state."""

    result = {
        "source": "kite",
        "wma_source": "kite",
        "wma_instrument": SYMBOL,
        "wma_timeframe": TIMEFRAME,
        "ma8": None,
        "wma8": None,
        "wma_gap": None,
        "wma_signal": "WAITING",
        "signal_time": datetime.now(IST).isoformat(),
    }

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

    if len(candles) < 8:
        raise ValueError(
            "Fewer than 8 completed NIFTY_FUT 15-minute candles."
        )

    ma8, wma8 = _calculate_ma8_wma8(candles)

    if not _numeric(ma8) or not _numeric(wma8):
        raise ValueError("Unable to calculate valid MA8/WMA8.")

    gap = wma8 - ma8

    result.update({
        "ma8": float(ma8),
        "wma8": float(wma8),
        "wma_gap": float(gap),
        "wma_signal": _classify_gap(gap),
        # Timestamp of the latest completed candle.
        "signal_time": datetime.fromtimestamp(
            float(candles[-1]["time"]),
            tz=IST,
        ).isoformat(),
    })

    return result


# ---------------------------------------------------------------------
# WMA RECORDER
# ---------------------------------------------------------------------

class TradeExcelRecorder:
    """Legacy class name; now only monitors WMA direction."""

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
            name="mm-wma-direction-monitor",
            daemon=True,
        )
        self._thread.start()

        log.info(
            "WMA direction monitor started. Symbol=%s Timeframe=%s",
            SYMBOL,
            TIMEFRAME,
        )

    def stop(self):
        self._stop.set()

        if self._thread:
            self._thread.join(timeout=10)

        log.info("WMA direction monitor stopped.")

    def record_once(self):
        """One WMA calculation and optional transition enqueue."""

        try:
            snapshot = get_wma_snapshot()

            action = snapshot["wma_signal"]
            gap = snapshot["wma_gap"]

            log_key = (
                action,
                round(gap, 3),
            )

            if log_key != self._last_log_key:
                log.info(
                    "WMA status. Instrument=%s Timeframe=%s "
                    "MA8=%.2f WMA8=%.2f Gap=%.2f Signal=%s",
                    SYMBOL,
                    TIMEFRAME,
                    snapshot["ma8"],
                    snapshot["wma8"],
                    gap,
                    action,
                )
                self._last_log_key = log_key

            # HOLD and EQUAL are not direction notifications.
            if action not in ("CALL BUY", "PUT BUY"):
                return False

            # Import inside method to avoid circular imports.
            from .notification_service import (
                enqueue_wma_signal_notification,
            )

            # Every valid direction reading is passed to PostgreSQL.
            # PostgreSQL suppresses the first baseline and repeated
            # direction, and queues only CALL <-> PUT transitions.
            snapshot["unique_id"] = (
                f"NIFTY_FUT-15m-{uuid.uuid4().hex}"
            )

            queued = enqueue_wma_signal_notification(snapshot)

            if queued:
                log.info(
                    "WMA direction transition queued for Telegram. "
                    "Action=%s Gap=%.2f",
                    action,
                    gap,
                )

            return bool(queued)

        except Exception:
            log.exception("WMA monitor cycle failed.")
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
# SINGLETON + LEGACY ROUTER COMPATIBILITY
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


# Retain the old startup function name if another module imports it.
def start_trade_excel_recorder():
    trade_excel_recorder.start()


def stop_trade_excel_recorder():
    trade_excel_recorder.stop()

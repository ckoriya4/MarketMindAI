"""Send today's NIFTY ORB history to the user who just logged in.

- One summary message per login, built from actual Kite NIFTY 50 candles.
- Same rules as the live recorder: 09:15-09:30 opening range, completed
  5-minute candle CLOSE for breakout and return to range.
- Sends only to the logging-in user's Telegram chat.
- Writes nothing to Google Sheets and creates no trades.
"""

import logging

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from . import oi_signal as shared
from .telegram_service import send_telegram_message


logger = logging.getLogger("marketmind.orb_login_replay")

IST = ZoneInfo("Asia/Kolkata")

OPENING_END_TIME = time(9, 30)
MARKET_CLOSE_TIME = time(15, 30)


def _clock(epoch):
    # Signals are confirmed when the 5-minute candle closes.
    return (
        datetime.fromtimestamp(epoch, IST) + timedelta(minutes=5)
    ).strftime("%I:%M %p")


def _history_lines(candles, high, low):
    """Breakout and return-to-range lines in time order."""
    lines = []
    active = ""

    for candle in candles:
        close = candle["close"]

        if not active and (close > high or close < low):
            active = "CALL BUY" if close > high else "PUT BUY"
            icon = "🟢" if close > high else "🔴"
            lines.append(
                f"{icon} {_clock(candle['time'])} - BREAKOUT {active} "
                f"(close {close:.2f})"
            )

        elif active and low <= close <= high:
            lines.append(
                f"🔄 {_clock(candle['time'])} - RETURN TO RANGE "
                f"after {active} (close {close:.2f})"
            )
            active = ""

    status = (
        f"{active} breakout is ACTIVE" if active
        else "Waiting for a breakout"
    )
    return lines, status


def build_today_summary(login_time):
    from .trade_excel_recorder_service import (
        _get_completed_index_5m_candles,
        _get_index_opening_range,
    )

    now = min(
        login_time,
        datetime.combine(login_time.date(), MARKET_CLOSE_TIME, tzinfo=IST),
    )
    header = (
        "📌 MARKETMIND AI - TODAY'S ORB HISTORY\n"
        f"Date: {now.strftime('%d-%m-%Y')}\n\n"
    )

    if now.weekday() >= 5:
        return header + "Weekend: no market session."

    if now.time() < OPENING_END_TIME:
        return header + "Opening range completes at 09:30 AM."

    kite = shared.kite_client()
    opening = _get_index_opening_range(kite, now)

    if not opening:
        return header + "No NIFTY opening candle for today (market holiday?)."

    high, low = opening["high"], opening["low"]
    candles = _get_completed_index_5m_candles(kite, {}, now)
    lines, status = _history_lines(candles, high, low)

    return (
        header
        + f"Opening range 09:15-09:30\n"
        f"Open {opening['open']:.2f} | High {high:.2f}\n"
        f"Low {low:.2f} | Close {opening['close']:.2f}\n\n"
        + ("\n".join(lines) or "No breakout so far.")
        + f"\n\nStatus: {status}"
    )


def replay_today_orb_events(chat_id, login_time=None):
    """Send today's ORB summary. Name kept for auth/router.py."""
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        logger.warning("ORB history skipped: invalid Telegram chat ID.")
        return 0

    if login_time is None:
        login_time = datetime.now(IST)
    elif login_time.tzinfo is None:
        login_time = login_time.replace(tzinfo=IST)
    else:
        login_time = login_time.astimezone(IST)

    try:
        message = build_today_summary(login_time)
    except Exception:
        logger.exception("Unable to build today's ORB history.")
        message = (
            "📌 MARKETMIND AI - TODAY'S ORB HISTORY\n\n"
            "History could not be read from Kite. "
            "Check that Kite is connected, then log in again."
        )

    send_telegram_message(chat_id, message)
    return 1


"""Kite historical candles and actual Kite quote snapshots.
No synthetic prices or generated market data.

Live dashboard indicators:
- Use actual Kite LTP for the currently forming candle.
- Recalculate indicators from the live LTP.
- Preserve original Kite OHLCV candles in the API response.
- Never modify completed candles with a later LTP.

Telegram notifications continue using completed candles only.
"""

import time
import math

from datetime import datetime, timedelta, timezone
from threading import Lock

from fastapi import HTTPException
from kiteconnect.exceptions import TokenException

from .oi_signal import kite_client
from . import oi_signal as shared
from .chart_indicators import enrich
from .market_session import intraday_session


IST = timezone(timedelta(hours=5, minutes=30))

INTERVALS = {
    "1m": "minute",
    "3m": "3minute",
    "5m": "5minute",
    "15m": "15minute",
    "30m": "30minute",
    "1H": "60minute",
    "1D": "day",
    "W": "day"
}

CANDLE_SECONDS = {
    "1m": 60,
    "3m": 180,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1H": 3600,
    "1D": 86400,
    "W": 604800
}

INDEX_INSTRUMENTS = {
    "NIFTY": ("NSE", "NIFTY 50", "NIFTY 50 · NIFTY spot"),
    "BANKNIFTY": ("NSE", "NIFTY BANK", "BANK NIFTY · BANKNIFTY spot"),
    "FINNIFTY": ("NSE", "NIFTY FIN SERVICE", "FINNIFTY · FINNIFTY spot"),
    "MIDCPNIFTY": ("NSE", "NIFTY MID SELECT", "MIDCPNIFTY · MIDCPNIFTY spot"),
    "NIFTYNXT50": ("NSE", "NIFTY NEXT 50", "NIFTY NEXT 50 · NIFTYNXT50 spot"),
    "SENSEX": ("BSE", "SENSEX", "SENSEX · SENSEX spot"),
    "BANKEX": ("BSE", "BANKEX", "BANKEX · BANKEX spot"),
}

_cache = {}
_history_cache = {}

_lock = Lock()
_instrument_cache_lock = Lock()

_exchange_instrument_cache = {}


# ---------------------------------------------------------
# EXCHANGE INSTRUMENT LOADER
# ---------------------------------------------------------

def exchange_instruments(kite, exchange, today):
    """Load and cache actual Kite exchange instruments."""

    with _instrument_cache_lock:
        cached = _exchange_instrument_cache.get(exchange)

        if cached and cached["date"] == today:
            return cached["rows"]

        try:
            rows = kite.instruments(exchange)

            if not isinstance(rows, list):
                raise ValueError(
                    f"Invalid instrument list returned for {exchange}"
                )

            _exchange_instrument_cache[exchange] = {
                "date": today,
                "rows": rows
            }

            return rows

        except Exception as exc:
            print(
                "[ChartService] Instrument loading failed:",
                exchange,
                str(exc)
            )

            raise HTTPException(
                503,
                f"Cannot load Kite {exchange} instruments. "
                "Check Kite connectivity and instrument access."
            ) from None


# ---------------------------------------------------------
# INDICATORS / TIME HELPERS
# ---------------------------------------------------------

def calculate_ema(prices, period):
    if not prices:
        return []

    values = [prices[0]]

    for price in prices[1:]:
        values.append(
            values[-1] + (price - values[-1]) * 2 / (period + 1)
        )

    return values


def calculate_rsi(prices, period=14):
    if len(prices) <= period:
        return None

    differences = [
        b - a
        for a, b in zip(prices, prices[1:])
    ]

    gain = sum(
        max(d, 0)
        for d in differences[:period]
    ) / period

    loss = sum(
        max(-d, 0)
        for d in differences[:period]
    ) / period

    for difference in differences[period:]:
        gain = (
            gain * (period - 1) + max(difference, 0)
        ) / period

        loss = (
            loss * (period - 1) + max(-difference, 0)
        ) / period

    if gain == loss == 0:
        return 50.0

    return (
        round(100 - 100 / (1 + gain / loss), 2)
        if loss
        else 100.0
    )


def weekly(candles):
    groups = {}

    for candle in candles:
        dt = datetime.fromtimestamp(candle["time"], IST)

        monday = (
            dt - timedelta(days=dt.weekday())
        ).replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0
        )

        bucket = int(monday.timestamp())

        if bucket not in groups:
            groups[bucket] = dict(candle, time=bucket)
        else:
            week = groups[bucket]

            week.update(
                high=max(week["high"], candle["high"]),
                low=min(week["low"], candle["low"]),
                close=candle["close"],
                volume=week["volume"] + candle["volume"]
            )

    return list(groups.values())


# ---------------------------------------------------------
# KITE CANDLE VALIDATION
# ---------------------------------------------------------

def normalize_records(records):
    by_time = {}

    for record in records:
        dt = record.get("date")

        if not isinstance(dt, datetime):
            raise HTTPException(
                503,
                "Kite candle timestamp invalid"
            )

        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)

        values = {
            key: record.get(key)
            for key in ("open", "high", "low", "close")
        }

        if any(
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(value)
            or value <= 0
            for value in values.values()
        ):
            raise HTTPException(
                503,
                "Kite returned invalid OHLC; no replacement price used"
            )

        if (
            values["high"] < max(
                values["open"],
                values["close"],
                values["low"]
            )
            or values["low"] > min(
                values["open"],
                values["close"]
            )
        ):
            raise HTTPException(
                503,
                "Inconsistent provider OHLC"
            )

        volume = record.get("volume", 0)

        if (
            not isinstance(volume, (int, float))
            or isinstance(volume, bool)
            or not math.isfinite(volume)
            or volume < 0
        ):
            raise HTTPException(
                503,
                "Invalid provider volume"
            )

        timestamp = int(dt.timestamp())

        by_time[timestamp] = dict(
            values,
            time=timestamp,
            volume=volume
        )

    return [
        by_time[timestamp]
        for timestamp in sorted(by_time)
    ]


# ---------------------------------------------------------
# QUOTE VALIDATION
# ---------------------------------------------------------

def valid_price(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


# ---------------------------------------------------------
# LIVE INDICATOR PRICE
# ---------------------------------------------------------

def prepare_live_indicator_candles(
    candles,
    ltp,
    quote,
    now,
    timeframe
):
    """Use actual fresh Kite LTP only in the indicator copy."""

    result = [dict(candle) for candle in candles]

    metadata = {
        "live_indicator_applied": False,
        "live_indicator_price": None,
        "live_indicator_candle_time": None,
        "live_indicator_source": "historical_kite_close",
    }

    if not result or timeframe not in CANDLE_SECONDS:
        return result, metadata

    if not valid_price(ltp):
        return result, metadata

    raw_timestamp = quote.get("timestamp")

    if raw_timestamp is None:
        return result, metadata

    try:
        quote_timestamp = shared.provider_time(raw_timestamp)
    except Exception:
        return result, metadata

    if quote_timestamp is None:
        return result, metadata

    quote_age = now.timestamp() - quote_timestamp

    if not (-5 <= quote_age <= 90):
        return result, metadata

    last = result[-1]
    candle_time = last.get("time")
    step = CANDLE_SECONDS[timeframe]

    if not isinstance(candle_time, (int, float)):
        return result, metadata

    current_time = now.timestamp()

    candle_is_forming = (
        candle_time <= current_time < candle_time + step
    )

    if not candle_is_forming:
        return result, metadata

    result[-1]["close"] = float(ltp)

    metadata.update({
        "live_indicator_applied": True,
        "live_indicator_price": float(ltp),
        "live_indicator_candle_time": int(candle_time),
        "live_indicator_source": "actual_kite_ltp",
    })

    return result, metadata


# ---------------------------------------------------------
# QUOTE FRESHNESS
# ---------------------------------------------------------

def quote_metadata(quote, candles, now, timeframe):
    raw = quote.get("timestamp")
    timestamp = None

    if raw is not None:
        try:
            timestamp = shared.provider_time(raw)
        except Exception:
            pass

    age = (
        now.timestamp() - timestamp
        if timestamp is not None
        else None
    )

    status = (
        "fresh"
        if age is not None and -5 <= age <= 90
        else "unverified"
        if timestamp is None
        else "stale"
    )

    last = candles[-1]["time"]
    step = CANDLE_SECONDS[timeframe]

    candle_recent = (
        0 <= now.timestamp() - last <= step + 120
    )

    return dict(
        quote_time=timestamp,
        quote_age_seconds=(
            max(0, int(age))
            if age is not None
            else None
        ),
        quote_status=status,
        status=(
            "fresh"
            if status == "fresh" and candle_recent
            else "stale"
        ),
        last_candle_time=last,
        last_candle_closed=(
            now.timestamp() >= last + step
        ),
        historical_candle_age_seconds=max(
            0,
            int(now.timestamp() - last)
        ),
        refresh_seconds=3,
        transport=(
            "Kite REST quote snapshots (3-second polling), "
            "not WebSocket ticks"
        ),
        indicator_source=(
            "Actual Kite historical OHLCV; "
            "current forming candle uses fresh actual Kite LTP "
            "when available"
        )
    )


# ---------------------------------------------------------
# INSTRUMENT RESOLUTION
# ---------------------------------------------------------

def resolve_instrument(kite, symbol, now):
    """Resolve the selected market to an actual Kite instrument."""

    if symbol in INDEX_INSTRUMENTS:
        exchange, tradingsymbol, label = INDEX_INSTRUMENTS[symbol]

        instruments = exchange_instruments(
            kite,
            exchange,
            now.date()
        )

        matches = [
            item
            for item in instruments
            if (
                item.get("exchange") == exchange
                and item.get("tradingsymbol") == tradingsymbol
                and item.get("instrument_token")
            )
        ]

        if matches:
            item = matches[0]

            return (
                item["instrument_token"],
                f"{exchange}:{tradingsymbol}",
                label,
                False
            )

        quote_key = f"{exchange}:{tradingsymbol}"

        try:
            quote_result = kite.ltp([quote_key])
            quote = quote_result.get(quote_key, {})
            token = quote.get("instrument_token")

            if token:
                return token, quote_key, label, False

        except Exception as exc:
            print(
                "[ChartService] Index LTP token lookup failed:",
                quote_key,
                str(exc)
            )

        raise HTTPException(
            503,
            f"Kite index instrument not found: {quote_key}. "
            f"Searched the {exchange} instrument list and LTP endpoint."
        )

    if symbol == "NIFTY_FUT":
        instruments = exchange_instruments(
            kite,
            "NFO",
            now.date()
        )

        futures = sorted(
            [
                item
                for item in instruments
                if (
                    item.get("name") == "NIFTY"
                    and item.get("instrument_type") == "FUT"
                    and item.get("exchange") == "NFO"
                    and item.get("instrument_token")
                    and shared.expiry_date(item["expiry"]) >= now.date()
                )
            ],
            key=lambda item: shared.expiry_date(item["expiry"])
        )

        if not futures:
            raise HTTPException(
                503,
                "No listed NIFTY futures contract"
            )

        item = futures[0]

        return (
            item["instrument_token"],
            "NFO:" + item["tradingsymbol"],
            item["tradingsymbol"] + " · NFO futures",
            True
        )

    if symbol == "CRUDE":
        instruments = exchange_instruments(
            kite,
            "MCX",
            now.date()
        )

        futures = sorted(
            [
                item
                for item in instruments
                if (
                    item.get("name") == "CRUDEOIL"
                    and item.get("instrument_type") == "FUT"
                    and item.get("exchange") == "MCX"
                    and item.get("instrument_token")
                    and shared.expiry_date(item["expiry"]) >= now.date()
                )
            ],
            key=lambda item: shared.expiry_date(item["expiry"])
        )

        if not futures:
            raise HTTPException(
                503,
                "No listed MCX CRUDEOIL futures contract"
            )

        item = futures[0]

        return (
            item["instrument_token"],
            "MCX:" + item["tradingsymbol"],
            item["tradingsymbol"] + " · MCX futures",
            True
        )

    raise HTTPException(
        422,
        "Unsupported chart symbol. Supported: "
        "NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY, "
        "NIFTYNXT50, SENSEX, BANKEX, CRUDE, NIFTY_FUT"
    )


# ---------------------------------------------------------
# HISTORY RANGE HELPERS
# ---------------------------------------------------------

def _session_open(day):
    """Regular Indian market opening time in IST."""

    return datetime(
        day.year,
        day.month,
        day.day,
        9,
        15,
        tzinfo=IST
    )


def _fetch_records(kite, token, timeframe, start, end):
    """Fetch actual Kite candles in provider-safe date chunks."""

    records = []

    max_days = (
        900
        if timeframe in ("1D", "W")
        else 55
    )

    cursor = start

    while cursor < end:
        chunk_end = min(
            end,
            cursor + timedelta(days=max_days)
        )

        records.extend(
            kite.historical_data(
                token,
                cursor,
                chunk_end,
                INTERVALS[timeframe]
            )
        )

        if chunk_end <= cursor:
            break

        cursor = chunk_end

    return normalize_records(records)


def _fetch_latest_session(kite, token, timeframe, now):
    """
    Fetch only the latest available trading session.
    On weekends/holidays, look backwards until Kite returns candles.
    """

    if timeframe in ("1D", "W"):
        start = now - timedelta(days=400 if timeframe == "1D" else 1900)
        return _fetch_records(kite, token, timeframe, start, now)

    for days_back in range(0, 15):
        day = (now - timedelta(days=days_back)).date()
        start = _session_open(day)

        if start >= now:
            continue

        records = _fetch_records(
            kite,
            token,
            timeframe,
            start,
            now
        )

        if records:
            return records

    return []


# ---------------------------------------------------------
# MAIN CHART DATA
# ---------------------------------------------------------

def get_chart_data(
    symbol="NIFTY",
    timeframe="5m",
    count=60,
    session=False,
    before=None
):
    """
    Initial session request:
        Fetch the latest available trading session only.

    Historical request:
        Pass before=<Unix timestamp> to fetch an earlier chunk.

    `before` is wired to the API route in the next replacement step.
    """

    symbol = symbol.strip().upper()

    supported_symbols = (
        set(INDEX_INSTRUMENTS.keys())
        | {"NIFTY_FUT", "CRUDE"}
    )

    if (
        symbol not in supported_symbols
        or timeframe not in INTERVALS
    ):
        raise HTTPException(
            422,
            "Unsupported chart symbol or timeframe"
        )

    if before is not None and timeframe in ("1D", "W"):
        raise HTTPException(
            422,
            "Historical pagination currently supports intraday timeframes only."
        )

    with _lock:
        try:
            kite = kite_client()
            now = datetime.now(IST)

            (
                token,
                quote_key,
                instrument,
                volume_supported
            ) = resolve_instrument(
                kite,
                symbol,
                now
            )

            history_key = (token, timeframe)
            previous = _history_cache.get(history_key)

            if before is not None:
                # Fetch a historical page ending before the supplied candle.
                before_timestamp = float(before)

                if not math.isfinite(before_timestamp):
                    raise HTTPException(
                        422,
                        "Invalid historical pagination timestamp."
                    )

                page_end = datetime.fromtimestamp(
                    before_timestamp,
                    IST
                )

                page_days = 7
                page_start = page_end - timedelta(days=page_days)

                # Warm-up history supports indicator calculation on
                # the historical page. This is real Kite history.
                warmup_start = page_start - timedelta(days=7)

                warmup_records = _fetch_records(
                    kite,
                    token,
                    timeframe,
                    warmup_start,
                    page_start
                )

                page_records = _fetch_records(
                    kite,
                    token,
                    timeframe,
                    page_start,
                    page_end
                )

                if not page_records:
                    raise HTTPException(
                        404,
                        "No older Kite candles are available for this chart."
                    )

                raw_by_time = {
                    candle["time"]: candle
                    for candle in warmup_records + page_records
                }

                raw = [
                    raw_by_time[timestamp]
                    for timestamp in sorted(raw_by_time)
                ]

                # Keep the page and warm-up candles together so indicators
                # are calculated from actual historical prices.
                candles = (
                    weekly(raw)
                    if timeframe == "W"
                    else raw
                )

                is_history_page = True

            else:
                cache_key = (symbol, timeframe)
                cached = _cache.get(cache_key)

                if (
                    cached
                    and time.monotonic() - cached[0] < 3
                    and not session
                ):
                    return intraday_session(
                        cached[1],
                        count=count,
                        enabled=session
                    )

                # For a session request, fetch only the latest trading
                # session instead of the previous 55 days.
                if session:
                    raw = _fetch_latest_session(
                        kite,
                        token,
                        timeframe,
                        now
                    )
                else:
                    # Keep the legacy full-history behavior for callers
                    # that have not yet switched to session-first loading.
                    days = (
                        1900
                        if timeframe == "W"
                        else 400
                        if timeframe == "1D"
                        else 55
                    )

                    raw = _fetch_records(
                        kite,
                        token,
                        timeframe,
                        now - timedelta(days=days),
                        now
                    )

                if not raw:
                    raise HTTPException(
                        503,
                        "No historical candles returned by Kite. "
                        "Check instrument, token and historical-data access."
                    )

                candles = (
                    weekly(raw)
                    if timeframe == "W"
                    else raw
                )

                is_history_page = False

            if not candles:
                raise HTTPException(
                    503,
                    "No valid actual Kite candles"
                )

            # Save only the latest-session/full response in the short cache.
            if not is_history_page:
                _history_cache[history_key] = {
                    "candles": candles,
                    "loaded": time.monotonic()
                }

            # Fetch actual current Kite quote.
            quote_response = kite.quote([quote_key])
            quote = quote_response.get(quote_key, {})

            ltp = quote.get("last_price")
            close = (quote.get("ohlc") or {}).get("close")

            if not valid_price(ltp):
                raise HTTPException(
                    503,
                    "Actual Kite LTP unavailable. "
                    "No candle-close substitution was used."
                )

            valid_close = valid_price(close)

            change = (
                ltp - close
                if valid_close
                else None
            )

            full = dict(
                symbol=symbol,
                timeframe=timeframe,
                source="kite",
                data_mode=(
                    "Actual Kite historical OHLCV + actual Kite LTP"
                ),
                instrument=instrument,
                instrument_token=token,
                quote_key=quote_key,
                candles=candles,
                indicators=dict(
                    ltp=ltp,
                    change=(
                        round(change, 2)
                        if change is not None
                        else None
                    ),
                    change_pct=(
                        round(change / close * 100, 2)
                        if change is not None
                        else None
                    )
                ),
                fetched_at=datetime.now(IST).isoformat()
            )

            # LIVE INDICATOR CALCULATION
            indicator_candles, live_metadata = (
                prepare_live_indicator_candles(
                    candles=candles,
                    ltp=ltp,
                    quote=quote,
                    now=datetime.now(IST),
                    timeframe=timeframe
                )
            )

            indicator_input = dict(full)
            indicator_input["candles"] = indicator_candles

            full = enrich(
                indicator_input,
                volume_supported=volume_supported
            )

            # Preserve original Kite OHLCV values.
            full["candles"] = candles

            full.update(live_metadata)

            full["indicator_calculation"] = (
                "Live indicators use actual Kite LTP for the "
                "currently forming candle when quote is fresh. "
                "Otherwise indicators use historical Kite closes."
            )

            full["telegram_calculation"] = (
                "Telegram notifications must continue using "
                "completed candles only."
            )

            full.update(
                quote_metadata(
                    quote,
                    candles,
                    datetime.now(IST),
                    timeframe
                )
            )

            full["latest_tick"] = dict(
                candles[-1],
                ema9=full["indicators"]["ema9"],
                ema21=full["indicators"]["ema21"],
                ma8=full["indicators"]["ma8"],
                wma8=full["indicators"]["wma8"],
                ma_wma_signal=full["indicators"]["ma_wma_signal"]
            )

            full["warmup_bars"] = len(candles)

            full["comparison_note"] = (
                "For comparison with TradingView, use the identical "
                "instrument/contract, timeframe, candle session and "
                "indicator settings. Live dashboard indicators may "
                "use the current Kite LTP; completed-candle Telegram "
                "signals do not."
            )

            if not is_history_page:
                _cache[(symbol, timeframe)] = (
                    time.monotonic(),
                    full
                )

            if is_history_page:
                # Return only the requested historical page candles.
                # Indicator arrays retain their warm-up data for now;
                # frontend will merge candle pages by actual timestamp.
                page_start_timestamp = int(page_start.timestamp())
                page_end_timestamp = int(page_end.timestamp())

                full["candles"] = [
                    candle
                    for candle in candles
                    if page_start_timestamp <= candle["time"] < page_end_timestamp
                ]

                full["history_page"] = True
                full["has_more_history"] = True

            else:
                full["history_page"] = False
                full["has_more_history"] = True

            return intraday_session(
                full,
                count=count,
                enabled=session and not is_history_page
            )

        except TokenException:
            raise HTTPException(
                401,
                "Kite session expired. Update token and restart."
            ) from None

        except HTTPException:
            raise

        except Exception as exc:
            print(
                "[ChartService] Chart fetch error:",
                symbol,
                str(exc)
            )

            raise HTTPException(
                503,
                "Actual Kite chart data unavailable; verify "
                "instrument mapping, token, historical-data "
                "access and network."
            ) from None

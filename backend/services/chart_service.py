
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
    """
    Load instruments from the requested exchange.

    Cached once per exchange per trading date.
    This deliberately does not use shared.instruments(),
    because that function loads NFO only.
    """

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

    for p in prices[1:]:
        values.append(
            values[-1] + (p - values[-1]) * 2 / (period + 1)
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

    for d in differences[period:]:
        gain = (
            gain * (period - 1) + max(d, 0)
        ) / period

        loss = (
            loss * (period - 1) + max(-d, 0)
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

    for c in candles:
        dt = datetime.fromtimestamp(c["time"], IST)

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
            groups[bucket] = dict(c, time=bucket)

        else:
            w = groups[bucket]

            w.update(
                high=max(w["high"], c["high"]),
                low=min(w["low"], c["low"]),
                close=c["close"],
                volume=w["volume"] + c["volume"]
            )

    return list(groups.values())


# ---------------------------------------------------------
# KITE CANDLE VALIDATION
# ---------------------------------------------------------

def normalize_records(records):
    by_time = {}

    for r in records:
        dt = r.get("date")

        if not isinstance(dt, datetime):
            raise HTTPException(
                503,
                "Kite candle timestamp invalid"
            )

        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)

        values = {
            k: r.get(k)
            for k in ("open", "high", "low", "close")
        }

        if any(
            not isinstance(v, (int, float))
            or isinstance(v, bool)
            or not math.isfinite(v)
            or v <= 0
            for v in values.values()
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

        volume = r.get("volume", 0)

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
        by_time[t]
        for t in sorted(by_time)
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
    """
    Create an indicator-only candle list.

    If the last Kite candle is still forming and the Kite quote
    timestamp is fresh, its close is replaced by the actual LTP.

    Original API OHLCV candles are never changed.

    This function does not create OHLCV candles, volume, highs,
    lows, or prices.
    """

    result = [dict(c) for c in candles]

    metadata = {
        "live_indicator_applied": False,
        "live_indicator_price": None,
        "live_indicator_candle_time": None,
        "live_indicator_source": "historical_kite_close",
    }

    if not result:
        return result, metadata

    if timeframe not in CANDLE_SECONDS:
        return result, metadata

    if not valid_price(ltp):
        return result, metadata

    # Verify that Kite supplied a recent quote timestamp.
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

    # Do not calculate live indicators from stale or future quotes.
    if not (-5 <= quote_age <= 90):
        return result, metadata

    last = result[-1]
    candle_time = last.get("time")
    step = CANDLE_SECONDS[timeframe]

    if not isinstance(candle_time, (int, float)):
        return result, metadata

    current_time = now.timestamp()

    # The last candle must be the currently forming candle.
    # Never overwrite a completed historical candle with LTP.
    candle_is_forming = (
        candle_time <= current_time < candle_time + step
    )

    if not candle_is_forming:
        return result, metadata

    # Replace only the close in this private indicator copy.
    # The original OHLCV response remains unchanged.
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
    ts = None

    if raw is not None:
        try:
            ts = shared.provider_time(raw)
        except Exception:
            pass

    age = (
        now.timestamp() - ts
        if ts is not None
        else None
    )

    status = (
        "fresh"
        if age is not None and -5 <= age <= 90
        else "unverified"
        if ts is None
        else "stale"
    )

    last = candles[-1]["time"]

    step = CANDLE_SECONDS[timeframe]

    candle_recent = (
        0 <= now.timestamp() - last <= step + 120
    )

    return dict(
        quote_time=ts,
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

    # NSE AND BSE INDEX INSTRUMENTS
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

        # Fallback: ask Kite's actual LTP endpoint for the token.
        quote_key = f"{exchange}:{tradingsymbol}"

        try:
            quote_result = kite.ltp([quote_key])
            quote = quote_result.get(quote_key, {})

            token = quote.get("instrument_token")

            if token:
                return (
                    token,
                    quote_key,
                    label,
                    False
                )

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

    # NIFTY FRONT-MONTH FUTURES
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
                    and shared.expiry_date(
                        item["expiry"]
                    ) >= now.date()
                )
            ],
            key=lambda item: shared.expiry_date(
                item["expiry"]
            )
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

    # MCX CRUDE OIL FUTURES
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
                    and shared.expiry_date(
                        item["expiry"]
                    ) >= now.date()
                )
            ],
            key=lambda item: shared.expiry_date(
                item["expiry"]
            )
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
# MAIN CHART DATA
# ---------------------------------------------------------

def get_chart_data(
    symbol="NIFTY",
    timeframe="5m",
    count=60,
    session=False
):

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

    with _lock:

        key = (symbol, timeframe)
        cached = _cache.get(key)

        # Cached REST response for three seconds.
        if (
            cached
            and time.monotonic() - cached[0] < 3
        ):
            full = cached[1]

        else:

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

                days = (
                    1900
                    if timeframe == "W"
                    else 400
                    if timeframe == "1D"
                    else 55
                )

                history_key = (token, timeframe)
                previous = _history_cache.get(history_key)

                full_reload = (
                    previous is None
                    or time.monotonic() - previous["loaded"] >= 1800
                )

                if full_reload:
                    start = now - timedelta(days=days)
                    existing = {}
                    loaded = time.monotonic()

                else:
                    step = CANDLE_SECONDS[timeframe]

                    start = datetime.fromtimestamp(
                        previous["candles"][-1]["time"] - 2 * step,
                        IST
                    )

                    existing = {
                        c["time"]: c
                        for c in previous["candles"]
                    }

                    loaded = previous["loaded"]

                records = []

                while start < now:

                    end = min(
                        now,
                        start + timedelta(
                            days=900
                            if timeframe in ("1D", "W")
                            else 55
                        )
                    )

                    records.extend(
                        kite.historical_data(
                            token,
                            start,
                            end,
                            INTERVALS[timeframe]
                        )
                    )

                    start = end

                incoming = normalize_records(records)

                if not incoming:
                    raise HTTPException(
                        503,
                        "No historical candles returned by Kite. "
                        "Check the instrument, token and historical-data access."
                    )

                existing.update({
                    c["time"]: c
                    for c in incoming
                })

                raw = [
                    existing[t]
                    for t in sorted(existing)
                    if t <= now.timestamp()
                ]

                if not raw:
                    raise HTTPException(
                        503,
                        "No valid actual Kite candles"
                    )

                _history_cache[history_key] = dict(
                    candles=raw,
                    loaded=loaded
                )

                candles = (
                    weekly(raw)
                    if timeframe == "W"
                    else raw
                )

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

                    # Original provider candles remain untouched.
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

                # -------------------------------------------------
                # LIVE INDICATOR CALCULATION
                # -------------------------------------------------

                indicator_candles, live_metadata = (
                    prepare_live_indicator_candles(
                        candles=candles,
                        ltp=ltp,
                        quote=quote,
                        now=datetime.now(IST),
                        timeframe=timeframe
                    )
                )

                # enrich() calculates EMA, WMA, MA, MACD, RSI etc.
                # It receives the indicator-only candle copy.
                # The original API candles are restored immediately
                # afterwards so their OHLCV values remain authentic.
                indicator_input = dict(full)
                indicator_input["candles"] = indicator_candles

                full = enrich(
                    indicator_input,
                    volume_supported=volume_supported
                )

                # Restore original Kite OHLCV candles.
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

                # Quote freshness metadata.
                full.update(
                    quote_metadata(
                        quote,
                        candles,
                        datetime.now(IST),
                        timeframe
                    )
                )

                # Latest tick uses original Kite candle OHLCV.
                # Indicator values can reflect the live LTP overlay.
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

                _cache[key] = (
                    time.monotonic(),
                    full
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

        return intraday_session(
            full,
            count=count,
            enabled=session
        )

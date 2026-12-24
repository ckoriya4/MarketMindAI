
"""Kite OHLCV chart data for an individually selected listed option contract.

All candles, prices and traded volumes come from Kite. No synthetic data is used.
"""

import logging
import math
import time

from datetime import datetime, timedelta, timezone
from threading import Lock

from fastapi import HTTPException
from kiteconnect.exceptions import TokenException

from . import oi_signal as shared
from .chart_service import (
    INTERVALS,
    normalize_records,
    quote_metadata,
    weekly,
)
from .chart_indicators import enrich
from .market_session import intraday_session
from .option_chain import OPTION_EXCHANGE, listed


IST = timezone(timedelta(hours=5, minutes=30))

_cache = {}
_history_cache = {}
_lock = Lock()


def _parse_expiry(value):
    if not value:
        raise HTTPException(422, "An option expiry is required.")

    if hasattr(value, "date"):
        return value.date() if isinstance(value, datetime) else value

    text = str(value).strip().upper()

    for fmt in ("%Y-%m-%d", "%d-%b-%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue

    raise HTTPException(
        422,
        "Expiry must use YYYY-MM-DD or DD-MMM-YYYY format."
    )


def _step_seconds(timeframe):
    return {
        "1m": 60,
        "3m": 180,
        "5m": 300,
        "15m": 900,
        "30m": 1800,
        "1H": 3600,
        "1D": 86400,
        "W": 604800,
    }[timeframe]


def _session_open(day):
    return datetime(
        day.year,
        day.month,
        day.day,
        9,
        15,
        tzinfo=IST
    )


def _fetch_records(kite, token, timeframe, start, end):
    """Fetch and validate actual Kite candles in safe date chunks."""

    records = []
    max_days = 900 if timeframe in ("1D", "W") else 55
    cursor = start

    while cursor < end:
        chunk_end = min(
            end,
            cursor + timedelta(days=max_days)
        )

        records.extend(
            kite.historical_data(
                int(token),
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
    Fetch the latest available regular trading session.
    Weekend/holiday requests fall back to the most recent session
    for which Kite returns candles.
    """

    if timeframe in ("1D", "W"):
        lookback = 400 if timeframe == "1D" else 1900

        return _fetch_records(
            kite,
            token,
            timeframe,
            now - timedelta(days=lookback),
            now
        )

    for days_back in range(15):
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


def _trim_time_series_fields(data, start_timestamp, end_timestamp):
    """
    Keep candle-aligned indicator arrays restricted to the requested
    historical page. Fields without candle timestamps are preserved.
    """

    result = dict(data)

    candle_times = {
        candle["time"]
        for candle in result.get("candles", [])
        if start_timestamp <= candle["time"] < end_timestamp
    }

    for key, value in list(result.items()):
        if not isinstance(value, list) or not value:
            continue

        if not all(
            isinstance(item, dict) and "time" in item
            for item in value
        ):
            continue

        result[key] = [
            item
            for item in value
            if item["time"] in candle_times
        ]

    result["candles"] = [
        candle
        for candle in result.get("candles", [])
        if start_timestamp <= candle["time"] < end_timestamp
    ]

    return result


def get_option_chart_data(
    symbol="NIFTY",
    expiry=None,
    strike=None,
    option_type="CE",
    timeframe="15m",
    count=1000,
    session=True,
    before=None,
):
    """Return actual Kite candles and indicators for one listed option."""

    symbol = str(symbol).strip().upper()
    option_type = str(option_type).strip().upper()

    if symbol not in OPTION_EXCHANGE:
        raise HTTPException(422, "Unsupported option-chain market.")

    if option_type not in ("CE", "PE"):
        raise HTTPException(422, "option_type must be CE or PE.")

    if timeframe not in INTERVALS:
        raise HTTPException(422, "Unsupported chart timeframe.")

    if (
        not isinstance(strike, (int, float))
        or isinstance(strike, bool)
        or not math.isfinite(strike)
        or strike <= 0
    ):
        raise HTTPException(422, "A valid option strike is required.")

    try:
        count = int(count)
    except (TypeError, ValueError):
        raise HTTPException(422, "Invalid candle count.") from None

    if not 20 <= count <= 1000:
        raise HTTPException(422, "count must be between 20 and 1000.")

    if before is not None and timeframe in ("1D", "W"):
        raise HTTPException(
            422,
            "Historical pagination currently supports intraday timeframes only."
        )

    selected_expiry = _parse_expiry(expiry)
    strike = float(strike)
    exchange = OPTION_EXCHANGE[symbol]

    with _lock:
        now = datetime.now(IST)

        try:
            kite = shared.kite_client()
            contracts = listed(kite, symbol, now)

            matches = [
                row
                for row in contracts
                if (
                    shared.expiry_date(row["expiry"]) == selected_expiry
                    and row.get("instrument_type") == option_type
                    and math.isclose(
                        float(row.get("strike", 0)),
                        strike,
                        rel_tol=0,
                        abs_tol=0.0001,
                    )
                )
            ]

            if not matches:
                raise HTTPException(
                    404,
                    f"No listed {symbol} {strike:g} {option_type} contract "
                    f"for expiry {selected_expiry.isoformat()}.",
                )

            contract = matches[0]
            token = contract.get("instrument_token")
            tradingsymbol = contract.get("tradingsymbol")
            contract_exchange = contract.get("exchange") or exchange

            if not token or not tradingsymbol:
                raise HTTPException(
                    503,
                    "Kite did not return a valid instrument token for this option.",
                )

            token = int(token)
            quote_key = f"{contract_exchange}:{tradingsymbol}"

            history_key = (token, timeframe)
            previous = _history_cache.get(history_key)

            is_history_page = before is not None

            if is_history_page:
                try:
                    before_timestamp = float(before)
                except (TypeError, ValueError):
                    raise HTTPException(
                        422,
                        "Invalid historical pagination timestamp."
                    ) from None

                if not math.isfinite(before_timestamp):
                    raise HTTPException(
                        422,
                        "Invalid historical pagination timestamp."
                    )

                page_end = datetime.fromtimestamp(
                    before_timestamp,
                    IST
                )

                page_start = page_end - timedelta(days=7)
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
                        "No older Kite candles are available for this option contract."
                    )

                raw_by_time = {
                    candle["time"]: candle
                    for candle in warmup_records + page_records
                }

                raw_candles = [
                    raw_by_time[timestamp]
                    for timestamp in sorted(raw_by_time)
                ]

            else:
                cache_key = (
                    symbol,
                    selected_expiry.isoformat(),
                    strike,
                    option_type,
                    timeframe,
                    count,
                    bool(session),
                )

                cached = _cache.get(cache_key)

                if cached and time.monotonic() - cached[0] < 3:
                    return cached[1]

                if session:
                    raw_candles = _fetch_latest_session(
                        kite,
                        token,
                        timeframe,
                        now
                    )

                else:
                    lookback_days = (
                        1900 if timeframe == "W"
                        else 400 if timeframe == "1D"
                        else 55
                    )

                    raw_candles = _fetch_records(
                        kite,
                        token,
                        timeframe,
                        now - timedelta(days=lookback_days),
                        now
                    )

                if not raw_candles:
                    raise HTTPException(
                        503,
                        "Kite returned no historical candles for the selected option contract.",
                    )

                _history_cache[history_key] = {
                    "candles": raw_candles,
                    "loaded": time.monotonic(),
                }

            if not raw_candles:
                raise HTTPException(
                    503,
                    "No valid Kite candles are available."
                )

            candles = (
                weekly(raw_candles)
                if timeframe == "W"
                else raw_candles
            )

            quote_response = kite.quote([quote_key])
            quote = quote_response.get(quote_key, {})
            ltp = quote.get("last_price")

            if (
                not isinstance(ltp, (int, float))
                or isinstance(ltp, bool)
                or not math.isfinite(ltp)
                or ltp <= 0
            ):
                raise HTTPException(
                    503,
                    f"Kite live quote is unavailable for {quote_key}.",
                )

            previous_close = (quote.get("ohlc") or {}).get("close")

            valid_previous_close = (
                isinstance(previous_close, (int, float))
                and not isinstance(previous_close, bool)
                and math.isfinite(previous_close)
                and previous_close > 0
            )

            change = (
                ltp - previous_close
                if valid_previous_close
                else None
            )

            instrument_label = (
                f"{symbol} {strike:g} {option_type} · "
                f"{selected_expiry.strftime('%d-%b-%Y').upper()} · "
                f"{contract_exchange}"
            )

            full = {
                "symbol": symbol,
                "timeframe": timeframe,
                "source": "kite",
                "data_mode": "Actual Kite option-contract OHLCV + live quote",
                "instrument": instrument_label,
                "instrument_token": token,
                "quote_key": quote_key,
                "option_contract": {
                    "symbol": symbol,
                    "exchange": contract_exchange,
                    "tradingsymbol": tradingsymbol,
                    "expiry": selected_expiry.isoformat(),
                    "strike": strike,
                    "option_type": option_type,
                },
                "selected_expiry": selected_expiry.strftime("%d-%b-%Y").upper(),
                "selected_strike": strike,
                "selected_option_type": option_type,
                "candles": candles,
                "indicators": {
                    "ltp": float(ltp),
                    "change": (
                        round(change, 2)
                        if change is not None
                        else None
                    ),
                    "change_pct": (
                        round(change / previous_close * 100, 2)
                        if change is not None
                        else None
                    ),
                },
                "fetched_at": now.isoformat(),
            }

            full = enrich(full, volume_supported=True)

            full.update(
                quote_metadata(
                    quote,
                    candles,
                    now,
                    timeframe
                )
            )

            indicators = full["indicators"]

            full["latest_tick"] = dict(
                candles[-1],
                ema9=indicators.get("ema9"),
                ema21=indicators.get("ema21"),
                ma8=indicators.get("ma8"),
                wma8=indicators.get("wma8"),
                ma_wma_signal=indicators.get("ma_wma_signal"),
            )

            full["warmup_bars"] = len(candles)

            full["comparison_note"] = (
                "All chart prices and volume are from the selected listed option contract. "
                "Indicators are calculated from its own Kite OHLCV candles."
            )

            if is_history_page:
                page_start_timestamp = int(page_start.timestamp())
                page_end_timestamp = int(page_end.timestamp())

                full = _trim_time_series_fields(
                    full,
                    page_start_timestamp,
                    page_end_timestamp
                )

                full["history_page"] = True
                full["has_more_history"] = True

                return full

            result = intraday_session(
                full,
                count=count,
                enabled=bool(session),
            )

            result["history_page"] = False
            result["has_more_history"] = True

            _cache[cache_key] = (
                time.monotonic(),
                result
            )

            return result

        except TokenException:
            raise HTTPException(
                401,
                "Kite session expired. Login again and restart the backend.",
            ) from None

        except HTTPException:
            raise

        except Exception:
            logging.exception(
                "Option chart fetch failed: %s %s %s %s",
                symbol,
                selected_expiry,
                strike,
                option_type,
            )

            raise HTTPException(
                503,
                "Actual Kite option-chart data unavailable. Check contract listing, "
                "Kite historical access, quote access and connectivity.",
            ) from None

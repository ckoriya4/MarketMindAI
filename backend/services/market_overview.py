
"""Live market-strip snapshots.

Indian market:
- Actual Kite quotes.
- Existing MCX crude quote.
- No simulated prices.

Global market:
- Yahoo Finance public chart endpoint (free, may be delayed).
- Independent 60-second cache to avoid excessive requests.
- Missing quotes are marked unavailable.
- No PostgreSQL or additional database is used.
"""

import math
import time
import requests

from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
# from threading import Lock
from threading import RLock

from fastapi import APIRouter, HTTPException
from kiteconnect.exceptions import TokenException

from .oi_signal import IST, kite_client, provider_time
from .energy_service import mcx_quote


router = APIRouter()

# _lock = Lock()
_lock = RLock()

_cache = None
_cache_at = 0.0

_global_cache = None
_global_cache_at = 0.0

_history = {}

GLOBAL_CACHE_SECONDS = 60
GLOBAL_REQUEST_TIMEOUT = 4
GLOBAL_MAX_WORKERS = 12

YAHOO_CHART_URL = (
    "https://query1.finance.yahoo.com/v8/finance/chart/{}"
)


# ---------------------------------------------------------
# LIVE INDIAN INDEX INSTRUMENTS
# ---------------------------------------------------------

INDEX_KEYS = {
    "NIFTY": ("NIFTY 50", "NSE:NIFTY 50"),
    "BANKNIFTY": ("BANK NIFTY", "NSE:NIFTY BANK"),
    "FINNIFTY": ("FINNIFTY", "NSE:NIFTY FIN SERVICE"),
    "MIDCPNIFTY": ("MIDCPNIFTY", "NSE:NIFTY MID SELECT"),
    "NIFTYNXT50": ("NIFTY NEXT 50", "NSE:NIFTY NEXT 50"),
    "SENSEX": ("SENSEX", "BSE:SENSEX"),
    "BANKEX": ("BANKEX", "BSE:BANKEX"),
}


# ---------------------------------------------------------
# GLOBAL MARKET SYMBOLS
# ---------------------------------------------------------
# Yahoo Finance symbols.
# Availability and quote delays depend on the provider.

GLOBAL_MARKETS = [
    {
        "id": "GLOBAL_DJIA",
        "name": "DOW JONES",
        "symbol": "^DJI",
        "region": "USA",
        "category": "index",
        "priority": "Very High",
        "currency": "USD",
    },
    {
        "id": "GLOBAL_NASDAQ100",
        "name": "NASDAQ 100",
        "symbol": "^NDX",
        "region": "USA",
        "category": "index",
        "priority": "Very High",
        "currency": "USD",
    },
    {
        "id": "GLOBAL_SP500",
        "name": "S&P 500",
        "symbol": "^GSPC",
        "region": "USA",
        "category": "index",
        "priority": "Very High",
        "currency": "USD",
    },
    {
        "id": "GLOBAL_NIKKEI",
        "name": "NIKKEI 225",
        "symbol": "^N225",
        "region": "Japan",
        "category": "index",
        "priority": "High",
        "currency": "JPY",
    },
    {
        "id": "GLOBAL_HANGSENG",
        "name": "HANG SENG",
        "symbol": "^HSI",
        "region": "Hong Kong",
        "category": "index",
        "priority": "High",
        "currency": "HKD",
    },
    {
        "id": "GLOBAL_SHANGHAI",
        "name": "SHANGHAI COMPOSITE",
        "symbol": "000001.SS",
        "region": "China",
        "category": "index",
        "priority": "High",
        "currency": "CNY",
    },
    {
        "id": "GLOBAL_KOSPI",
        "name": "KOSPI",
        "symbol": "^KS11",
        "region": "South Korea",
        "category": "index",
        "priority": "High",
        "currency": "KRW",
    },
    {
        "id": "GLOBAL_STI",
        "name": "STRAITS TIMES",
        "symbol": "^STI",
        "region": "Singapore",
        "category": "index",
        "priority": "Medium",
        "currency": "SGD",
    },
    {
        "id": "GLOBAL_TAIEX",
        "name": "TAIEX",
        "symbol": "^TWII",
        "region": "Taiwan",
        "category": "index",
        "priority": "Medium",
        "currency": "TWD",
    },
    {
        "id": "GLOBAL_ASX200",
        "name": "ASX 200",
        "symbol": "^AXJO",
        "region": "Australia",
        "category": "index",
        "priority": "Medium",
        "currency": "AUD",
    },
    {
        "id": "GLOBAL_FTSE",
        "name": "FTSE 100",
        "symbol": "^FTSE",
        "region": "UK",
        "category": "index",
        "priority": "High",
        "currency": "GBP",
    },
    {
        "id": "GLOBAL_DAX",
        "name": "DAX",
        "symbol": "^GDAXI",
        "region": "Germany",
        "category": "index",
        "priority": "High",
        "currency": "EUR",
    },
    {
        "id": "GLOBAL_CAC40",
        "name": "CAC 40",
        "symbol": "^FCHI",
        "region": "France",
        "category": "index",
        "priority": "Medium",
        "currency": "EUR",
    },
    {
        "id": "GLOBAL_EUROSTOXX50",
        "name": "EURO STOXX 50",
        "symbol": "^STOXX50E",
        "region": "Europe",
        "category": "index",
        "priority": "High",
        "currency": "EUR",
    },
    {
        "id": "GLOBAL_GIFT_NIFTY",
        "name": "GIFT NIFTY",
        "symbol": "GIFTNIFTY.NS",
        "region": "India",
        "category": "index",
        "priority": "Very High",
        "currency": "USD",
    },
    {
        "id": "GLOBAL_DXY",
        "name": "US DOLLAR INDEX",
        "symbol": "DX-Y.NYB",
        "region": "USA",
        "category": "currency",
        "priority": "High",
        "currency": "USD",
    },
    {
        "id": "GLOBAL_USDINR",
        "name": "USD / INR",
        "symbol": "USDINR=X",
        "region": "India",
        "category": "forex",
        "priority": "High",
        "currency": "INR",
    },
    {
        "id": "GLOBAL_BRENT",
        "name": "BRENT CRUDE",
        "symbol": "BZ=F",
        "region": "Global",
        "category": "commodity",
        "priority": "High",
        "currency": "USD",
    },
    {
        "id": "GLOBAL_WTI",
        "name": "WTI CRUDE",
        "symbol": "CL=F",
        "region": "USA",
        "category": "commodity",
        "priority": "High",
        "currency": "USD",
    },
    {
        "id": "GLOBAL_GOLD",
        "name": "GOLD",
        "symbol": "GC=F",
        "region": "Global",
        "category": "commodity",
        "priority": "High",
        "currency": "USD",
    },
    {
        "id": "GLOBAL_SILVER",
        "name": "SILVER",
        "symbol": "SI=F",
        "region": "Global",
        "category": "commodity",
        "priority": "Medium",
        "currency": "USD",
    },
    {
        "id": "GLOBAL_US10Y",
        "name": "US 10Y BOND YIELD",
        "symbol": "^TNX",
        "region": "USA",
        "category": "bond",
        "priority": "High",
        "currency": "%",
    },
    {
        "id": "GLOBAL_USVIX",
        "name": "US VIX",
        "symbol": "^VIX",
        "region": "USA",
        "category": "volatility",
        "priority": "High",
        "currency": "USD",
    },
    {
        "id": "GLOBAL_INDIAVIX",
        "name": "INDIA VIX",
        "symbol": "^INDIAVIX",
        "region": "India",
        "category": "volatility",
        "priority": "High",
        "currency": "INR",
    },
    {
        "id": "GLOBAL_DOW_FUTURES",
        "name": "DOW FUTURES",
        "symbol": "YM=F",
        "region": "USA",
        "category": "futures",
        "priority": "High",
        "currency": "USD",
    },
    {
        "id": "GLOBAL_NASDAQ_FUTURES",
        "name": "NASDAQ FUTURES",
        "symbol": "NQ=F",
        "region": "USA",
        "category": "futures",
        "priority": "High",
        "currency": "USD",
    },
    {
        "id": "GLOBAL_SP500_FUTURES",
        "name": "S&P 500 FUTURES",
        "symbol": "ES=F",
        "region": "USA",
        "category": "futures",
        "priority": "High",
        "currency": "USD",
    },
]


# FII/DII is deliberately not assigned a fabricated quote.
# It needs a separate official NSE data integration.

NON_QUOTE_MARKETS = [
    {
        "id": "GLOBAL_FII_DII",
        "name": "FII / DII DATA",
        "symbol": "FII_DII",
        "region": "India",
        "category": "institutional",
        "priority": "High",
        "currency": "INR",
    },
]


# ---------------------------------------------------------
# HELPERS
# ---------------------------------------------------------

def finite(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def change_values(price, previous):

    if not finite(previous) or previous <= 0:
        return None, None

    change = price - previous

    return (
        round(change, 2),
        round(change / previous * 100, 2),
    )


def atm_strike(price, step=50):

    return int(
        math.floor(price / step + 0.5) * step
    )


# ---------------------------------------------------------
# MINI CHART HISTORY
# ---------------------------------------------------------

def observations(key, value, observed):

    day = datetime.fromtimestamp(
        observed,
        IST,
    ).date().isoformat()

    old = _history.get(key)

    if old is None or old["day"] != day:

        old = {
            "day": day,
            "points": deque(maxlen=120),
        }

        _history[key] = old

    points = old["points"]

    if not points or observed > points[-1]["time"]:

        points.append({
            "time": observed,
            "value": value,
        })

    elif observed == points[-1]["time"]:

        points[-1] = {
            "time": observed,
            "value": value,
        }

    return list(points)


# ---------------------------------------------------------
# INDEX CARD - KITE
# ---------------------------------------------------------

def index_card(code, name, quote, received):

    quote = quote or {}

    price = quote.get("last_price")

    if not finite(price) or price <= 0:

        return {
            "id": code,
            "symbol": code,
            "name": name,
            "status": "unavailable",
            "price": None,
            "change": None,
            "change_pct": None,
            "currency": "INR",
            "source": "Kite",
            "history": [],
            "error": (
                "Live quote unavailable. Check the Kite "
                "instrument key and exchange market-data permissions."
            ),
        }

    supplied = quote.get("timestamp")

    try:

        ts = (
            provider_time(supplied)
            if supplied is not None
            else None
        )

    except (ValueError, TypeError, HTTPException):

        ts = None

    observed = ts if ts is not None else received

    status = (
        "stale"
        if ts is not None and not -5 <= received - ts <= 90
        else "ok"
    )

    ohlc = quote.get("ohlc") or {}

    change, pct = change_values(
        price,
        ohlc.get("close"),
    )

    return {
        "id": code,
        "symbol": code,
        "name": name,
        "price": price,
        "change": change,
        "change_pct": pct,
        "currency": "INR",
        "status": status,
        "source": "Kite",
        "quote_time": ts,
        "received_at": received,
        "time_kind": (
            "exchange" if ts is not None else "received"
        ),
        "history": observations(
            code,
            price,
            observed,
        ),
    }


# ---------------------------------------------------------
# CRUDE OIL CARD - EXISTING MCX SERVICE
# ---------------------------------------------------------

def crude_card(received):

    try:

        crude = mcx_quote() or {}

    except Exception as exc:

        print(
            "[MarketOverview] Crude quote error:",
            str(exc),
        )

        crude = {
            "price": None,
            "error": "MCX crude oil quote request failed.",
        }

    price = crude.get("price")

    if not finite(price) or price <= 0:

        return {
            "id": "CRUDE",
            "symbol": "CRUDE",
            "name": "CRUDE OIL",
            "price": None,
            "change": None,
            "change_pct": None,
            "currency": "INR",
            "status": "unavailable",
            "source": "Kite / MCX",
            "history": [],
            "error": crude.get(
                "error",
                "MCX crude oil quote unavailable.",
            ),
        }

    ts = crude.get("quote_time")

    status = (
        "ok"
        if (
            crude.get("status") == "fresh"
            and ts is not None
            and -5 <= received - ts <= 90
        )
        else "stale"
    )

    return {
        "id": "CRUDE",
        "symbol": crude.get("symbol", "CRUDE"),
        "name": "CRUDE OIL",
        "price": price,
        "change": crude.get("change"),
        "change_pct": crude.get("change_pct"),
        "currency": "INR",
        "status": status,
        "source": "Kite / MCX",
        "expiry": crude.get("expiry"),
        "quote_time": ts,
        "received_at": received,
        "time_kind": "exchange",
        "history": observations(
            "CRUDE:" + str(crude.get("symbol")),
            price,
            ts if ts is not None else received,
        ),
    }


# ---------------------------------------------------------
# GLOBAL UNAVAILABLE CARD
# ---------------------------------------------------------

def unavailable_global_card(item, error):

    return {
        "id": item["id"],
        "symbol": item["symbol"],
        "name": item["name"],
        "region": item["region"],
        "category": item["category"],
        "priority": item["priority"],
        "price": None,
        "change": None,
        "change_pct": None,
        "currency": item["currency"],
        "status": "unavailable",
        "source": "Yahoo Finance",
        "quote_time": None,
        "received_at": int(time.time()),
        "time_kind": None,
        "history": [],
        "error": error,
    }


# ---------------------------------------------------------
# FETCH ONE GLOBAL MARKET QUOTE
# ---------------------------------------------------------

def fetch_global_quote(item):

    symbol = item["symbol"]

    try:

        response = requests.get(
            YAHOO_CHART_URL.format(symbol),
            params={
                "range": "5d",
                "interval": "1m",
            },
            headers={
                "User-Agent": (
                    "Mozilla/5.0 "
                    "(Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 "
                    "Chrome/120.0 Safari/537.36"
                ),
            },
            timeout=GLOBAL_REQUEST_TIMEOUT,
        )

        response.raise_for_status()

        payload = response.json()

        chart = payload.get("chart") or {}

        if chart.get("error"):
            raise ValueError(str(chart["error"]))

        results = chart.get("result") or []

        if not results:
            raise ValueError("No quote returned by provider.")

        result = results[0]

        meta = result.get("meta") or {}

        price = meta.get("regularMarketPrice")

        if not finite(price) or price <= 0:

            indicators = (
                result.get("indicators") or {}
            )

            quote_rows = (
                indicators.get("quote") or []
            )

            closes = (
                quote_rows[0].get("close") or []
                if quote_rows
                else []
            )

            valid_closes = [
                value
                for value in closes
                if finite(value) and value > 0
            ]

            price = (
                valid_closes[-1]
                if valid_closes
                else None
            )

        if not finite(price) or price <= 0:
            raise ValueError("Valid market price unavailable.")

        previous = (
            meta.get("chartPreviousClose")
            or meta.get("previousClose")
        )

        if not finite(previous) or previous <= 0:
            previous = None

        change, change_pct = change_values(
            price,
            previous,
        )

        quote_time = meta.get("regularMarketTime")

        if not isinstance(quote_time, (int, float)):
            quote_time = None

        received = int(time.time())

        if quote_time is not None:

            age = received - int(quote_time)

            status = (
                "stale"
                if age < -300 or age > 1800
                else "delayed"
            )

        else:

            status = "delayed"

        observed = (
            int(quote_time)
            if quote_time is not None
            else received
        )

        history = observations(
            item["id"],
            price,
            observed,
        )

        return {
            "id": item["id"],
            "symbol": symbol,
            "name": item["name"],
            "region": item["region"],
            "category": item["category"],
            "priority": item["priority"],
            "price": price,
            "change": change,
            "change_pct": change_pct,
            "currency": item["currency"],
            "status": status,
            "source": "Yahoo Finance",
            "quote_time": quote_time,
            "received_at": received,
            "time_kind": (
                "provider"
                if quote_time is not None
                else "received"
            ),
            "data_delay": "May be delayed",
            "history": history,
        }

    except Exception as exc:

        print(
            "[MarketOverview] Global quote failed:",
            symbol,
            str(exc),
        )

        return unavailable_global_card(
            item,
            "Global quote unavailable from free provider.",
        )


# ---------------------------------------------------------
# GLOBAL MARKET DATA CACHE
# ---------------------------------------------------------

def get_global_cards():

    global _global_cache
    global _global_cache_at

    with _lock:

        if (
            _global_cache is not None
            and time.monotonic() - _global_cache_at
            < GLOBAL_CACHE_SECONDS
        ):
            return _global_cache

    results = {}

    with ThreadPoolExecutor(
        max_workers=GLOBAL_MAX_WORKERS,
        thread_name_prefix="global-market",
    ) as executor:

        futures = {
            executor.submit(
                fetch_global_quote,
                item,
            ): item
            for item in GLOBAL_MARKETS
        }

        for future in as_completed(futures):

            item = futures[future]

            try:

                results[item["id"]] = future.result()

            except Exception as exc:

                print(
                    "[MarketOverview] Global worker error:",
                    item["id"],
                    str(exc),
                )

                results[item["id"]] = unavailable_global_card(
                    item,
                    "Global market data request failed.",
                )

    # FII/DII has no fabricated value.
    for item in NON_QUOTE_MARKETS:

        results[item["id"]] = unavailable_global_card(
            item,
            "Official FII/DII data integration is not configured.",
        )

    ordered = [
        results[item["id"]]
        for item in GLOBAL_MARKETS
    ]

    ordered.extend(
        results[item["id"]]
        for item in NON_QUOTE_MARKETS
    )

    with _lock:

        _global_cache = ordered
        _global_cache_at = time.monotonic()

    return ordered


# ---------------------------------------------------------
# MARKET OVERVIEW API
# ---------------------------------------------------------

@router.get("/api/market/overview")
def market_overview():

    global _cache
    global _cache_at

    with _lock:

        if (
            _cache is not None
            and time.monotonic() - _cache_at < 5
        ):
            return _cache

        # -------------------------------------------------
        # FETCH EXISTING KITE INDEX QUOTES
        # -------------------------------------------------

        try:

            kite = kite_client()

            instrument_keys = [
                instrument
                for name, instrument in INDEX_KEYS.values()
            ]

            raw = kite.quote(instrument_keys)

            if not isinstance(raw, dict):
                raw = {}

        except TokenException:

            raise HTTPException(
                401,
                "Kite session expired. Update the backend "
                "access token and restart.",
            ) from None

        except HTTPException:

            raise

        except Exception as exc:

            print(
                "[MarketOverview] Kite quote error:",
                str(exc),
            )

            raise HTTPException(
                503,
                "Market quotes unavailable. Check Kite "
                "connectivity and NSE/BSE quote permissions.",
            ) from None

        received = int(time.time())

        # -------------------------------------------------
        # BUILD EXISTING INDIAN INDEX CARDS
        # -------------------------------------------------

        cards = []

        for code, (name, instrument_key) in INDEX_KEYS.items():

            quote = raw.get(instrument_key, {})

            cards.append(
                index_card(
                    code,
                    name,
                    quote,
                    received,
                )
            )

        # -------------------------------------------------
        # EXISTING MCX CRUDE CARD
        # -------------------------------------------------

        cards.append(
            crude_card(received)
        )

        # -------------------------------------------------
        # ADD GLOBAL MARKET CARDS
        # These appear before the ATM response.
        # -------------------------------------------------

        global_cards = get_global_cards()

        cards.extend(global_cards)

        # -------------------------------------------------
        # ATM DATA BASED ON LIVE KITE NIFTY
        # -------------------------------------------------

        nifty = next(
            card
            for card in cards
            if card["id"] == "NIFTY"
        )

        spot = nifty.get("price")

        atm = {
            "strike": (
                atm_strike(spot)
                if finite(spot) and spot > 0
                else None
            ),
            "spot": spot,
            "step": 50,
            "spot_change_pct": nifty.get("change_pct"),
            "status": nifty["status"],
            "quote_time": nifty.get("quote_time"),
        }

        # -------------------------------------------------
        # FINAL RESPONSE
        # -------------------------------------------------

        all_cards_ok = all(
            card["status"] == "ok"
            for card in cards
        )

        _cache = {
            "source": "kite",
            "cards": cards,
            "global_cards": global_cards,
            "atm": atm,
            "fetched_at": datetime.now(
                timezone.utc
            ).isoformat(),
            "status": (
                "ok"
                if all_cards_ok
                else "partial"
            ),
        }

        _cache_at = time.monotonic()

        return _cache

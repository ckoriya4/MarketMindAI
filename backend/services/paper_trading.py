
"""MarketMind AI - Manual Google Sheets backed paper trading.

MANUAL PAPER TRADING ONLY.

Rules:
- BUY at actual Kite best Ask.
- SELL/EXIT against the exact original BUY Trade ID at Kite best Bid.
- Partial SELL cannot exceed remaining lots.
- CE and PE positions are never interchangeable.
- Manual trades are stored only in the "Paper Trading" sheet.
- Automatic ORB trading is handled by auto_paper_trading.py.
- No real Zerodha orders are placed.
"""

import json
import logging
import threading
import time
import uuid

from datetime import date, datetime, timezone, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from .kite_client import kite_manager
from . import user_excel_store as store
from ..auth.router import current_user


logger = logging.getLogger("marketmind.paper_trading")

IST = timezone(timedelta(hours=5, minutes=30), name="IST")

SHEET_NAME = "Paper Trading"

INDEX_EXCHANGE = {
    "NIFTY": "NFO",
    "BANKNIFTY": "NFO",
    "FINNIFTY": "NFO",
    "MIDCPNIFTY": "NFO",
    "NIFTYNXT50": "NFO",
    "SENSEX": "BFO",
    "BANKEX": "BFO",
}

UNDERLYING_KEYS = {
    "NIFTY": "NSE:NIFTY 50",
    "BANKNIFTY": "NSE:NIFTY BANK",
    "FINNIFTY": "NSE:NIFTY FIN SERVICE",
    "MIDCPNIFTY": "NSE:NIFTY MID SELECT",
    "NIFTYNXT50": "NSE:NIFTY NEXT 50",
    "SENSEX": "BSE:SENSEX",
    "BANKEX": "BSE:BANKEX",
}

LEGACY_HEADERS = [
    "Trade ID", "User ID", "Phone", "Date", "Entry Time", "Exit Time",
    "Index", "Expiry", "Trading Symbol", "Exchange", "Strike",
    "Option Type", "Lot Size", "Lots", "Quantity", "Buy Price",
    "Entry Value", "Sell Price", "Exit Value", "Gross P&L", "Status",
    "Stop Loss", "Target", "Exit Reason",
]

# Keep existing sheet columns compatible with the current Google Sheet.
# Auto Strategy and ORB Event ID are legacy columns only.
# Manual API never reads or writes Auto Trading records.
HEADERS = LEGACY_HEADERS + [
    "Position Side",
    "Remaining Lots",
    "Remaining Quantity",
    "Realized P&L",
    "Exit Records",
    "Auto Strategy",
    "ORB Event ID",
]

store.SHEETS[SHEET_NAME] = HEADERS

router = APIRouter(
    prefix="/api/paper-trading",
    tags=["Paper Trading"],
)

_INSTRUMENT_CACHE = {}
_INSTRUMENT_CACHE_TIME = {}
_INSTRUMENT_CACHE_TTL = 900

_INSTRUMENT_LOCK = threading.RLock()

QUOTE_MAX_AGE_SECONDS = 180
QUOTE_FUTURE_TOLERANCE_SECONDS = 30


# ---------------------------------------------------------------------
# General helpers
# ---------------------------------------------------------------------

def _now():
    return datetime.now(IST)


def _date_text():
    return _now().strftime("%Y-%m-%d")


def _time_text():
    return _now().strftime("%Y-%m-%d %H:%M:%S")


def _number(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _expiry_date(value):

    if isinstance(value, datetime):
        return value.date()

    if isinstance(value, date):
        return value

    if isinstance(value, str):

        value = value.strip()

        if not value:
            return None

        for fmt in (
            "%Y-%m-%d",
            "%d-%b-%Y",
            "%d-%B-%Y",
            "%d-%m-%Y",
            "%d/%m/%Y",
        ):

            try:
                return datetime.strptime(
                    value[:11],
                    fmt,
                ).date()

            except ValueError:
                pass

        try:
            return date.fromisoformat(value[:10])

        except ValueError:
            return None

    return None


def _is_manual_trade(row):
    """
    Exclude legacy Auto Trading rows from Manual Trading.

    Manual rows must have empty Auto Strategy and ORB Event ID.
    """

    auto_strategy = str(
        row.get("Auto Strategy") or ""
    ).strip()

    orb_event_id = str(
        row.get("ORB Event ID") or ""
    ).strip()

    return not auto_strategy and not orb_event_id


# ---------------------------------------------------------------------
# Google Sheets - MANUAL ONLY
# ---------------------------------------------------------------------

def _worksheet():

    try:

        ws = store._ws(SHEET_NAME)

        if store._headers(SHEET_NAME) != HEADERS:

            raise HTTPException(
                status_code=503,
                detail=(
                    "Paper Trading sheet headers do not "
                    "match the expected schema."
                ),
            )

        return ws

    except HTTPException:
        raise

    except Exception:

        logger.exception(
            "Unable to access Manual Paper Trading sheet."
        )

        raise HTTPException(
            status_code=503,
            detail="Unable to access Paper Trading Google Sheet.",
        ) from None


def _read_trade_records():

    try:

        _worksheet()

        records = store._records(SHEET_NAME)

        return [
            dict(row)
            for row in records
            if _is_manual_trade(row)
        ]

    except HTTPException:
        raise

    except Exception:

        logger.exception(
            "Unable to read Manual Paper Trading records."
        )

        raise HTTPException(
            status_code=503,
            detail="Unable to read Paper Trading records.",
        ) from None


def _find_trade(trade_id, user_id):

    ws = _worksheet()

    for row_number, item in enumerate(
        store._records(SHEET_NAME),
        start=2,
    ):

        if not _is_manual_trade(item):
            continue

        if (
            str(item.get("Trade ID")) == str(trade_id)
            and str(item.get("User ID")) == str(user_id)
        ):

            row = dict(item)

            row["Position Side"] = str(
                row.get("Position Side") or "BUY"
            ).upper()

            return ws, row_number, row

    return None, None, None


def _append_trade(row):

    try:

        _worksheet()

        if not _is_manual_trade(row):

            raise HTTPException(
                status_code=400,
                detail=(
                    "Auto Trading records cannot be saved "
                    "in Manual Trading."
                ),
            )

        store._append(
            SHEET_NAME,
            {
                header: row.get(header, "")
                for header in HEADERS
            },
        )

    except HTTPException:
        raise

    except Exception:

        logger.exception(
            "Manual paper trade append failed."
        )

        raise HTTPException(
            status_code=503,
            detail="Unable to save paper trade in Google Sheets.",
        ) from None


def _update_trade(ws, row_number, updates):

    try:

        _worksheet()

        store._update(
            SHEET_NAME,
            row_number,
            updates,
        )

    except HTTPException:
        raise

    except Exception:

        logger.exception(
            "Manual paper trade update failed."
        )

        raise HTTPException(
            status_code=503,
            detail="Unable to update paper trade in Google Sheets.",
        ) from None


# ---------------------------------------------------------------------
# Kite connection and instruments
# ---------------------------------------------------------------------

def _kite():

    lock = getattr(
        kite_manager,
        "lock",
        _INSTRUMENT_LOCK,
    )

    with lock:

        if (
            not kite_manager.is_connected
            or not kite_manager.kite
        ):

            raise HTTPException(
                status_code=503,
                detail=(
                    "Kite is not connected. "
                    "Please login to Zerodha."
                ),
            )

        return kite_manager.kite


def _load_instruments(kite, exchange):

    now = time.monotonic()

    with _INSTRUMENT_LOCK:

        cached = _INSTRUMENT_CACHE.get(exchange)

        cached_at = _INSTRUMENT_CACHE_TIME.get(
            exchange,
            0,
        )

        if (
            cached is not None
            and now - cached_at < _INSTRUMENT_CACHE_TTL
        ):

            return cached

        try:

            instruments = kite.instruments(exchange)

            if not isinstance(instruments, list):

                raise ValueError(
                    "Invalid Kite instrument response."
                )

            _INSTRUMENT_CACHE[exchange] = instruments

            _INSTRUMENT_CACHE_TIME[exchange] = (
                time.monotonic()
            )

            return instruments

        except Exception:

            logger.exception(
                "Kite instruments failed for %s",
                exchange,
            )

            if cached is not None:
                return cached

            raise HTTPException(
                status_code=503,
                detail="Unable to load Kite option instruments.",
            ) from None


def _get_contract(
    kite,
    exchange,
    trading_symbol,
    index=None,
):

    if exchange not in ("NFO", "BFO"):

        raise HTTPException(
            status_code=400,
            detail="Only NFO and BFO are supported.",
        )

    if (
        index
        and INDEX_EXCHANGE.get(index.upper()) != exchange
    ):

        raise HTTPException(
            status_code=400,
            detail="Selected index and exchange do not match.",
        )

    for item in _load_instruments(kite, exchange):

        if item.get("tradingsymbol") != trading_symbol:
            continue

        option_type = str(
            item.get("instrument_type") or ""
        ).upper()

        if option_type not in ("CE", "PE"):

            raise HTTPException(
                status_code=400,
                detail="Selected instrument is not a CE/PE option.",
            )

        if (
            index
            and str(item.get("name", "")).upper()
            != index.upper()
        ):

            raise HTTPException(
                status_code=400,
                detail="Contract does not belong to selected index.",
            )

        if not item.get("expiry"):

            raise HTTPException(
                status_code=400,
                detail="Option expiry is unavailable.",
            )

        return item

    raise HTTPException(
        status_code=404,
        detail="Option contract was not found in Kite.",
    )


# ---------------------------------------------------------------------
# Live quote validation
# ---------------------------------------------------------------------

def _quote_timestamp(quote):

    value = (
        quote.get("timestamp")
        or quote.get("last_trade_time")
    )

    if isinstance(value, datetime):

        if value.tzinfo is None:
            value = value.replace(tzinfo=IST)

        return value.astimezone(IST)

    if isinstance(value, str):

        try:

            parsed = datetime.fromisoformat(
                value.strip().replace("Z", "+00:00")
            )

            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=IST)

            return parsed.astimezone(IST)

        except ValueError:
            return None

    return None


def _validate_quote_timestamp(quote):

    stamp = _quote_timestamp(quote)

    now = _now()

    if stamp is None:

        raise ValueError(
            "Kite quote timestamp is missing. Live trading is blocked."
        )

    age = (now - stamp).total_seconds()

    if age > QUOTE_MAX_AGE_SECONDS:

        raise ValueError(
            f"Kite quote is stale ({int(age)} seconds old). "
            "Live trading is blocked."
        )

    if age < -QUOTE_FUTURE_TOLERANCE_SECONDS:

        raise ValueError(
            "Kite quote timestamp is invalid or in the future."
        )

    return stamp


def _ensure_market_open(kite, index):

    now = _now()

    if (
        now.weekday() >= 5
        or not (
            now.replace(
                hour=9,
                minute=15,
                second=0,
                microsecond=0,
            )
            <= now
            <= now.replace(
                hour=15,
                minute=30,
                second=0,
                microsecond=0,
            )
        )
    ):

        raise HTTPException(
            status_code=403,
            detail=(
                "Market is closed. Paper BUY/SELL is allowed "
                "only during the live exchange session "
                "(09:15–15:30 IST)."
            ),
        )

    key = UNDERLYING_KEYS.get(index.upper())

    if not key:

        raise HTTPException(
            status_code=400,
            detail="Unsupported index for live market validation.",
        )

    try:

        quote = (
            kite.quote([key]) or {}
        ).get(key) or {}

        _validate_quote_timestamp(quote)

    except ValueError as exc:

        raise HTTPException(
            status_code=503,
            detail=str(exc),
        ) from None

    except Exception:

        logger.exception(
            "Underlying quote failed for %s",
            key,
        )

        raise HTTPException(
            status_code=503,
            detail=(
                "Cannot verify live exchange session from Kite. "
                "Trading is blocked."
            ),
        ) from None

    if _number(quote.get("last_price")) <= 0:

        raise HTTPException(
            status_code=503,
            detail=(
                "Live underlying price is unavailable. "
                "Trading is blocked."
            ),
        )


def _depth_price(quote, action):

    depth = quote.get("depth") or {}

    levels = depth.get(
        "sell" if action == "BUY" else "buy"
    ) or []

    side = (
        "Ask"
        if action == "BUY"
        else "Bid"
    )

    if not levels:

        raise ValueError(
            f"Kite best {side} is unavailable."
        )

    price = _number(
        levels[0].get("price")
    )

    quantity = int(
        _number(levels[0].get("quantity"))
    )

    if price <= 0 or quantity <= 0:

        raise ValueError(
            f"Kite best {side} price or quantity is unavailable."
        )

    return price, quantity


def _quote(
    kite,
    exchange,
    symbol,
    action,
):

    key = f"{exchange}:{symbol}"

    try:

        quote = (
            kite.quote([key]) or {}
        ).get(key)

    except Exception:

        logger.exception(
            "Kite quote failed for %s",
            key,
        )

        raise HTTPException(
            status_code=503,
            detail="Unable to fetch live Kite quote.",
        ) from None

    if not quote:

        raise HTTPException(
            status_code=503,
            detail="Kite did not return an option quote.",
        )

    try:

        stamp = _validate_quote_timestamp(quote)

        price, available = _depth_price(
            quote,
            action,
        )

    except ValueError as exc:

        raise HTTPException(
            status_code=503,
            detail=f"{exc} No trade was recorded.",
        ) from None

    return price, quote, available, stamp


def _batch_quotes(kite, positions):

    keys = list(dict.fromkeys(
        f"{p['exchange']}:{p['symbol']}"
        for p in positions
        if (
            p.get("exchange") in ("NFO", "BFO")
            and p.get("symbol")
        )
    ))

    if not keys:
        return {}

    try:

        response = kite.quote(keys)

        if not isinstance(response, dict):
            return {}

    except Exception:

        logger.exception(
            "Kite batch quote failed."
        )

        return {}

    result = {}

    for position in positions:

        key = (
            f"{position.get('exchange')}:"
            f"{position.get('symbol')}"
        )

        quote = response.get(key)

        if not quote:
            continue

        try:

            stamp = _validate_quote_timestamp(quote)

            price, available = _depth_price(
                quote,
                position.get("action", "SELL"),
            )

            result[key] = {
                "quote": quote,
                "price": price,
                "available_quantity": available,
                "quote_timestamp": stamp.isoformat(),
            }

        except ValueError:

            continue

    return result


# ---------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------

class PaperTradeRequest(BaseModel):

    exchange: str = Field(
        pattern=r"^(NFO|BFO)$"
    )

    trading_symbol: str = Field(
        min_length=3,
        max_length=80,
    )

    index: str = Field(
        default="",
        max_length=30,
    )

    lots: int = Field(
        default=1,
        ge=1,
        le=1000,
    )

    stop_loss: float | None = Field(
        default=None,
        gt=0,
    )

    target: float | None = Field(
        default=None,
        gt=0,
    )


class PaperSellRequest(BaseModel):

    trade_id: str = Field(
        min_length=10,
        max_length=80,
    )

    lots: int = Field(
        ge=1,
        le=1000,
    )

    reason: str = Field(
        default="PARTIAL SELL",
        max_length=100,
    )


class PaperExitRequest(BaseModel):

    trade_id: str = Field(
        min_length=10,
        max_length=80,
    )

    reason: str = Field(
        default="MANUAL EXIT",
        max_length=100,
    )


# ---------------------------------------------------------------------
# Position helpers
# ---------------------------------------------------------------------

def _remaining(row):

    original_lots = int(
        _number(row.get("Lots"))
    )

    original_qty = int(
        _number(row.get("Quantity"))
    )

    raw_lots = row.get("Remaining Lots")
    raw_qty = row.get("Remaining Quantity")

    remaining_lots = (
        int(_number(raw_lots))
        if str(raw_lots).strip()
        else original_lots
    )

    remaining_qty = (
        int(_number(raw_qty))
        if str(raw_qty).strip()
        else original_qty
    )

    return (
        max(0, remaining_lots),
        max(0, remaining_qty),
    )


def _validate_stored_option(row, contract):

    stored_type = str(
        row.get("Option Type") or ""
    ).upper()

    actual_type = str(
        contract.get("instrument_type") or ""
    ).upper()

    if (
        stored_type not in ("CE", "PE")
        or actual_type != stored_type
    ):

        raise HTTPException(
            status_code=409,
            detail=(
                "CALL/PUT option type mismatch. "
                "This Trade ID can only close its original option type."
            ),
        )

    if (
        str(_expiry_date(contract.get("expiry")))
        != str(_expiry_date(row.get("Expiry")))
        or _number(contract.get("strike"))
        != _number(row.get("Strike"))
        or str(contract.get("tradingsymbol"))
        != str(row.get("Trading Symbol"))
    ):

        raise HTTPException(
            status_code=409,
            detail=(
                "Stored option contract does not match "
                "this BUY Trade ID."
            ),
        )


def _exit_preview(kite, row, lots):

    if str(row.get("Status") or "").upper() != "OPEN":

        raise HTTPException(
            status_code=409,
            detail="This paper position is already closed.",
        )

    if (
        str(row.get("Position Side") or "BUY").upper()
        != "BUY"
    ):

        raise HTTPException(
            status_code=409,
            detail=(
                "Only BUY positions can be sold "
                "through this workflow."
            ),
        )

    option_type = str(
        row.get("Option Type") or ""
    ).upper()

    if option_type not in ("CE", "PE"):

        raise HTTPException(
            status_code=409,
            detail="Stored position is not a valid CE/PE BUY position.",
        )

    remaining_lots, remaining_qty = _remaining(row)

    if lots < 1 or lots > remaining_lots:

        raise HTTPException(
            status_code=400,
            detail=(
                f"Cannot sell {lots} lots. "
                f"This BUY Trade ID has only "
                f"{remaining_lots} remaining lots."
            ),
        )

    lot_size = int(
        _number(row.get("Lot Size"))
    )

    quantity = lot_size * lots

    if (
        lot_size <= 0
        or quantity > remaining_qty
    ):

        raise HTTPException(
            status_code=409,
            detail="Stored remaining position quantity is inconsistent.",
        )

    exchange = str(
        row.get("Exchange") or ""
    )

    symbol = str(
        row.get("Trading Symbol") or ""
    )

    price, quote, available, stamp = _quote(
        kite,
        exchange,
        symbol,
        "SELL",
    )

    if available < quantity:

        raise HTTPException(
            status_code=400,
            detail=(
                "Insufficient Kite best Bid depth. "
                f"Available: {available}, required: {quantity}."
            ),
        )

    entry_price = _number(
        row.get("Buy Price")
    )

    pnl = round(
        (price - entry_price) * quantity,
        2,
    )

    return {
        "success": True,
        "action": "SELL",
        "trade_id": row.get("Trade ID"),
        "trading_symbol": symbol,
        "option_type": option_type,
        "price": price,
        "price_source": "Kite best Bid",
        "entry_price": entry_price,
        "quantity": quantity,
        "lot_size": lot_size,
        "lots": lots,
        "remaining_lots": remaining_lots,
        "remaining_quantity": remaining_qty,
        "total_value": round(
            price * quantity,
            2,
        ),
        "estimated_pnl": pnl,
        "available_quantity": available,
        "quote_timestamp": stamp.isoformat(),
    }


# ---------------------------------------------------------------------
# Quote preview
# ---------------------------------------------------------------------

@router.get("/quote")
def paper_quote_preview(

    action: str = Query(
        ...,
        pattern=r"^(BUY|SELL|EXIT)$",
    ),

    exchange: str | None = None,

    trading_symbol: str | None = None,

    index: str = "",

    lots: int = Query(
        default=1,
        ge=1,
        le=1000,
    ),

    trade_id: str | None = None,

    user=Depends(current_user),
):

    kite = _kite()

    if action in ("SELL", "EXIT"):

        if not trade_id:

            raise HTTPException(
                status_code=400,
                detail="Trade ID is required for SELL/EXIT preview.",
            )

        with store.LOCK:

            _, _, row = _find_trade(
                trade_id,
                user["id"],
            )

        if not row:

            raise HTTPException(
                status_code=404,
                detail="Manual paper position not found.",
            )

        remaining_lots, _ = _remaining(row)

        requested_lots = (
            remaining_lots
            if action == "EXIT"
            else lots
        )

        result = _exit_preview(
            kite,
            row,
            requested_lots,
        )

        result["action"] = action
        result["lots"] = requested_lots

        result["remaining_lots_after"] = (
            remaining_lots - requested_lots
        )

        return result

    index = index.strip().upper()

    if not exchange or not trading_symbol:

        raise HTTPException(
            status_code=400,
            detail="Exchange and trading symbol are required.",
        )

    if not index:

        raise HTTPException(
            status_code=400,
            detail="Index is required.",
        )

    _ensure_market_open(
        kite,
        index,
    )

    contract = _get_contract(
        kite,
        exchange,
        trading_symbol,
        index,
    )

    lot_size = int(
        _number(contract.get("lot_size"))
    )

    if lot_size <= 0:

        raise HTTPException(
            status_code=400,
            detail="Invalid Kite lot size.",
        )

    quantity = lot_size * lots

    price, quote, available, stamp = _quote(
        kite,
        exchange,
        trading_symbol,
        "BUY",
    )

    if available < quantity:

        raise HTTPException(
            status_code=400,
            detail=(
                "Insufficient Kite best Ask depth. "
                f"Available: {available}, required: {quantity}."
            ),
        )

    return {
        "success": True,
        "action": "BUY",
        "trading_symbol": trading_symbol,
        "option_type": contract.get("instrument_type"),
        "price": price,
        "price_source": "Kite best Ask",
        "lot_size": lot_size,
        "lots": lots,
        "quantity": quantity,
        "total_value": round(
            price * quantity,
            2,
        ),
        "available_quantity": available,
        "quote_timestamp": stamp.isoformat(),
    }


# ---------------------------------------------------------------------
# Contract list
# ---------------------------------------------------------------------

@router.get("/contracts")
def get_option_contracts(

    index: str = Query(
        default="NIFTY"
    ),

    expiry: str | None = Query(
        default=None
    ),

    user=Depends(current_user),
):

    kite = _kite()

    index = index.strip().upper()

    exchange = INDEX_EXCHANGE.get(index)

    if not exchange:

        raise HTTPException(
            status_code=400,
            detail="Unsupported index.",
        )

    instruments = _load_instruments(
        kite,
        exchange,
    )

    today = _now().date()

    matching = []
    expiry_dates = set()

    for item in instruments:

        if str(
            item.get("name", "")
        ).upper() != index:
            continue

        if item.get("instrument_type") not in ("CE", "PE"):
            continue

        exp = _expiry_date(
            item.get("expiry")
        )

        strike = _number(
            item.get("strike")
        )

        lot_size = int(
            _number(item.get("lot_size"))
        )

        symbol = item.get("tradingsymbol")

        if (
            not exp
            or exp < today
            or not symbol
            or strike <= 0
            or lot_size <= 0
        ):
            continue

        expiry_dates.add(exp)

        matching.append((
            item,
            exp,
            strike,
            lot_size,
        ))

    sorted_expiries = sorted(expiry_dates)

    if not sorted_expiries:

        raise HTTPException(
            status_code=404,
            detail=(
                f"No future Kite option contracts found for {index}."
            ),
        )

    if expiry:

        try:

            selected = date.fromisoformat(
                expiry[:10]
            )

        except ValueError:

            raise HTTPException(
                status_code=400,
                detail="Expiry must be YYYY-MM-DD.",
            ) from None

        if selected not in expiry_dates:

            raise HTTPException(
                status_code=404,
                detail="Selected expiry is not available in Kite.",
            )

    else:

        selected = sorted_expiries[0]

    by_strike = {}

    for item, exp, strike, lot_size in matching:

        if exp != selected:
            continue

        entry = by_strike.setdefault(
            float(strike),
            {
                "strike": float(strike),
                "CE": None,
                "PE": None,
            },
        )

        entry[item["instrument_type"]] = {
            "trading_symbol": item["tradingsymbol"],
            "lot_size": lot_size,
        }

    contracts = [
        by_strike[key]
        for key in sorted(by_strike)
    ]

    atm = None

    underlying_key = UNDERLYING_KEYS.get(index)

    if underlying_key and contracts:

        try:

            quote = (
                kite.quote([underlying_key]) or {}
            ).get(underlying_key) or {}

            spot = _number(
                quote.get("last_price")
            )

            if spot > 0:

                atm = min(
                    contracts,
                    key=lambda item: abs(
                        item["strike"] - spot
                    ),
                )["strike"]

        except Exception:

            logger.warning(
                "Unable to fetch spot for ATM selection: %s",
                index,
            )

    return {
        "success": True,
        "index": index,
        "exchange": exchange,
        "expiries": [
            item.isoformat()
            for item in sorted_expiries
        ],
        "selected_expiry": selected.isoformat(),
        "atm_strike": atm,
        "contracts": contracts,
    }


# ---------------------------------------------------------------------
# MANUAL BUY
# ---------------------------------------------------------------------

def buy_paper_trade(
    data: PaperTradeRequest,
    user,
):

    kite = _kite()

    index = data.index.strip().upper()

    if not index:

        raise HTTPException(
            status_code=400,
            detail="Index is required.",
        )

    _ensure_market_open(
        kite,
        index,
    )

    contract = _get_contract(
        kite,
        data.exchange,
        data.trading_symbol,
        index,
    )

    lot_size = int(
        _number(contract.get("lot_size"))
    )

    if lot_size <= 0:

        raise HTTPException(
            status_code=400,
            detail="Invalid Kite contract lot size.",
        )

    quantity = lot_size * data.lots

    price, quote, available, stamp = _quote(
        kite,
        data.exchange,
        data.trading_symbol,
        "BUY",
    )

    if available < quantity:

        raise HTTPException(
            status_code=400,
            detail=(
                "Insufficient Kite best Ask depth. "
                f"Available: {available}, required: {quantity}."
            ),
        )

    expiry = _expiry_date(
        contract.get("expiry")
    )

    now = _now()

    value = round(
        price * quantity,
        2,
    )

    row = {
        "Trade ID": str(uuid.uuid4()),
        "User ID": str(user["id"]),
        "Phone": user.get("phone", ""),
        "Date": now.strftime("%Y-%m-%d"),
        "Entry Time": now.strftime("%Y-%m-%d %H:%M:%S"),
        "Exit Time": "",
        "Index": index,
        "Expiry": expiry.isoformat() if expiry else "",
        "Trading Symbol": data.trading_symbol,
        "Exchange": data.exchange,
        "Strike": contract.get("strike"),
        "Option Type": contract.get("instrument_type"),
        "Lot Size": lot_size,
        "Lots": data.lots,
        "Quantity": quantity,
        "Buy Price": price,
        "Entry Value": value,
        "Sell Price": "",
        "Exit Value": 0,
        "Gross P&L": 0,
        "Status": "OPEN",
        "Stop Loss": data.stop_loss or "",
        "Target": data.target or "",
        "Exit Reason": "",
        "Position Side": "BUY",
        "Remaining Lots": data.lots,
        "Remaining Quantity": quantity,
        "Realized P&L": 0,
        "Exit Records": "[]",
        "Auto Strategy": "",
        "ORB Event ID": "",
    }

    with store.LOCK:

        _append_trade(row)

    return {
        "success": True,
        "message": "Manual Paper BUY recorded successfully.",
        "trade": row,
        "position_side": "BUY",
        "option_type": contract.get("instrument_type"),
        "entry_price": price,
        "entry_value": value,
        "lot_size": lot_size,
        "lots": data.lots,
        "quantity": quantity,
        "total_value": value,
        "fill_source": "Kite best Ask",
        "quote_timestamp": stamp.isoformat(),
    }


# ---------------------------------------------------------------------
# MANUAL PARTIAL SELL
# ---------------------------------------------------------------------

def sell_paper_trade(
    data: PaperSellRequest,
    user,
):

    kite = _kite()

    with store.LOCK:

        ws, row_number, row = _find_trade(
            data.trade_id,
            user["id"],
        )

        if not row:

            raise HTTPException(
                status_code=404,
                detail=(
                    "Manual Paper BUY position not found for this user."
                ),
            )

        if (
            str(row.get("Position Side") or "BUY").upper()
            != "BUY"
        ):

            raise HTTPException(
                status_code=409,
                detail=(
                    "SELL is allowed only against "
                    "its original BUY position."
                ),
            )

        if (
            str(row.get("Status") or "").upper()
            != "OPEN"
        ):

            raise HTTPException(
                status_code=409,
                detail="This position is already closed.",
            )

        index = str(
            row.get("Index") or ""
        ).upper()

        _ensure_market_open(
            kite,
            index,
        )

        exchange = str(
            row.get("Exchange") or ""
        )

        symbol = str(
            row.get("Trading Symbol") or ""
        )

        contract = _get_contract(
            kite,
            exchange,
            symbol,
            index,
        )

        _validate_stored_option(
            row,
            contract,
        )

        result = _exit_preview(
            kite,
            row,
            data.lots,
        )

        quantity = result["quantity"]
        price = result["price"]

        entry_price = _number(
            row.get("Buy Price")
        )

        realized = round(
            (price - entry_price) * quantity,
            2,
        )

        remaining_lots = (
            result["remaining_lots"] - data.lots
        )

        remaining_qty = (
            result["remaining_quantity"] - quantity
        )

        previous_exit_value = _number(
            row.get("Exit Value")
        )

        previous_realized = _number(
            row.get("Realized P&L")
            if row.get("Realized P&L") not in (None, "")
            else row.get("Gross P&L")
        )

        cumulative_exit_value = round(
            previous_exit_value + price * quantity,
            2,
        )

        cumulative_realized = round(
            previous_realized + realized,
            2,
        )

        try:

            exit_records = json.loads(
                row.get("Exit Records") or "[]"
            )

            if not isinstance(exit_records, list):
                exit_records = []

        except (TypeError, ValueError):

            exit_records = []

        exit_records.append({
            "time": _time_text(),
            "lots": data.lots,
            "quantity": quantity,
            "price": price,
            "exit_value": round(
                price * quantity,
                2,
            ),
            "pnl": realized,
            "reason": data.reason,
            "price_source": "Kite best Bid",
        })

        original_quantity = int(
            _number(row.get("Quantity"))
        )

        sold_quantity = (
            original_quantity - remaining_qty
        )

        updates = {
            "Remaining Lots": remaining_lots,
            "Remaining Quantity": remaining_qty,
            "Exit Value": cumulative_exit_value,
            "Sell Price": round(
                cumulative_exit_value / max(1, sold_quantity),
                4,
            ),
            "Realized P&L": cumulative_realized,
            "Gross P&L": cumulative_realized,
            "Exit Records": json.dumps(
                exit_records,
                separators=(",", ":"),
            ),
            "Status": (
                "CLOSED"
                if remaining_lots == 0
                else "OPEN"
            ),
            "Exit Time": (
                _time_text()
                if remaining_lots == 0
                else ""
            ),
            "Exit Reason": (
                data.reason
                if remaining_lots == 0
                else "PARTIAL SELL"
            ),
        }

        _update_trade(
            ws,
            row_number,
            updates,
        )

    return {
        "success": True,
        "message": "Manual Paper SELL recorded successfully.",
        "trade_id": data.trade_id,
        "option_type": row.get("Option Type"),
        "sold_lots": data.lots,
        "sold_quantity": quantity,
        "remaining_lots": remaining_lots,
        "remaining_quantity": remaining_qty,
        "exit_price": price,
        "exit_value": round(
            price * quantity,
            2,
        ),
        "realized_pnl": realized,
        "cumulative_realized_pnl": cumulative_realized,
        "status": (
            "CLOSED"
            if remaining_lots == 0
            else "OPEN"
        ),
        "fill_source": "Kite best Bid",
        "quote_timestamp": result.get("quote_timestamp"),
    }


# ---------------------------------------------------------------------
# MANUAL EXIT ALL
# ---------------------------------------------------------------------

def exit_paper_trade(
    data: PaperExitRequest,
    user,
):

    with store.LOCK:

        _, _, row = _find_trade(
            data.trade_id,
            user["id"],
        )

        if not row:

            raise HTTPException(
                status_code=404,
                detail="Manual Paper position not found.",
            )

        remaining_lots, _ = _remaining(row)

    if remaining_lots <= 0:

        raise HTTPException(
            status_code=409,
            detail="No remaining lots to exit.",
        )

    return sell_paper_trade(
        PaperSellRequest(
            trade_id=data.trade_id,
            lots=remaining_lots,
            reason=data.reason,
        ),
        user,
    )


# ---------------------------------------------------------------------
# MANUAL STATUS AND P&L
# ---------------------------------------------------------------------

def get_paper_trades(user):

    today = _date_text()

    with store.LOCK:

        rows = _read_trade_records()

    own_today = [
        dict(row)
        for row in rows
        if (
            str(row.get("User ID")) == str(user["id"])
            and str(row.get("Date", ""))[:10] == today
            and _is_manual_trade(row)
        )
    ]

    quote_requests = [
        {
            "exchange": str(row.get("Exchange") or ""),
            "symbol": str(row.get("Trading Symbol") or ""),
            "action": "SELL",
        }
        for row in own_today
        if (
            str(row.get("Status") or "").upper()
            == "OPEN"
        )
    ]

    # History and realized P&L must remain accessible even if Kite
    # temporarily disconnects. Only live unrealized P&L needs Kite.
    quotes = {}

    try:

        kite = _kite()

        quotes = _batch_quotes(
            kite,
            quote_requests,
        )

    except HTTPException:

        logger.warning(
            "Kite unavailable while loading Manual Paper Trading status. "
            "Returning stored trades without live unrealized P&L."
        )

    open_positions = []

    closed_pnl = 0.0
    open_pnl = 0.0

    for row in own_today:

        status = str(
            row.get("Status") or ""
        ).upper()

        position_side = str(
            row.get("Position Side") or "BUY"
        ).upper()

        realized = _number(
            row.get("Realized P&L")
            if row.get("Realized P&L") not in (None, "")
            else row.get("Gross P&L")
        )

        closed_pnl += realized

        if status != "OPEN":
            continue

        remaining_lots, remaining_qty = _remaining(row)

        entry_price = _number(
            row.get("Buy Price")
        )

        key = (
            f"{row.get('Exchange')}:"
            f"{row.get('Trading Symbol')}"
        )

        market = quotes.get(key)

        item = {
            **row,
            "Position Side": position_side,
            "Remaining Lots": remaining_lots,
            "Remaining Quantity": remaining_qty,
            "entry_price": entry_price,
            "entry_value": round(
                entry_price * remaining_qty,
                2,
            ),
            "realized_pnl": realized,
            "ltp": None,
            "current_value": None,
            "unrealized_pnl": None,
            "price_source": "Live depth unavailable",
        }

        if (
            market
            and position_side == "BUY"
            and remaining_qty > 0
        ):

            price = market["price"]

            unrealized = round(
                (price - entry_price) * remaining_qty,
                2,
            )

            item.update({
                "ltp": price,
                "current_value": round(
                    price * remaining_qty,
                    2,
                ),
                "unrealized_pnl": unrealized,
                "price_source": "Kite best Bid",
                "quote_timestamp": market["quote_timestamp"],
            })

            open_pnl += unrealized

        open_positions.append(item)

    return {
        "success": True,
        "date": today,
        "currency": "INR",
        "open_positions": open_positions,
        "today_closed_pnl": round(
            closed_pnl,
            2,
        ),
        "today_realized_pnl": round(
            closed_pnl,
            2,
        ),
        "today_open_pnl": round(
            open_pnl,
            2,
        ),
        "today_total_pnl": round(
            closed_pnl + open_pnl,
            2,
        ),
        "trades": [
            {
                **row,
                "Position Side": str(
                    row.get("Position Side") or "BUY"
                ).upper(),
                "Remaining Lots": _remaining(row)[0],
                "Remaining Quantity": _remaining(row)[1],
                "Realized P&L": _number(
                    row.get("Realized P&L")
                    if row.get("Realized P&L") not in (None, "")
                    else row.get("Gross P&L")
                ),
            }
            for row in own_today
        ],
    }


# ---------------------------------------------------------------------
# MANUAL API ROUTES
# ---------------------------------------------------------------------

@router.get("/status")
def paper_status(
    user=Depends(current_user),
):

    return get_paper_trades(user)


@router.post("/buy")
def paper_buy(
    data: PaperTradeRequest,
    user=Depends(current_user),
):

    return buy_paper_trade(
        data,
        user,
    )


@router.post("/sell")
def paper_sell(
    data: PaperSellRequest,
    user=Depends(current_user),
):

    return sell_paper_trade(
        data,
        user,
    )


@router.post("/exit")
def paper_exit(
    data: PaperExitRequest,
    user=Depends(current_user),
):

    return exit_paper_trade(
        data,
        user,
    )


"""MarketMind AI - Google Sheets backed paper trading.

BUY entry  : Kite best Ask
SELL entry : Kite best Bid
BUY exit   : Kite best Bid
SELL exit  : Kite best Ask

All prices use actual Kite market depth. No simulated prices.
No real Zerodha orders are placed.

One shared Google Sheets tab; records isolated by User ID.
"""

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

LEGACY_HEADERS = [
    "Trade ID", "User ID", "Phone", "Date", "Entry Time", "Exit Time",
    "Index", "Expiry", "Trading Symbol", "Exchange", "Strike",
    "Option Type", "Lot Size", "Lots", "Quantity", "Buy Price",
    "Entry Value", "Sell Price", "Exit Value", "Gross P&L", "Status",
    "Stop Loss", "Target", "Exit Reason",
]

HEADERS = LEGACY_HEADERS + ["Position Side"]

# Register the Paper Trading worksheet with the shared Sheets store.
store.SHEETS[SHEET_NAME] = HEADERS

router = APIRouter(
    prefix="/api/paper-trading",
    tags=["Paper Trading"],
)

# Kite instrument master cache.
# Instrument metadata is not live market-price data.
_INSTRUMENT_CACHE = {}
_INSTRUMENT_CACHE_TIME = {}
_INSTRUMENT_CACHE_TTL = 900

_INSTRUMENT_LOCK = threading.RLock()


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
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None

    return None


# =========================================================
# GOOGLE SHEETS
# =========================================================

def _worksheet():
    """
    Use the shared store worksheet/header cache.

    Do not call row_values() directly on every API request.
    """
    try:
        ws = store._ws(SHEET_NAME)
        current_headers = store._headers(SHEET_NAME)

        if current_headers != HEADERS:
            raise HTTPException(
                status_code=503,
                detail=(
                    "Paper Trading sheet headers do not match. "
                    "Please verify the existing Paper Trading worksheet."
                ),
            )

        return ws

    except HTTPException:
        raise

    except Exception:
        logger.exception(
            "Unable to access Paper Trading Google Sheet."
        )

        raise HTTPException(
            status_code=503,
            detail="Unable to access Paper Trading Google Sheet.",
        ) from None


def _read_trade_records():
    """
    Read through the shared short-lived record cache.

    This replaces direct worksheet.get_all_records() calls.
    """
    try:
        _worksheet()
        return store._records(SHEET_NAME)

    except HTTPException:
        raise

    except Exception:
        logger.exception(
            "Unable to read Paper Trading records."
        )

        raise HTTPException(
            status_code=503,
            detail="Unable to read Paper Trading records.",
        ) from None


def _find_trade(trade_id, user_id):
    """
    Return worksheet, row number and matching trade.

    Row numbering starts at 2 because row 1 contains headers.
    """
    ws = _worksheet()
    records = _read_trade_records()

    for row_number, row in enumerate(records, start=2):
        if (
            str(row.get("Trade ID")) == str(trade_id)
            and str(row.get("User ID")) == str(user_id)
        ):
            row = dict(row)

            row["Position Side"] = str(
                row.get("Position Side") or "BUY"
            ).upper()

            return ws, row_number, row

    return None, None, None


def _append_trade(row):
    """
    Append through the shared store helper.

    The store invalidates its records cache after a successful write.
    """
    try:
        _worksheet()

        data = {
            header: row.get(header, "")
            for header in HEADERS
        }

        store._append(SHEET_NAME, data)

    except HTTPException:
        raise

    except Exception:
        logger.exception(
            "Paper trade Google Sheets append failed."
        )

        raise HTTPException(
            status_code=503,
            detail="Unable to save paper trade in Google Sheets.",
        ) from None


def _update_trade_exit(ws, row_number, updates):
    """
    Update the existing row using the shared store helper.

    Existing worksheet columns and records are preserved.
    """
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
            "Paper trade exit update failed."
        )

        raise HTTPException(
            status_code=503,
            detail="Unable to update paper trade exit in Google Sheets.",
        ) from None


# =========================================================
# KITE CONNECTION AND INSTRUMENTS
# =========================================================

def _kite():
    with getattr(kite_manager, "lock", threading.RLock()):
        if (
            not kite_manager.is_connected
            or not kite_manager.kite
        ):
            raise HTTPException(
                status_code=503,
                detail="Kite is not connected. Please login to Zerodha.",
            )

        return kite_manager.kite


def _load_instruments(kite, exchange):
    """
    Cache the exchange instrument master for 15 minutes.

    Live option prices are never cached here.
    """
    now = time.monotonic()

    with _INSTRUMENT_LOCK:
        cached = _INSTRUMENT_CACHE.get(exchange)
        cached_at = _INSTRUMENT_CACHE_TIME.get(exchange, 0)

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
            _INSTRUMENT_CACHE_TIME[exchange] = time.monotonic()

            return instruments

        except Exception:
            logger.exception(
                "Kite instrument lookup failed for %s",
                exchange,
            )

            # Use existing cached master if Kite temporarily fails.
            if cached is not None:
                logger.warning(
                    "Using previously cached instrument master for %s.",
                    exchange,
                )
                return cached

            raise HTTPException(
                status_code=503,
                detail="Unable to load Kite option instruments.",
            ) from None


def _get_contract(kite, exchange, trading_symbol, index=None):
    if exchange not in ("NFO", "BFO"):
        raise HTTPException(
            status_code=400,
            detail="Only NFO and BFO option contracts are supported.",
        )

    if index:
        expected_exchange = INDEX_EXCHANGE.get(index.upper())

        if not expected_exchange or expected_exchange != exchange:
            raise HTTPException(
                status_code=400,
                detail="Selected index and exchange do not match.",
            )

    for instrument in _load_instruments(kite, exchange):
        if instrument.get("tradingsymbol") != trading_symbol:
            continue

        if instrument.get("instrument_type") not in ("CE", "PE"):
            raise HTTPException(
                status_code=400,
                detail="Selected instrument is not a CE/PE option.",
            )

        if (
            index
            and str(instrument.get("name", "")).upper()
            != index.upper()
        ):
            raise HTTPException(
                status_code=400,
                detail="Selected contract does not belong to the selected index.",
            )

        if not instrument.get("expiry"):
            raise HTTPException(
                status_code=400,
                detail="Option expiry information is unavailable.",
            )

        return instrument

    raise HTTPException(
        status_code=404,
        detail="This listed option contract was not found in Kite.",
    )


# =========================================================
# LIVE KITE MARKET DEPTH
# =========================================================

def _depth_price(quote, action):
    """
    BUY  -> best Ask
    SELL -> best Bid

    Returns price, available quantity.
    """
    depth = quote.get("depth") or {}

    if action == "BUY":
        levels = depth.get("sell") or []
        depth_name = "Ask"
    else:
        levels = depth.get("buy") or []
        depth_name = "Bid"

    if not levels:
        raise ValueError(
            f"Kite best {depth_name} is unavailable."
        )

    price = _number(levels[0].get("price"))
    available_quantity = int(
        _number(levels[0].get("quantity"))
    )

    if price <= 0 or available_quantity <= 0:
        raise ValueError(
            "Kite market-depth price or quantity is unavailable."
        )

    return price, available_quantity


def _quote(kite, exchange, trading_symbol, action):
    """Fetch a fresh quote for one contract."""
    key = f"{exchange}:{trading_symbol}"

    try:
        response = kite.quote([key])
        quote = response.get(key)

    except Exception:
        logger.exception(
            "Kite quote request failed for %s",
            key,
        )

        raise HTTPException(
            status_code=503,
            detail="Unable to fetch live Kite quote.",
        ) from None

    if not quote:
        raise HTTPException(
            status_code=503,
            detail="Kite did not return a quote for this option.",
        )

    try:
        price, available_quantity = _depth_price(
            quote,
            action,
        )

    except ValueError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"{exc} No trade was recorded.",
        ) from None

    return price, quote, available_quantity


def _batch_quotes(kite, positions):
    """
    Fetch live quotes for all open positions in one Kite request.

    positions:
        [
            {
                "exchange": "NFO",
                "symbol": "NIFTY...",
                "action": "SELL"
            }
        ]

    Returns:
        {
            "NFO:NIFTY...": {
                "quote": {...},
                "price": ...,
                "available_quantity": ...
            }
        }

    Invalid or missing individual quotes are skipped.
    """
    keys = list(dict.fromkeys(
        f"{item['exchange']}:{item['symbol']}"
        for item in positions
        if (
            item.get("exchange") in ("NFO", "BFO")
            and item.get("symbol")
        )
    ))

    if not keys:
        return {}

    try:
        response = kite.quote(keys)

        if not isinstance(response, dict):
            raise ValueError(
                "Invalid Kite batch quote response."
            )

    except Exception:
        logger.exception(
            "Kite batch quote request failed for open paper positions."
        )
        return {}

    results = {}

    for item in positions:
        exchange = item.get("exchange")
        symbol = item.get("symbol")
        action = item.get("action")

        if exchange not in ("NFO", "BFO") or not symbol:
            continue

        key = f"{exchange}:{symbol}"
        quote = response.get(key)

        if not quote:
            continue

        try:
            price, available_quantity = _depth_price(
                quote,
                action,
            )

            results[key] = {
                "quote": quote,
                "price": price,
                "available_quantity": available_quantity,
            }

        except ValueError:
            logger.warning(
                "No usable best depth for %s.",
                key,
            )

    return results


# =========================================================
# REQUEST MODELS
# =========================================================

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


class PaperExitRequest(BaseModel):
    trade_id: str = Field(
        min_length=10,
        max_length=80,
    )

    reason: str = Field(
        default="MANUAL EXIT",
        max_length=100,
    )


# =========================================================
# LIVE PRICE PREVIEW
# =========================================================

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
    """Preview actual executable Kite depth price without saving a trade."""

    kite = _kite()

    if action == "EXIT":
        if not trade_id:
            raise HTTPException(
                status_code=400,
                detail="Trade ID is required for exit preview.",
            )

        with store.LOCK:
            _, _, row = _find_trade(
                trade_id,
                user["id"],
            )

        if not row:
            raise HTTPException(
                status_code=404,
                detail="Paper trade not found.",
            )

        if str(row.get("Status", "")).upper() != "OPEN":
            raise HTTPException(
                status_code=409,
                detail="This paper trade is already closed.",
            )

        exchange = str(row.get("Exchange") or "")
        trading_symbol = str(
            row.get("Trading Symbol") or ""
        )

        position_side = str(
            row.get("Position Side") or "BUY"
        ).upper()

        lots = int(_number(row.get("Lots")))
        quantity = int(_number(row.get("Quantity")))
        lot_size = int(_number(row.get("Lot Size")))

        if position_side not in ("BUY", "SELL"):
            raise HTTPException(
                status_code=400,
                detail="Invalid position side.",
            )

        # Long BUY exits at Bid.
        # Short SELL exits at Ask.
        exit_action = (
            "SELL"
            if position_side == "BUY"
            else "BUY"
        )

        price, quote, available_quantity = _quote(
            kite,
            exchange,
            trading_symbol,
            exit_action,
        )

        if quantity <= 0:
            raise HTTPException(
                status_code=400,
                detail="Invalid trade quantity.",
            )

        if available_quantity < quantity:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Insufficient quantity at best depth. "
                    f"Available: {available_quantity}, "
                    f"required: {quantity}."
                ),
            )

        entry_price = (
            _number(row.get("Buy Price"))
            if position_side == "BUY"
            else _number(row.get("Sell Price"))
        )

        pnl = (
            (price - entry_price) * quantity
            if position_side == "BUY"
            else (entry_price - price) * quantity
        )

        return {
            "success": True,
            "action": "EXIT",
            "position_side": position_side,
            "trading_symbol": trading_symbol,
            "price": price,
            "price_source": (
                "Kite best "
                + ("Bid" if exit_action == "SELL" else "Ask")
            ),
            "entry_price": entry_price,
            "entry_value": round(
                entry_price * quantity,
                2,
            ),
            "total_value": round(
                price * quantity,
                2,
            ),
            "quantity": quantity,
            "lot_size": lot_size,
            "lots": lots,
            "estimated_pnl": round(pnl, 2),
            "available_quantity": available_quantity,
            "quote_timestamp": str(
                quote.get("timestamp") or ""
            ),
        }

    if not exchange or not trading_symbol:
        raise HTTPException(
            status_code=400,
            detail="Exchange and trading symbol are required.",
        )

    contract = _get_contract(
        kite,
        exchange,
        trading_symbol,
        index=index.strip().upper() or None,
    )

    lot_size = int(
        contract.get("lot_size") or 0
    )

    if lot_size <= 0:
        raise HTTPException(
            status_code=400,
            detail="Invalid Kite lot size.",
        )

    if lots > lot_size:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Maximum allowed lots for this contract "
                f"is {lot_size}."
            ),
        )

    quantity = lot_size * lots

    price, quote, available_quantity = _quote(
        kite,
        exchange,
        trading_symbol,
        action,
    )

    if available_quantity < quantity:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Insufficient quantity at best depth. "
                f"Available: {available_quantity}, "
                f"required: {quantity}."
            ),
        )

    return {
        "success": True,
        "action": action,
        "trading_symbol": trading_symbol,
        "price": price,
        "price_source": (
            "Kite best "
            + ("Ask" if action == "BUY" else "Bid")
        ),
        "lot_size": lot_size,
        "lots": lots,
        "quantity": quantity,
        "total_value": round(
            price * quantity,
            2,
        ),
        "available_quantity": available_quantity,
        "quote_timestamp": str(
            quote.get("timestamp") or ""
        ),
    }


# =========================================================
# CONTRACTS
# =========================================================

@router.get("/contracts")
def get_option_contracts(
    index: str = Query(default="NIFTY"),
    expiry: str | None = Query(default=None),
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

    for instrument in instruments:
        if (
            str(instrument.get("name", "")).upper()
            != index
        ):
            continue

        if instrument.get("instrument_type") not in (
            "CE",
            "PE",
        ):
            continue

        exp_date = _expiry_date(
            instrument.get("expiry")
        )

        if not exp_date or exp_date < today:
            continue

        symbol = instrument.get("tradingsymbol")
        strike = _number(
            instrument.get("strike")
        )

        lot_size = int(
            _number(instrument.get("lot_size"))
        )

        if not symbol or strike <= 0 or lot_size <= 0:
            continue

        expiry_dates.add(exp_date)

        matching.append((
            instrument,
            exp_date,
            strike,
            lot_size,
        ))

    sorted_expiries = sorted(expiry_dates)

    if not sorted_expiries:
        raise HTTPException(
            status_code=404,
            detail=(
                f"No future Kite option contracts found "
                f"for {index}."
            ),
        )

    expiry_texts = [
        item.isoformat()
        for item in sorted_expiries
    ]

    if expiry:
        try:
            requested_expiry = date.fromisoformat(
                expiry[:10]
            )

        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="Expiry must be in YYYY-MM-DD format.",
            ) from None

        if requested_expiry not in expiry_dates:
            raise HTTPException(
                status_code=404,
                detail="Selected expiry is not available in Kite.",
            )

        selected_expiry = requested_expiry

    else:
        selected_expiry = sorted_expiries[0]

    by_strike = {}

    for instrument, exp_date, strike, lot_size in matching:
        if exp_date != selected_expiry:
            continue

        entry = by_strike.setdefault(
            float(strike),
            {
                "strike": float(strike),
                "CE": None,
                "PE": None,
            },
        )

        entry[instrument["instrument_type"]] = {
            "trading_symbol": instrument["tradingsymbol"],
            "lot_size": lot_size,
        }

    contracts = [
        by_strike[key]
        for key in sorted(by_strike)
    ]

    atm_strike = None

    underlying_keys = {
        "NIFTY": "NSE:NIFTY 50",
        "BANKNIFTY": "NSE:NIFTY BANK",
        "FINNIFTY": "NSE:NIFTY FIN SERVICE",
        "MIDCPNIFTY": "NSE:NIFTY MID SELECT",
        "NIFTYNXT50": "NSE:NIFTY NEXT 50",
        "SENSEX": "BSE:SENSEX",
        "BANKEX": "BSE:BANKEX",
    }

    underlying_key = underlying_keys.get(index)

    if underlying_key and contracts:
        try:
            underlying_quote = (
                kite.quote([underlying_key]).get(
                    underlying_key
                ) or {}
            )

            spot = _number(
                underlying_quote.get("last_price")
            )

            if spot > 0:
                atm_strike = min(
                    contracts,
                    key=lambda item: abs(
                        item["strike"] - spot
                    ),
                )["strike"]

        except Exception:
            logger.warning(
                "Unable to fetch underlying spot for ATM selection: %s",
                index,
            )

    return {
        "success": True,
        "index": index,
        "exchange": exchange,
        "expiries": expiry_texts,
        "selected_expiry": selected_expiry.isoformat(),
        "atm_strike": atm_strike,
        "contracts": contracts,
    }


# =========================================================
# OPEN POSITION
# =========================================================

def _open_paper_trade(data, user, position_side):
    kite = _kite()
    index = data.index.strip().upper()

    contract = _get_contract(
        kite,
        data.exchange,
        data.trading_symbol,
        index=index,
    )

    lot_size = int(
        contract.get("lot_size") or 0
    )

    if lot_size <= 0:
        raise HTTPException(
            status_code=400,
            detail="Invalid Kite contract lot size.",
        )

    if data.lots > lot_size:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Maximum allowed lots for this contract "
                f"is {lot_size}."
            ),
        )

    quantity = lot_size * data.lots

    entry_action = (
        "BUY"
        if position_side == "BUY"
        else "SELL"
    )

    # Always fetch fresh depth at confirmation.
    price, quote, available_quantity = _quote(
        kite,
        data.exchange,
        data.trading_symbol,
        entry_action,
    )

    if available_quantity < quantity:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Insufficient quantity at best "
                f"{'Ask' if entry_action == 'BUY' else 'Bid'}. "
                f"Available: {available_quantity}, "
                f"required: {quantity}."
            ),
        )

    expiry = contract.get("expiry")

    expiry_text = (
        _expiry_date(expiry).isoformat()
        if expiry
        else ""
    )

    now = _now()
    trade_id = str(uuid.uuid4())

    entry_value = round(
        price * quantity,
        2,
    )

    row = {
        "Trade ID": trade_id,
        "User ID": str(user["id"]),
        "Phone": user.get("phone", ""),
        "Date": now.strftime("%Y-%m-%d"),
        "Entry Time": now.strftime("%Y-%m-%d %H:%M:%S"),
        "Exit Time": "",
        "Index": index,
        "Expiry": expiry_text,
        "Trading Symbol": data.trading_symbol,
        "Exchange": data.exchange,
        "Strike": contract.get("strike"),
        "Option Type": contract.get("instrument_type"),
        "Lot Size": lot_size,
        "Lots": data.lots,
        "Quantity": quantity,
        "Buy Price": (
            price if position_side == "BUY" else ""
        ),
        "Entry Value": entry_value,
        "Sell Price": (
            price if position_side == "SELL" else ""
        ),
        "Exit Value": "",
        "Gross P&L": "",
        "Status": "OPEN",
        "Stop Loss": data.stop_loss or "",
        "Target": data.target or "",
        "Exit Reason": "",
        "Position Side": position_side,
    }

    with store.LOCK:
        _append_trade(row)

    return {
        "success": True,
        "message": (
            f"Paper {position_side} recorded successfully."
        ),
        "trade": row,
        "position_side": position_side,
        "entry_price": price,
        "entry_value": entry_value,
        "lot_size": lot_size,
        "lots": data.lots,
        "quantity": quantity,
        "total_value": entry_value,
        "fill_source": (
            "Kite best "
            + ("Ask" if position_side == "BUY" else "Bid")
        ),
        "quote_timestamp": str(
            quote.get("timestamp") or ""
        ),
    }


def buy_paper_trade(data: PaperTradeRequest, user):
    return _open_paper_trade(
        data,
        user,
        "BUY",
    )


def sell_paper_trade(data: PaperTradeRequest, user):
    return _open_paper_trade(
        data,
        user,
        "SELL",
    )


# =========================================================
# CLOSE POSITION
# =========================================================

def exit_paper_trade(data: PaperExitRequest, user):
    kite = _kite()

    with store.LOCK:
        ws, row_number, row = _find_trade(
            data.trade_id,
            user["id"],
        )

        if not row:
            raise HTTPException(
                status_code=404,
                detail="Paper trade not found.",
            )

        if str(row.get("Status", "")).upper() != "OPEN":
            raise HTTPException(
                status_code=409,
                detail="This paper trade is already closed.",
            )

        exchange = str(
            row.get("Exchange") or ""
        )

        trading_symbol = str(
            row.get("Trading Symbol") or ""
        )

        position_side = str(
            row.get("Position Side") or "BUY"
        ).upper()

        if position_side not in ("BUY", "SELL"):
            raise HTTPException(
                status_code=400,
                detail="Invalid stored position side.",
            )

        if not exchange or not trading_symbol:
            raise HTTPException(
                status_code=400,
                detail="Trade contract details are incomplete.",
            )

        exit_action = (
            "SELL"
            if position_side == "BUY"
            else "BUY"
        )

        # Re-fetch latest depth when user confirms EXIT.
        price, quote, available_quantity = _quote(
            kite,
            exchange,
            trading_symbol,
            exit_action,
        )

        quantity = int(
            _number(row.get("Quantity"))
        )

        if quantity <= 0:
            raise HTTPException(
                status_code=400,
                detail="Invalid paper trade quantity.",
            )

        if available_quantity < quantity:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Insufficient quantity at best depth. "
                    f"Available: {available_quantity}, "
                    f"required: {quantity}."
                ),
            )

        entry_price = (
            _number(row.get("Buy Price"))
            if position_side == "BUY"
            else _number(row.get("Sell Price"))
        )

        entry_value = round(
            entry_price * quantity,
            2,
        )

        exit_value = round(
            price * quantity,
            2,
        )

        pnl = (
            round(
                (price - entry_price) * quantity,
                2,
            )
            if position_side == "BUY"
            else round(
                (entry_price - price) * quantity,
                2,
            )
        )

        updates = {
            "Exit Time": _time_text(),
            "Buy Price": (
                price
                if position_side == "SELL"
                else row.get("Buy Price", "")
            ),
            "Sell Price": (
                price
                if position_side == "BUY"
                else row.get("Sell Price", "")
            ),
            "Exit Value": exit_value,
            "Gross P&L": pnl,
            "Status": "CLOSED",
            "Exit Reason": data.reason,
        }

        _update_trade_exit(
            ws,
            row_number,
            updates,
        )

    return {
        "success": True,
        "message": "Paper trade exited successfully.",
        "trade_id": data.trade_id,
        "position_side": position_side,
        "exit_price": price,
        "quantity": quantity,
        "entry_value": entry_value,
        "exit_value": exit_value,
        "pnl": pnl,
        "fill_source": (
            "Kite best "
            + ("Bid" if exit_action == "SELL" else "Ask")
        ),
        "quote_timestamp": str(
            quote.get("timestamp") or ""
        ),
    }


# =========================================================
# STATUS AND DAILY P&L
# =========================================================

def get_paper_trades(user):
    kite = _kite()
    today = _date_text()

    with store.LOCK:
        all_rows = _read_trade_records()

    own_rows = [
        row for row in all_rows
        if str(row.get("User ID")) == str(user["id"])
    ]

    today_rows = [
        row for row in own_rows
        if str(row.get("Date", ""))[:10] == today
    ]

    open_positions = []
    closed_pnl = 0.0
    open_pnl = 0.0

    # Collect all today's open positions first.
    quote_requests = []

    for row in today_rows:
        if str(row.get("Status") or "").upper() != "OPEN":
            continue

        position_side = str(
            row.get("Position Side") or "BUY"
        ).upper()

        exit_action = (
            "SELL"
            if position_side == "BUY"
            else "BUY"
        )

        quote_requests.append({
            "exchange": str(
                row.get("Exchange") or ""
            ),
            "symbol": str(
                row.get("Trading Symbol") or ""
            ),
            "action": exit_action,
        })

    # One Kite API request for all open positions.
    batch_quotes = _batch_quotes(
        kite,
        quote_requests,
    )

    for row in today_rows:
        status = str(
            row.get("Status") or ""
        ).upper()

        position_side = str(
            row.get("Position Side") or "BUY"
        ).upper()

        if status == "CLOSED":
            closed_pnl += _number(
                row.get("Gross P&L")
            )
            continue

        if status != "OPEN":
            continue

        symbol = str(
            row.get("Trading Symbol") or ""
        )

        exchange = str(
            row.get("Exchange") or ""
        )

        entry_price = (
            _number(row.get("Buy Price"))
            if position_side == "BUY"
            else _number(row.get("Sell Price"))
        )

        quantity = int(
            _number(row.get("Quantity"))
        )

        key = f"{exchange}:{symbol}"
        market_data = batch_quotes.get(key)

        try:
            if position_side not in ("BUY", "SELL"):
                raise ValueError(
                    "Invalid stored position side."
                )

            if (
                not symbol
                or exchange not in ("NFO", "BFO")
                or quantity <= 0
                or entry_price <= 0
            ):
                raise ValueError(
                    "Invalid stored paper trade."
                )

            if not market_data:
                raise ValueError(
                    "Live Kite depth unavailable."
                )

            price = market_data["price"]
            quote = market_data["quote"]
            available_quantity = market_data[
                "available_quantity"
            ]

            if available_quantity < quantity:
                raise ValueError(
                    "Insufficient quantity at best exit depth."
                )

            entry_value = round(
                entry_price * quantity,
                2,
            )

            current_value = round(
                price * quantity,
                2,
            )

            unrealized = (
                round(
                    (price - entry_price) * quantity,
                    2,
                )
                if position_side == "BUY"
                else round(
                    (entry_price - price) * quantity,
                    2,
                )
            )

            open_pnl += unrealized

            exit_action = (
                "SELL"
                if position_side == "BUY"
                else "BUY"
            )

            open_positions.append({
                **row,
                "Position Side": position_side,
                "entry_price": entry_price,
                "entry_value": entry_value,
                "ltp": price,
                "current_value": current_value,
                "unrealized_pnl": unrealized,
                "price_source": (
                    "Kite best "
                    + (
                        "Bid"
                        if exit_action == "SELL"
                        else "Ask"
                    )
                ),
                "quote_timestamp": str(
                    quote.get("timestamp") or ""
                ),
            })

        except Exception:
            logger.warning(
                "Open paper position live quote unavailable: %s",
                symbol,
                exc_info=True,
            )

            open_positions.append({
                **row,
                "Position Side": position_side,
                "entry_price": entry_price,
                "entry_value": _number(
                    row.get("Entry Value")
                ),
                "ltp": None,
                "current_value": None,
                "unrealized_pnl": None,
                "price_source": "Live depth unavailable",
            })

    closed_pnl = round(
        closed_pnl,
        2,
    )

    open_pnl = round(
        open_pnl,
        2,
    )

    return {
        "success": True,
        "date": today,
        "currency": "INR",
        "open_positions": open_positions,
        "today_closed_pnl": closed_pnl,
        "today_open_pnl": open_pnl,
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
            }
            for row in today_rows
        ],
    }


# =========================================================
# API ROUTES
# =========================================================

@router.get("/status")
def paper_status(user=Depends(current_user)):
    return get_paper_trades(user)


@router.post("/buy")
def paper_buy(
    data: PaperTradeRequest,
    user=Depends(current_user),
):
    return buy_paper_trade(data, user)


@router.post("/sell")
def paper_sell(
    data: PaperTradeRequest,
    user=Depends(current_user),
):
    return sell_paper_trade(data, user)


@router.post("/exit")
def paper_exit(
    data: PaperExitRequest,
    user=Depends(current_user),
):
    return exit_paper_trade(data, user)

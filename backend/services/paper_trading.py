
"""MarketMind AI - Google Sheets backed paper trading.

Manual:
- BUY opens a long option position at Kite best Ask.
- SELL partially closes that BUY position at Kite best Bid.
- EXIT closes all remaining lots at Kite best Bid.

Automatic ORB:
- CALL BUY -> NIFTY ATM + 50 CE.
- PUT BUY  -> NIFTY ATM - 50 PE.
- Exactly one lot per automatic entry.
- Entry at Kite best Ask.
- Automatic exit when Kite best Bid reaches entry + 10 points.
- One entry per user per ORB event.
- All active registered users are included; Telegram verification is not required.
- Paper trading only. No real Zerodha orders are placed.

All paper trades remain isolated by User ID.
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
from . import orb_google_sheets as orb_sheet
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

router = APIRouter(prefix="/api/paper-trading", tags=["Paper Trading"])

_INSTRUMENT_CACHE = {}
_INSTRUMENT_CACHE_TIME = {}
_INSTRUMENT_CACHE_TTL = 900
_INSTRUMENT_LOCK = threading.RLock()

# Automatic trading worker state.
_AUTO_LOCK = threading.RLock()
_AUTO_LAST_RUN = 0.0
_AUTO_SCAN_SECONDS = 6

_AUTO_USERS_CACHE = []
_AUTO_USERS_CACHE_TIME = 0.0
_AUTO_USERS_CACHE_TTL = 30

_AUTO_EVENTS_CACHE = []
_AUTO_EVENTS_CACHE_DATE = ""
_AUTO_EVENTS_CACHE_TIME = 0.0
_AUTO_EVENTS_CACHE_TTL = 6

AUTO_STRATEGY_NAME = "ORB AUTO"
AUTO_TARGET_POINTS = 10.0
AUTO_STRIKE_OFFSET = 50.0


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
        text = value.strip()
        if not text:
            return None

        for fmt in (
            "%Y-%m-%d",
            "%d-%b-%Y",
            "%d-%B-%Y",
            "%d-%m-%Y",
            "%d/%m/%Y",
        ):
            try:
                return datetime.strptime(text[:11], fmt).date()
            except ValueError:
                continue

        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------------
# Google Sheets helpers
# ---------------------------------------------------------------------

def _worksheet():
    try:
        ws = store._ws(SHEET_NAME)
        headers = store._headers(SHEET_NAME)
        if headers != HEADERS:
            raise HTTPException(
                status_code=503,
                detail="Paper Trading sheet headers do not match the expected schema.",
            )
        return ws
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unable to access Paper Trading Google Sheet.")
        raise HTTPException(
            status_code=503,
            detail="Unable to access Paper Trading Google Sheet.",
        ) from None


def _read_trade_records():
    try:
        _worksheet()
        return store._records(SHEET_NAME)
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unable to read Paper Trading records.")
        raise HTTPException(
            status_code=503,
            detail="Unable to read Paper Trading records.",
        ) from None


def _find_trade(trade_id, user_id):
    ws = _worksheet()
    for row_number, item in enumerate(_read_trade_records(), start=2):
        if (
            str(item.get("Trade ID")) == str(trade_id)
            and str(item.get("User ID")) == str(user_id)
        ):
            row = dict(item)
            row["Position Side"] = str(row.get("Position Side") or "BUY").upper()
            return ws, row_number, row
    return None, None, None


def _append_trade(row):
    try:
        _worksheet()
        store._append(SHEET_NAME, {h: row.get(h, "") for h in HEADERS})
    except HTTPException:
        raise
    except Exception:
        logger.exception("Paper trade append failed.")
        raise HTTPException(
            status_code=503,
            detail="Unable to save paper trade in Google Sheets.",
        ) from None


def _update_trade(ws, row_number, updates):
    try:
        _worksheet()
        store._update(SHEET_NAME, row_number, updates)
    except HTTPException:
        raise
    except Exception:
        logger.exception("Paper trade update failed.")
        raise HTTPException(
            status_code=503,
            detail="Unable to update paper trade in Google Sheets.",
        ) from None


# ---------------------------------------------------------------------
# Kite and market-session validation
# ---------------------------------------------------------------------

def _kite():
    lock = getattr(kite_manager, "lock", _INSTRUMENT_LOCK)
    with lock:
        if not kite_manager.is_connected or not kite_manager.kite:
            raise HTTPException(
                status_code=503,
                detail="Kite is not connected. Please login to Zerodha.",
            )
        return kite_manager.kite


def _load_instruments(kite, exchange):
    now = time.monotonic()
    with _INSTRUMENT_LOCK:
        cached = _INSTRUMENT_CACHE.get(exchange)
        cached_at = _INSTRUMENT_CACHE_TIME.get(exchange, 0)

        if cached is not None and now - cached_at < _INSTRUMENT_CACHE_TTL:
            return cached

        try:
            instruments = kite.instruments(exchange)
            if not isinstance(instruments, list):
                raise ValueError("Invalid Kite instrument response.")

            _INSTRUMENT_CACHE[exchange] = instruments
            _INSTRUMENT_CACHE_TIME[exchange] = time.monotonic()
            return instruments

        except Exception:
            logger.exception("Kite instrument lookup failed for %s", exchange)
            if cached is not None:
                return cached
            raise HTTPException(
                status_code=503,
                detail="Unable to load Kite option instruments.",
            ) from None


def _get_contract(kite, exchange, trading_symbol, index=None):
    if exchange not in ("NFO", "BFO"):
        raise HTTPException(status_code=400, detail="Only NFO and BFO are supported.")

    if index:
        if INDEX_EXCHANGE.get(index.upper()) != exchange:
            raise HTTPException(
                status_code=400,
                detail="Selected index and exchange do not match.",
            )

    for item in _load_instruments(kite, exchange):
        if item.get("tradingsymbol") != trading_symbol:
            continue

        if item.get("instrument_type") not in ("CE", "PE"):
            raise HTTPException(
                status_code=400,
                detail="Selected instrument is not a CE/PE option.",
            )

        if index and str(item.get("name", "")).upper() != index.upper():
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

    raise HTTPException(status_code=404, detail="Option contract was not found in Kite.")


def _quote_timestamp(quote):
    value = quote.get("timestamp") or quote.get("last_trade_time")

    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=IST)
        return value.astimezone(IST)

    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=IST)
            return parsed.astimezone(IST)
        except ValueError:
            return None

    return None


def _ensure_market_open(kite, index):
    """Fail closed on weekends, outside regular hours, holidays, or stale underlying quote."""
    now = _now()

    if now.weekday() >= 5 or not (
        now.replace(hour=9, minute=15, second=0, microsecond=0)
        <= now
        <= now.replace(hour=15, minute=30, second=0, microsecond=0)
    ):
        raise HTTPException(
            status_code=market_closed_status(),
            detail="Market is closed. Paper BUY/SELL is allowed only during the live exchange session (09:15–15:30 IST).",
        )

    key = UNDERLYING_KEYS.get(index.upper())
    if not key:
        raise HTTPException(
            status_code=400,
            detail="Unsupported index for live market validation.",
        )

    try:
        quote = (kite.quote([key]) or {}).get(key) or {}
    except Exception:
        logger.exception("Underlying session quote failed for %s", key)
        raise HTTPException(
            status_code=503,
            detail="Cannot verify live exchange session from Kite. Trading is blocked.",
        ) from None

    stamp = _quote_timestamp(quote)

    if (
        not stamp
        or (now - stamp).total_seconds() > 180
        or stamp > now + timedelta(seconds=30)
    ):
        raise HTTPException(
            status_code=503,
            detail="Kite underlying quote is stale or has no valid timestamp. Trading is blocked (possible exchange holiday).",
        )

    if _number(quote.get("last_price")) <= 0:
        raise HTTPException(
            status_code=503,
            detail="Live underlying price is unavailable. Trading is blocked.",
        )


def market_closed_status():
    return 403


def _depth_price(quote, action):
    depth = quote.get("depth") or {}
    levels = depth.get("sell" if action == "BUY" else "buy") or []
    side = "Ask" if action == "BUY" else "Bid"

    if not levels:
        raise ValueError(f"Kite best {side} is unavailable.")

    price = _number(levels[0].get("price"))
    quantity = int(_number(levels[0].get("quantity")))

    if price <= 0 or quantity <= 0:
        raise ValueError("Kite market-depth price or quantity is unavailable.")

    return price, quantity


def _quote(kite, exchange, symbol, action):
    key = f"{exchange}:{symbol}"

    try:
        quote = (kite.quote([key]) or {}).get(key)
    except Exception:
        logger.exception("Kite quote failed for %s", key)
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
        price, available = _depth_price(quote, action)
    except ValueError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"{exc} No trade was recorded.",
        ) from None

    return price, quote, available


def _batch_quotes(kite, positions):
    keys = list(dict.fromkeys(
        f"{p['exchange']}:{p['symbol']}"
        for p in positions
        if p.get("exchange") in ("NFO", "BFO") and p.get("symbol")
    ))

    if not keys:
        return {}

    try:
        response = kite.quote(keys)
        if not isinstance(response, dict):
            return {}
    except Exception:
        logger.exception("Kite batch quote failed.")
        return {}

    result = {}

    for p in positions:
        key = f"{p.get('exchange')}:{p.get('symbol')}"
        quote = response.get(key)

        if not quote:
            continue

        try:
            price, available = _depth_price(quote, p.get("action", "SELL"))
            result[key] = {
                "quote": quote,
                "price": price,
                "available_quantity": available,
            }
        except ValueError:
            continue

    return result


# ---------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------

class PaperTradeRequest(BaseModel):
    exchange: str = Field(pattern=r"^(NFO|BFO)$")
    trading_symbol: str = Field(min_length=3, max_length=80)
    index: str = Field(default="", max_length=30)
    lots: int = Field(default=1, ge=1, le=1000)
    stop_loss: float | None = Field(default=None, gt=0)
    target: float | None = Field(default=None, gt=0)


class PaperSellRequest(BaseModel):
    trade_id: str = Field(min_length=10, max_length=80)
    lots: int = Field(ge=1, le=1000)
    reason: str = Field(default="PARTIAL SELL", max_length=100)


class PaperExitRequest(BaseModel):
    trade_id: str = Field(min_length=10, max_length=80)
    reason: str = Field(default="MANUAL EXIT", max_length=100)


# ---------------------------------------------------------------------
# Position helpers and preview
# ---------------------------------------------------------------------

def _remaining(row):
    original_lots = int(_number(row.get("Lots")))
    original_qty = int(_number(row.get("Quantity")))

    rem_lots_value = row.get("Remaining Lots")
    rem_qty_value = row.get("Remaining Quantity")

    rem_lots = (
        int(_number(rem_lots_value))
        if str(rem_lots_value).strip()
        else original_lots
    )

    rem_qty = (
        int(_number(rem_qty_value))
        if str(rem_qty_value).strip()
        else original_qty
    )

    return max(0, rem_lots), max(0, rem_qty)


def _exit_preview(kite, row, lots):
    if str(row.get("Status", "")).upper() != "OPEN":
        raise HTTPException(
            status_code=409,
            detail="This paper position is already closed.",
        )

    if str(row.get("Position Side") or "BUY").upper() != "BUY":
        raise HTTPException(
            status_code=409,
            detail="Only BUY positions can be sold through this workflow.",
        )

    remaining_lots, remaining_qty = _remaining(row)

    if lots < 1 or lots > remaining_lots:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot sell {lots} lots. Remaining lots: {remaining_lots}.",
        )

    lot_size = int(_number(row.get("Lot Size")))
    quantity = lot_size * lots

    if lot_size <= 0 or quantity > remaining_qty:
        raise HTTPException(
            status_code=409,
            detail="Stored remaining position quantity is inconsistent.",
        )

    exchange = str(row.get("Exchange") or "")
    symbol = str(row.get("Trading Symbol") or "")

    price, quote, available = _quote(kite, exchange, symbol, "SELL")

    if available < quantity:
        raise HTTPException(
            status_code=400,
            detail=f"Insufficient Kite best Bid depth. Available: {available}, required: {quantity}.",
        )

    entry_price = _number(row.get("Buy Price"))
    pnl = round((price - entry_price) * quantity, 2)

    return {
        "success": True,
        "action": "SELL",
        "trade_id": row.get("Trade ID"),
        "trading_symbol": symbol,
        "price": price,
        "price_source": "Kite best Bid",
        "entry_price": entry_price,
        "quantity": quantity,
        "lot_size": lot_size,
        "lots": lots,
        "remaining_lots": remaining_lots,
        "remaining_quantity": remaining_qty,
        "total_value": round(price * quantity, 2),
        "estimated_pnl": pnl,
        "available_quantity": available,
        "quote_timestamp": str(quote.get("timestamp") or ""),
    }


@router.get("/quote")
def paper_quote_preview(
    action: str = Query(..., pattern=r"^(BUY|SELL|EXIT)$"),
    exchange: str | None = None,
    trading_symbol: str | None = None,
    index: str = "",
    lots: int = Query(default=1, ge=1, le=1000),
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
            _, _, row = _find_trade(trade_id, user["id"])

        if not row:
            raise HTTPException(
                status_code=404,
                detail="Paper position not found.",
            )

        remaining_lots, _ = _remaining(row)
        requested_lots = remaining_lots if action == "EXIT" else lots

        if action == "EXIT":
            lots = remaining_lots

        result = _exit_preview(kite, row, requested_lots)
        result["action"] = action
        result["lots"] = requested_lots
        result["remaining_lots_after"] = remaining_lots - requested_lots
        return result

    index = index.strip().upper()

    if not exchange or not trading_symbol:
        raise HTTPException(
            status_code=400,
            detail="Exchange and trading symbol are required.",
        )

    if not index:
        raise HTTPException(status_code=400, detail="Index is required.")

    _ensure_market_open(kite, index)

    contract = _get_contract(kite, exchange, trading_symbol, index)
    lot_size = int(_number(contract.get("lot_size")))

    if lot_size <= 0:
        raise HTTPException(status_code=400, detail="Invalid Kite lot size.")

    quantity = lot_size * lots
    price, quote, available = _quote(kite, exchange, trading_symbol, "BUY")

    if available < quantity:
        raise HTTPException(
            status_code=400,
            detail=f"Insufficient Kite best Ask depth. Available: {available}, required: {quantity}.",
        )

    return {
        "success": True,
        "action": "BUY",
        "trading_symbol": trading_symbol,
        "price": price,
        "price_source": "Kite best Ask",
        "lot_size": lot_size,
        "lots": lots,
        "quantity": quantity,
        "total_value": round(price * quantity, 2),
        "available_quantity": available,
        "quote_timestamp": str(quote.get("timestamp") or ""),
    }


# ---------------------------------------------------------------------
# Contract list
# ---------------------------------------------------------------------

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
        raise HTTPException(status_code=400, detail="Unsupported index.")

    instruments = _load_instruments(kite, exchange)
    today = _now().date()

    matching, expiry_dates = [], set()

    for item in instruments:
        if str(item.get("name", "")).upper() != index:
            continue

        if item.get("instrument_type") not in ("CE", "PE"):
            continue

        exp = _expiry_date(item.get("expiry"))
        strike = _number(item.get("strike"))
        lot_size = int(_number(item.get("lot_size")))
        symbol = item.get("tradingsymbol")

        if not exp or exp < today or not symbol or strike <= 0 or lot_size <= 0:
            continue

        expiry_dates.add(exp)
        matching.append((item, exp, strike, lot_size))

    sorted_expiries = sorted(expiry_dates)

    if not sorted_expiries:
        raise HTTPException(
            status_code=404,
            detail=f"No future Kite option contracts found for {index}.",
        )

    if expiry:
        try:
            selected = date.fromisoformat(expiry[:10])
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
            {"strike": float(strike), "CE": None, "PE": None},
        )

        entry[item["instrument_type"]] = {
            "trading_symbol": item["tradingsymbol"],
            "lot_size": lot_size,
        }

    contracts = [by_strike[k] for k in sorted(by_strike)]
    atm = None
    underlying_key = UNDERLYING_KEYS.get(index)

    if underlying_key and contracts:
        try:
            q = (kite.quote([underlying_key]) or {}).get(underlying_key) or {}
            spot = _number(q.get("last_price"))

            if spot > 0:
                atm = min(
                    contracts,
                    key=lambda x: abs(x["strike"] - spot),
                )["strike"]

        except Exception:
            logger.warning("Unable to fetch spot for ATM selection: %s", index)

    return {
        "success": True,
        "index": index,
        "exchange": exchange,
        "expiries": [x.isoformat() for x in sorted_expiries],
        "selected_expiry": selected.isoformat(),
        "atm_strike": atm,
        "contracts": contracts,
    }


# ---------------------------------------------------------------------
# BUY / partial SELL / full EXIT
# ---------------------------------------------------------------------

def buy_paper_trade(data: PaperTradeRequest, user):
    kite = _kite()
    index = data.index.strip().upper()

    if not index:
        raise HTTPException(status_code=400, detail="Index is required.")

    _ensure_market_open(kite, index)

    contract = _get_contract(
        kite,
        data.exchange,
        data.trading_symbol,
        index,
    )

    lot_size = int(_number(contract.get("lot_size")))

    if lot_size <= 0:
        raise HTTPException(status_code=400, detail="Invalid Kite contract lot size.")

    quantity = lot_size * data.lots
    price, quote, available = _quote(
        kite,
        data.exchange,
        data.trading_symbol,
        "BUY",
    )

    if available < quantity:
        raise HTTPException(
            status_code=400,
            detail=f"Insufficient Kite best Ask depth. Available: {available}, required: {quantity}.",
        )

    expiry = _expiry_date(contract.get("expiry"))
    now = _now()
    value = round(price * quantity, 2)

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
        "message": "Paper BUY recorded successfully.",
        "trade": row,
        "position_side": "BUY",
        "entry_price": price,
        "entry_value": value,
        "lot_size": lot_size,
        "lots": data.lots,
        "quantity": quantity,
        "total_value": value,
        "fill_source": "Kite best Ask",
        "quote_timestamp": str(quote.get("timestamp") or ""),
    }


def sell_paper_trade(data: PaperSellRequest, user):
    kite = _kite()

    with store.LOCK:
        ws, row_number, row = _find_trade(data.trade_id, user["id"])

        if not row:
            raise HTTPException(
                status_code=404,
                detail="Paper BUY position not found.",
            )

        if str(row.get("Position Side") or "BUY").upper() != "BUY":
            raise HTTPException(
                status_code=409,
                detail="SELL is allowed only against a BUY position.",
            )

        if str(row.get("Status") or "").upper() != "OPEN":
            raise HTTPException(
                status_code=409,
                detail="This position is already closed.",
            )

        index = str(row.get("Index") or "").upper()
        _ensure_market_open(kite, index)

        contract = _get_contract(
            kite,
            str(row.get("Exchange") or ""),
            str(row.get("Trading Symbol") or ""),
            index,
        )

        if (
            str(contract.get("instrument_type")) != str(row.get("Option Type"))
            or str(_expiry_date(contract.get("expiry"))) != str(_expiry_date(row.get("Expiry")))
            or _number(contract.get("strike")) != _number(row.get("Strike"))
        ):
            raise HTTPException(
                status_code=409,
                detail="Stored option contract no longer matches the selected BUY position.",
            )

        result = _exit_preview(kite, row, data.lots)
        quantity = result["quantity"]
        price = result["price"]
        entry_price = _number(row.get("Buy Price"))

        realized = round((price - entry_price) * quantity, 2)
        remaining_lots = result["remaining_lots"] - data.lots
        remaining_qty = result["remaining_quantity"] - quantity

        previous_exit_value = _number(row.get("Exit Value"))
        previous_realized = _number(
            row.get("Realized P&L") or row.get("Gross P&L")
        )

        cumulative_exit_value = round(
            previous_exit_value + price * quantity,
            2,
        )
        cumulative_realized = round(previous_realized + realized, 2)

        try:
            exit_records = json.loads(row.get("Exit Records") or "[]")
            if not isinstance(exit_records, list):
                exit_records = []
        except (TypeError, ValueError):
            exit_records = []

        exit_records.append({
            "time": _time_text(),
            "lots": data.lots,
            "quantity": quantity,
            "price": price,
            "exit_value": round(price * quantity, 2),
            "pnl": realized,
            "reason": data.reason,
        })

        updates = {
            "Remaining Lots": remaining_lots,
            "Remaining Quantity": remaining_qty,
            "Exit Value": cumulative_exit_value,
            "Sell Price": round(
                cumulative_exit_value
                / max(1, int(_number(row.get("Quantity"))) - remaining_qty),
                4,
            ),
            "Realized P&L": cumulative_realized,
            "Gross P&L": cumulative_realized,
            "Exit Records": json.dumps(exit_records, separators=(",", ":")),
            "Status": "CLOSED" if remaining_lots == 0 else "OPEN",
            "Exit Time": _time_text() if remaining_lots == 0 else "",
            "Exit Reason": data.reason if remaining_lots == 0 else "PARTIAL SELL",
        }

        _update_trade(ws, row_number, updates)

    return {
        "success": True,
        "message": "Paper SELL recorded successfully.",
        "trade_id": data.trade_id,
        "sold_lots": data.lots,
        "sold_quantity": quantity,
        "remaining_lots": remaining_lots,
        "remaining_quantity": remaining_qty,
        "exit_price": price,
        "exit_value": round(price * quantity, 2),
        "realized_pnl": realized,
        "cumulative_realized_pnl": cumulative_realized,
        "status": "CLOSED" if remaining_lots == 0 else "OPEN",
        "fill_source": "Kite best Bid",
        "quote_timestamp": result.get("quote_timestamp"),
    }


def exit_paper_trade(data: PaperExitRequest, user):
    with store.LOCK:
        _, _, row = _find_trade(data.trade_id, user["id"])

        if not row:
            raise HTTPException(
                status_code=404,
                detail="Paper position not found.",
            )

        remaining_lots, _ = _remaining(row)

    if remaining_lots <= 0:
        raise HTTPException(
            status_code=409,
            detail="No remaining lots to exit.",
        )

    sell_data = PaperSellRequest(
        trade_id=data.trade_id,
        lots=remaining_lots,
        reason=data.reason,
    )

    return sell_paper_trade(sell_data, user)


# ---------------------------------------------------------------------
# Automatic ORB paper trading helpers
# ---------------------------------------------------------------------

def _auto_active_users():
    """Cache active registered users to reduce Google Sheets API calls."""
    global _AUTO_USERS_CACHE, _AUTO_USERS_CACHE_TIME

    now = time.monotonic()

    if now - _AUTO_USERS_CACHE_TIME < _AUTO_USERS_CACHE_TTL:
        return list(_AUTO_USERS_CACHE)

    try:
        users = store.get_all_active_users()
        active = []

        for user in users:
            if not isinstance(user, dict):
                continue

            if not user.get("id") or not user.get("is_active"):
                continue

            active.append(user)

        _AUTO_USERS_CACHE = active
        _AUTO_USERS_CACHE_TIME = now

        return list(active)

    except Exception:
        logger.exception("Auto paper trading could not load active users.")
        return list(_AUTO_USERS_CACHE)


def _auto_orb_events():
    """Read current-day ORB entry events with a short cache."""
    global _AUTO_EVENTS_CACHE
    global _AUTO_EVENTS_CACHE_DATE
    global _AUTO_EVENTS_CACHE_TIME

    today = _date_text()
    now = time.monotonic()

    if (
        _AUTO_EVENTS_CACHE_DATE == today
        and now - _AUTO_EVENTS_CACHE_TIME < _AUTO_EVENTS_CACHE_TTL
    ):
        return list(_AUTO_EVENTS_CACHE)

    try:
        events = orb_sheet.get_orb_signal_events(today)
        valid = []

        for event in events:
            action = str(event.get("action") or "").strip().upper()

            # RETURN TO RANGE and other notifications are never entries.
            if action not in ("CALL BUY", "PUT BUY"):
                continue

            if not str(event.get("event_id") or "").strip():
                continue

            valid.append(event)

        _AUTO_EVENTS_CACHE = valid
        _AUTO_EVENTS_CACHE_DATE = today
        _AUTO_EVENTS_CACHE_TIME = now

        return list(valid)

    except Exception:
        logger.exception("Auto paper trading could not read ORB events.")
        return list(_AUTO_EVENTS_CACHE)


def _auto_contract(kite, event):
    """Resolve the exact NIFTY option contract from the ORB event."""
    action = str(event.get("action") or "").strip().upper()

    if action == "CALL BUY":
        option_type = "CE"
        strike = _number(event.get("atm_strike")) + AUTO_STRIKE_OFFSET
    elif action == "PUT BUY":
        option_type = "PE"
        strike = _number(event.get("atm_strike")) - AUTO_STRIKE_OFFSET
    else:
        return None

    if strike <= 0:
        return None

    expiry = _expiry_date(event.get("expiry"))
    if not expiry:
        logger.warning(
            "Auto ORB event %s has invalid expiry: %s",
            event.get("event_id"),
            event.get("expiry"),
        )
        return None

    exchange = "NFO"

    for item in _load_instruments(kite, exchange):
        if str(item.get("name") or "").upper() != "NIFTY":
            continue

        if str(item.get("instrument_type") or "").upper() != option_type:
            continue

        if _number(item.get("strike")) != strike:
            continue

        if _expiry_date(item.get("expiry")) != expiry:
            continue

        lot_size = int(_number(item.get("lot_size")))
        symbol = str(item.get("tradingsymbol") or "")

        if not symbol or lot_size <= 0:
            continue

        return {
            "index": "NIFTY",
            "exchange": exchange,
            "symbol": symbol,
            "strike": strike,
            "option_type": option_type,
            "expiry": expiry,
            "lot_size": lot_size,
        }

    logger.warning(
        "Auto ORB contract unavailable: event=%s strike=%s type=%s expiry=%s",
        event.get("event_id"),
        strike,
        option_type,
        expiry,
    )

    return None


def _auto_event_already_used(records, user_id, event_id):
    """Prevent duplicate entry for the same event and user, including closed trades."""
    for row in records:
        if (
            str(row.get("User ID")) == str(user_id)
            and str(row.get("Auto Strategy") or "").upper() == AUTO_STRATEGY_NAME
            and str(row.get("ORB Event ID") or "") == str(event_id)
        ):
            return True

    return False


def _auto_entry_row(user, event, contract, price):
    """Build exactly one lot for an automatic entry."""
    now = _now()
    lot_size = int(contract["lot_size"])
    quantity = lot_size
    value = round(price * quantity, 2)

    return {
        "Trade ID": str(uuid.uuid4()),
        "User ID": str(user["id"]),
        "Phone": user.get("phone", ""),
        "Date": now.strftime("%Y-%m-%d"),
        "Entry Time": now.strftime("%Y-%m-%d %H:%M:%S"),
        "Exit Time": "",
        "Index": "NIFTY",
        "Expiry": contract["expiry"].isoformat(),
        "Trading Symbol": contract["symbol"],
        "Exchange": "NFO",
        "Strike": contract["strike"],
        "Option Type": contract["option_type"],
        "Lot Size": lot_size,
        "Lots": 1,
        "Quantity": quantity,
        "Buy Price": price,
        "Entry Value": value,
        "Sell Price": "",
        "Exit Value": 0,
        "Gross P&L": 0,
        "Status": "OPEN",
        "Stop Loss": "",
        "Target": round(price + AUTO_TARGET_POINTS, 2),
        "Exit Reason": "",
        "Position Side": "BUY",
        "Remaining Lots": 1,
        "Remaining Quantity": quantity,
        "Realized P&L": 0,
        "Exit Records": "[]",
        "Auto Strategy": AUTO_STRATEGY_NAME,
        "ORB Event ID": str(event["event_id"]),
    }


def _auto_close_trade(ws, row_number, row, price, quote):
    """Close the complete automatic one-lot position at Kite best Bid."""
    remaining_lots, remaining_qty = _remaining(row)

    if remaining_lots <= 0 or remaining_qty <= 0:
        return False

    lot_size = int(_number(row.get("Lot Size")))

    if lot_size <= 0 or remaining_qty != lot_size:
        logger.error(
            "Auto trade quantity mismatch; refusing exit. Trade ID=%s",
            row.get("Trade ID"),
        )
        return False

    entry_price = _number(row.get("Buy Price"))
    realized = round((price - entry_price) * remaining_qty, 2)
    exit_value = round(price * remaining_qty, 2)

    try:
        exit_records = json.loads(row.get("Exit Records") or "[]")
        if not isinstance(exit_records, list):
            exit_records = []
    except (TypeError, ValueError):
        exit_records = []

    exit_records.append({
        "time": _time_text(),
        "lots": 1,
        "quantity": remaining_qty,
        "price": price,
        "exit_value": exit_value,
        "pnl": realized,
        "reason": "AUTO TARGET +10",
        "price_source": "Kite best Bid",
    })

    updates = {
        "Remaining Lots": 0,
        "Remaining Quantity": 0,
        "Sell Price": price,
        "Exit Value": exit_value,
        "Realized P&L": realized,
        "Gross P&L": realized,
        "Exit Records": json.dumps(exit_records, separators=(",", ":")),
        "Status": "CLOSED",
        "Exit Time": _time_text(),
        "Exit Reason": "AUTO TARGET +10",
    }

    _update_trade(ws, row_number, updates)

    logger.info(
        "AUTO PAPER EXIT user=%s trade=%s symbol=%s entry=%.2f exit=%.2f pnl=%.2f",
        row.get("User ID"),
        row.get("Trade ID"),
        row.get("Trading Symbol"),
        entry_price,
        price,
        realized,
    )

    return True


def _process_auto_exits(kite, ws, records):
    """Check all open automatic positions and exit when best Bid reaches target."""
    positions = []

    for row_number, row in enumerate(records, start=2):
        if str(row.get("Auto Strategy") or "").upper() != AUTO_STRATEGY_NAME:
            continue

        if str(row.get("Status") or "").upper() != "OPEN":
            continue

        remaining_lots, remaining_qty = _remaining(row)

        if remaining_lots != 1 or remaining_qty <= 0:
            continue

        entry_price = _number(row.get("Buy Price"))
        target_price = entry_price + AUTO_TARGET_POINTS

        positions.append({
            "row_number": row_number,
            "row": row,
            "exchange": str(row.get("Exchange") or ""),
            "symbol": str(row.get("Trading Symbol") or ""),
            "action": "SELL",
            "target": target_price,
        })

    if not positions:
        return

    quotes = _batch_quotes(kite, positions)

    for position in positions:
        key = f"{position['exchange']}:{position['symbol']}"
        market = quotes.get(key)

        if not market:
            continue

        best_bid = market["price"]
        available = market["available_quantity"]
        row = position["row"]
        required = _remaining(row)[1]

        if best_bid < position["target"]:
            continue

        # Do not create a simulated fill if best Bid depth is insufficient.
        if available < required:
            logger.info(
                "Auto target reached but Bid depth insufficient: trade=%s available=%s required=%s",
                row.get("Trade ID"),
                available,
                required,
            )
            continue

        _auto_close_trade(
            ws,
            position["row_number"],
            row,
            best_bid,
            market["quote"],
        )


def _process_auto_entries(kite, users, events, records):
    """Create one automatic paper BUY per active user per ORB event."""
    for event in events:
        event_id = str(event.get("event_id") or "").strip()

        if not event_id:
            continue

        action = str(event.get("action") or "").strip().upper()

        if action not in ("CALL BUY", "PUT BUY"):
            continue

        # Check whether at least one active user still needs this event.
        pending_users = [
            user for user in users
            if not _auto_event_already_used(records, user["id"], event_id)
        ]

        if not pending_users:
            continue

        contract = _auto_contract(kite, event)

        if not contract:
            continue

        try:
            price, quote, available = _quote(
                kite,
                contract["exchange"],
                contract["symbol"],
                "BUY",
            )
        except HTTPException as exc:
            logger.warning(
                "Auto entry quote unavailable for event %s: %s",
                event_id,
                exc.detail,
            )
            continue

        quantity = int(contract["lot_size"])

        if quantity <= 0 or available < quantity:
            logger.warning(
                "Auto entry skipped: insufficient Ask depth for %s. Available=%s required=%s",
                contract["symbol"],
                available,
                quantity,
            )
            continue

        # The same actual Kite quote is used for each user's paper entry.
        for user in pending_users:
            if _auto_event_already_used(records, user["id"], event_id):
                continue

            row = _auto_entry_row(user, event, contract, price)

            try:
                with store.LOCK:
                    _append_trade(row)

                # Add to local records immediately to protect against duplicates
                # during this same worker run.
                records.append(row)

                logger.info(
                    "AUTO PAPER BUY user=%s event=%s action=%s symbol=%s lots=1 price=%.2f qty=%s",
                    user["id"],
                    event_id,
                    action,
                    contract["symbol"],
                    price,
                    quantity,
                )

            except Exception:
                logger.exception(
                    "Auto paper entry failed for user=%s event=%s",
                    user.get("id"),
                    event_id,
                )


def process_auto_paper_trading():
    """
    Called by the background recorder.

    This function only writes Paper Trading Google Sheets rows.
    It never sends real orders to Zerodha.
    """
    global _AUTO_LAST_RUN

    now_mono = time.monotonic()

    if not _AUTO_LOCK.acquire(blocking=False):
        return False

    try:
        if now_mono - _AUTO_LAST_RUN < _AUTO_SCAN_SECONDS:
            return False

        _AUTO_LAST_RUN = now_mono

        # Automatic strategy is specifically NIFTY ORB.
        users = _auto_active_users()
        events = _auto_orb_events()

        if not users or not events:
            # Existing open auto trades must still be checked for exits.
            pass

        try:
            kite = _kite()
            _ensure_market_open(kite, "NIFTY")
        except HTTPException as exc:
            logger.info("Auto paper trading paused: %s", exc.detail)
            return False

        with store.LOCK:
            ws = _worksheet()
            records = _read_trade_records()

            # First manage already-open automatic positions.
            _process_auto_exits(kite, ws, records)

            # Then process new ORB entry events.
            if users and events:
                _process_auto_entries(kite, users, events, records)

        return True

    except Exception:
        logger.exception("Automatic paper trading worker failed.")
        return False

    finally:
        _AUTO_LOCK.release()


# ---------------------------------------------------------------------
# Status and P&L
# ---------------------------------------------------------------------

def get_paper_trades(user):
    kite = _kite()
    today = _date_text()

    with store.LOCK:
        rows = _read_trade_records()

    own_today = [
        dict(r) for r in rows
        if str(r.get("User ID")) == str(user["id"])
        and str(r.get("Date", ""))[:10] == today
    ]

    quote_requests = []

    for row in own_today:
        if str(row.get("Status") or "").upper() == "OPEN":
            quote_requests.append({
                "exchange": str(row.get("Exchange") or ""),
                "symbol": str(row.get("Trading Symbol") or ""),
                "action": "SELL",
            })

    quotes = _batch_quotes(kite, quote_requests)

    open_positions = []
    closed_pnl = 0.0
    open_pnl = 0.0

    for row in own_today:
        status = str(row.get("Status") or "").upper()
        position_side = str(row.get("Position Side") or "BUY").upper()
        realized = _number(
            row.get("Realized P&L") or row.get("Gross P&L")
        )

        closed_pnl += realized

        if status != "OPEN":
            continue

        remaining_lots, remaining_qty = _remaining(row)
        entry_price = _number(row.get("Buy Price"))
        key = f"{row.get('Exchange')}:{row.get('Trading Symbol')}"
        md = quotes.get(key)

        item = {
            **row,
            "Position Side": position_side,
            "Remaining Lots": remaining_lots,
            "Remaining Quantity": remaining_qty,
            "entry_price": entry_price,
            "entry_value": round(entry_price * remaining_qty, 2),
            "realized_pnl": realized,
            "ltp": None,
            "current_value": None,
            "unrealized_pnl": None,
            "price_source": "Live depth unavailable",
        }

        if md and position_side == "BUY" and remaining_qty > 0:
            price = md["price"]
            unrealized = round(
                (price - entry_price) * remaining_qty,
                2,
            )

            item.update({
                "ltp": price,
                "current_value": round(price * remaining_qty, 2),
                "unrealized_pnl": unrealized,
                "price_source": "Kite best Bid",
                "quote_timestamp": str(md["quote"].get("timestamp") or ""),
            })

            open_pnl += unrealized

        open_positions.append(item)

    return {
        "success": True,
        "date": today,
        "currency": "INR",
        "open_positions": open_positions,
        "today_closed_pnl": round(closed_pnl, 2),
        "today_realized_pnl": round(closed_pnl, 2),
        "today_open_pnl": round(open_pnl, 2),
        "today_total_pnl": round(closed_pnl + open_pnl, 2),
        "trades": [
            {
                **r,
                "Position Side": str(r.get("Position Side") or "BUY").upper(),
                "Remaining Lots": _remaining(r)[0],
                "Remaining Quantity": _remaining(r)[1],
                "Realized P&L": _number(
                    r.get("Realized P&L") or r.get("Gross P&L")
                ),
            }
            for r in own_today
        ],
    }


# ---------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------

@router.get("/status")
def paper_status(user=Depends(current_user)):
    return get_paper_trades(user)


@router.post("/buy")
def paper_buy(data: PaperTradeRequest, user=Depends(current_user)):
    return buy_paper_trade(data, user)


@router.post("/sell")
def paper_sell(data: PaperSellRequest, user=Depends(current_user)):
    return sell_paper_trade(data, user)


@router.post("/exit")
def paper_exit(data: PaperExitRequest, user=Depends(current_user)):
    return exit_paper_trade(data, user)

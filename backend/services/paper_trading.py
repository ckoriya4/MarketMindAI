
"""MarketMind AI - Manual Paper Trading using Google Sheets and live Kite quotes.

- No real Zerodha orders are placed.
- One Google Sheets tab: Paper Trading.
- Each user's trades are isolated by authenticated User ID.
- BUY uses best Ask; EXIT uses best Bid.
- One trade row is updated when the trade is exited.
"""

import logging
import uuid

from datetime import datetime, timezone, timedelta

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .kite_client import kite_manager
from . import user_excel_store as store
from ..auth.router import current_user


logger = logging.getLogger("marketmind.paper_trading")

IST = timezone(timedelta(hours=5, minutes=30), name="IST")

SHEET_NAME = "Paper Trading"

HEADERS = [
    "Trade ID",
    "User ID",
    "Phone",
    "Date",
    "Entry Time",
    "Exit Time",
    "Index",
    "Expiry",
    "Trading Symbol",
    "Exchange",
    "Strike",
    "Option Type",
    "Lot Size",
    "Lots",
    "Quantity",
    "Buy Price",
    "Entry Value",
    "Sell Price",
    "Exit Value",
    "Gross P&L",
    "Status",
    "Stop Loss",
    "Target",
    "Exit Reason",
]

# Register the worksheet in the existing Google Sheets store.
# All Paper Trading records use this single tab.
store.SHEETS[SHEET_NAME] = HEADERS

router = APIRouter(
    prefix="/api/paper-trading",
    tags=["Paper Trading"],
)


# =========================================================
# TIME / GENERAL HELPERS
# =========================================================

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


def _worksheet():
    try:
        ws = store._ws(SHEET_NAME)

        current_headers = ws.row_values(1)

        if not current_headers:
            ws.update("A1", [HEADERS])
        elif current_headers != HEADERS:
            raise RuntimeError(
                "Paper Trading sheet headers do not match the expected layout. "
                "Please verify the existing sheet before changing its columns."
            )

        return ws

    except Exception:
        logger.exception("Unable to access Paper Trading Google Sheet.")
        raise HTTPException(
            status_code=503,
            detail="Unable to access Paper Trading Google Sheet.",
        ) from None


def _kite():
    if not kite_manager.is_connected or not kite_manager.kite:
        raise HTTPException(
            status_code=503,
            detail="Kite is not connected. Please login to Zerodha.",
        )

    return kite_manager.kite


# =========================================================
# KITE CONTRACT / QUOTE HELPERS
# =========================================================

def _get_contract(kite, exchange, trading_symbol):
    if exchange not in ("NFO", "BFO"):
        raise HTTPException(
            status_code=400,
            detail="Only NFO and BFO option contracts are supported.",
        )

    try:
        instruments = kite.instruments(exchange)
    except Exception:
        logger.exception("Kite instrument lookup failed.")
        raise HTTPException(
            status_code=503,
            detail="Unable to load Kite option instruments.",
        ) from None

    for instrument in instruments:
        if instrument.get("tradingsymbol") != trading_symbol:
            continue

        if instrument.get("instrument_type") not in ("CE", "PE"):
            raise HTTPException(
                status_code=400,
                detail="Selected instrument is not a CE/PE option.",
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


def _quote(kite, exchange, trading_symbol, side):
    key = f"{exchange}:{trading_symbol}"

    try:
        response = kite.quote([key])
        quote = response.get(key)
    except Exception:
        logger.exception("Kite quote request failed for %s", key)
        raise HTTPException(
            status_code=503,
            detail="Unable to fetch live Kite quote.",
        ) from None

    if not quote:
        raise HTTPException(
            status_code=503,
            detail="Kite did not return a quote for this option.",
        )

    depth = quote.get("depth") or {}

    if side == "BUY":
        levels = depth.get("sell") or []
    else:
        levels = depth.get("buy") or []

    if not levels:
        raise HTTPException(
            status_code=503,
            detail=(
                f"Kite best {'Ask' if side == 'BUY' else 'Bid'} "
                "is unavailable. No paper trade was recorded."
            ),
        )

    price = _number(levels[0].get("price"))
    available_quantity = int(_number(levels[0].get("quantity")))

    if price <= 0:
        raise HTTPException(
            status_code=503,
            detail="Invalid Kite market-depth price. No paper trade was recorded.",
        )

    if available_quantity <= 0:
        raise HTTPException(
            status_code=503,
            detail="Kite market-depth quantity is unavailable.",
        )

    return price, quote, available_quantity


# =========================================================
# GOOGLE SHEETS HELPERS
# =========================================================

def _find_trade(trade_id, user_id):
    ws = _worksheet()

    try:
        records = ws.get_all_records()
    except Exception:
        logger.exception("Unable to read Paper Trading records.")
        raise HTTPException(
            status_code=503,
            detail="Unable to read Paper Trading records.",
        ) from None

    for row_number, row in enumerate(records, start=2):
        if (
            str(row.get("Trade ID")) == str(trade_id)
            and str(row.get("User ID")) == str(user_id)
        ):
            return ws, row_number, row

    return None, None, None


def _append_trade(row):
    values = [row.get(header, "") for header in HEADERS]

    try:
        ws = _worksheet()

        ws.append_row(
            values,
            value_input_option="USER_ENTERED",
        )

    except Exception:
        logger.exception("Paper trade Google Sheets append failed.")
        raise HTTPException(
            status_code=503,
            detail="Unable to save paper trade in Google Sheets.",
        ) from None


def _update_trade_exit(ws, row_number, updates):
    try:
        cells = []

        for header, value in updates.items():
            column_number = HEADERS.index(header) + 1

            cells.append(
                {
                    "row": row_number,
                    "col": column_number,
                    "value": value,
                }
            )

        from gspread import Cell

        ws.update_cells(
            [
                Cell(
                    item["row"],
                    item["col"],
                    item["value"],
                )
                for item in cells
            ],
            value_input_option="USER_ENTERED",
        )

    except Exception:
        logger.exception("Paper trade exit update failed.")
        raise HTTPException(
            status_code=503,
            detail="Unable to update paper trade exit in Google Sheets.",
        ) from None


# =========================================================
# REQUEST MODELS
# =========================================================

class PaperBuyRequest(BaseModel):
    exchange: str = Field(pattern=r"^(NFO|BFO)$")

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
# MANUAL PAPER BUY
# =========================================================

def buy_paper_trade(data: PaperBuyRequest, user):
    kite = _kite()

    contract = _get_contract(
        kite,
        data.exchange,
        data.trading_symbol,
    )

    lot_size = int(contract.get("lot_size") or 0)

    if lot_size <= 0:
        raise HTTPException(
            status_code=400,
            detail="Invalid Kite contract lot size.",
        )

    quantity = lot_size * data.lots

    price, quote, available_quantity = _quote(
        kite,
        data.exchange,
        data.trading_symbol,
        "BUY",
    )

    if available_quantity < quantity:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Insufficient quantity at best Ask. "
                f"Available: {available_quantity}, required: {quantity}. "
                "No paper trade was recorded."
            ),
        )

    expiry = contract.get("expiry")

    expiry_text = (
        expiry.strftime("%Y-%m-%d")
        if expiry else ""
    )

    now = _now()
    trade_id = str(uuid.uuid4())

    entry_value = round(price * quantity, 2)

    row = {
        "Trade ID": trade_id,
        "User ID": str(user["id"]),
        "Phone": user["phone"],
        "Date": now.strftime("%Y-%m-%d"),
        "Entry Time": now.strftime("%Y-%m-%d %H:%M:%S"),
        "Exit Time": "",
        "Index": data.index,
        "Expiry": expiry_text,
        "Trading Symbol": data.trading_symbol,
        "Exchange": data.exchange,
        "Strike": contract.get("strike"),
        "Option Type": contract.get("instrument_type"),
        "Lot Size": lot_size,
        "Lots": data.lots,
        "Quantity": quantity,
        "Buy Price": price,
        "Entry Value": entry_value,
        "Sell Price": "",
        "Exit Value": "",
        "Gross P&L": "",
        "Status": "OPEN",
        "Stop Loss": data.stop_loss or "",
        "Target": data.target or "",
        "Exit Reason": "",
    }

    with store.LOCK:
        _append_trade(row)

    return {
        "success": True,
        "message": "Paper BUY recorded successfully.",
        "trade": row,
        "fill_source": "Kite best Ask",
        "quote_timestamp": str(
            quote.get("timestamp") or ""
        ),
    }


# =========================================================
# MANUAL PAPER EXIT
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

        exchange = str(row.get("Exchange") or "")
        trading_symbol = str(row.get("Trading Symbol") or "")

        if not exchange or not trading_symbol:
            raise HTTPException(
                status_code=400,
                detail="Trade contract details are incomplete.",
            )

        price, quote, available_quantity = _quote(
            kite,
            exchange,
            trading_symbol,
            "SELL",
        )

        quantity = int(_number(row.get("Quantity")))

        if quantity <= 0:
            raise HTTPException(
                status_code=400,
                detail="Invalid paper trade quantity.",
            )

        if available_quantity < quantity:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Insufficient quantity at best Bid. "
                    f"Available: {available_quantity}, required: {quantity}."
                ),
            )

        buy_price = _number(row.get("Buy Price"))

        entry_value = round(
            buy_price * quantity,
            2,
        )

        exit_value = round(
            price * quantity,
            2,
        )

        pnl = round(
            exit_value - entry_value,
            2,
        )

        updates = {
            "Exit Time": _time_text(),
            "Sell Price": price,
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
        "sell_price": price,
        "quantity": quantity,
        "entry_value": entry_value,
        "exit_value": exit_value,
        "pnl": pnl,
        "fill_source": "Kite best Bid",
        "quote_timestamp": str(
            quote.get("timestamp") or ""
        ),
    }


# =========================================================
# PAPER TRADING STATUS / TODAY'S P&L
# =========================================================

def get_paper_trades(user):
    kite = _kite()
    today = _date_text()

    with store.LOCK:
        ws = _worksheet()

        try:
            all_rows = ws.get_all_records()
        except Exception:
            logger.exception("Paper Trading records read failed.")
            raise HTTPException(
                status_code=503,
                detail="Unable to load Paper Trading records.",
            ) from None

    own_rows = [
        row
        for row in all_rows
        if str(row.get("User ID")) == str(user["id"])
    ]

    today_rows = [
        row
        for row in own_rows
        if str(row.get("Date", ""))[:10] == today
    ]

    open_positions = []
    closed_pnl = 0.0
    open_pnl = 0.0

    for row in today_rows:
        status = str(row.get("Status") or "").upper()

        if status == "CLOSED":
            closed_pnl += _number(
                row.get("Gross P&L")
            )
            continue

        if status != "OPEN":
            continue

        symbol = str(row.get("Trading Symbol") or "")
        exchange = str(row.get("Exchange") or "")

        try:
            if not symbol or exchange not in ("NFO", "BFO"):
                raise ValueError("Invalid stored contract.")

            key = f"{exchange}:{symbol}"

            quote_response = kite.quote([key])
            quote = quote_response.get(key) or {}

            ltp = _number(
                quote.get("last_price")
            )

            if ltp <= 0:
                raise ValueError("Kite LTP unavailable.")

            quantity = int(
                _number(row.get("Quantity"))
            )

            buy_price = _number(
                row.get("Buy Price")
            )

            unrealized = round(
                (ltp - buy_price) * quantity,
                2,
            )

            open_pnl += unrealized

            open_positions.append({
                **row,
                "ltp": ltp,
                "unrealized_pnl": unrealized,
            })

        except Exception:
            logger.exception(
                "Open paper position quote failed: %s",
                symbol,
            )

            open_positions.append({
                **row,
                "ltp": None,
                "unrealized_pnl": None,
            })

    closed_pnl = round(closed_pnl, 2)
    open_pnl = round(open_pnl, 2)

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
        "trades": today_rows,
    }


# =========================================================
# API ROUTES
# =========================================================

@router.get("/status")
def paper_status(
    user=Depends(current_user),
):
    return get_paper_trades(user)


@router.post("/buy")
def paper_buy(
    data: PaperBuyRequest,
    user=Depends(current_user),
):
    return buy_paper_trade(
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

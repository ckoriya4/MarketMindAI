"""MarketMind AI - Automatic ORB Paper Trading.

Paper trading only. No real orders.

Storage:
- Google Sheets is the source of truth.
- One trade per user per ORB Event ID.
- Four current Kite lots per automatic entry.
- User-specific Auto Trading setting.
- Live entries are accepted only for ORB events created after this
  worker process started. Older events are historical-backfill only.

Entry:
- One strike ITM from the NIFTY breakout candle close
  (CALL: ATM - 50, PUT: ATM + 50).
- Only within ENTRY_MAX_DELAY_SECONDS of the breakout candle close.

Live exits:
- Sell one lot at each new level: +/-5, +/-10, +/-15 points.
- Sell all remaining lots at +20, -20 or ORB return to range.
  Each sale is a PARTIAL SELL row and one notification.
- The TRADE row holds the total realized P&L.
- Exit prices use the actual executable option bid.

Login:
- No trades are created from history.
- If the current ORB breakout is still active (not returned to range), the
  logged-in user buys it at the live price. Otherwise the user waits for the
  next breakout.
"""

import logging
import threading
import time

from datetime import date, datetime, timezone, timedelta

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from .kite_client import kite_manager
from . import user_excel_store as store
from . import orb_google_sheets as orb_sheet
from .telegram_service import send_telegram_message
from ..auth.router import current_user


logger = logging.getLogger("marketmind.auto_paper_trading")

IST = timezone(timedelta(hours=5, minutes=30))
SHEET_NAME = "Auto Paper Trading"

MILESTONES = (5.0, 10.0, 15.0, 20.0)
AUTO_EXIT_POINTS = 20.0
ITM_OFFSET = 50
AUTO_LOTS = 4
STRIKE_STEP = 50
EXIT_ON_RETURN_TO_RANGE = True
ENTRY_MAX_DELAY_SECONDS = 180

AUTO_SCAN_SECONDS = 6
QUOTE_MAX_AGE_SECONDS = 180
QUOTE_FUTURE_TOLERANCE_SECONDS = 30
LIVE_FILL_LABEL = "LIVE SIMULATED FILL"

router = APIRouter(
    prefix="/api/auto-paper-trading",
    tags=["Auto Paper Trading"],
)

_WORKER_LOCK = threading.Lock()
_INSTRUMENT_LOCK = threading.Lock()
_LAST_RUN = 0.0
# (user_id, date) for users who logged in since this server started.
_LOGGED_IN = set()
# The recorder is caught up if its last 5m candle started this recently.
RECORDER_LAG_SECONDS = 690
_INSTRUMENT_CACHE = []
_INSTRUMENT_CACHE_TIME = 0.0

# Signals already present before this process started must never be
# executed at current prices. Login backfill handles those separately.
_LIVE_STARTED_AT = datetime.now(IST)

HEADERS = [
    "Record Type", "User ID", "Enabled", "Event ID", "Trading Date",
    "Signal Time", "Action", "Trading Symbol", "Option Type", "Strike",
    "Expiry", "Lot Size", "Buy Price", "Buy Time", "Sell Price",
    "Sell Time", "Quantity", "P&L", "Status", "Updated At", "Fill Type",
]


class AutoTradingSettingRequest(BaseModel):
    enabled: bool


def _now():
    return datetime.now(IST)


def _today():
    return _now().strftime("%Y-%m-%d")


def _time_text(value=None):
    return (value or _now()).astimezone(IST).strftime("%Y-%m-%d %H:%M:%S")


def _number(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _text(value):
    return str(value if value is not None else "").strip()


def _expiry_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = _text(value)
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%B-%Y", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            pass
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _parse_datetime(value):
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime.combine(value, datetime.min.time())
    else:
        raw = _text(value)
        if not raw:
            return None
        parsed = None
        for candidate in (raw, raw.replace("Z", "+00:00")):
            try:
                parsed = datetime.fromisoformat(candidate)
                break
            except ValueError:
                pass
        if parsed is None:
            for fmt in (
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M",
                "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M",
            ):
                try:
                    parsed = datetime.strptime(raw, fmt)
                    break
                except ValueError:
                    pass
        if parsed is None:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    return parsed.astimezone(IST)


def _normal_key(value):
    return _text(value).lower().replace(" ", "_")


def _field(record, *names):
    if not isinstance(record, dict):
        return ""
    for name in names:
        if record.get(name) not in (None, ""):
            return record[name]
    normalised = {_normal_key(k): v for k, v in record.items()}
    for name in names:
        value = normalised.get(_normal_key(name))
        if value not in (None, ""):
            return value
    return ""


def _event_id(event):
    return _text(_field(event, "event_id", "Event ID"))


def _event_action(event):
    return _text(_field(event, "action", "Action")).upper()


def _event_time(event):
    return _parse_datetime(_field(
        event, "event_time", "Event Time", "signal_time", "Signal Time"
    ))


def _event_breakout_time(event):
    return _parse_datetime(_field(
        event, "breakout_candle_time", "Breakout Candle Time",
        "event_time", "Event Time", "signal_time", "Signal Time"
    ))


def _event_return_time(event):
    return _parse_datetime(_field(
        event, "return_candle_time", "Return Candle Time",
        "event_time", "Event Time", "signal_time", "Signal Time"
    ))


def _event_breakout_link(event):
    return _text(_field(event, "breakout_event_id", "Breakout Event ID"))


def _is_return_event(event):
    return (
        "RETURN" in _event_action(event)
        or "RETURN" in _text(_field(event, "event_type", "Event Type")).upper()
    )


def _read_records(force=False):
    return store._records(SHEET_NAME, force=force)


def _append_row(row):
    # store._append maps only to the worksheet's declared header columns.
    store._append(SHEET_NAME, {header: row.get(header, "") for header in HEADERS})


def _update_row(row_number, updates):
    store._update(SHEET_NAME, row_number, updates)


def _get_user_auto_enabled(user_id):
    return bool(store.get_auto_paper_trading_enabled(_text(user_id)))


def _set_user_auto_enabled(user_id, enabled):
    return store.set_auto_paper_trading_enabled(_text(user_id), bool(enabled))


@router.get("/settings")
def get_auto_trading_settings(user=Depends(current_user)):
    return {"success": True, "enabled": _get_user_auto_enabled(user["id"])}


@router.post("/settings")
def update_auto_trading_settings(
    payload: AutoTradingSettingRequest,
    user=Depends(current_user),
):
    _set_user_auto_enabled(user["id"], payload.enabled)
    return {
        "success": True,
        "enabled": payload.enabled,
        "message": "Auto Trading enabled." if payload.enabled else "Auto Trading disabled.",
    }


def _kite():
    lock = getattr(kite_manager, "_lock", _INSTRUMENT_LOCK)
    with lock:
        if not kite_manager.is_connected or not kite_manager.kite:
            raise RuntimeError("Kite is not connected.")
        return kite_manager.kite


def _load_nfo_instruments(kite):
    global _INSTRUMENT_CACHE, _INSTRUMENT_CACHE_TIME
    now = time.monotonic()
    with _INSTRUMENT_LOCK:
        if _INSTRUMENT_CACHE and now - _INSTRUMENT_CACHE_TIME < 900:
            return _INSTRUMENT_CACHE
        instruments = kite.instruments("NFO")
        if not isinstance(instruments, list):
            raise RuntimeError("Invalid Kite instrument response.")
        _INSTRUMENT_CACHE = instruments
        _INSTRUMENT_CACHE_TIME = now
        return instruments


def _quote_timestamp(quote):
    value = quote.get("timestamp") or quote.get("last_trade_time")
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=IST)
        return value.astimezone(IST)
    if isinstance(value, str):
        return _parse_datetime(value)
    return None


def _validate_timestamp(quote):
    stamp = _quote_timestamp(quote)
    if stamp is None:
        raise ValueError("Quote timestamp missing.")
    age = (_now() - stamp).total_seconds()
    if age > QUOTE_MAX_AGE_SECONDS:
        raise ValueError("Stale quote.")
    if age < -QUOTE_FUTURE_TOLERANCE_SECONDS:
        raise ValueError("Future quote timestamp.")
    return stamp


def _best_price(quote, action):
    depth = quote.get("depth") or {}
    side = "sell" if action == "BUY" else "buy"
    levels = depth.get(side) or []
    if not levels:
        raise ValueError("Market depth unavailable.")
    price = _number(levels[0].get("price"))
    quantity = int(_number(levels[0].get("quantity")))
    if price <= 0 or quantity <= 0:
        raise ValueError("Invalid bid/ask.")
    return price, quantity


def _get_live_quote(kite, symbol, action):
    key = f"NFO:{symbol}"
    quote = (kite.quote([key]) or {}).get(key)
    if not quote:
        raise ValueError("Option quote unavailable.")
    stamp = _validate_timestamp(quote)
    price, available = _best_price(quote, action)
    return {"price": price, "available": available, "timestamp": stamp.isoformat()}


def _market_open(kite):
    now = _now()
    if now.weekday() >= 5:
        return False
    start = now.replace(hour=9, minute=15, second=0, microsecond=0)
    end = now.replace(hour=15, minute=30, second=0, microsecond=0)
    if not start <= now <= end:
        return False
    try:
        quote = (kite.quote(["NSE:NIFTY 50"]) or {}).get("NSE:NIFTY 50") or {}
        _validate_timestamp(quote)
        return _number(quote.get("last_price")) > 0
    except Exception:
        return False


def _orb_events():
    events = orb_sheet.get_orb_signal_events(_today()) or []
    return [
        event for event in events
        if isinstance(event, dict)
        and _event_action(event) in ("CALL BUY", "PUT BUY")
        and _event_id(event)
    ]


def _all_orb_events(trading_date):
    getter = getattr(orb_sheet, "get_orb_events", None)
    if not callable(getter):
        raise RuntimeError("ORB history reader get_orb_events() is unavailable.")
    return [e for e in (getter(trading_date) or []) if isinstance(e, dict)]


def _select_contract(kite, event):
    action = _event_action(event)
    spot = _number(_field(event, "nifty_spot", "NIFTY Spot"))
    if spot > 0:
        atm = int(spot / STRIKE_STEP + 0.5) * STRIKE_STEP
    else:
        atm = _number(_field(event, "atm_strike", "ATM Strike"))
    if atm <= 0:
        raise ValueError("Invalid ATM strike.")
    if action == "CALL BUY":
        option_type, strike = "CE", atm - ITM_OFFSET
    elif action == "PUT BUY":
        option_type, strike = "PE", atm + ITM_OFFSET
    else:
        raise ValueError("Invalid ORB action.")
    expiry = _expiry_date(_field(event, "expiry", "Expiry"))
    if expiry is None or expiry < _now().date():
        raise ValueError("Invalid or expired signal contract.")
    matches = [
        item for item in _load_nfo_instruments(kite)
        if item.get("name") == "NIFTY"
        and item.get("instrument_type") == option_type
        and _expiry_date(item.get("expiry")) == expiry
        and _number(item.get("strike")) == strike
    ]
    if len(matches) != 1:
        raise ValueError("Exact NIFTY option contract not found.")
    item = matches[0]
    lot_size = int(_number(item.get("lot_size")))
    symbol = _text(item.get("tradingsymbol"))
    token = int(_number(item.get("instrument_token")))
    if lot_size <= 0 or not symbol or token <= 0:
        raise ValueError("Invalid contract details.")
    return {
        "symbol": symbol, "option_type": option_type, "strike": strike,
        "expiry": expiry.isoformat(), "lot_size": lot_size,
        "instrument_token": token,
    }


def _user_chat_id(user_id):
    getter = getattr(store, "get_all_telegram_users", None)
    if not callable(getter):
        return None
    for record in getter() or []:
        if _text(_field(record, "user_id", "User ID", "id", "ID")) == _text(user_id):
            raw = _field(record, "telegram_chat_id", "Telegram Chat ID", "chat_id")
            try:
                return int(raw)
            except (TypeError, ValueError):
                return None
    return None


def _notify_user(user_id, message):
    chat_id = _user_chat_id(user_id)
    if chat_id is None:
        logger.warning("Auto Trading Telegram skipped: no verified chat ID for user=%s", user_id)
        return False
    try:
        send_telegram_message(chat_id, message)
        return True
    except Exception:
        logger.exception("Auto Trading Telegram delivery failed for user=%s", user_id)
        return False


def _notify_entry(user_id, trade):
    message = (
        "🤖 AUTO PAPER TRADE BUY\n"
        f"Signal: {trade['Action']}\n"
        f"Contract: {trade['Trading Symbol']}\n"
        f"Entry: ₹{_number(trade['Buy Price']):.2f}\n"
        f"Quantity: {trade['Quantity']} ({AUTO_LOTS} lots)\n"
        f"Event ID: {trade['Event ID']}\n"
        "Sell 1 lot every 5 points; rest at +20 / -20"
    )
    return _notify_user(user_id, message)


def _level_label(points):
    return f"SELL {points:+g}"


def _trade_rows(rows, user_id, event_id):
    return [
        row for row in rows
        if _text(row.get("User ID")) == _text(user_id)
        and _text(row.get("Event ID")) == _text(event_id)
    ]


def _recorded_levels(rows, user_id, event_id):
    done = set()
    for row in _trade_rows(rows, user_id, event_id):
        if _text(row.get("Record Type")).upper() in ("PARTIAL SELL", "SELL", "MILESTONE"):
            status = _text(row.get("Status")).upper()
            # Rows written by older versions: "MILESTONE UP 5".
            status = status.replace("MILESTONE UP ", "SELL +")
            status = status.replace("MILESTONE DOWN ", "SELL -")
            done.add(status)
    return done


def _sold(rows, user_id, event_id):
    """Quantity sold and realized P&L from this trade's PARTIAL SELL rows."""
    sales = [
        row for row in _trade_rows(rows, user_id, event_id)
        if _text(row.get("Record Type")).upper() == "PARTIAL SELL"
    ]
    quantity = sum(int(_number(row.get("Quantity"))) for row in sales)
    pnl = round(sum(_number(row.get("P&L")) for row in sales), 2)
    return quantity, pnl


def _crossed_levels(points):
    return [
        value if points > 0 else -value
        for value in MILESTONES if abs(points) >= value
    ]


def _plan_sales(trade, points, rows, returned=False):
    """List of (label, quantity) that should be sold at this price."""
    user_id, event_id = trade.get("User ID"), trade.get("Event ID")
    total = int(_number(trade.get("Quantity")))
    lot = int(_number(trade.get("Lot Size"))) or total
    remaining = total - _sold(rows, user_id, event_id)[0]
    done = _recorded_levels(rows, user_id, event_id)
    sales = []
    for level in _crossed_levels(points):
        label = _level_label(level)
        final = abs(level) >= AUTO_EXIT_POINTS
        if remaining <= 0 or (label in done and not final):
            continue
        quantity = remaining if final else min(lot, remaining)
        sales.append((label, quantity))
        remaining -= quantity
    if returned and remaining > 0:
        sales.append(("SELL RETURN", remaining))
    return sales


def _record_sale(user_id, trade, label, price, quantity, rows,
                 sell_time=None, fill_type=LIVE_FILL_LABEL, notify=True):
    buy = _number(trade["Buy Price"])
    pnl = round((price - buy) * quantity, 2)
    row = {header: trade.get(header, "") for header in HEADERS}
    row.update({
        "Record Type": "PARTIAL SELL",
        "User ID": user_id,
        "Enabled": True,
        "Sell Price": round(price, 2),
        "Sell Time": _time_text(sell_time),
        "Quantity": quantity,
        "P&L": pnl,
        "Status": label,
        "Updated At": _time_text(),
        "Fill Type": fill_type,
    })
    _append_row(row)
    rows.append(row)
    if notify:
        sold, total_pnl = _sold(rows, user_id, trade["Event ID"])
        left = int(_number(trade["Quantity"])) - sold
        _notify_user(
            user_id,
            f"{'🟢' if pnl >= 0 else '🔴'} AUTO PAPER {label}\n"
            f"{trade.get('Trading Symbol', '')}\n"
            f"Buy: ₹{buy:.2f} | Sell: ₹{price:.2f}\n"
            f"Quantity sold: {quantity} | Remaining: {left}\n"
            f"This sale P&L: ₹{pnl:.2f}\n"
            f"Total realized P&L: ₹{total_pnl:.2f}"
            + ("\nTrade CLOSED." if left <= 0 else ""),
        )


def _position_update(trade, rows, sell_time=None):
    """Values for the TRADE row after sales."""
    total = int(_number(trade["Quantity"]))
    sold, pnl = _sold(rows, trade["User ID"], trade["Event ID"])
    update = {"P&L": pnl, "Updated At": _time_text()}
    if sold >= total:
        update.update({
            "Status": "CLOSED",
            # Average sell price across all lots.
            "Sell Price": round(_number(trade["Buy Price"]) + pnl / total, 2),
            "Sell Time": _time_text(sell_time),
        })
    return update


def backfill_auto_paper_trading_for_user(user_id, login_time=None):
    """Called at login (name kept for auth/router.py). No historical fills.

    The live worker then buys a still-active breakout at the live price.
    """
    user_id = _text(user_id)
    if not user_id:
        return {"success": False, "created": 0, "message": "User ID missing."}
    _LOGGED_IN.add((user_id, _today()))
    return {
        "success": True, "created": 0,
        "message": "Live Auto Trading will check for an active ORB breakout.",
    }


def _active_breakout_id():
    """Event ID of the breakout that is active now, or an empty string."""
    state = orb_sheet.get_state(_today()) or {}
    if _text(state.get("ORB Cycle State")).upper() != "BREAKOUT_ACTIVE":
        return ""
    candle = _number(state.get("Last Processed Index 5m Candle"))
    # Do not trust the state while the recorder is still catching up.
    if _now().timestamp() - candle > RECORDER_LAG_SECONDS:
        return ""
    return _text(state.get("Last ORB Event ID"))


def _returned_breakout_ids():
    """Breakout Event IDs that already have a Return-to-Range signal."""
    try:
        return {
            _event_breakout_link(event)
            for event in _all_orb_events(_today())
            if _is_return_event(event) and _event_breakout_link(event)
        }
    except Exception:
        logger.exception("Unable to read ORB return signals.")
        return set()


def _monitor_open_trades(kite, rows, returned):
    # A single cached sheet read is shared by this whole scan.
    for row_number, row in enumerate(rows, start=2):
        if _text(row.get("Record Type")).upper() != "TRADE":
            continue
        if _text(row.get("Status")).upper() != "OPEN":
            continue
        user_id = _text(row.get("User ID"))
        symbol = _text(row.get("Trading Symbol"))
        buy_price = _number(row.get("Buy Price"))
        qty = int(_number(row.get("Quantity")))
        if not user_id or not symbol or buy_price <= 0 or qty <= 0:
            continue
        try:
            quote = _get_live_quote(kite, symbol, "SELL")
            bid = quote["price"]
            points = round(bid - buy_price, 2)
            came_back = (
                EXIT_ON_RETURN_TO_RANGE
                and _text(row.get("Event ID")) in returned
            )
            sales = _plan_sales(row, points, rows, came_back)
            if quote["available"] < sum(quantity for _, quantity in sales):
                continue
            for label, quantity in sales:
                _record_sale(user_id, row, label, bid, quantity, rows)
            # Also closes a trade left OPEN if an earlier update failed.
            if sales or _sold(rows, user_id, row.get("Event ID"))[0] >= qty:
                update = _position_update(row, rows)
                _update_row(row_number, update)
                row.update(update)
        except Exception:
            logger.exception("Unable to monitor auto trade user=%s symbol=%s", user_id, symbol)


def _open_new_trades(kite, rows, returned):
    events = _orb_events()
    if not events:
        return
    users = store.get_all_active_users() or []
    active_id = _active_breakout_id()
    existing = {
        (_text(row.get("User ID")), _text(row.get("Event ID")))
        for row in rows
        if _text(row.get("Record Type")).upper() == "TRADE"
    }
    for user in users:
        if not isinstance(user, dict):
            continue
        user_id = _text(_field(user, "id", "user_id", "User ID"))
        active = _field(user, "is_active", "Is Active", "active")
        if not user_id or not (active is True or _text(active).lower() in ("true", "1", "yes", "on")):
            continue
        if not _get_user_auto_enabled(user_id):
            continue
        for event in events:
            event_id = _event_id(event)
            key = (user_id, event_id)
            if key in existing or (EXIT_ON_RETURN_TO_RANGE and event_id in returned):
                continue
            signal_time = _event_time(event) or _event_breakout_time(event)
            # Critical: do not execute any pre-existing signal at current price.
            if signal_time is None:
                continue
            closed_at = signal_time + timedelta(minutes=5)
            delay = (_now() - closed_at).total_seconds()
            fresh = closed_at >= _LIVE_STARTED_AT and delay <= ENTRY_MAX_DELAY_SECONDS
            login_entry = event_id == active_id and (user_id, _today()) in _LOGGED_IN
            if not fresh and not login_entry:
                continue
            try:
                selection = event
                if not fresh:
                    # Late entry: pick the ITM strike from NIFTY's price now.
                    index = (kite.quote(["NSE:NIFTY 50"]) or {}).get("NSE:NIFTY 50") or {}
                    _validate_timestamp(index)
                    selection = dict(event, nifty_spot=index.get("last_price"))
                contract = _select_contract(kite, selection)
                quote = _get_live_quote(kite, contract["symbol"], "BUY")
                lot = int(contract["lot_size"])
                qty = lot * AUTO_LOTS
                if quote["available"] < qty:
                    continue
                if not _get_user_auto_enabled(user_id):
                    break
                trade = {
                    "Record Type": "TRADE", "User ID": user_id, "Enabled": True,
                    "Event ID": event_id, "Trading Date": _today(),
                    "Signal Time": _time_text(signal_time), "Action": _event_action(event),
                    "Trading Symbol": contract["symbol"], "Option Type": contract["option_type"],
                    "Strike": contract["strike"], "Expiry": contract["expiry"],
                    "Lot Size": lot, "Buy Price": round(quote["price"], 2),
                    "Buy Time": _time_text(), "Sell Price": "", "Sell Time": "",
                    "Quantity": qty, "P&L": 0, "Status": "OPEN",
                    "Updated At": _time_text(), "Fill Type": LIVE_FILL_LABEL,
                }
                _append_row(trade)
                rows.append(trade)
                existing.add(key)
                _notify_entry(user_id, trade)
                logger.info("Auto trade opened user=%s event=%s symbol=%s", user_id, event_id, contract["symbol"])
            except Exception:
                logger.exception("Auto entry failed user=%s event=%s", user_id, event_id)


def process_auto_paper_trading():
    global _LAST_RUN
    now = time.monotonic()
    if now - _LAST_RUN < AUTO_SCAN_SECONDS:
        return
    if not _WORKER_LOCK.acquire(blocking=False):
        return
    try:
        _LAST_RUN = now
        kite = _kite()
        if not _market_open(kite):
            return
        # Cache-aware read. The storage layer's short cache avoids repeated
        # Google Sheets API calls during the six-second worker interval.
        rows = _read_records(force=False)
        returned = _returned_breakout_ids()
        _monitor_open_trades(kite, rows, returned)
        _open_new_trades(kite, rows, returned)
    except Exception:
        logger.exception("Auto paper trading worker failed.")
    finally:
        _WORKER_LOCK.release()


@router.get("/status")
def get_auto_trading_status(user=Depends(current_user)):
    user_id = _text(user["id"])
    today = _today()
    rows = _read_records(force=False)
    trades = [
        dict(row) for row in rows
        if _text(row.get("Record Type")).upper() == "TRADE"
        and _text(row.get("User ID")) == user_id
    ]
    closed_pnl = 0.0
    open_pnl = 0.0
    for trade in trades:
        if _text(trade.get("Trading Date")) != today:
            continue
        # Includes lots already sold from a trade that is still open.
        closed_pnl += _number(trade.get("P&L"))
    return {
        "success": True,
        "auto_enabled": _get_user_auto_enabled(user_id),
        "trades": trades,
        "today_closed_pnl": round(closed_pnl, 2),
        "today_open_pnl": round(open_pnl, 2),
        "today_total_pnl": round(closed_pnl + open_pnl, 2),
    }

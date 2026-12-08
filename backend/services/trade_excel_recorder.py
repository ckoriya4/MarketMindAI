
"""Automatic Telegram signal notifier for CALL BUY / PUT BUY.

Excel recording has been completely removed.
Actual signal data comes from the existing Kite-backed trade_setups service.

SQLite is used only for recorder configuration and signal state.
"""

import json
import math
import sqlite3
import threading
import uuid

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field


# ============================================================
# CONFIGURATION
# ============================================================

IST = ZoneInfo("Asia/Kolkata")

BASE = Path(__file__).resolve().parent.parent
DATA_DIR = BASE / "data"

DATA_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = DATA_DIR / "trade_excel_recorder.sqlite3"

POLL_SECONDS = 10
MIN_SCORE = 60.0
SCORE_STEP = 5.0

router = APIRouter()

_db_lock = threading.RLock()
_warning_lock = threading.Lock()

_last_warning = None


# ============================================================
# COMMON HELPERS
# ============================================================

def number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def log_warning(message):
    global _last_warning

    message = str(message)

    with _warning_lock:
        if message == _last_warning:
            return

        _last_warning = message

    print("[TelegramSignalRecorder] Warning:", message)


def clear_warning():
    global _last_warning

    with _warning_lock:
        _last_warning = None


def clean_text(value):
    if value is None:
        return None

    value = str(value).strip()

    if not value or value.lower() in ("none", "null", "nan"):
        return None

    return value


def get_leg_symbol(leg):
    """Extract the actual trading symbol supplied by Kite."""

    for key in (
        "symbol",
        "trading_symbol",
        "tradingsymbol",
        "tradingSymbol",
        "instrument_symbol",
    ):
        value = clean_text(leg.get(key))

        if value:
            return value

    return None


# ============================================================
# SQLITE DATABASE
# Configuration and signal state only. No Excel storage.
# ============================================================

def connect_db():
    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


def initialize_db():
    with _db_lock:
        with connect_db() as db:

            db.execute("""
                CREATE TABLE IF NOT EXISTS recorder_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    expiry TEXT,
                    risk_budget REAL,
                    updated_at TEXT
                )
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS recorder_state (
                    state_key TEXT PRIMARY KEY,
                    state_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)

            db.commit()


# ============================================================
# SAVE CONFIGURATION
# ============================================================

def save_config(expiry=None, risk_budget=None):

    if risk_budget is not None:
        if not number(risk_budget) or risk_budget <= 0:
            raise HTTPException(
                status_code=422,
                detail="Risk budget must be greater than zero."
            )

    if expiry is not None:
        expiry = str(expiry).strip() or None

    now = datetime.now(IST).isoformat()

    with _db_lock:
        with connect_db() as db:

            existing = db.execute("""
                SELECT expiry, risk_budget
                FROM recorder_config
                WHERE id = 1
            """).fetchone()

            if existing:
                if expiry is None:
                    expiry = existing["expiry"]

                if risk_budget is None:
                    risk_budget = existing["risk_budget"]

            db.execute("""
                INSERT INTO recorder_config
                    (id, expiry, risk_budget, updated_at)
                VALUES (1, ?, ?, ?)

                ON CONFLICT(id) DO UPDATE SET
                    expiry = excluded.expiry,
                    risk_budget = excluded.risk_budget,
                    updated_at = excluded.updated_at
            """, (expiry, risk_budget, now))

            db.commit()

    result = {
        "saved": True,
        "expiry": expiry,
        "risk_budget": risk_budget,
    }

    print(
        "[TelegramSignalRecorder] Config saved | "
        f"Expiry: {expiry} | "
        f"Risk Budget: {risk_budget}"
    )

    return result


# ============================================================
# UPDATE EXPIRY ONLY
# ============================================================

def save_expiry_only(expiry):

    if expiry is not None:
        expiry = str(expiry).strip() or None

    now = datetime.now(IST).isoformat()

    with _db_lock:
        with connect_db() as db:

            db.execute("""
                INSERT INTO recorder_config
                    (id, expiry, risk_budget, updated_at)
                VALUES (1, ?, NULL, ?)

                ON CONFLICT(id) DO UPDATE SET
                    expiry = excluded.expiry,
                    updated_at = excluded.updated_at
            """, (expiry, now))

            db.commit()

    print(
        "[TelegramSignalRecorder] Expiry updated:",
        expiry
    )


# ============================================================
# READ CONFIG
# ============================================================

def read_config():

    with _db_lock:
        with connect_db() as db:

            row = db.execute("""
                SELECT expiry, risk_budget
                FROM recorder_config
                WHERE id = 1
            """).fetchone()

    if not row:
        return {
            "expiry": None,
            "risk_budget": None,
        }

    return {
        "expiry": row["expiry"],
        "risk_budget": row["risk_budget"],
    }


# ============================================================
# SIGNAL STATE
# ============================================================

def read_state(key):

    with _db_lock:
        with connect_db() as db:

            row = db.execute("""
                SELECT state_json
                FROM recorder_state
                WHERE state_key = ?
            """, (key,)).fetchone()

    if not row:
        return {}

    try:
        return json.loads(row["state_json"])
    except Exception:
        return {}


def save_state(key, state):

    with _db_lock:
        with connect_db() as db:

            db.execute("""
                INSERT INTO recorder_state
                    (state_key, state_json, updated_at)
                VALUES (?, ?, ?)

                ON CONFLICT(state_key) DO UPDATE SET
                    state_json = excluded.state_json,
                    updated_at = excluded.updated_at
            """, (
                key,
                json.dumps(state, ensure_ascii=False),
                datetime.now(IST).isoformat(),
            ))

            db.commit()


def reset_signal_state(state_key):

    state = {
        "active": False,
        "last_score": None,
        "unique_id": None,
        "initial_ltp": None,
        "expiry": None,
        "strike": None,
        "option_type": None,
        "trading_symbol": None,
    }

    save_state(state_key, state)


# ============================================================
# SIGNAL ID
# ============================================================

def make_signal_id():
    return str(uuid.uuid4())


# ============================================================
# DIRECT TELEGRAM NOTIFICATION
# ============================================================

def queue_telegram_notification(signal):

    from .notification_service import enqueue_signal_notification

    result = enqueue_signal_notification(signal)

    print(
        "[TelegramSignalRecorder] Notification enqueue completed | "
        f"Signal ID: {signal['signal_id']} | "
        f"Action: {signal['action']} | "
        f"Symbol: {signal['trading_symbol']} | "
        f"Result: {result}"
    )

    return result


# ============================================================
# SIGNAL PROCESSING
# ============================================================

def process_card(action, card, config, expiry, quote_time):

    if action not in ("CALL BUY", "PUT BUY"):
        return

    dashboard_score = card.get("score")
    base_score = card.get("base_score")

    risk_budget = config.get("risk_budget")

    score = base_score

    print(
        f"[TelegramSignalRecorder] Checking {action} | "
        f"Dashboard Score: {dashboard_score} | "
        f"Base Score: {base_score} | "
        f"Risk Budget: {risk_budget}"
    )

    if not number(score):

        print(
            f"[TelegramSignalRecorder] Skipped {action}: "
            f"Invalid Base Score: {base_score!r}"
        )

        return

    score = float(score)

    state_key = (
        datetime.now(IST).strftime("%Y-%m-%d")
        + ":"
        + action
    )

    state = read_state(state_key)

    if score < MIN_SCORE:

        print(
            f"[TelegramSignalRecorder] {action} Base Score "
            f"{score:.2f}% is below {MIN_SCORE:.2f}%."
        )

        if state.get("active"):
            reset_signal_state(state_key)

        return

    execution = card.get("execution") or {}
    legs = execution.get("legs") or []

    if not legs:

        print(
            f"[TelegramSignalRecorder] Skipped {action}: "
            "Execution legs are missing."
        )

        return

    leg = legs[0]

    ltp = leg.get("ltp")

    if not number(ltp) or ltp <= 0:

        print(
            f"[TelegramSignalRecorder] Skipped {action}: "
            f"Invalid execution LTP: {ltp!r}"
        )

        return

    ltp = float(ltp)

    trading_symbol = get_leg_symbol(leg)

    if not trading_symbol:

        print(
            f"[TelegramSignalRecorder] Skipped {action}: "
            "Actual Kite trading symbol is missing."
        )

        return

    instrument_token = (
        leg.get("instrument_token")
        or leg.get("instrumentToken")
        or leg.get("token")
    )

    option_type = (
        leg.get("type")
        or leg.get("option_type")
    )

    current_contract = {
        "expiry": expiry,
        "strike": leg.get("strike"),
        "option_type": option_type,
        "trading_symbol": trading_symbol,
    }

    same_contract = (
        state.get("expiry") == current_contract["expiry"]
        and state.get("strike") == current_contract["strike"]
        and state.get("option_type") == current_contract["option_type"]
        and state.get("trading_symbol") == current_contract["trading_symbol"]
    )

    previous_score = state.get("last_score")
    active = state.get("active", False)

    score_difference = (
        abs(score - float(previous_score))
        if number(previous_score)
        else None
    )

    score_changed = (
        score_difference is not None
        and score_difference >= SCORE_STEP
    )

    new_signal = (
        not active
        or not number(previous_score)
        or score_changed
        or not same_contract
    )

    print(
        f"[TelegramSignalRecorder] Signal decision | "
        f"Action: {action} | "
        f"Previous Score: {previous_score} | "
        f"Current Score: {score:.2f}% | "
        f"Active: {active} | "
        f"Same Contract: {same_contract} | "
        f"New Signal: {new_signal}"
    )

    if not new_signal:

        print(
            f"[TelegramSignalRecorder] No new {action} notification. "
            f"Score change is below {SCORE_STEP:.2f}% "
            "and contract is unchanged."
        )

        return

    # --------------------------------------------------------
    # BUILD SIGNAL FROM ACTUAL SETUP / KITE DATA
    # --------------------------------------------------------

    unique_id = make_signal_id()

    signal = {
        "unique_id": unique_id,
        "signal_id": unique_id,
        "action": action,
        "score": round(score, 2),
        "base_score": round(float(base_score), 2),
        "risk_budget": risk_budget,
        "expiry": expiry,
        "strike": leg.get("strike"),
        "option_type": option_type,
        "trading_symbol": trading_symbol,
        "symbol": trading_symbol,
        "instrument_token": instrument_token,
        "initial_ltp": ltp,
        "ltp": ltp,
        "oi": leg.get("oi"),
        "oi_change": leg.get("oi_change"),
        "oi_change_pct": leg.get("oi_change_pct"),
        "quote_time": quote_time,
        "market": "NIFTY",
        "source": "kite",
    }

    # --------------------------------------------------------
    # QUEUE TELEGRAM DIRECTLY
    # No Excel operation is performed.
    # --------------------------------------------------------

    try:

        queue_telegram_notification(signal)

    except Exception as exc:

        print(
            "[TelegramSignalRecorder] Telegram enqueue failed. "
            "Signal state will not be updated, so the next polling "
            "cycle can retry. Error:",
            str(exc)
        )

        return

    # Save state only after notification enqueue succeeds.
    state = {
        "active": True,
        "last_score": round(score, 2),
        "unique_id": unique_id,
        "initial_ltp": ltp,
        "expiry": expiry,
        "strike": leg.get("strike"),
        "option_type": option_type,
        "trading_symbol": trading_symbol,
    }

    save_state(state_key, state)

    print(
        "[TelegramSignalRecorder] New Telegram signal queued | "
        f"{action} | "
        f"Base Score: {score:.2f}% | "
        f"Signal ID: {unique_id} | "
        f"Symbol: {trading_symbol} | "
        f"LTP: {ltp}"
    )


# ============================================================
# BACKGROUND TELEGRAM SIGNAL RECORDER
# ============================================================

class TradeExcelRecorder:
    """
    Class name retained for compatibility with existing imports.
    This class no longer creates or writes Excel files.
    """

    def __init__(self):

        self._stop = threading.Event()
        self._thread = None

    def start(self):

        initialize_db()

        if self._thread and self._thread.is_alive():
            return

        self._stop.clear()

        self._thread = threading.Thread(
            target=self._run,
            name="TelegramSignalRecorder",
            daemon=True,
        )

        self._thread.start()

        print(
            "[TelegramSignalRecorder] Started. "
            "Excel recording is disabled."
        )

    def stop(self):

        self._stop.set()

        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=30)

        if self._thread and self._thread.is_alive():

            print(
                "[TelegramSignalRecorder] Stop requested; "
                "current cycle is still finishing."
            )

        else:

            print("[TelegramSignalRecorder] Stopped.")

    def _run(self):

        while not self._stop.is_set():

            try:

                self.record_once()
                clear_warning()

            except Exception as exc:

                log_warning(exc)

            self._stop.wait(POLL_SECONDS)

    def get_valid_expiry(self, config):

        from .option_chain import get_upcoming_expiries

        valid_expiries = get_upcoming_expiries("NIFTY")

        if not valid_expiries:

            log_warning(
                "No valid NIFTY expiry returned by Kite."
            )

            return None

        requested_expiry = config.get("expiry")

        expiry_map = {
            str(item).strip().upper(): item
            for item in valid_expiries
        }

        selected_expiry = None

        if requested_expiry:

            selected_expiry = expiry_map.get(
                str(requested_expiry).strip().upper()
            )

        if selected_expiry is None:

            selected_expiry = valid_expiries[0]

            print(
                "[TelegramSignalRecorder] Invalid/missing expiry:",
                repr(requested_expiry),
                "-> Using valid Kite expiry:",
                selected_expiry,
            )

            save_expiry_only(selected_expiry)

            config["expiry"] = selected_expiry

        return selected_expiry

    def record_once(self):

        config = read_config()

        print(
            "[TelegramSignalRecorder] Config loaded | "
            f"Expiry: {config.get('expiry')} | "
            f"Risk Budget: {config.get('risk_budget')}"
        )

        from .trade_setups import setups

        selected_expiry = self.get_valid_expiry(config)

        if not selected_expiry:

            print(
                "[TelegramSignalRecorder] Skipped: "
                "No valid expiry."
            )

            return

        result = setups(
            expiry=selected_expiry,
            risk_budget=config.get("risk_budget"),
        )

        if not isinstance(result, dict):

            print(
                "[TelegramSignalRecorder] Skipped: "
                "Trade setups returned a non-dictionary result."
            )

            return

        if result.get("status") != "fresh":

            print(
                "[TelegramSignalRecorder] Skipped: "
                f"Setup status is {result.get('status')!r}; "
                "expected 'fresh'."
            )

            return

        quote_time = result.get("quote_time")

        if not number(quote_time):

            print(
                "[TelegramSignalRecorder] Skipped: "
                f"Invalid quote_time: {quote_time!r}"
            )

            return

        actual_expiry = (
            result.get("expiry")
            or selected_expiry
        )

        cards = result.get("cards", [])

        if not isinstance(cards, list):

            print(
                "[TelegramSignalRecorder] Skipped: "
                "Result cards are not a list."
            )

            return

        print(
            "[TelegramSignalRecorder] Fresh Kite setup received | "
            f"Expiry: {actual_expiry} | "
            f"Cards: {len(cards)}"
        )

        for action in ("CALL BUY", "PUT BUY"):

            card = next(
                (
                    item
                    for item in cards
                    if isinstance(item, dict)
                    and item.get("action") == action
                ),
                None,
            )

            if card is None:

                print(
                    f"[TelegramSignalRecorder] {action} card "
                    "not found."
                )

                continue

            process_card(
                action=action,
                card=card,
                config=config,
                expiry=actual_expiry,
                quote_time=quote_time,
            )


# ============================================================
# SINGLETON
# Existing import name retained for compatibility.
# ============================================================

trade_excel_recorder = TradeExcelRecorder()


# ============================================================
# API CONFIGURATION
# ============================================================

class RecorderConfig(BaseModel):

    expiry: str | None = None

    risk_budget: float | None = Field(
        default=None,
        gt=0,
    )


@router.post("/api/signals/trade-setups/recorder-config")
def update_recorder_config(payload: RecorderConfig):

    result = save_config(
        expiry=payload.expiry,
        risk_budget=payload.risk_budget,
    )

    print(
        "[TelegramSignalRecorder] Config updated | "
        f"Expiry: {result['expiry']} | "
        f"Risk Budget: {result['risk_budget']}"
    )

    return result


@router.get("/api/signals/trade-setups/recorder-config")
def get_recorder_config():

    return read_config()

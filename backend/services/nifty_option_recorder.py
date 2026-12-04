
"""MarketMind AI - Continuous NIFTY option-chain snapshot recorder.

Stores 21 strikes (ATM +/- 10) and 42 CE/PE contracts.
Uses actual Kite quotes and shared Kite WebSocket ticks only.
Stores snapshots in USER_DATABASE_URL.
"""

import logging
import threading
import time

from datetime import date, datetime, timezone, timedelta

from fastapi import APIRouter

from ..database import get_user_db_connection
from .kite_client import kite_manager
from .kite_stream import kite_stream


logger = logging.getLogger("marketmind.nifty_option_recorder")

IST = timezone(timedelta(hours=5, minutes=30))

SYMBOL = "NIFTY"
SPOT_KEY = "NSE:NIFTY 50"

INTERVAL_SECONDS = 3
STRIKE_STEP = 50
STRIKES_EACH_SIDE = 10
EXPECTED_STRIKES = 21
EXPECTED_CONTRACTS = 42

# A tick older than this is recorded as stale, not fresh.
TICK_FRESH_SECONDS = 30


router = APIRouter(
    prefix="/api/options/recorder",
    tags=["NIFTY Option Snapshot Recorder"],
)


class NiftyOptionRecorder:

    def __init__(self):

        self._lock = threading.RLock()

        self._thread = None
        self._stop_event = threading.Event()

        self._tables_ready = False

        self._last_error = None
        self._last_snapshot_id = None
        self._last_snapshot_at = None
        self._last_contract_count = 0
        self._last_fresh_count = 0
        self._last_status = "not_started"

        self._instrument_cache = None
        self._instrument_cache_date = None

        self._selected_expiry = None
        self._subscribed_tokens = set()

    # -----------------------------------------------------
    # DATABASE CONNECTION
    # -----------------------------------------------------

    def _connection(self):

        connection = get_user_db_connection()

        if connection is None:
            raise RuntimeError(
                "USER_DATABASE_URL connection is unavailable."
            )

        return connection

    # -----------------------------------------------------
    # CREATE TABLES
    # -----------------------------------------------------

    def _create_tables(self):

        connection = self._connection()

        try:

            with connection.cursor() as cursor:

                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS mm_nifty_option_snapshots (
                        id BIGSERIAL PRIMARY KEY,
                        symbol VARCHAR(20) NOT NULL,
                        expiry DATE NOT NULL,
                        spot_price DOUBLE PRECISION NOT NULL,
                        atm_strike DOUBLE PRECISION NOT NULL,
                        strike_step INTEGER NOT NULL,
                        expected_contracts INTEGER NOT NULL,
                        saved_contracts INTEGER NOT NULL,
                        fresh_contracts INTEGER NOT NULL,
                        snapshot_status VARCHAR(20) NOT NULL,
                        spot_quote_at TIMESTAMPTZ NULL,
                        recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                """)

                cursor.execute("""
                    CREATE INDEX IF NOT EXISTS
                    idx_mm_nifty_snapshots_recorded_at
                    ON mm_nifty_option_snapshots (recorded_at DESC);
                """)

                cursor.execute("""
                    CREATE INDEX IF NOT EXISTS
                    idx_mm_nifty_snapshots_expiry
                    ON mm_nifty_option_snapshots
                    (expiry, recorded_at DESC);
                """)

                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS mm_nifty_option_snapshot_contracts (
                        id BIGSERIAL PRIMARY KEY,
                        snapshot_id BIGINT NOT NULL
                            REFERENCES mm_nifty_option_snapshots(id)
                            ON DELETE CASCADE,
                        strike DOUBLE PRECISION NOT NULL,
                        option_type VARCHAR(2) NOT NULL,
                        trading_symbol VARCHAR(80) NOT NULL,
                        instrument_token BIGINT NOT NULL,
                        ltp DOUBLE PRECISION NULL,
                        oi BIGINT NULL,
                        volume BIGINT NULL,
                        average_price DOUBLE PRECISION NULL,
                        last_quantity BIGINT NULL,
                        exchange_timestamp TIMESTAMPTZ NULL,
                        quote_status VARCHAR(20) NOT NULL,
                        recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (snapshot_id, instrument_token)
                    );
                """)

                cursor.execute("""
                    CREATE INDEX IF NOT EXISTS
                    idx_mm_nifty_contract_snapshot
                    ON mm_nifty_option_snapshot_contracts (snapshot_id);
                """)

                cursor.execute("""
                    CREATE INDEX IF NOT EXISTS
                    idx_mm_nifty_contract_symbol_time
                    ON mm_nifty_option_snapshot_contracts
                    (trading_symbol, recorded_at DESC);
                """)

            connection.commit()

            self._tables_ready = True

            logger.info(
                "NIFTY option snapshot database tables are ready."
            )

        except Exception:

            connection.rollback()
            raise

        finally:

            connection.close()

    # -----------------------------------------------------
    # GET AUTHENTICATED KITE CLIENT
    # -----------------------------------------------------

    def _get_kite(self):

        with kite_manager._lock:

            if (
                not kite_manager.is_connected
                or kite_manager.kite is None
            ):
                return None

            return kite_manager.kite

    # -----------------------------------------------------
    # DATE HELPER
    # -----------------------------------------------------

    @staticmethod
    def _as_date(value):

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

    # -----------------------------------------------------
    # LOAD ACTUAL KITE INSTRUMENTS
    # -----------------------------------------------------

    def _load_instruments(self, kite):

        today = datetime.now(IST).date()

        if (
            self._instrument_cache is not None
            and self._instrument_cache_date == today
        ):
            return self._instrument_cache

        instruments = kite.instruments("NFO")

        nifty_options = [
            item
            for item in instruments
            if item.get("name") == SYMBOL
            and item.get("segment") == "NFO-OPT"
            and item.get("instrument_type") in ("CE", "PE")
        ]

        if not nifty_options:

            raise RuntimeError(
                "Kite returned no actual NIFTY option contracts."
            )

        self._instrument_cache = nifty_options
        self._instrument_cache_date = today

        return nifty_options

    # -----------------------------------------------------
    # SELECT NEAREST EXPIRY AND 21 STRIKES
    # -----------------------------------------------------

    def _select_contracts(self, kite, spot_price):

        instruments = self._load_instruments(kite)

        today = datetime.now(IST).date()

        expiries = sorted({
            self._as_date(item.get("expiry"))
            for item in instruments
            if self._as_date(item.get("expiry")) is not None
            and self._as_date(item.get("expiry")) >= today
        })

        if not expiries:

            raise RuntimeError(
                "No current or upcoming NIFTY option expiry found in Kite instruments."
            )

        expiry = expiries[0]

        atm = (
            round(float(spot_price) / STRIKE_STEP)
            * STRIKE_STEP
        )

        required_strikes = [
            atm + (offset * STRIKE_STEP)
            for offset in range(
                -STRIKES_EACH_SIDE,
                STRIKES_EACH_SIDE + 1
            )
        ]

        selected = []

        for strike in required_strikes:

            for option_type in ("CE", "PE"):

                matches = [
                    item
                    for item in instruments
                    if self._as_date(item.get("expiry")) == expiry
                    and float(item.get("strike") or 0) == float(strike)
                    and item.get("instrument_type") == option_type
                    and item.get("tradingsymbol")
                    and item.get("instrument_token")
                ]

                if len(matches) != 1:

                    raise RuntimeError(
                        f"Expected exactly one NIFTY {strike} {option_type} "
                        f"contract for expiry {expiry}; found {len(matches)}."
                    )

                selected.append(matches[0])

        if len(selected) != EXPECTED_CONTRACTS:

            raise RuntimeError(
                f"Expected {EXPECTED_CONTRACTS} contracts, "
                f"but selected {len(selected)}."
            )

        self._selected_expiry = expiry

        # Subscribe only to tokens owned by this recorder.
        # Existing shared WebSocket subscriptions are preserved.
        for contract in selected:

            token = int(contract["instrument_token"])

            if token not in self._subscribed_tokens:

                kite_stream.subscribe(token)
                self._subscribed_tokens.add(token)

        return expiry, atm, selected

    # -----------------------------------------------------
    # ACTUAL NIFTY SPOT QUOTE
    # -----------------------------------------------------

    def _get_spot(self, kite):

        response = kite.quote([SPOT_KEY])

        quote = response.get(SPOT_KEY)

        if not quote:

            raise RuntimeError(
                "Actual NIFTY spot quote is unavailable from Kite."
            )

        spot = quote.get("last_price")

        if spot is None or float(spot) <= 0:

            raise RuntimeError(
                "Kite returned an invalid NIFTY spot price."
            )

        quote_at = (
            quote.get("timestamp")
            or quote.get("last_trade_time")
        )

        if isinstance(quote_at, str):

            try:

                quote_at = datetime.fromisoformat(
                    quote_at.replace("Z", "+00:00")
                )

            except ValueError:

                quote_at = None

        if (
            isinstance(quote_at, datetime)
            and quote_at.tzinfo is None
        ):

            quote_at = quote_at.replace(tzinfo=IST)

        return float(spot), quote_at

    # -----------------------------------------------------
    # PARSE WEBSOCKET TIMESTAMP
    # -----------------------------------------------------

    @staticmethod
    def _parse_tick_timestamp(value):

        if isinstance(value, datetime):

            result = value

        elif isinstance(value, str):

            try:

                result = datetime.fromisoformat(
                    value.replace("Z", "+00:00")
                )

            except ValueError:

                return None

        else:

            return None

        if result.tzinfo is None:

            result = result.replace(tzinfo=IST)

        return result

    # -----------------------------------------------------
    # READ ONE ACTUAL CONTRACT TICK
    # -----------------------------------------------------

    def _contract_tick_row(self, contract, recorded_at):

        token = int(contract["instrument_token"])

        tick = kite_stream.get_tick(token)

        ltp = tick.get("last_price")

        exchange_at = self._parse_tick_timestamp(
            tick.get("exchange_timestamp")
        )

        status = "missing"

        if ltp is not None and exchange_at is not None:

            age = (
                recorded_at - exchange_at.astimezone(IST)
            ).total_seconds()

            if 0 <= age <= TICK_FRESH_SECONDS:

                status = "fresh"

            else:

                status = "stale"

        elif ltp is not None:

            status = "stale"

        return {
            "strike": float(contract["strike"]),
            "option_type": contract["instrument_type"],
            "trading_symbol": contract["tradingsymbol"],
            "instrument_token": token,
            "ltp": float(ltp) if ltp is not None else None,
            "oi": tick.get("oi"),
            "volume": tick.get("volume"),
            "average_price": tick.get("average_price"),
            "last_quantity": tick.get("last_quantity"),
            "exchange_timestamp": exchange_at,
            "quote_status": status,
        }

    # -----------------------------------------------------
    # SAVE SNAPSHOT AND CONTRACT ROWS
    # -----------------------------------------------------

    def _save_snapshot(
        self,
        expiry,
        spot,
        atm,
        spot_quote_at,
        contract_rows,
        recorded_at,
    ):

        expected = EXPECTED_CONTRACTS
        saved = len(contract_rows)

        fresh = sum(
            1
            for row in contract_rows
            if row["quote_status"] == "fresh"
        )

        snapshot_status = (
            "complete"
            if saved == expected and fresh == expected
            else "partial"
        )

        connection = self._connection()

        try:

            with connection.cursor() as cursor:

                cursor.execute(
                    """
                    INSERT INTO mm_nifty_option_snapshots (
                        symbol,
                        expiry,
                        spot_price,
                        atm_strike,
                        strike_step,
                        expected_contracts,
                        saved_contracts,
                        fresh_contracts,
                        snapshot_status,
                        spot_quote_at,
                        recorded_at
                    )
                    VALUES (
                        %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s
                    )
                    RETURNING id;
                    """,
                    (
                        SYMBOL,
                        expiry,
                        spot,
                        atm,
                        STRIKE_STEP,
                        expected,
                        saved,
                        fresh,
                        snapshot_status,
                        spot_quote_at,
                        recorded_at,
                    ),
                )

                snapshot_id = cursor.fetchone()[0]

                for row in contract_rows:

                    cursor.execute(
                        """
                        INSERT INTO mm_nifty_option_snapshot_contracts (
                            snapshot_id,
                            strike,
                            option_type,
                            trading_symbol,
                            instrument_token,
                            ltp,
                            oi,
                            volume,
                            average_price,
                            last_quantity,
                            exchange_timestamp,
                            quote_status,
                            recorded_at
                        )
                        VALUES (
                            %s, %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s, %s
                        );
                        """,
                        (
                            snapshot_id,
                            row["strike"],
                            row["option_type"],
                            row["trading_symbol"],
                            row["instrument_token"],
                            row["ltp"],
                            row["oi"],
                            row["volume"],
                            row["average_price"],
                            row["last_quantity"],
                            row["exchange_timestamp"],
                            row["quote_status"],
                            recorded_at,
                        ),
                    )

            connection.commit()

            with self._lock:

                self._last_snapshot_id = snapshot_id
                self._last_snapshot_at = recorded_at.isoformat()
                self._last_contract_count = saved
                self._last_fresh_count = fresh
                self._last_status = snapshot_status
                self._last_error = None

            logger.info(
                "NIFTY snapshot saved: id=%s contracts=%s fresh=%s status=%s",
                snapshot_id,
                saved,
                fresh,
                snapshot_status,
            )

        except Exception:

            connection.rollback()
            raise

        finally:

            connection.close()

    # -----------------------------------------------------
    # ONE RECORDING CYCLE
    # -----------------------------------------------------

    def _record_once(self):

        kite = self._get_kite()

        if kite is None:

            raise RuntimeError(
                "Kite session is not connected. Waiting for login or session restore."
            )

        spot, spot_quote_at = self._get_spot(kite)

        expiry, atm, contracts = self._select_contracts(
            kite,
            spot,
        )

        recorded_at = datetime.now(IST)

        contract_rows = [
            self._contract_tick_row(
                contract,
                recorded_at
            )
            for contract in contracts
        ]

        if len(contract_rows) != EXPECTED_CONTRACTS:

            raise RuntimeError(
                f"Snapshot has {len(contract_rows)} contracts; "
                f"expected {EXPECTED_CONTRACTS}."
            )

        self._save_snapshot(
            expiry=expiry,
            spot=spot,
            atm=atm,
            spot_quote_at=spot_quote_at,
            contract_rows=contract_rows,
            recorded_at=recorded_at,
        )

    # -----------------------------------------------------
    # BACKGROUND LOOP
    # -----------------------------------------------------

    def _run(self):

        logger.info(
            "NIFTY option snapshot recorder background thread started."
        )

        while not self._stop_event.is_set():

            cycle_started = time.monotonic()

            try:

                if not self._tables_ready:
                    self._create_tables()

                self._record_once()

            except Exception as exc:

                message = str(exc)

                with self._lock:

                    self._last_error = message
                    self._last_status = "waiting"

                logger.warning(
                    "NIFTY option snapshot cycle failed: %s",
                    message,
                )

            elapsed = time.monotonic() - cycle_started

            wait_seconds = max(
                0,
                INTERVAL_SECONDS - elapsed
            )

            self._stop_event.wait(wait_seconds)

        logger.info(
            "NIFTY option snapshot recorder background thread stopped."
        )

    # -----------------------------------------------------
    # START
    # -----------------------------------------------------

    def start(self):

        with self._lock:

            if self._thread and self._thread.is_alive():
                return True

            self._stop_event.clear()

            self._thread = threading.Thread(
                target=self._run,
                name="nifty-option-snapshot-recorder",
                daemon=True,
            )

            self._thread.start()

        logger.info(
            "NIFTY option snapshot recorder started. Interval=%s seconds",
            INTERVAL_SECONDS,
        )

        return True

    # -----------------------------------------------------
    # STOP
    # -----------------------------------------------------

    def stop(self):

        self._stop_event.set()

        thread = self._thread

        if thread and thread.is_alive():

            thread.join(timeout=15)

        return True

    # -----------------------------------------------------
    # STATUS
    # -----------------------------------------------------

    def get_status(self):

        with self._lock:

            thread_running = bool(
                self._thread and self._thread.is_alive()
            )

            return {
                "running": thread_running,
                "interval_seconds": INTERVAL_SECONDS,
                "symbol": SYMBOL,
                "strikes_each_side": STRIKES_EACH_SIDE,
                "expected_strikes": EXPECTED_STRIKES,
                "expected_contracts": EXPECTED_CONTRACTS,
                "database": "USER_DATABASE_URL",
                "kite_connected": bool(
                    kite_manager.is_connected
                ),
                "websocket": kite_stream.get_status(),
                "last_snapshot_id": self._last_snapshot_id,
                "last_snapshot_at": self._last_snapshot_at,
                "last_contract_count": self._last_contract_count,
                "last_fresh_count": self._last_fresh_count,
                "last_status": self._last_status,
                "last_error": self._last_error,
                "selected_expiry": (
                    self._selected_expiry.isoformat()
                    if self._selected_expiry
                    else None
                ),
            }


# ---------------------------------------------------------
# SINGLETON
# ---------------------------------------------------------

nifty_option_recorder = NiftyOptionRecorder()


# ---------------------------------------------------------
# STATUS API
# ---------------------------------------------------------

@router.get("/status")
def nifty_option_recorder_status():

    return nifty_option_recorder.get_status()

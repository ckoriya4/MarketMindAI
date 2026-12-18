
"""Kite OI snapshots with a fixed strike universe and persistent observed history."""

import logging
import sqlite3
import threading

from datetime import date, datetime, timezone, timedelta
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from kiteconnect.exceptions import TokenException

from .market_session import session_bounds
from .kite_client import kite_manager


logger = logging.getLogger("marketmind.oi_signal")


# ---------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------

BASE = Path(__file__).resolve().parents[1]

IST = timezone(timedelta(hours=5, minutes=30))

DB = BASE / "data" / "oi-signals.sqlite3"

router = APIRouter()

lock = threading.RLock()

_instruments = []
_instrument_day = None

_instrument_lock = threading.RLock()

_cache = {}


INDEX = {
    "NIFTY": ("NSE:NIFTY 50", 50),
    "BANKNIFTY": ("NSE:NIFTY BANK", 100),
}


# ---------------------------------------------------------
# SHARED KITE CLIENT
# ---------------------------------------------------------

def kite_client():
    """
    Return the same authenticated Kite client used by
    KiteClientManager.

    Never create another Kite client or use an old
    access token from an environment variable.
    """

    with kite_manager._lock:

        if (
            not kite_manager.is_connected
            or kite_manager.kite is None
        ):

            raise HTTPException(
                status_code=503,
                detail=(
                    "Kite login required. "
                    "Authenticate using Login with Kite."
                ),
            )

        return kite_manager.kite


# ---------------------------------------------------------
# SQLITE STORAGE
# ---------------------------------------------------------

def connection():
    """
    Keep the existing SQLite storage interface.

    This database is separate from the Google Sheets
    authentication and Paper Trading storage.
    """

    DB.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    db = sqlite3.connect(
        DB,
        timeout=15,
    )

    db.execute(
        """
        CREATE TABLE IF NOT EXISTS scopes (
            id TEXT PRIMARY KEY,
            config TEXT NOT NULL
        )
        """
    )

    db.execute(
        """
        CREATE TABLE IF NOT EXISTS samples (
            scope TEXT,
            time INTEGER,
            put_oi INTEGER,
            call_oi INTEGER,
            PRIMARY KEY(scope, time)
        )
        """
    )

    return db


# ---------------------------------------------------------
# KITE TIMESTAMP
# ---------------------------------------------------------

def provider_time(value):
    """
    Convert the actual Kite quote timestamp to Unix time.
    """

    if isinstance(value, str):

        try:
            value = datetime.fromisoformat(
                value.replace("Z", "+00:00")
            )

        except ValueError:

            raise HTTPException(
                status_code=503,
                detail="Kite supplied an invalid quote timestamp.",
            ) from None

    if not isinstance(value, datetime):

        raise HTTPException(
            status_code=503,
            detail=(
                "Kite did not supply an option quote timestamp."
            ),
        )

    if value.tzinfo is None:

        value = value.replace(tzinfo=IST)

    return int(value.timestamp())


# ---------------------------------------------------------
# INSTRUMENT CACHE
# ---------------------------------------------------------

def instruments(kite, today):
    """
    Load the NFO instrument master once per trading day.

    Thread-safe cache prevents simultaneous requests from
    repeatedly downloading the complete instrument master.

    Only instrument metadata is cached.
    Live spot, option prices and OI are never cached here.
    """

    global _instruments
    global _instrument_day

    with _instrument_lock:

        if (
            _instrument_day == today
            and _instruments
        ):

            return _instruments

        try:

            loaded = kite.instruments("NFO")

            if not isinstance(loaded, list):

                raise ValueError(
                    "Invalid Kite instrument response."
                )

            _instruments = loaded
            _instrument_day = today

            logger.info(
                "Loaded %s NFO instruments from Kite for %s.",
                len(loaded),
                today,
            )

            return _instruments

        except Exception:

            logger.exception(
                "Unable to load NFO instruments from Kite."
            )

            # Do not discard a previously loaded instrument
            # master if Kite temporarily fails.
            if _instruments:

                logger.warning(
                    "Using previously cached NFO instrument master."
                )

                return _instruments

            raise


# ---------------------------------------------------------
# EXPIRY CONVERSION
# ---------------------------------------------------------

def expiry_date(value):

    if isinstance(value, datetime):

        return value.date()

    if isinstance(value, date):

        return value

    if isinstance(value, str):

        try:

            return date.fromisoformat(
                value[:10]
            )

        except ValueError:

            raise ValueError(
                f"Invalid Kite expiry date: {value}"
            ) from None

    raise ValueError(
        "Invalid Kite expiry date."
    )


# ---------------------------------------------------------
# OI SIGNAL API
# ---------------------------------------------------------

@router.get("/api/signals/oi")
def oi_signals(

    symbol: str = Query(
        "NIFTY",
        pattern="^(NIFTY|BANKNIFTY)$",
    ),

    expiry: str | None = Query(None),

    num_strikes: int = Query(
        7,
        ge=3,
        le=50,
    ),

    side_strikes: int = Query(
        4,
        ge=3,
        le=4,
    ),

    itm_strikes: int = Query(
        0,
        ge=0,
        le=1,
    ),

):
    """
    Return recorded OI history from the existing recorder.

    The recorder currently uses its fixed strike universe.
    num_strikes remains accepted for API compatibility.
    """

    from .session_recorder import recorder

    try:

        return recorder.read(
            symbol,
            expiry,
            side_strikes,
            itm_strikes,
        )

    except HTTPException:

        raise

    except TokenException:

        raise HTTPException(
            status_code=401,
            detail="Kite session expired.",
        ) from None

    except Exception:

        logger.exception(
            "OI signal read failed for %s.",
            symbol,
        )

        raise HTTPException(
            status_code=503,
            detail="Unable to read OI signal history.",
        ) from None


# ---------------------------------------------------------
# LIVE OPTION EXPIRIES
# ---------------------------------------------------------

def live_expiries():
    """
    Return the first four actual upcoming NIFTY expiries
    from Zerodha Kite instruments.
    """

    with lock:

        try:

            today = datetime.now(IST).date()

            kite = kite_client()

            values = sorted({

                expiry_date(
                    instrument["expiry"]
                )

                for instrument in instruments(
                    kite,
                    today,
                )

                if (
                    instrument.get("name") == "NIFTY"

                    and instrument.get(
                        "instrument_type"
                    ) in ("CE", "PE")

                    and expiry_date(
                        instrument["expiry"]
                    ) >= today
                )

            })

            if not values:

                raise HTTPException(
                    status_code=503,
                    detail=(
                        "No current NIFTY option expiries "
                        "found in Kite."
                    ),
                )

            return [
                expiry.strftime(
                    "%d-%b-%Y"
                ).upper()

                for expiry in values[:4]
            ]

        except HTTPException:

            raise

        except TokenException:

            raise HTTPException(
                status_code=401,
                detail="Kite session expired.",
            ) from None

        except Exception:

            logger.exception(
                "Unable to load live NIFTY expiries."
            )

            raise HTTPException(
                status_code=503,
                detail=(
                    "Cannot load option expiries from Kite."
                ),
            ) from None


# ---------------------------------------------------------
# COLLECTOR STATUS
# ---------------------------------------------------------

@router.get("/api/signals/collector/status")
def collector_status():

    from .session_recorder import recorder

    try:

        return recorder.status()

    except Exception:

        logger.exception(
            "OI collector status request failed."
        )

        raise HTTPException(
            status_code=503,
            detail="Unable to read OI collector status.",
        ) from None


# ---------------------------------------------------------
# END
# ---------------------------------------------------------

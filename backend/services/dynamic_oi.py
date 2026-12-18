
"""Directional near-ATM OI baskets, with separate delta baselines for each ATM segment."""

import json
import logging
import math
import sqlite3
import time

from pathlib import Path
from datetime import date, datetime, timezone

from fastapi import HTTPException
from kiteconnect.exceptions import TokenException

from . import oi_signal as shared
from .market_session import session_bounds


logger = logging.getLogger(__name__)

_cache = {}


def strike_selection(spot, listed, side_count=4, itm_count=0):
    """Select the configured near-ATM CE and PE basket."""

    if side_count not in (3, 4) or itm_count not in (0, 1):
        raise HTTPException(
            422,
            "Choose 3 or 4 strikes per side, and 0 or 1 extra ITM strike.",
        )

    if (
        not isinstance(spot, (int, float))
        or isinstance(spot, bool)
        or not math.isfinite(spot)
        or spot <= 0
    ):
        raise HTTPException(
            503,
            "A valid underlying spot quote is required.",
        )

    available = sorted({
        int(strike)
        for strike in listed
        if isinstance(strike, (int, float))
        and not isinstance(strike, bool)
        and math.isfinite(strike)
        and strike > 0
    })

    if len(available) < 3:
        raise HTTPException(
            503,
            "Not enough listed strikes to determine the strike interval.",
        )

    near = sorted(
        sorted(
            available,
            key=lambda strike: abs(strike - spot),
        )[:12]
    )

    gaps = [
        second - first
        for first, second in zip(near, near[1:])
        if second > first
    ]

    if not gaps:
        raise HTTPException(
            503,
            "Unable to determine the listed option strike interval.",
        )

    step = min(gaps)

    # Nearest actually listed strike.
    # Midpoint ties choose the higher strike.
    anchor = min(
        available,
        key=lambda strike: (
            abs(strike - spot),
            -strike,
        ),
    )

    # Existing MarketMindAI direct-sum configuration.
    # Keep this at 3 strikes on each side and no extra ITM strike.
    side_count = 3
    itm_count = 0

    puts = [
        anchor - index * step
        for index in range(3)
    ]

    calls = [
        anchor + index * step
        for index in range(3)
    ]

    if itm_count:
        puts = [anchor + step] + puts
        calls = [anchor - step] + calls

    if not set(puts + calls).issubset(set(available)):
        raise HTTPException(
            503,
            "The requested near-ATM strikes are not all listed for this expiry.",
        )

    return {
        "anchor": anchor,
        "step": step,
        "put_strikes": puts,
        "call_strikes": calls,
        "weights": [1, 1, 1],
        "aggregation": "plain-sum",
    }


def plain_total(selection, side, values):
    """Calculate the plain OI sum for the selected option side."""

    if side == "PE":
        strikes = selection["put_strikes"]
    elif side == "CE":
        strikes = selection["call_strikes"]
    else:
        raise ValueError("Invalid option side.")

    return sum(
        values[(strike, side)]
        for strike in strikes
    )


def prepare_db():
    """Open SQLite with safer settings for concurrent recorder access."""

    path = (
        Path(__file__).resolve().parents[1]
        / "data"
        / "direct-sum-oi-graph.sqlite3"
    )

    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    db = sqlite3.connect(
        path,
        timeout=30,
    )

    db.execute("PRAGMA busy_timeout = 30000")
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("PRAGMA synchronous = NORMAL")

    db.execute(
        """
        CREATE TABLE IF NOT EXISTS dynamic_oi_samples (
            scope TEXT,
            time INTEGER,
            segment INTEGER,
            atm INTEGER,
            step INTEGER,
            put_oi INTEGER,
            call_oi INTEGER,
            put_change INTEGER,
            call_change INTEGER,
            selection TEXT,
            PRIMARY KEY(scope, time)
        )
        """
    )

    db.execute(
        """
        CREATE TABLE IF NOT EXISTS dynamic_oi_origins (
            scope TEXT,
            time INTEGER,
            source TEXT,
            spot REAL,
            PRIMARY KEY(scope, time)
        )
        """
    )

    return db


def record_sample(
    db,
    scope,
    observed,
    selection,
    put_oi,
    call_oi,
):
    """
    Save a live OI observation.

    OI change is measured from the first accepted observation
    of the same ATM basket segment.
    """

    encoded = json.dumps(
        selection,
        sort_keys=True,
    )

    last = db.execute(
        """
        SELECT time, segment, selection
        FROM dynamic_oi_samples
        WHERE scope = ?
        ORDER BY time DESC
        LIMIT 1
        """,
        (scope,),
    ).fetchone()

    if last and observed <= last[0]:

        if encoded != last[2]:
            raise HTTPException(
                503,
                "ATM changed; waiting for the next complete provider "
                "timestamp before starting the new basket.",
            )

        # Do not duplicate an already accepted provider timestamp.
        return False

    changed = (
        last is None
        or encoded != last[2]
    )

    if last is None:
        segment = 1
    elif changed:
        segment = last[1] + 1
    else:
        segment = last[1]

    if changed:

        put_base = put_oi
        call_base = call_oi

    else:

        baseline = db.execute(
            """
            SELECT put_oi, call_oi
            FROM dynamic_oi_samples
            WHERE scope = ?
              AND segment = ?
            ORDER BY time
            LIMIT 1
            """,
            (
                scope,
                segment,
            ),
        ).fetchone()

        if baseline is None:
            raise HTTPException(
                503,
                "OI segment baseline is unavailable.",
            )

        put_base, call_base = baseline

    db.execute(
        """
        INSERT INTO dynamic_oi_samples
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            scope,
            observed,
            segment,
            selection["anchor"],
            selection["step"],
            put_oi,
            call_oi,
            put_oi - put_base,
            call_oi - call_base,
            encoded,
        ),
    )

    db.commit()

    return True


def parse_selected_expiry(expiry, available):
    if not expiry:
        if not available:
            raise HTTPException(
                503,
                "No current option expiries are available.",
            )

        return available[0]

    try:
        return date.fromisoformat(expiry)

    except (ValueError, TypeError):
        pass

    try:
        return datetime.strptime(
            expiry,
            "%d-%b-%Y",
        ).date()

    except (ValueError, TypeError):
        raise HTTPException(
            422,
            "Invalid expiry date.",
        ) from None


def get_live_option_basket(
    kite,
    contracts,
    today,
):
    """Fetch and validate all selected option OI quotes."""

    keys = [
        f"NFO:{contract['tradingsymbol']}"
        for contract in contracts
    ]

    raw = kite.quote(keys)

    totals = {
        "PE": 0,
        "CE": 0,
    }

    timestamps = []

    for contract, key in zip(contracts, keys):

        quote = raw.get(key)

        if not quote:
            raise HTTPException(
                503,
                "A selected option quote is missing from Kite.",
            )

        oi = quote.get("oi")

        if (
            not isinstance(oi, (int, float))
            or isinstance(oi, bool)
            or not math.isfinite(oi)
            or oi < 0
        ):
            raise HTTPException(
                503,
                "A selected option OI quote is missing or invalid.",
            )

        timestamp = shared.provider_time(
            quote.get("timestamp")
        )

        if not timestamp:
            raise HTTPException(
                503,
                "A selected option quote timestamp is unavailable.",
            )

        quote_day = datetime.fromtimestamp(
            timestamp,
            shared.IST,
        ).date()

        if quote_day != today:
            raise HTTPException(
                503,
                "Waiting for current-day option quotes.",
            )

        totals[contract["instrument_type"]] += int(oi)
        timestamps.append(timestamp)

    now = time.time()

    if not timestamps:
        raise HTTPException(
            503,
            "No selected option quote timestamps are available.",
        )

    if max(timestamps) > now + 5:
        raise HTTPException(
            503,
            "Provider timestamps are ahead of backend time.",
        )

    if (
        max(timestamps) - min(timestamps) > 30
        or now - min(timestamps) > 30
    ):
        raise HTTPException(
            503,
            "Selected option quotes are stale/out of sync; "
            "waiting for a complete fresh basket.",
        )

    return totals, timestamps, now


def dynamic_oi_signals(
    symbol="NIFTY",
    expiry=None,
    side_count=4,
    itm_count=0,
    record_only=False,
):
    """
    Record and return actual Kite near-ATM direct-sum OI.

    Existing configuration:
        3 PE strikes
        3 CE strikes
        No additional ITM strike
        Plain OI summation
    """

    side_count = 3
    itm_count = 0

    with shared.lock:

        today = datetime.now(shared.IST).date()

        key = (
            symbol,
            expiry or "",
            side_count,
            itm_count,
            today.isoformat(),
        )

        cached = _cache.get(key)

        if (
            not record_only
            and cached
            and time.monotonic() - cached[0] < 3
        ):
            return cached[1]

        db = None

        try:

            if symbol not in shared.INDEX:
                raise HTTPException(
                    422,
                    "Unsupported index symbol.",
                )

            kite = shared.kite_client()

            # Actual Kite NFO instruments only.
            options = [
                instrument
                for instrument in shared.instruments(kite, today)
                if instrument.get("name") == symbol
                and instrument.get("instrument_type") in ("CE", "PE")
                and shared.expiry_date(instrument["expiry"]) >= today
            ]

            expiries = sorted({
                shared.expiry_date(instrument["expiry"])
                for instrument in options
            })

            if not expiries:
                raise HTTPException(
                    503,
                    "No current option expiries are available.",
                )

            selected = parse_selected_expiry(
                expiry,
                expiries,
            )

            if selected not in expiries:
                raise HTTPException(
                    422,
                    "Select an expiry currently listed in Kite.",
                )

            underlying = shared.INDEX[symbol][0]

            underlying_quote = kite.quote(
                [underlying]
            ).get(
                underlying,
                {},
            )

            spot = underlying_quote.get("last_price")

            if (
                not isinstance(spot, (int, float))
                or isinstance(spot, bool)
                or not math.isfinite(spot)
                or spot <= 0
            ):
                raise HTTPException(
                    503,
                    "Underlying spot quote is unavailable.",
                )

            expiry_options = [
                instrument
                for instrument in options
                if shared.expiry_date(instrument["expiry"]) == selected
            ]

            selection = strike_selection(
                spot,
                [
                    instrument["strike"]
                    for instrument in expiry_options
                ],
                side_count,
                itm_count,
            )

            wanted = (
                {
                    (strike, "PE")
                    for strike in selection["put_strikes"]
                }
                |
                {
                    (strike, "CE")
                    for strike in selection["call_strikes"]
                }
            )

            contracts = [
                instrument
                for instrument in expiry_options
                if (
                    int(instrument["strike"]),
                    instrument["instrument_type"],
                ) in wanted
            ]

            actual = {
                (
                    int(instrument["strike"]),
                    instrument["instrument_type"],
                )
                for instrument in contracts
            }

            if (
                len(contracts) != len(wanted)
                or actual != wanted
            ):
                raise HTTPException(
                    503,
                    "A selected PE/CE contract is missing. "
                    "No partial OI sum was used.",
                )

            totals, timestamps, now = get_live_option_basket(
                kite,
                contracts,
                today,
            )

            bounds = session_bounds(
                today,
                derivatives=True,
            )

            observed = min(timestamps)

            if not bounds["open"] <= observed <= bounds["close"]:
                raise HTTPException(
                    503,
                    "Waiting for regular-session option quotes.",
                )

            scope = (
                f"directsum-v3:{today}:{symbol}:{selected}:"
                f"{side_count}:{itm_count}"
            )

            db = prepare_db()

            inserted = record_sample(
                db,
                scope,
                observed,
                selection,
                totals["PE"],
                totals["CE"],
            )

            # Preserve existing origin if this timestamp already exists.
            db.execute(
                """
                INSERT OR IGNORE INTO dynamic_oi_origins
                VALUES (?, ?, ?, ?)
                """,
                (
                    scope,
                    observed,
                    "live",
                    spot,
                ),
            )

            db.commit()

            if record_only:
                return {
                    "scope": scope,
                    "expiry": selected.isoformat(),
                    "quote_time": observed,
                    "inserted": inserted,
                }

            rows = db.execute(
                """
                SELECT
                    time,
                    segment,
                    atm,
                    step,
                    put_oi,
                    call_oi,
                    put_change,
                    call_change,
                    selection
                FROM dynamic_oi_samples
                WHERE scope = ?
                ORDER BY time
                """,
                (scope,),
            ).fetchall()

            if not rows:
                raise HTTPException(
                    503,
                    "No OI observations are available yet.",
                )

            points = [
                {
                    "time": row[0],
                    "segment": row[1],
                    "atm": row[2],
                    "step": row[3],
                    "put_oi": row[4],
                    "call_oi": row[5],
                    "put_change": row[6],
                    "call_change": row[7],
                }
                for row in rows
            ]

            latest = points[-1]

            current = [
                point
                for point in points
                if point["segment"] == latest["segment"]
            ]

            result = {
                "source": "kite",
                "status": "fresh",
                "selection_mode": "dynamic-direct-sum",
                "scope": scope,
                "symbol": symbol,
                "expiry": selected.isoformat(),
                "spot": spot,
                **selection,
                "strikes": sorted(
                    set(
                        selection["put_strikes"]
                        + selection["call_strikes"]
                    )
                ),
                "contract_count": len(contracts),
                "side_strikes": side_count,
                "itm_strikes": itm_count,
                "points": points,
                "latest": latest,
                "baseline_time": current[0]["time"],
                "segment": latest["segment"],
                "segment_points": len(current),
                "observations": len(points),
                "session": bounds,
                "quote_time": latest["time"],
                "age_seconds": max(
                    0,
                    int(now - latest["time"]),
                ),
                "change_definition": (
                    "OI minus first accepted OI in the same "
                    "ATM basket segment"
                ),
                "fetched_at": datetime.now(
                    timezone.utc
                ).isoformat(),
            }

            _cache[key] = (
                time.monotonic(),
                result,
            )

            return result

        except TokenException:

            logger.exception(
                "Kite token error during dynamic OI collection."
            )

            raise HTTPException(
                401,
                "Kite access token expired. Update backend/.env and restart.",
            ) from None

        except HTTPException:
            raise

        except Exception:

            logger.exception(
                "Unexpected dynamic OI error: symbol=%s expiry=%s",
                symbol,
                expiry,
            )

            raise HTTPException(
                503,
                "Dynamic OI unavailable. Check Kite permissions/connectivity "
                "and backend/data access.",
            ) from None

        finally:

            if db is not None:
                db.close()

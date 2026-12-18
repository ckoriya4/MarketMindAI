
"""Backend-owned OI recording and historical minute-OI reconstruction."""

import json
import logging
import math
import os
import threading
import time

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone

from fastapi import HTTPException

from . import oi_signal as shared
from .dynamic_oi import (
    prepare_db,
    dynamic_oi_signals,
    strike_selection,
    plain_total,
)
from .market_session import session_bounds


logger = logging.getLogger(__name__)


def scope_for(day, profile, expiry):
    return (
        f"directsum-v3:{day}:{profile['symbol']}:{expiry}:"
        f"{profile['side']}:{profile['itm']}"
    )


def parse_expiry(value):
    if not value:
        return None

    if isinstance(value, datetime):
        return value.date().isoformat()

    if isinstance(value, date):
        return value.isoformat()

    value = str(value).strip()

    formats = (
        "%Y-%m-%d",
        "%d-%b-%Y",
        "%d-%B-%Y",
        "%d-%m-%Y",
        "%d/%m/%Y",
    )

    for fmt in formats:
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            continue

    raise HTTPException(422, "Invalid expiry.")


def minute_map(records, day, now, require_oi=False):
    result = {}

    for record in records:
        try:
            dt = record["date"]

            if isinstance(dt, str):
                dt = datetime.fromisoformat(
                    dt.replace("Z", "+00:00")
                )

            if not isinstance(dt, datetime):
                continue

            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=shared.IST)

            ts = int(dt.timestamp())

            if dt.astimezone(shared.IST).date() != day:
                continue

            # Only completed one-minute candles are accepted.
            if ts + 60 > now:
                continue

            value = (
                record.get("oi")
                if require_oi
                else record.get("close")
            )

            if not isinstance(value, (int, float)):
                continue

            if not math.isfinite(value):
                continue

            if require_oi and value < 0:
                continue

            result[ts] = value

        except (
            KeyError,
            TypeError,
            ValueError,
            OverflowError,
        ):
            continue

    return result


def rebuild_history(db, scope, historical):
    """
    Merge historical observations with existing live observations.

    Existing live observations always win exact timestamp collisions.
    Existing records are retained in the merged result.
    """

    db.execute("BEGIN IMMEDIATE")

    try:
        merged = {
            point["time"]: point
            for point in historical
        }

        existing = db.execute(
            """
            SELECT time, put_oi, call_oi, selection
            FROM dynamic_oi_samples
            WHERE scope = ?
            ORDER BY time
            """,
            (scope,),
        ).fetchall()

        for timestamp, put_oi, call_oi, selection_text in existing:
            origin = db.execute(
                """
                SELECT source, spot
                FROM dynamic_oi_origins
                WHERE scope = ? AND time = ?
                """,
                (scope, timestamp),
            ).fetchone()

            if (
                timestamp not in merged
                or not origin
                or origin[0] == "live"
            ):
                merged[timestamp] = {
                    "time": timestamp,
                    "put_oi": put_oi,
                    "call_oi": call_oi,
                    "selection": json.loads(selection_text),
                    "source": origin[0] if origin else "live",
                    "spot": origin[1] if origin else None,
                }

        rows = []
        origins = []

        segment = 0
        previous_selection = None
        previous_put = 0
        previous_call = 0

        for timestamp, point in sorted(merged.items()):
            selection = point["selection"]
            encoded = json.dumps(selection, sort_keys=True)

            if encoded != previous_selection:
                segment += 1
                previous_put = point["put_oi"]
                previous_call = point["call_oi"]
                previous_selection = encoded

            rows.append(
                (
                    scope,
                    timestamp,
                    segment,
                    selection["anchor"],
                    selection["step"],
                    point["put_oi"],
                    point["call_oi"],
                    point["put_oi"] - previous_put,
                    point["call_oi"] - previous_call,
                    encoded,
                )
            )

            origins.append(
                (
                    scope,
                    timestamp,
                    point.get("source", "historical-minute"),
                    point.get("spot"),
                )
            )

            previous_put = point["put_oi"]
            previous_call = point["call_oi"]

        db.execute(
            "DELETE FROM dynamic_oi_samples WHERE scope = ?",
            (scope,),
        )

        db.execute(
            "DELETE FROM dynamic_oi_origins WHERE scope = ?",
            (scope,),
        )

        db.executemany(
            "INSERT INTO dynamic_oi_samples VALUES (?,?,?,?,?,?,?,?,?,?)",
            rows,
        )

        db.executemany(
            "INSERT INTO dynamic_oi_origins VALUES (?,?,?,?)",
            origins,
        )

        db.commit()

    except Exception:
        db.rollback()
        raise


class SessionRecorder:

    def __init__(self):
        self.stop_event = threading.Event()
        self.mutex = threading.RLock()

        self.targets = {}
        self.jobs = {}
        self.job_status = {}

        self.thread = None
        self.pool = None

    # ---------------------------------------------------------
    # Database
    # ---------------------------------------------------------

    def db(self):
        db = prepare_db()

        db.execute(
            """
            CREATE TABLE IF NOT EXISTS oi_recorder_targets (
                id TEXT PRIMARY KEY,
                config TEXT,
                scope TEXT,
                error TEXT
            )
            """
        )

        return db

    # ---------------------------------------------------------
    # Lifecycle
    # ---------------------------------------------------------

    def start(self):
        with self.mutex:

            if self.thread and self.thread.is_alive():
                return

            self.stop_event.clear()

            db = self.db()

            try:
                saved_targets = db.execute(
                    """
                    SELECT id, config, scope, error
                    FROM oi_recorder_targets
                    """
                ).fetchall()

                for key, config, scope, error in saved_targets:
                    try:
                        profile = json.loads(config)

                        profile["expiry"] = parse_expiry(
                            profile.get("expiry")
                        )

                        profile["side"] = 3
                        profile["itm"] = 0

                        self.targets[key] = {
                            "profile": profile,
                            "scope": scope,
                            "error": error,
                        }

                    except Exception:
                        logger.exception(
                            "Unable to load saved OI target: %s",
                            key,
                        )

            finally:
                db.close()

            self.pool = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="oi-backfill",
            )

            # Register default target. It automatically uses
            # the nearest available current Kite expiry.
            self.register("NIFTY", None, 3, 0)

            self.thread = threading.Thread(
                target=self.run,
                name="oi-session-recorder",
                daemon=True,
            )

            self.thread.start()

            logger.info("OI session recorder started.")

    def stop(self):
        self.stop_event.set()

        thread = self.thread

        if thread and thread.is_alive():
            thread.join(timeout=3)

        pool = self.pool

        if pool:
            pool.shutdown(
                wait=False,
                cancel_futures=True,
            )

        logger.info("OI session recorder stop requested.")

    # ---------------------------------------------------------
    # Target registration
    # ---------------------------------------------------------

    def register(self, symbol, expiry, side, itm):

        profile = {
            "symbol": str(symbol).upper().strip(),
            "expiry": parse_expiry(expiry),
            "side": 3,
            "itm": 0,
        }

        key = json.dumps(profile, sort_keys=True)

        with self.mutex:

            if key not in self.targets:

                self.targets[key] = {
                    "profile": profile,
                    "scope": None,
                    "error": None,
                }

                db = self.db()

                try:
                    db.execute(
                        """
                        INSERT OR IGNORE INTO oi_recorder_targets
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            key,
                            json.dumps(profile),
                            None,
                            None,
                        ),
                    )

                    db.commit()

                finally:
                    db.close()

        return key

    # ---------------------------------------------------------
    # Target state
    # ---------------------------------------------------------

    def state(self, key, scope=None, error=None):

        with self.mutex:

            target = self.targets.get(key)

            if target is None:
                return

            if scope is not None:
                target["scope"] = scope

            target["error"] = error

            db = self.db()

            try:
                db.execute(
                    """
                    UPDATE oi_recorder_targets
                    SET scope = ?, error = ?
                    WHERE id = ?
                    """,
                    (
                        target["scope"],
                        error,
                        key,
                    ),
                )

                db.commit()

            finally:
                db.close()

    # ---------------------------------------------------------
    # Expiry resolution
    # ---------------------------------------------------------

    def available_expiries(self, symbol, day):

        with shared.lock:

            kite = shared.kite_client()

            instruments = shared.instruments(
                kite,
                day,
            )

            available = set()

            for instrument in instruments:

                if instrument.get("name") != symbol:
                    continue

                if instrument.get("instrument_type") not in (
                    "CE",
                    "PE",
                ):
                    continue

                raw_expiry = instrument.get("expiry")

                if not raw_expiry:
                    continue

                try:
                    expiry = shared.expiry_date(raw_expiry)
                except Exception:
                    continue

                if expiry >= day:
                    available.add(expiry)

        return sorted(available)

    def resolve(self, profile, day):

        available = self.available_expiries(
            profile["symbol"],
            day,
        )

        requested = profile.get("expiry")

        if requested:
            selected = date.fromisoformat(
                parse_expiry(requested)
            )

            if selected < day:
                raise ValueError(
                    f"Requested expiry {selected} has already expired."
                )

            if selected not in available:
                available_text = ", ".join(
                    item.isoformat()
                    for item in available
                )

                raise ValueError(
                    f"Requested expiry {selected} is not available "
                    f"in the current Kite instrument list. "
                    f"Available expiries: {available_text or 'none'}"
                )

        else:
            selected = (
                available[0]
                if available
                else None
            )

        if selected is None:
            raise ValueError(
                f"No current Kite expiry available for "
                f"{profile['symbol']}."
            )

        return (
            scope_for(day, profile, selected),
            selected,
        )

    # ---------------------------------------------------------
    # Backfill queue
    # ---------------------------------------------------------

    def queue_backfill(self, scope, profile):

        if os.getenv(
            "OI_BACKFILL_ENABLED",
            "true",
        ).lower() not in ("1", "true", "yes"):
            return

        with self.mutex:

            old = self.jobs.get(scope)
            previous = self.job_status.get(scope, {})

            if self.pool is None:
                return

            if old is not None and not old.done():
                return

            if previous.get("status") == "complete":
                return

            last_attempt = previous.get(
                "attempted_at",
                0,
            )

            if time.time() - last_attempt < 900:
                return

            attempted = time.time()

            self.job_status[scope] = {
                "status": "queued",
                "attempted_at": attempted,
            }

            self.jobs[scope] = self.pool.submit(
                self.backfill,
                scope,
                dict(profile),
            )

            logger.info(
                "OI historical backfill queued for scope %s",
                scope,
            )

    def update_job_status(self, scope, status):
        with self.mutex:
            self.job_status[scope] = dict(status)

    # ---------------------------------------------------------
    # Live recorder loop
    # ---------------------------------------------------------

    def run(self):

        logger.info("OI live collection loop started.")

        while not self.stop_event.is_set():

            try:
                now = datetime.now(shared.IST)
                day = now.date()

                bounds = session_bounds(
                    day,
                    derivatives=True,
                )

                if (
                    day.weekday() < 5
                    and now.timestamp() >= bounds["open"]
                ):

                    with self.mutex:
                        targets = [
                            (key, dict(value["profile"]))
                            for key, value in self.targets.items()
                        ]

                    collected = set()

                    for key, profile in targets:

                        if self.stop_event.is_set():
                            break

                        try:
                            requested_expiry = profile.get("expiry")

                            # Old saved targets are retained in SQLite,
                            # but are not repeatedly processed.
                            if (
                                requested_expiry
                                and date.fromisoformat(
                                    requested_expiry
                                ) < day
                            ):
                                self.state(
                                    key,
                                    error=(
                                        "Expired target skipped. "
                                        "Historical records are retained."
                                    ),
                                )
                                continue

                            scope, selected = self.resolve(
                                profile,
                                day,
                            )

                            self.state(
                                key,
                                scope=scope,
                                error=None,
                            )

                            if now.timestamp() >= bounds["open"] + 60:
                                self.queue_backfill(
                                    scope,
                                    profile,
                                )

                            if (
                                now.timestamp() <= bounds["close"]
                                and scope not in collected
                            ):

                                dynamic_oi_signals(
                                    profile["symbol"],
                                    selected.isoformat(),
                                    profile["side"],
                                    profile["itm"],
                                    record_only=True,
                                )

                                collected.add(scope)

                        except Exception as exc:

                            if isinstance(exc, HTTPException):
                                message = str(exc.detail)
                            else:
                                message = str(exc)

                            logger.exception(
                                "OI collection failed for target %s",
                                key,
                            )

                            self.state(
                                key,
                                error=message,
                            )

            except Exception:
                logger.exception(
                    "Unexpected error in OI recorder main loop."
                )

            try:
                interval = max(
                    5,
                    float(
                        os.getenv(
                            "OI_COLLECT_INTERVAL_SECONDS",
                            "5",
                        )
                    ),
                )

            except (TypeError, ValueError):
                interval = 5

            self.stop_event.wait(interval)

        logger.info("OI live collection loop stopped.")

    # ---------------------------------------------------------
    # Kite historical data
    # ---------------------------------------------------------

    def historical_call(
        self,
        kite,
        token,
        start,
        end,
        oi=False,
    ):

        if self.stop_event.wait(1.0):
            raise RuntimeError("Backfill stopped.")

        return kite.historical_data(
            token,
            start,
            end,
            "minute",
            oi=oi,
        )

    # ---------------------------------------------------------
    # Historical OI reconstruction
    # ---------------------------------------------------------

    def backfill(self, scope, profile):

        attempted = time.time()

        self.update_job_status(
            scope,
            {
                "status": "running",
                "attempted_at": attempted,
                "contracts_done": 0,
                "contracts_total": 0,
            },
        )

        try:

            (
                _,
                day_text,
                symbol,
                expiry_text,
                _,
                _,
            ) = scope.split(":")

            day = date.fromisoformat(day_text)
            expiry = date.fromisoformat(expiry_text)

            bounds = session_bounds(
                day,
                derivatives=True,
            )

            now = time.time()
            end_ts = min(now, bounds["close"])

            start = datetime.fromtimestamp(
                bounds["open"],
                shared.IST,
            )

            end = datetime.fromtimestamp(
                end_ts,
                shared.IST,
            )

            kite = shared.kite_client()

            with shared.lock:

                options = [
                    instrument
                    for instrument in shared.instruments(kite, day)
                    if instrument.get("name") == symbol
                    and instrument.get("instrument_type") in (
                        "PE",
                        "CE",
                    )
                    and shared.expiry_date(
                        instrument["expiry"]
                    ) == expiry
                ]

            if not options:
                raise ValueError(
                    "No option instruments found for selected expiry."
                )

            underlying = shared.INDEX[symbol][0]

            underlying_quote = kite.quote(
                [underlying]
            ).get(
                underlying,
                {},
            )

            token = underlying_quote.get(
                "instrument_token"
            )

            if token is None:
                raise ValueError(
                    "Index instrument token missing."
                )

            spot_records = self.historical_call(
                kite,
                token,
                start,
                end,
            )

            spots = minute_map(
                spot_records,
                day,
                now,
            )

            spots = {
                timestamp: value
                for timestamp, value in spots.items()
                if (
                    bounds["open"]
                    <= timestamp
                    < bounds["close"]
                )
            }

            by_contract = {
                (
                    int(instrument["strike"]),
                    instrument["instrument_type"],
                ): instrument
                for instrument in options
            }

            windows = {}
            required = set()

            listed_strikes = [
                instrument["strike"]
                for instrument in options
            ]

            for timestamp, spot in spots.items():

                selection = strike_selection(
                    spot,
                    listed_strikes,
                    profile["side"],
                    profile["itm"],
                )

                keys = (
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

                if not keys.issubset(by_contract):
                    continue

                windows[timestamp] = (
                    selection,
                    keys,
                )

                required.update(keys)

            histories = {}

            total_contracts = len(required)

            self.update_job_status(
                scope,
                {
                    "status": "running",
                    "attempted_at": attempted,
                    "contracts_done": 0,
                    "contracts_total": total_contracts,
                    "candidate_minutes": len(spots),
                },
            )

            for index, contract_key in enumerate(
                sorted(required),
                start=1,
            ):

                if self.stop_event.is_set():
                    raise RuntimeError(
                        "Backfill stopped."
                    )

                instrument = by_contract[contract_key]

                records = self.historical_call(
                    kite,
                    instrument["instrument_token"],
                    start,
                    end,
                    oi=True,
                )

                histories[contract_key] = minute_map(
                    records,
                    day,
                    now,
                    require_oi=True,
                )

                self.update_job_status(
                    scope,
                    {
                        "status": "running",
                        "attempted_at": attempted,
                        "contracts_done": index,
                        "contracts_total": total_contracts,
                        "candidate_minutes": len(spots),
                    },
                )

            samples = []

            for timestamp, (selection, keys) in sorted(
                windows.items()
            ):

                # All selected contracts must have OI
                # for the exact same minute.
                if not all(
                    timestamp in histories[key]
                    for key in keys
                ):
                    continue

                values = {
                    key: histories[key][timestamp]
                    for key in keys
                }

                samples.append(
                    {
                        "time": timestamp + 60,
                        "selection": selection,
                        "spot": spots[timestamp],
                        "put_oi": int(
                            plain_total(
                                selection,
                                "PE",
                                values,
                            )
                        ),
                        "call_oi": int(
                            plain_total(
                                selection,
                                "CE",
                                values,
                            )
                        ),
                        "source": "historical-minute",
                    }
                )

            if samples:

                with shared.lock:

                    db = self.db()

                    try:
                        rebuild_history(
                            db,
                            scope,
                            samples,
                        )
                    finally:
                        db.close()

            status = (
                "complete"
                if len(samples) == len(spots) and samples
                else "partial"
            )

            self.update_job_status(
                scope,
                {
                    "status": status,
                    "attempted_at": attempted,
                    "historical_minutes": len(samples),
                    "candidate_minutes": len(spots),
                    "contracts_done": total_contracts,
                    "contracts_total": total_contracts,
                    "note": (
                        "Historical observations are timestamped "
                        "at minute close. Missing contract-minute "
                        "OI stays blank."
                    ),
                },
            )

            logger.info(
                "OI backfill finished: scope=%s, status=%s, "
                "historical_minutes=%s, candidate_minutes=%s",
                scope,
                status,
                len(samples),
                len(spots),
            )

        except Exception as exc:

            logger.exception(
                "OI historical backfill failed for scope %s",
                scope,
            )

            self.update_job_status(
                scope,
                {
                    "status": "unavailable",
                    "attempted_at": attempted,
                    "note": (
                        "Historical backfill unavailable. "
                        "Check Kite historical/OI permissions. "
                        "Live recording continues."
                    ),
                    "error": str(exc),
                },
            )

    # ---------------------------------------------------------
    # Collector status
    # ---------------------------------------------------------

    def status(self):

        with self.mutex:

            targets = []

            for value in self.targets.values():

                scope = value["scope"]

                targets.append(
                    {
                        "profile": dict(value["profile"]),
                        "scope": scope,
                        "last_error": value["error"],
                        "backfill": dict(
                            self.job_status.get(
                                scope,
                                {"status": "waiting"},
                            )
                        ),
                    }
                )

            return {
                "running": bool(
                    self.thread and self.thread.is_alive()
                ),
                "time": datetime.now(
                    shared.IST
                ).isoformat(),
                "targets": targets,
            }

    # ---------------------------------------------------------
    # Read recorded OI
    # ---------------------------------------------------------

    def read(self, symbol, expiry, side, itm):

        key = self.register(
            symbol,
            expiry,
            side,
            itm,
        )

        with self.mutex:
            target = dict(self.targets[key])

        now = datetime.now(shared.IST)
        day = now.date()

        # Resolve the requested expiry here as well.
        # This prevents the API from depending only on the
        # background loop to initialize the target scope.
        try:
            scope, selected = self.resolve(
                target["profile"],
                day,
            )

            self.state(
                key,
                scope=scope,
                error=None,
            )

        except Exception as exc:

            message = str(exc)

            self.state(
                key,
                error=message,
            )

            raise HTTPException(
                503,
                (
                    "Unable to resolve the requested current Kite "
                    f"expiry. {message}"
                ),
            ) from None

        with shared.lock:

            db = self.db()

            try:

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

                origins = {
                    row[0]: (row[1], row[2])
                    for row in db.execute(
                        """
                        SELECT time, source, spot
                        FROM dynamic_oi_origins
                        WHERE scope = ?
                        """,
                        (scope,),
                    )
                }

            finally:
                db.close()

        if not rows:
            raise HTTPException(
                503,
                (
                    target["error"]
                    or
                    "No recorded OI yet. Background collection/backfill "
                    "is in progress. Please retry shortly."
                ),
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
                "source": origins.get(
                    row[0],
                    ("live", None),
                )[0],
            }
            for row in rows
        ]

        latest = points[-1]
        selection = json.loads(rows[-1][8])

        current = [
            point
            for point in points
            if point["segment"] == latest["segment"]
        ]

        _, day_text, _, expiry_text, _, _ = scope.split(":")

        age = max(
            0,
            int(time.time() - latest["time"]),
        )

        with self.mutex:
            backfill_status = dict(
                self.job_status.get(
                    scope,
                    {"status": "waiting"},
                )
            )

        return {
            "source": "kite",
            "selection_mode": "dynamic-direct-sum",
            "status": (
                "fresh"
                if age <= 30 and latest["source"] == "live"
                else "stale"
            ),
            "scope": scope,
            "symbol": symbol,
            "expiry": expiry_text,
            "spot": origins.get(
                latest["time"],
                ("", None),
            )[1],
            **selection,
            "strikes": sorted(
                set(
                    selection["put_strikes"]
                    + selection["call_strikes"]
                )
            ),
            "contract_count": (
                len(selection["put_strikes"])
                + len(selection["call_strikes"])
            ),
            "points": points,
            "latest": latest,
            "baseline_time": current[0]["time"],
            "segment": latest["segment"],
            "segment_points": len(current),
            "observations": len(points),
            "session": session_bounds(
                date.fromisoformat(day_text),
                derivatives=True,
            ),
            "quote_time": latest["time"],
            "age_seconds": age,
            "fetched_at": datetime.now(
                timezone.utc
            ).isoformat(),
            "collector": {
                "running": bool(
                    self.thread and self.thread.is_alive()
                ),
                "last_error": target["error"],
                "backfill": backfill_status,
            },
            "history_source": (
                "Saved live snapshots + available historical minute OI"
            ),
            "history_start": points[0]["time"],
            "historical_samples": sum(
                point["source"] == "historical-minute"
                for point in points
            ),
            "live_samples": sum(
                point["source"] == "live"
                for point in points
            ),
        }


recorder = SessionRecorder()

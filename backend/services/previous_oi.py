
"""Asynchronous actual previous-session closing OI; never uses login-time snapshots."""

import sqlite3
import time

from pathlib import Path
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

from . import oi_signal as shared


DB = (
    Path(__file__).resolve().parents[1]
    / "data"
    / "previous-close-oi.sqlite3"
)

_pool = ThreadPoolExecutor(
    max_workers=1,
    thread_name_prefix="previous-close-oi"
)

_lock = Lock()
_jobs = {}
_last_request = 0.0


def connect():
    DB.parent.mkdir(parents=True, exist_ok=True)

    db = sqlite3.connect(DB, timeout=30)

    db.execute(
        """
        CREATE TABLE IF NOT EXISTS previous_oi (
            day TEXT,
            contract TEXT,
            token INTEGER,
            baseline_day TEXT,
            oi INTEGER,
            status TEXT,
            updated REAL,
            PRIMARY KEY (day, contract, token)
        )
        """
    )

    return db


def historical(kite, token, start, end, oi):
    """Rate-limited actual Kite historical-data request."""

    global _last_request

    delay = 1.05 - (time.monotonic() - _last_request)

    if delay > 0:
        time.sleep(delay)

    _last_request = time.monotonic()

    return kite.historical_data(
        token,
        start,
        end,
        "day",
        oi=oi
    )


def record_day(value):
    if isinstance(value, str):
        return datetime.fromisoformat(
            value.replace("Z", "+00:00")
        ).date()

    return value.date()


def select_previous(records, previous):
    """Return only the actual OI record for the previous trading day."""

    for row in reversed(records):
        oi = row.get("oi")

        if (
            record_day(row["date"]) == previous
            and isinstance(oi, (int, float))
            and not isinstance(oi, bool)
            and oi >= 0
        ):
            return int(oi)

    return None


def store_rows(records):
    """Write rows and always close the SQLite connection."""

    db = connect()

    try:
        with db:
            db.executemany(
                """
                INSERT OR REPLACE INTO previous_oi (
                    day,
                    contract,
                    token,
                    baseline_day,
                    oi,
                    status,
                    updated
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                records
            )
    finally:
        db.close()


def fetch_batch(day, contracts):
    """
    Fetch previous-session closing OI for every requested contract.

    This job is intentionally asynchronous. No login-time OI snapshots
    or current-session snapshots are used as a baseline.
    """

    now = datetime.fromisoformat(day).replace(
        tzinfo=shared.IST
    )

    end = now - timedelta(seconds=1)
    start = now - timedelta(days=30)

    try:
        kite = shared.kite_client()

        sessions = historical(
            kite,
            256265,
            start,
            end,
            False
        )

        dates = [
            record_day(row["date"])
            for row in sessions
            if record_day(row["date"]) < now.date()
        ]

        if not dates:
            raise ValueError(
                "No previous trading session returned by Kite."
            )

        previous = max(dates)

        records_to_store = []

        for key, token in contracts:
            oi = None
            status = "unavailable"

            try:
                records = historical(
                    kite,
                    token,
                    datetime.combine(
                        previous,
                        datetime.min.time(),
                        tzinfo=shared.IST
                    ),
                    end,
                    True
                )

                oi = select_previous(records, previous)

                if oi is not None:
                    status = "ok"

            except Exception:
                # A failed contract remains unavailable.
                pass

            records_to_store.append((
                day,
                key,
                token,
                previous.isoformat(),
                oi,
                status,
                time.time()
            ))

        store_rows(records_to_store)

    except Exception:
        # If the session lookup fails, do not invent a baseline.
        unavailable_rows = [
            (
                day,
                key,
                token,
                None,
                None,
                "unavailable",
                time.time()
            )
            for key, token in contracts
        ]

        store_rows(unavailable_rows)


def previous_baselines(day, contracts):
    """
    Nonblocking baseline lookup.

    Returns:
        {
            "NFO:CONTRACT": (previous_closing_oi, baseline_date)
        }

    Only verified previous-session closing OI is returned.
    Missing baselines are queued for background retrieval.
    """

    result = {}
    pending = []

    with _lock:
        db = connect()

        try:
            for key, token in contracts:
                row = db.execute(
                    """
                    SELECT baseline_day, oi, status, updated
                    FROM previous_oi
                    WHERE day = ?
                      AND contract = ?
                      AND token = ?
                    """,
                    (day, key, token)
                ).fetchone()

                if (
                    row
                    and row[2] == "ok"
                    and isinstance(row[1], int)
                    and row[1] >= 0
                    and row[0]
                ):
                    result[key] = (
                        row[1],
                        row[0]
                    )
                    continue

                old_job = _jobs.get((day, key, token))

                if old_job and not old_job.done():
                    continue

                # Avoid repeatedly retrying a recently failed contract.
                if row and time.time() - row[3] < 300:
                    continue

                pending.append((key, token))

        finally:
            db.close()

        if pending:
            job = _pool.submit(
                fetch_batch,
                day,
                pending
            )

            for key, token in pending:
                _jobs[(day, key, token)] = job

    return result


"""MarketMind AI database connections.

DATABASE_URL:
    Render PostgreSQL for market/trading and notification data.

USER_DATABASE_URL:
    Local PostgreSQL for NIFTY option recorder and user-related
    PostgreSQL data that has not yet been migrated.
    
Google Sheets:
    Authentication storage is handled by user_excel_store.py.
"""

import os
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from dotenv import load_dotenv

BASE = Path(__file__).resolve().parents[1]
load_dotenv(BASE / ".env", override=False)


def _normalize_database_url(url: str) -> str:
    url = (url or "").strip()

    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)

    return url


def get_database_url() -> str:
    url = os.getenv("DATABASE_URL", "").strip()

    if not url:
        raise RuntimeError(
            "DATABASE_URL is missing. "
            "Set the Render market/trading PostgreSQL URL."
        )

    return _normalize_database_url(url)


def get_user_database_url() -> str:
    url = os.getenv("USER_DATABASE_URL", "").strip()

    if not url:
        raise RuntimeError(
            "USER_DATABASE_URL is missing. "
            "Set the local PostgreSQL connection URL."
        )

    return _normalize_database_url(url)


@contextmanager
def _connection(database_url: str):
    conn = None

    try:
        conn = psycopg.connect(
            database_url,
            connect_timeout=15,
            row_factory=dict_row,
        )

        yield conn
        conn.commit()

    except Exception:
        if conn is not None:
            conn.rollback()
        raise

    finally:
        if conn is not None:
            conn.close()


@contextmanager
def get_db_connection():
    """Connect to Render market/trading PostgreSQL."""

    with _connection(get_database_url()) as conn:
        yield conn


@contextmanager
def get_user_db_connection():
    """Connect to local PostgreSQL through USER_DATABASE_URL."""

    with _connection(get_user_database_url()) as conn:
        yield conn


def test_database():
    with get_db_connection() as conn:
        return conn.execute(
            """
            SELECT current_database() AS database_name,
                   current_timestamp AS checked_at
            """
        ).fetchone()


def test_user_database():
    with get_user_db_connection() as conn:
        return conn.execute(
            """
            SELECT current_database() AS database_name,
                   current_timestamp AS checked_at
            """
        ).fetchone()


def check_auth_tables():
    """Check PostgreSQL notification tables."""

    required_tables = [
        "mm_signal_outbox",
        "mm_notification_deliveries",
    ]

    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'public'
              AND table_name = ANY(%s)
            """,
            (required_tables,),
        ).fetchall()

    existing = sorted(row["table_name"] for row in rows)
    missing = sorted(set(required_tables) - set(existing))

    return {
        "existing_tables": existing,
        "missing_tables": missing,
        "ready": not missing,
    }

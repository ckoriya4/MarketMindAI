
import os
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from dotenv import load_dotenv


# ---------------------------------------------------------
# ENVIRONMENT
# ---------------------------------------------------------

BASE = Path(__file__).resolve().parents[1]

load_dotenv(BASE / ".env", override=False)


# ---------------------------------------------------------
# DATABASE URL NORMALIZATION
# ---------------------------------------------------------

def _normalize_database_url(url: str) -> str:

    url = url.strip()

    if url.startswith("postgres://"):
        url = url.replace(
            "postgres://",
            "postgresql://",
            1,
        )

    return url


# ---------------------------------------------------------
# MARKET / TRADING DATABASE URL
# ---------------------------------------------------------

def get_database_url():

    url = os.getenv("DATABASE_URL", "").strip()

    if not url:
        raise RuntimeError(
            "DATABASE_URL is missing. "
            "Configure DATABASE_URL for the market/trading database."
        )

    return _normalize_database_url(url)


# ---------------------------------------------------------
# USER / AUTH DATABASE URL
# ---------------------------------------------------------

def get_user_database_url():

    url = os.getenv("USER_DATABASE_URL", "").strip()

    if not url:
        raise RuntimeError(
            "USER_DATABASE_URL is missing. "
            "Configure USER_DATABASE_URL for the user/auth database."
        )

    return _normalize_database_url(url)


# ---------------------------------------------------------
# MARKET / TRADING DATABASE CONNECTION
# ---------------------------------------------------------

@contextmanager
def get_db_connection():
    """
    Existing market/trading PostgreSQL connection.

    Do not change its usage in existing trading modules.
    """

    conn = None

    try:
        conn = psycopg.connect(
            get_database_url(),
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


# ---------------------------------------------------------
# USER / AUTH DATABASE CONNECTION
# ---------------------------------------------------------

@contextmanager
def get_user_db_connection():
    """
    Separate PostgreSQL connection for user/authentication data.

    Used by:
    - Registration
    - Telegram OTP verification
    - Login
    - Current user lookup
    - Telegram webhook
    """

    conn = None

    try:
        conn = psycopg.connect(
            get_user_database_url(),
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


# ---------------------------------------------------------
# MARKET DATABASE HEALTH TEST
# ---------------------------------------------------------

def test_database():

    with get_db_connection() as conn:

        row = conn.execute(
            """
            SELECT
                current_database() AS database,
                current_timestamp AS server_time
            """
        ).fetchone()

        return {
            "database": row["database"],
            "server_time": row["server_time"],
        }


# ---------------------------------------------------------
# USER DATABASE HEALTH TEST
# ---------------------------------------------------------

def test_user_database():

    with get_user_db_connection() as conn:

        row = conn.execute(
            """
            SELECT
                current_database() AS database,
                current_timestamp AS server_time
            """
        ).fetchone()

        return {
            "database": row["database"],
            "server_time": row["server_time"],
        }


# ---------------------------------------------------------
# MARKET DATABASE AUTH TABLE CHECK
# ---------------------------------------------------------

def check_auth_tables():

    required_tables = [
        "mm_users",
        "mm_auth_otps",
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

        existing = {
            row["table_name"]
            for row in rows
        }

        missing = [
            table
            for table in required_tables
            if table not in existing
        ]

        return {
            "existing_tables": sorted(existing),
            "missing_tables": missing,
            "ready": len(missing) == 0,
        }


# ---------------------------------------------------------
# USER DATABASE AUTH TABLE CHECK
# ---------------------------------------------------------

def check_user_auth_tables():

    required_tables = [
        "mm_users",
        "mm_pending_registrations",
        "mm_user_telegram",
    ]

    with get_user_db_connection() as conn:

        rows = conn.execute(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'public'
              AND table_name = ANY(%s)
            """,
            (required_tables,),
        ).fetchall()

        existing = {
            row["table_name"]
            for row in rows
        }

        missing = [
            table
            for table in required_tables
            if table not in existing
        ]

        return {
            "existing_tables": sorted(existing),
            "missing_tables": missing,
            "ready": len(missing) == 0,
        }

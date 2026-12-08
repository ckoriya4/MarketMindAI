
"""PostgreSQL outbox + Google Sheets Telegram delivery.

Only WMA8/MA8 direction changes can generate Telegram notifications.

Rules:
    Instrument: NIFTY_FUT
    Timeframe: 15m
    Gap: WMA8 - MA8

    gap >= 5   -> CALL BUY
    gap <= -5  -> PUT BUY
    otherwise  -> HOLD
    missing    -> WAITING

The first valid direction is stored as a baseline and is NOT notified.
Only CALL BUY <-> PUT BUY transitions are queued.

No trade setup scores, option contracts, strikes, entries, targets,
stop-losses, or Excel reports are used by this notification service.
"""

import json
import logging
import math
import threading
import uuid

from datetime import datetime
from zoneinfo import ZoneInfo

from .database import get_db_connection
from .user_excel_store import get_all_telegram_users
from .telegram_service import send_telegram_message


log = logging.getLogger("marketmind.notifications")

IST = ZoneInfo("Asia/Kolkata")

WMA_SYMBOL = "NIFTY_FUT"
WMA_TIMEFRAME = "15m"

ALLOWED_ACTIONS = {"CALL BUY", "PUT BUY"}

MIRROR_PASSWORD_SENTINEL = "!GOOGLE_SHEETS_AUTH_ONLY_NO_LOGIN!"


# ---------------------------------------------------------------------
# HELPERS
# ---------------------------------------------------------------------

def numeric(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _normalize_action(value):
    if value is None:
        return None

    value = str(value).strip().upper().replace("_", " ")
    return " ".join(value.split())


def _format_number(value):
    if not numeric(value):
        return "Not available"
    return f"{float(value):,.2f}"


def _format_signal_time(value=None):
    try:
        if isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(float(value), tz=IST)
        elif value:
            dt = datetime.fromisoformat(
                str(value).replace("Z", "+00:00")
            )
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=IST)
            else:
                dt = dt.astimezone(IST)
        else:
            dt = datetime.now(IST)

        return dt.strftime("%d-%m-%Y %I:%M:%S %p IST")

    except (ValueError, TypeError, OverflowError, OSError):
        return datetime.now(IST).strftime(
            "%d-%m-%Y %I:%M:%S %p IST"
        )


def _json_payload(payload):
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (ValueError, TypeError):
            return {}

    return payload if isinstance(payload, dict) else {}


def _ensure_wma_tables(conn):
    """Create the persistent WMA direction state table if required."""

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mm_wma_signal_state (
            state_key TEXT PRIMARY KEY,
            last_signal TEXT NOT NULL,
            last_signal_id TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )


# ---------------------------------------------------------------------
# WMA SIGNAL VALIDATION
# ---------------------------------------------------------------------

def _validate_wma_payload(payload):
    """Validate and independently recalculate the WMA direction."""

    payload = _json_payload(payload)

    if payload.get("source") != "kite":
        raise ValueError("Only actual Kite data is accepted.")

    if payload.get("wma_source") != "kite":
        raise ValueError("WMA source must be Kite.")

    if payload.get("wma_instrument") != WMA_SYMBOL:
        raise ValueError("WMA instrument must be NIFTY_FUT.")

    if payload.get("wma_timeframe") != WMA_TIMEFRAME:
        raise ValueError("WMA timeframe must be 15m.")

    ma8 = payload.get("ma8")
    wma8 = payload.get("wma8")

    if not numeric(ma8) or not numeric(wma8):
        raise ValueError("MA8/WMA8 values are missing or invalid.")

    gap = float(wma8) - float(ma8)

    if gap >= 5:
        action = "CALL BUY"
    elif gap <= -5:
        action = "PUT BUY"
    else:
        return None

    clean = {
        "notification_type": "WMA_DIRECTION",
        "source": "kite",
        "wma_source": "kite",
        "wma_instrument": WMA_SYMBOL,
        "wma_timeframe": WMA_TIMEFRAME,
        "ma8": float(ma8),
        "wma8": float(wma8),
        "wma_gap": gap,
        "wma_signal": action,
        "action": action,
        "signal_time": payload.get("signal_time"),
    }

    clean["unique_id"] = (
        str(payload.get("unique_id") or "").strip()
        or f"NIFTY_FUT-15m-{uuid.uuid4().hex}"
    )

    return clean


# ---------------------------------------------------------------------
# TELEGRAM MESSAGE
# ---------------------------------------------------------------------

def _signal_message(payload, signal_id=None):
    action = _normalize_action(payload.get("wma_signal"))

    if action not in ALLOWED_ACTIONS:
        raise ValueError("Unsupported WMA notification action.")

    ma8 = payload.get("ma8")
    wma8 = payload.get("wma8")
    gap = payload.get("wma_gap")

    if not all(numeric(v) for v in (ma8, wma8, gap)):
        raise ValueError("Invalid WMA values in notification payload.")

    if action == "CALL BUY":
        heading = "🟢 WMA DIRECTION CHANGED: CALL BUY"
    else:
        heading = "🔴 WMA DIRECTION CHANGED: PUT BUY"

    timestamp = _format_signal_time(payload.get("signal_time"))

    return "\n".join([
        "━━━━━━━━━━━━━━━━━━━━",
        "📊 MARKETMIND AI",
        "🚨 WMA DIRECTION ALERT",
        "━━━━━━━━━━━━━━━━━━━━",
        "",
        heading,
        "",
        f"📌 Instrument: {WMA_SYMBOL}",
        f"⏱ Timeframe: {WMA_TIMEFRAME}",
        "",
        "📈 WMA INDICATORS",
        f"• MA8: {_format_number(ma8)}",
        f"• WMA8: {_format_number(wma8)}",
        f"• Gap (WMA8 - MA8): {_format_number(gap)}",
        "",
        f"📍 Current Direction: {action}",
        "",
        f"🕒 Signal Time: {timestamp}",
        f"🆔 Signal ID: {signal_id or payload.get('unique_id')}",
        "",
        "ℹ️ Signal based on actual Kite completed candles.",
        "⚠️ Review market conditions and risk before trading.",
        "━━━━━━━━━━━━━━━━━━━━",
    ])


# ---------------------------------------------------------------------
# PERSISTENT DIRECTION STATE + OUTBOX
# ---------------------------------------------------------------------

def enqueue_wma_signal_notification(payload):
    """Store baseline or enqueue only an opposite WMA direction.

    Returns:
        True  - a direction transition was queued.
        False - baseline, repeated direction, or HOLD.
    """

    signal = _validate_wma_payload(payload)

    # A gap inside the threshold is HOLD. It does not change the
    # previous CALL/PUT state.
    if signal is None:
        return False

    signal_id = signal["unique_id"]
    action = signal["wma_signal"]
    state_key = f"{WMA_SYMBOL}:{WMA_TIMEFRAME}"

    # Validate the message before touching the database.
    _signal_message(signal, signal_id)

    with get_db_connection() as conn:
        _ensure_wma_tables(conn)

        # Serialize state transitions for this instrument/timeframe.
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            (state_key,),
        )

        existing = conn.execute(
            """
            SELECT last_signal
            FROM mm_wma_signal_state
            WHERE state_key = %s
            FOR UPDATE
            """,
            (state_key,),
        ).fetchone()

        # First valid direction: baseline only, no Telegram.
        if not existing:
            conn.execute(
                """
                INSERT INTO mm_wma_signal_state (
                    state_key,
                    last_signal,
                    last_signal_id,
                    updated_at
                )
                VALUES (%s, %s, %s, NOW())
                ON CONFLICT (state_key) DO NOTHING
                """,
                (state_key, action, signal_id),
            )

            log.info(
                "WMA baseline stored. Instrument=%s Action=%s. "
                "No Telegram notification sent.",
                WMA_SYMBOL,
                action,
            )
            return False

        previous = _normalize_action(existing["last_signal"])

        # Repeated direction: suppress.
        if previous == action:
            log.debug(
                "Repeated WMA direction suppressed. Action=%s",
                action,
            )
            return False

        # Only the opposite CALL/PUT transition is valid here.
        if previous not in ALLOWED_ACTIONS:
            log.warning(
                "Unexpected stored WMA state=%s. Updating baseline.",
                previous,
            )
            conn.execute(
                """
                UPDATE mm_wma_signal_state
                SET last_signal = %s,
                    last_signal_id = %s,
                    updated_at = NOW()
                WHERE state_key = %s
                """,
                (action, signal_id, state_key),
            )
            return False

        # Update persistent state and insert outbox in one transaction.
        conn.execute(
            """
            UPDATE mm_wma_signal_state
            SET last_signal = %s,
                last_signal_id = %s,
                updated_at = NOW()
            WHERE state_key = %s
            """,
            (action, signal_id, state_key),
        )

        conn.execute(
            """
            INSERT INTO mm_signal_outbox (
                signal_id,
                payload,
                status,
                created_at
            )
            VALUES (%s, %s::jsonb, 'pending', NOW())
            ON CONFLICT (signal_id) DO NOTHING
            """,
            (
                signal_id,
                json.dumps(signal, default=str),
            ),
        )

    log.info(
        "WMA direction transition queued. Previous=%s New=%s "
        "Gap=%.2f SignalID=%s",
        previous,
        action,
        signal["wma_gap"],
        signal_id,
    )

    return True


# Keep the old public function name for existing imports.
# It now accepts WMA payloads only; trade-setup payloads are rejected.
def enqueue_signal_notification(signal: dict):
    return enqueue_wma_signal_notification(signal)


# ---------------------------------------------------------------------
# GOOGLE SHEETS USERS -> POSTGRESQL IDENTITY MIRROR
# ---------------------------------------------------------------------

def _sync_google_sheet_users_to_pg(users):
    mapped = []

    if not users:
        return mapped

    with get_db_connection() as conn:
        for user in users:
            if not isinstance(user, dict):
                continue

            phone = user.get("phone")
            chat_id = user.get("telegram_chat_id")

            if not phone or not chat_id:
                continue

            row = conn.execute(
                """
                INSERT INTO mm_users (
                    full_name,
                    email,
                    phone,
                    password_hash,
                    email_verified,
                    phone_verified,
                    telegram_verified,
                    is_active
                )
                VALUES (%s, %s, %s, %s, FALSE, FALSE, TRUE, TRUE)
                ON CONFLICT (phone) DO UPDATE SET
                    full_name = EXCLUDED.full_name,
                    email = EXCLUDED.email,
                    telegram_verified = TRUE,
                    is_active = TRUE
                RETURNING id
                """,
                (
                    user.get("full_name") or "MarketMind User",
                    user.get("email"),
                    phone,
                    MIRROR_PASSWORD_SENTINEL,
                ),
            ).fetchone()

            if row:
                item = dict(user)
                item["_pg_user_id"] = int(row["id"])
                mapped.append(item)

    return mapped


# ---------------------------------------------------------------------
# OUTBOX RETRY
# ---------------------------------------------------------------------

def _schedule_outbox_retry(signal_id, reason=None):
    with get_db_connection() as conn:
        conn.execute(
            """
            UPDATE mm_signal_outbox
            SET status = 'retry',
                next_attempt_at = NOW() + INTERVAL '2 minutes',
                completed_at = NULL
            WHERE signal_id = %s
            """,
            (signal_id,),
        )

    log.warning(
        "WMA outbox retry scheduled. SignalID=%s Reason=%s",
        signal_id,
        reason or "Delivery pending",
    )


def _mark_outbox_discarded(signal_id, reason):
    """Do not send legacy trade-setup notifications."""

    with get_db_connection() as conn:
        conn.execute(
            """
            UPDATE mm_signal_outbox
            SET status = 'sent',
                next_attempt_at = NULL,
                completed_at = NOW()
            WHERE signal_id = %s
            """,
            (signal_id,),
        )

    log.warning(
        "Non-WMA outbox item discarded. SignalID=%s Reason=%s",
        signal_id,
        reason,
    )


# ---------------------------------------------------------------------
# OUTBOX DELIVERY
# ---------------------------------------------------------------------

def _deliver_one():
    with get_db_connection() as conn:
        event = conn.execute(
            """
            SELECT signal_id, payload
            FROM mm_signal_outbox
            WHERE (
                status IN ('pending', 'retry')
                AND (
                    next_attempt_at IS NULL
                    OR next_attempt_at <= NOW()
                )
            )
            OR (
                status = 'processing'
                AND created_at < NOW() - INTERVAL '5 minutes'
            )
            ORDER BY created_at
            LIMIT 1
            FOR UPDATE SKIP LOCKED
            """
        ).fetchone()

        if not event:
            return False

        signal_id = str(event["signal_id"])

        conn.execute(
            """
            UPDATE mm_signal_outbox
            SET status = 'processing',
                attempts = attempts + 1
            WHERE signal_id = %s
            """,
            (signal_id,),
        )

        payload = _json_payload(event["payload"])

    # Only the new WMA notification payload is permitted.
    if payload.get("notification_type") != "WMA_DIRECTION":
        _mark_outbox_discarded(
            signal_id,
            "Legacy or non-WMA notification payload",
        )
        return True

    try:
        signal = _validate_wma_payload(payload)

        if signal is None:
            _mark_outbox_discarded(
                signal_id,
                "Payload WMA gap is inside HOLD range",
            )
            return True

        # Preserve the original outbox ID.
        signal["unique_id"] = signal_id
        body = _signal_message(signal, signal_id)

    except Exception as exc:
        _mark_outbox_discarded(
            signal_id,
            f"Invalid WMA payload: {str(exc)[:200]}",
        )
        return True

    # Read Telegram recipients from Google Sheets.
    try:
        users = get_all_telegram_users()
        recipients = _sync_google_sheet_users_to_pg(users)
    except Exception as exc:
        log.exception("Unable to load Telegram recipients.")
        _schedule_outbox_retry(signal_id, str(exc)[:300])
        return True

    if recipients:
        with get_db_connection() as conn:
            for user in recipients:
                conn.execute(
                    """
                    INSERT INTO mm_notification_deliveries (
                        signal_id,
                        user_id,
                        channel,
                        destination,
                        status
                    )
                    VALUES (%s, %s, 'telegram', %s, 'pending')
                    ON CONFLICT (signal_id, user_id, channel)
                    DO NOTHING
                    """,
                    (
                        signal_id,
                        int(user["_pg_user_id"]),
                        str(user["telegram_chat_id"]),
                    ),
                )

    with get_db_connection() as conn:
        total = conn.execute(
            """
            SELECT COUNT(*) AS n
            FROM mm_notification_deliveries
            WHERE signal_id = %s
              AND channel = 'telegram'
            """,
            (signal_id,),
        ).fetchone()["n"]

    if total == 0:
        _schedule_outbox_retry(
            signal_id,
            "No Telegram recipients found in Google Sheets",
        )
        return True

    with get_db_connection() as conn:
        deliveries = conn.execute(
            """
            SELECT id, destination
            FROM mm_notification_deliveries
            WHERE signal_id = %s
              AND channel = 'telegram'
              AND status IN ('pending', 'retry')
              AND (
                  next_attempt_at IS NULL
                  OR next_attempt_at <= NOW()
              )
            ORDER BY id
            """,
            (signal_id,),
        ).fetchall()

    for item in deliveries:
        try:
            send_telegram_message(
                int(item["destination"]),
                body,
            )

            with get_db_connection() as conn:
                conn.execute(
                    """
                    UPDATE mm_notification_deliveries
                    SET status = 'sent',
                        sent_at = NOW(),
                        last_error = NULL,
                        next_attempt_at = NULL
                    WHERE id = %s
                    """,
                    (item["id"],),
                )

            log.info(
                "WMA Telegram delivery successful. "
                "SignalID=%s DeliveryID=%s",
                signal_id,
                item["id"],
            )

        except Exception as exc:
            log.exception(
                "WMA Telegram delivery failed. DeliveryID=%s",
                item["id"],
            )

            with get_db_connection() as conn:
                conn.execute(
                    """
                    UPDATE mm_notification_deliveries
                    SET status = 'retry',
                        attempts = attempts + 1,
                        last_error = %s,
                        next_attempt_at = NOW() + INTERVAL '2 minutes'
                    WHERE id = %s
                    """,
                    (str(exc)[:1000], item["id"]),
                )

    with get_db_connection() as conn:
        remaining = conn.execute(
            """
            SELECT COUNT(*) AS n
            FROM mm_notification_deliveries
            WHERE signal_id = %s
              AND channel = 'telegram'
              AND status IN ('pending', 'retry')
            """,
            (signal_id,),
        ).fetchone()["n"]

        conn.execute(
            """
            UPDATE mm_signal_outbox
            SET status = %s,
                next_attempt_at = CASE
                    WHEN %s = 0 THEN NULL
                    ELSE NOW() + INTERVAL '2 minutes'
                END,
                completed_at = CASE
                    WHEN %s = 0 THEN NOW()
                    ELSE NULL
                END
            WHERE signal_id = %s
            """,
            (
                "sent" if remaining == 0 else "retry",
                remaining,
                remaining,
                signal_id,
            ),
        )

    log.info(
        "WMA outbox processing completed. SignalID=%s Remaining=%s",
        signal_id,
        remaining,
    )

    return True


# ---------------------------------------------------------------------
# BACKGROUND WORKER
# ---------------------------------------------------------------------

class NotificationWorker:

    def __init__(self):
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return

        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="mm-notifications",
            daemon=True,
        )
        self._thread.start()
        log.info("WMA Telegram notification worker started.")

    def stop(self):
        self._stop.set()

        if self._thread:
            self._thread.join(timeout=10)

        log.info("Telegram notification worker stopped.")

    def _run(self):
        while not self._stop.is_set():
            try:
                worked = _deliver_one()
            except Exception:
                log.exception("WMA notification worker cycle failed.")
                worked = False

            self._stop.wait(3 if worked else 8)


notification_worker = NotificationWorker()

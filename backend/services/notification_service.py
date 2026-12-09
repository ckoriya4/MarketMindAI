
"""PostgreSQL outbox + Google Sheets Telegram delivery.

Only confirmed WMA8/SMA8 + MACD(12,26,9) + volume events
can generate Telegram notifications.

Instrument: NIFTY_FUT
Timeframe: 15m

CALL BUY:
    WMA8 crosses above SMA8
    MACD line crosses above MACD signal
    Current volume > previous 20-candle average volume

PUT BUY:
    WMA8 crosses below SMA8
    MACD line crosses below MACD signal
    Current volume > previous 20-candle average volume

One event per completed candle is allowed.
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

SYMBOL = "NIFTY_FUT"
TIMEFRAME = "15m"
VOLUME_LOOKBACK = 20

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


def _format_number(value, decimals=2):
    if not numeric(value):
        return "Not available"

    return f"{float(value):,.{decimals}f}"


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


def _ensure_notification_tables(conn):
    """Persist one unique event per instrument/timeframe/candle."""

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mm_wma_macd_volume_events (
            event_id TEXT PRIMARY KEY,
            signal_id TEXT NOT NULL UNIQUE,
            action TEXT NOT NULL,
            candle_time BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )


# ---------------------------------------------------------------------
# STRICT EVENT VALIDATION
# ---------------------------------------------------------------------

def _validate_event(payload):
    payload = _json_payload(payload)

    if payload.get("notification_type") != "WMA_MACD_VOLUME":
        raise ValueError(
            "Only WMA_MACD_VOLUME events are accepted."
        )

    if payload.get("source") != "kite":
        raise ValueError("Only actual Kite data is accepted.")

    if payload.get("instrument") != SYMBOL:
        raise ValueError("Instrument must be NIFTY_FUT.")

    if payload.get("timeframe") != TIMEFRAME:
        raise ValueError("Timeframe must be 15m.")

    candle_time = payload.get("candle_time")

    if not isinstance(candle_time, int) or isinstance(candle_time, bool):
        raise ValueError("Completed candle timestamp is invalid.")

    names = (
        "previous_sma8",
        "previous_wma8",
        "sma8",
        "wma8",
        "previous_macd",
        "previous_macd_signal",
        "macd",
        "macd_signal",
        "volume",
        "average_volume",
    )

    values = {
        name: payload.get(name)
        for name in names
    }

    if not all(numeric(value) for value in values.values()):
        raise ValueError(
            "One or more indicator values are invalid."
        )

    if values["volume"] < 0 or values["average_volume"] < 0:
        raise ValueError("Volume values cannot be negative.")

    # WMA8 / SMA8 crossover verification.
    wma_bullish = (
        values["previous_wma8"] <= values["previous_sma8"]
        and values["wma8"] > values["sma8"]
    )

    wma_bearish = (
        values["previous_wma8"] >= values["previous_sma8"]
        and values["wma8"] < values["sma8"]
    )

    # MACD / Signal crossover verification.
    macd_bullish = (
        values["previous_macd"] <= values["previous_macd_signal"]
        and values["macd"] > values["macd_signal"]
    )

    macd_bearish = (
        values["previous_macd"] >= values["previous_macd_signal"]
        and values["macd"] < values["macd_signal"]
    )

    # Current candle volume must exceed previous 20-candle average.
    volume_confirmed = (
        values["volume"] > values["average_volume"]
    )

    # Payload flags must match independently calculated conditions.
    if payload.get("wma_bullish_cross") is not wma_bullish:
        raise ValueError(
            "WMA bullish crossover flag is inconsistent."
        )

    if payload.get("wma_bearish_cross") is not wma_bearish:
        raise ValueError(
            "WMA bearish crossover flag is inconsistent."
        )

    if payload.get("macd_bullish_cross") is not macd_bullish:
        raise ValueError(
            "MACD bullish crossover flag is inconsistent."
        )

    if payload.get("macd_bearish_cross") is not macd_bearish:
        raise ValueError(
            "MACD bearish crossover flag is inconsistent."
        )

    if payload.get("volume_confirmed") is not volume_confirmed:
        raise ValueError(
            "Volume confirmation flag is inconsistent."
        )

    bullish = (
        wma_bullish
        and macd_bullish
        and volume_confirmed
    )

    bearish = (
        wma_bearish
        and macd_bearish
        and volume_confirmed
    )

    if bullish:
        action = "CALL BUY"

    elif bearish:
        action = "PUT BUY"

    else:
        raise ValueError(
            "All three same-direction conditions are not satisfied."
        )

    if _normalize_action(payload.get("action")) != action:
        raise ValueError(
            "Signal action does not match the validated conditions."
        )

    lookback = payload.get("volume_lookback")

    if lookback != VOLUME_LOOKBACK:
        raise ValueError(
            "Volume average must use the previous 20 candles."
        )

    event_id = f"{SYMBOL}:{TIMEFRAME}:{candle_time}"

    return {
        "notification_type": "WMA_MACD_VOLUME",
        "source": "kite",
        "instrument": SYMBOL,
        "timeframe": TIMEFRAME,
        "candle_time": candle_time,
        "signal_time": payload.get("signal_time"),

        "previous_sma8": float(values["previous_sma8"]),
        "previous_wma8": float(values["previous_wma8"]),
        "sma8": float(values["sma8"]),
        "wma8": float(values["wma8"]),

        "previous_macd": float(values["previous_macd"]),
        "previous_macd_signal": float(
            values["previous_macd_signal"]
        ),
        "macd": float(values["macd"]),
        "macd_signal": float(values["macd_signal"]),

        "volume": float(values["volume"]),
        "average_volume": float(values["average_volume"]),
        "volume_lookback": VOLUME_LOOKBACK,

        "wma_bullish_cross": wma_bullish,
        "wma_bearish_cross": wma_bearish,
        "macd_bullish_cross": macd_bullish,
        "macd_bearish_cross": macd_bearish,
        "volume_confirmed": volume_confirmed,

        "action": action,
        "event_id": event_id,
    }


# ---------------------------------------------------------------------
# TELEGRAM MESSAGE
# ---------------------------------------------------------------------

def _signal_message(signal, signal_id=None):
    action = _normalize_action(signal.get("action"))

    if action not in ALLOWED_ACTIONS:
        raise ValueError("Unsupported notification action.")

    if action == "CALL BUY":
        heading = "🟢 BULLISH CONFIRMED: CALL BUY"
    else:
        heading = "🔴 BEARISH CONFIRMED: PUT BUY"

    return "\n".join([
        "━━━━━━━━━━━━━━━━━━━━",
        "📊 MARKETMIND AI",
        "🚨 3-CONDITION SIGNAL",
        "━━━━━━━━━━━━━━━━━━━━",
        "",
        heading,
        "",
        f"📌 Instrument: {SYMBOL}",
        f"⏱ Timeframe: {TIMEFRAME}",
        "",
        "📈 WMA8 / SMA8 CROSSOVER",
        f"• Previous WMA8: {_format_number(signal['previous_wma8'])}",
        f"• Previous SMA8: {_format_number(signal['previous_sma8'])}",
        f"• Current WMA8: {_format_number(signal['wma8'])}",
        f"• Current SMA8: {_format_number(signal['sma8'])}",
        "• Crossover: CONFIRMED",
        "",
        "📉 MACD CROSSOVER (12, 26, 9)",
        f"• MACD Line: {_format_number(signal['macd'], 4)}",
        f"• Signal Line: {_format_number(signal['macd_signal'], 4)}",
        "• Crossover: CONFIRMED",
        "",
        "📊 VOLUME CONFIRMATION",
        f"• Current Volume: {_format_number(signal['volume'], 0)}",
        f"• Previous 20 Candle Average: {_format_number(signal['average_volume'], 0)}",
        "• Volume: ABOVE AVERAGE",
        "",
        f"📍 Signal: {action}",
        f"🕒 Candle Time: {_format_signal_time(signal.get('signal_time'))}",
        f"🆔 Signal ID: {signal_id or signal.get('event_id')}",
        "",
        "ℹ️ Based on actual Kite completed 15-minute candles.",
        "⚠️ Review market conditions and risk before trading.",
        "━━━━━━━━━━━━━━━━━━━━",
    ])


# ---------------------------------------------------------------------
# EVENT DEDUPLICATION + POSTGRESQL OUTBOX
# ---------------------------------------------------------------------

def enqueue_wma_macd_volume_notification(payload):
    """Queue a fully validated crossover event only once per candle."""

    signal = _validate_event(payload)
    signal_id = str(uuid.uuid4())

    _signal_message(signal, signal_id)

    with get_db_connection() as conn:
        _ensure_notification_tables(conn)

        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            (signal["event_id"],),
        )

        inserted = conn.execute(
            """
            INSERT INTO mm_wma_macd_volume_events (
                event_id,
                signal_id,
                action,
                candle_time
            )
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (event_id) DO NOTHING
            RETURNING event_id
            """,
            (
                signal["event_id"],
                signal_id,
                signal["action"],
                signal["candle_time"],
            ),
        ).fetchone()

        if not inserted:
            log.info(
                "Duplicate candle event suppressed. EventID=%s",
                signal["event_id"],
            )
            return False

        signal["unique_id"] = signal_id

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
        "WMA+MACD+Volume event queued. Action=%s EventID=%s SignalID=%s",
        signal["action"],
        signal["event_id"],
        signal_id,
    )

    return True


def enqueue_wma_signal_notification(payload):
    return enqueue_wma_macd_volume_notification(payload)


def enqueue_signal_notification(signal: dict):
    return enqueue_wma_macd_volume_notification(signal)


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
# OUTBOX RETRY HELPERS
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
        "Telegram outbox retry scheduled. SignalID=%s Reason=%s",
        signal_id,
        reason or "Delivery pending",
    )


def _mark_outbox_discarded(signal_id, reason):
    """Mark an invalid/legacy event as processed without NULL timestamps."""

    with get_db_connection() as conn:
        conn.execute(
            """
            UPDATE mm_signal_outbox
            SET status = 'sent',
                next_attempt_at = NOW(),
                completed_at = NOW()
            WHERE signal_id = %s
            """,
            (signal_id,),
        )

    log.warning(
        "Outbox item discarded. SignalID=%s Reason=%s",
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

    if payload.get("notification_type") != "WMA_MACD_VOLUME":
        _mark_outbox_discarded(
            signal_id,
            "Legacy or unsupported notification payload",
        )
        return True

    try:
        signal = _validate_event(payload)
        body = _signal_message(signal, signal_id)

    except Exception as exc:
        _mark_outbox_discarded(
            signal_id,
            f"Invalid crossover event: {str(exc)[:200]}",
        )
        return True

    # Load Telegram recipients from Google Sheets.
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
                "Telegram delivery successful. SignalID=%s DeliveryID=%s",
                signal_id,
                item["id"],
            )

        except Exception as exc:
            log.exception(
                "Telegram delivery failed. DeliveryID=%s",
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

        # IMPORTANT:
        # mm_signal_outbox.next_attempt_at is NOT NULL.
        # Never assign NULL to this column.
        conn.execute(
            """
            UPDATE mm_signal_outbox
            SET status = %s,
                next_attempt_at = CASE
                    WHEN %s = 0 THEN NOW()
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
        "Telegram outbox processing completed. SignalID=%s Remaining=%s",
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

        log.info("WMA+MACD+Volume Telegram worker started.")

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
                log.exception("Notification worker cycle failed.")
                worked = False

            self._stop.wait(3 if worked else 8)


notification_worker = NotificationWorker()

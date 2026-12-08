
"""PostgreSQL outbox + Google Sheets Telegram recipient delivery.

Supported notifications:
    CALL BUY
    PUT BUY

Other actions are intentionally rejected.

Features:
    - PostgreSQL transactional outbox
    - Google Sheets Telegram recipients
    - PostgreSQL identity mirror for delivery foreign keys
    - Duplicate signal prevention
    - Per-user delivery deduplication
    - Automatic retry
    - Professional Telegram signal message
    - Actual data only; no fabricated targets or stop losses
"""

import json
import logging
import threading

from datetime import datetime
from zoneinfo import ZoneInfo

from .database import get_db_connection
from .user_excel_store import get_all_telegram_users
from .telegram_service import send_telegram_message


log = logging.getLogger("marketmind.notifications")

IST = ZoneInfo("Asia/Kolkata")

ALLOWED_ACTIONS = {
    "CALL BUY",
    "PUT BUY",
}

# Deliberately invalid as a real password hash.
# Google Sheets remains the authentication credential source.
MIRROR_PASSWORD_SENTINEL = "!GOOGLE_SHEETS_AUTH_ONLY_NO_LOGIN!"


# ---------------------------------------------------------------------
# GENERAL HELPERS
# ---------------------------------------------------------------------

def _get_value(data, *keys, default=None):
    """Return the first available non-empty dictionary value."""

    if not isinstance(data, dict):
        return default

    for key in keys:
        value = data.get(key)

        if value is not None and str(value).strip():
            return value

    return default


def _display(value, default="Not available"):
    """Convert a value into safe display text."""

    if value is None:
        return default

    result = str(value).strip()

    if not result or result.lower() in (
        "none",
        "null",
        "nan",
        "n/a",
    ):
        return default

    return result


def _format_number(value, decimals=2):
    """Format a real numeric value without inventing missing values."""

    if value is None:
        return "Not available"

    if isinstance(value, bool):
        return "Not available"

    try:
        number = float(value)

        if number != number or number in (float("inf"), float("-inf")):
            return "Not available"

        return f"{number:,.{decimals}f}"

    except (TypeError, ValueError, OverflowError):
        return _display(value)


def _normalize_action(value):
    """Normalize action names into a consistent format."""

    if value is None:
        return None

    action = str(value).strip().upper()
    action = action.replace("_", " ")
    action = " ".join(action.split())

    return action or None


def _signal_action(signal):
    """Read action from supported signal payload fields."""

    return _normalize_action(
        _get_value(
            signal,
            "action",
            "signal",
            "recommendation",
            "trade_action",
        )
    )


def _normalize_signal(signal, signal_id=None):
    """Normalize the notification payload."""

    if isinstance(signal, str):
        try:
            signal = json.loads(signal)
        except (ValueError, TypeError):
            signal = {}

    if not isinstance(signal, dict):
        signal = {}

    signal = dict(signal)

    unique_id = signal_id or _get_value(
        signal,
        "unique_id",
        "signal_id",
        "id",
    )

    symbol = _get_value(
        signal,
        "trading_symbol",
        "tradingsymbol",
        "tradingSymbol",
        "instrument_symbol",
        "kite_symbol",
        "option_symbol",
        "symbol",
    )

    action = _signal_action(signal)

    if unique_id is not None:
        signal["unique_id"] = str(unique_id)

    if symbol is not None:
        signal["trading_symbol"] = str(symbol)

    if action is not None:
        signal["action"] = action

    return signal


def _signal_is_allowed(signal):
    """Only CALL BUY and PUT BUY may enter the notification outbox."""

    action = _signal_action(signal)

    return action in ALLOWED_ACTIONS


# ---------------------------------------------------------------------
# SIGNAL DATA EXTRACTION
# ---------------------------------------------------------------------

def _get_execution(signal):
    execution = signal.get("execution")

    return execution if isinstance(execution, dict) else {}


def _get_first_leg(signal):
    execution = _get_execution(signal)
    legs = execution.get("legs")

    if isinstance(legs, list) and legs:
        if isinstance(legs[0], dict):
            return legs[0]

    return {}


def _get_strike(signal):
    leg = _get_first_leg(signal)

    return _get_value(
        signal,
        "strike",
        "strike_price",
        default=_get_value(leg, "strike"),
    )


def _get_option_type(signal):
    leg = _get_first_leg(signal)

    option_type = _get_value(
        signal,
        "option_type",
        "instrument_type",
        "type",
        default=_get_value(leg, "type"),
    )

    if option_type is None:
        return None

    option_type = str(option_type).upper().strip()

    if option_type == "CE":
        return "CE (CALL)"

    if option_type == "PE":
        return "PE (PUT)"

    return option_type


def _get_option_ltp(signal):
    leg = _get_first_leg(signal)

    return _get_value(
        signal,
        "option_ltp",
        "initial_ltp",
        "entry_ltp",
        "ltp",
        "last_price",
        default=_get_value(leg, "ltp"),
    )


def _get_entry(signal):
    leg = _get_first_leg(signal)

    # An execution-plan BUY leg's price is the actual quoted ask.
    # It is not represented as an LTP.
    return _get_value(
        signal,
        "entry_price",
        "entry",
        "entry_ltp",
        "initial_ltp",
        default=_get_value(leg, "price"),
    )


def _get_confirmation_factors(signal):
    """Return only checks explicitly marked as passed."""

    checks = signal.get("checks")

    if not isinstance(checks, list):
        return []

    confirmed = []

    for check in checks:
        if not isinstance(check, dict):
            continue

        if check.get("passed") is True:
            name = _display(
                check.get("name"),
                default="",
            )

            if name:
                confirmed.append(name)

    return confirmed


def _get_signal_time(signal):
    """Return the supplied signal timestamp, if available."""

    value = _get_value(
        signal,
        "signal_time",
        "created_at",
        "timestamp",
        "time",
        "generated_at",
    )

    if value is None:
        return None

    try:
        if isinstance(value, (int, float)):
            timestamp = datetime.fromtimestamp(
                float(value),
                tz=IST,
            )
            return timestamp.strftime("%d-%m-%Y %I:%M:%S %p IST")

        text_value = str(value).strip()

        parsed = datetime.fromisoformat(
            text_value.replace("Z", "+00:00")
        )

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=IST)
        else:
            parsed = parsed.astimezone(IST)

        return parsed.strftime("%d-%m-%Y %I:%M:%S %p IST")

    except (ValueError, TypeError, OverflowError, OSError):
        return _display(value)


# ---------------------------------------------------------------------
# TELEGRAM MESSAGE
# ---------------------------------------------------------------------

def _signal_message(signal, signal_id=None):
    """Build a professional CALL BUY / PUT BUY Telegram message."""

    signal = _normalize_signal(signal, signal_id)

    action = _signal_action(signal)

    if action not in ALLOWED_ACTIONS:
        raise ValueError(
            f"Unsupported Telegram signal action: {action}"
        )

    execution = _get_execution(signal)

    market = _get_value(
        signal,
        "market",
        "index",
        "underlying",
        "underlying_symbol",
        default="NIFTY",
    )

    symbol = _get_value(
        signal,
        "trading_symbol",
        "tradingsymbol",
        "option_symbol",
        "symbol",
    )

    expiry = _get_value(
        signal,
        "expiry",
        "expiry_date",
        "selected_expiry",
    )

    strike = _get_strike(signal)
    option_type = _get_option_type(signal)

    option_ltp = _get_option_ltp(signal)
    entry = _get_entry(signal)

    target = _get_value(
        signal,
        "target",
        "target_price",
        "target_ltp",
        "take_profit",
    )

    stop_loss = _get_value(
        signal,
        "stop_loss",
        "stoploss",
        "sl",
        "stop_loss_price",
    )

    score = _get_value(
        signal,
        "score",
        "final_score",
    )

    base_score = _get_value(
        signal,
        "base_score",
    )

    risk_fit = _get_value(
        signal,
        "risk_fit_pct",
        "risk_fit",
    )

    lot_size = _get_value(
        signal,
        "lot_size",
        default=execution.get("lot_size"),
    )

    signal_time = _get_signal_time(signal)

    if signal_time is None:
        signal_time = datetime.now(IST).strftime(
            "%d-%m-%Y %I:%M:%S %p IST"
        )
        time_label = "Notification Time"
    else:
        time_label = "Signal Time"

    signal_id = _display(
        signal.get("unique_id"),
    )

    # Confirmation factors: only passed checks are displayed.
    confirmations = _get_confirmation_factors(signal)

    if confirmations:
        confirmation_text = "\n".join(
            f"  ✅ {name}"
            for name in confirmations[:12]
        )
    else:
        confirmation_text = "  No confirmed factors supplied"

    # Use actual option contract symbol where available.
    if not symbol:
        leg = _get_first_leg(signal)
        symbol = _get_value(
            leg,
            "symbol",
            default="Not available",
        )

    fields = [
        "━━━━━━━━━━━━━━━━━━━━",
        "📊 MARKETMIND AI",
        "🚨 NEW TRADING SIGNAL",
        "━━━━━━━━━━━━━━━━━━━━",
        "",
        f"📌 Action: {action}",
        f"📈 Market: {_display(market)}",
        f"🔹 Symbol: {_display(symbol)}",
        f"📅 Expiry: {_display(expiry)}",
        f"🎯 Strike: {_display(strike)}",
        f"📄 Option Type: {_display(option_type)}",
        "",
        "💰 PRICE DETAILS",
        f"• Option LTP: {_format_number(option_ltp)}",
        f"• Entry Price: {_format_number(entry)}",
        f"• Target: {_format_number(target)}",
        f"• Stop Loss: {_format_number(stop_loss)}",
        "",
        "📊 SETUP SCORE",
        f"• Final Score: {_format_number(score)}%",
        f"• Base Score: {_format_number(base_score)}%",
        f"• Risk Fit: {_format_number(risk_fit)}%",
        f"• Lot Size: {_display(lot_size)}",
        "",
        "✅ CONFIRMATION FACTORS",
        confirmation_text,
        "",
        "🕒 " + time_label + ": " + signal_time,
        f"🆔 Signal ID: {signal_id}",
        "",
        "⚠️ Educational signal only.",
        "Review market conditions and risk before trading.",
        "━━━━━━━━━━━━━━━━━━━━",
    ]

    return "\n".join(fields)


# ---------------------------------------------------------------------
# OUTBOX INSERTION
# ---------------------------------------------------------------------

def enqueue_signal_notification(signal: dict):
    """Queue only valid CALL BUY / PUT BUY signals.

    The database unique constraint on signal_id prevents duplicate events.
    """

    if not isinstance(signal, dict):
        raise ValueError(
            "Signal notification payload must be a dictionary."
        )

    signal = _normalize_signal(signal)

    action = _signal_action(signal)

    if action not in ALLOWED_ACTIONS:
        log.info(
            "Notification ignored. Unsupported action=%s",
            action,
        )
        return False

    signal_id = signal.get("unique_id")

    if not signal_id:
        raise ValueError(
            "Cannot enqueue notification: signal unique_id is missing."
        )

    # Validate that the message can be built before inserting it.
    _signal_message(signal, signal_id)

    with get_db_connection() as conn:
        result = conn.execute(
            """
            INSERT INTO mm_signal_outbox(
                signal_id,
                payload,
                status,
                created_at
            )
            VALUES (
                %s,
                %s::jsonb,
                'pending',
                NOW()
            )
            ON CONFLICT (signal_id) DO NOTHING
            RETURNING signal_id
            """,
            (
                str(signal_id),
                json.dumps(signal, default=str),
            ),
        ).fetchone()

    if result:
        log.info(
            "Signal notification queued. SignalID=%s Action=%s",
            signal_id,
            action,
        )
        return True

    log.info(
        "Duplicate signal ignored. SignalID=%s",
        signal_id,
    )

    return False


# ---------------------------------------------------------------------
# GOOGLE SHEETS USERS -> POSTGRESQL IDENTITY MIRROR
# ---------------------------------------------------------------------

def _sync_google_sheet_users_to_pg(users):
    """Maintain the PostgreSQL identity mirror for delivery foreign keys.

    Google Sheets remains the authentication source.

    Existing PostgreSQL user IDs are preserved by matching phone numbers.
    """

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
                INSERT INTO mm_users(
                    full_name,
                    email,
                    phone,
                    password_hash,
                    email_verified,
                    phone_verified,
                    telegram_verified,
                    is_active
                )
                VALUES (
                    %s,
                    %s,
                    %s,
                    %s,
                    FALSE,
                    FALSE,
                    TRUE,
                    TRUE
                )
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

            if not row:
                continue

            item = dict(user)
            item["_pg_user_id"] = int(row["id"])

            mapped.append(item)

    return mapped


# ---------------------------------------------------------------------
# OUTBOX DELIVERY
# ---------------------------------------------------------------------

def _deliver_one():
    """Deliver one outbox event to eligible Telegram recipients."""

    # Claim one event.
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
            FOR UPDATE SKIP LOCKED
            LIMIT 1
            """
        ).fetchone()

        if not event:
            return False

        signal_id = str(event["signal_id"])
        payload = event["payload"]

        conn.execute(
            """
            UPDATE mm_signal_outbox
            SET status = 'processing',
                attempts = attempts + 1
            WHERE signal_id = %s
            """,
            (signal_id,),
        )

    signal = _normalize_signal(
        payload,
        signal_id,
    )

    # Safety check: old pending outbox records must not send SELL/HOLD.
    if not _signal_is_allowed(signal):

        log.warning(
            "Unsupported old outbox signal discarded. SignalID=%s Action=%s",
            signal_id,
            _signal_action(signal),
        )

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

        return True

    body = _signal_message(
        signal,
        signal_id,
    )

    # Get Telegram users from Google Sheets.
    users = get_all_telegram_users()

    recipients = _sync_google_sheet_users_to_pg(users)

    # Create one delivery row per recipient.
    with get_db_connection() as conn:

        for user in recipients:

            conn.execute(
                """
                INSERT INTO mm_notification_deliveries(
                    signal_id,
                    user_id,
                    channel,
                    destination,
                    status
                )
                VALUES (
                    %s,
                    %s,
                    'telegram',
                    %s,
                    'pending'
                )
                ON CONFLICT (
                    signal_id,
                    user_id,
                    channel
                ) DO NOTHING
                """,
                (
                    signal_id,
                    int(user["_pg_user_id"]),
                    str(user["telegram_chat_id"]),
                ),
            )

    # Fetch pending deliveries.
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

    # Deliver Telegram messages.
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
                "Telegram notification delivery failed. DeliveryID=%s",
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
                    (
                        str(exc)[:1000],
                        item["id"],
                    ),
                )

    # Check whether any delivery still needs retry.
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
                    ELSE completed_at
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
        "Outbox processing completed. SignalID=%s Remaining=%s",
        signal_id,
        remaining,
    )

    return True


# ---------------------------------------------------------------------
# BACKGROUND NOTIFICATION WORKER
# ---------------------------------------------------------------------

class NotificationWorker:
    """Background worker for PostgreSQL Telegram notification outbox."""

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

        log.info(
            "Telegram notification worker started."
        )

    def stop(self):

        self._stop.set()

        if self._thread:
            self._thread.join(timeout=10)

        log.info(
            "Telegram notification worker stopped."
        )

    def _run(self):

        while not self._stop.is_set():

            try:
                worked = _deliver_one()

            except Exception:

                log.exception(
                    "Telegram notification worker cycle failed"
                )

                worked = False

            self._stop.wait(
                3 if worked else 8
            )


# ---------------------------------------------------------------------
# SINGLE WORKER INSTANCE
# ---------------------------------------------------------------------

notification_worker = NotificationWorker()

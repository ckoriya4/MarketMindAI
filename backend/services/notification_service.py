
"""PostgreSQL outbox + Google Sheets Telegram recipient delivery.

Supported notifications:
    CALL BUY
    PUT BUY

Notifications are sent only:
    - For the first valid CALL BUY / PUT BUY signal per market.
    - When the action changes from CALL BUY to PUT BUY.
    - When the action changes from PUT BUY to CALL BUY.

Repeated same-action signals are suppressed using PostgreSQL state.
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

MIRROR_PASSWORD_SENTINEL = "!GOOGLE_SHEETS_AUTH_ONLY_NO_LOGIN!"


# ---------------------------------------------------------------------
# GENERAL HELPERS
# ---------------------------------------------------------------------

def _get_value(data, *keys, default=None):
    if not isinstance(data, dict):
        return default

    for key in keys:
        value = data.get(key)

        if value is not None and str(value).strip():
            return value

    return default


def _display(value, default="Not available"):
    if value is None:
        return default

    result = str(value).strip()

    if not result or result.lower() in (
        "none", "null", "nan", "n/a", "not available"
    ):
        return default

    return result


def _format_number(value, decimals=2):
    if value is None or isinstance(value, bool):
        return "Not available"

    try:
        number = float(value)

        if number != number or number in (
            float("inf"), float("-inf")
        ):
            return "Not available"

        return f"{number:,.{decimals}f}"

    except (TypeError, ValueError, OverflowError):
        return _display(value)


def _format_percent(value):
    formatted = _format_number(value)

    if formatted == "Not available":
        return formatted

    return f"{formatted}%"


def _normalize_action(value):
    if value is None:
        return None

    action = str(value).strip().upper()
    action = action.replace("_", " ")
    action = " ".join(action.split())

    return action or None


def _signal_action(signal):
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
    if isinstance(signal, str):
        try:
            signal = json.loads(signal)
        except (ValueError, TypeError):
            signal = {}

    if not isinstance(signal, dict):
        signal = {}

    signal = dict(signal)

    unique_id = signal_id or _get_value(
        signal, "unique_id", "signal_id", "id"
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
    return _signal_action(signal) in ALLOWED_ACTIONS


def _get_market(signal):
    """Return the market key used to track action changes."""

    market = _get_value(
        signal,
        "market",
        "index",
        "underlying",
        "underlying_symbol",
        default="NIFTY",
    )

    return str(market).strip().upper()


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

    return _get_value(
        signal,
        "entry_price",
        "entry",
        "entry_ltp",
        "initial_ltp",
        default=_get_value(leg, "price"),
    )


def _get_confirmation_factors(signal):
    """Display only explicitly confirmed factors."""

    confirmed = []
    checks = signal.get("checks")

    if isinstance(checks, list):
        for check in checks:
            if not isinstance(check, dict):
                continue

            if check.get("passed") is True:
                name = _display(check.get("name"), default="")

                if name and name not in confirmed:
                    confirmed.append(name)

    # Include WMA only when the payload explicitly supplies it.
    wma = _get_value(
        signal,
        "wma_signal",
        "wma_status",
        "wma_confirmation",
        "wma",
    )

    if isinstance(wma, dict):
        wma = _get_value(
            wma,
            "signal",
            "status",
            "direction",
            "trend",
        )

    if wma is not None:
        wma_text = _display(wma, default="")

        if wma_text:
            wma_label = f"WMA: {wma_text}"

            if wma_label not in confirmed:
                confirmed.append(wma_label)

    return confirmed


def _get_signal_time(signal):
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
            return timestamp.strftime(
                "%d-%m-%Y %I:%M:%S %p IST"
            )

        parsed = datetime.fromisoformat(
            str(value).strip().replace("Z", "+00:00")
        )

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=IST)
        else:
            parsed = parsed.astimezone(IST)

        return parsed.strftime(
            "%d-%m-%Y %I:%M:%S %p IST"
        )

    except (ValueError, TypeError, OverflowError, OSError):
        return _display(value)


# ---------------------------------------------------------------------
# TELEGRAM MESSAGE
# ---------------------------------------------------------------------

def _signal_message(signal, signal_id=None):
    signal = _normalize_signal(signal, signal_id)

    action = _signal_action(signal)

    if action not in ALLOWED_ACTIONS:
        raise ValueError(
            f"Unsupported Telegram signal action: {action}"
        )

    execution = _get_execution(signal)

    market = _get_market(signal)

    symbol = _get_value(
        signal,
        "trading_symbol",
        "tradingsymbol",
        "option_symbol",
        "symbol",
    )

    if not symbol:
        symbol = _get_value(
            _get_first_leg(signal),
            "symbol",
            default="Not available",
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

    score = _get_value(signal, "score", "final_score")
    base_score = _get_value(signal, "base_score")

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

    signal_id = _display(signal.get("unique_id"))

    confirmations = _get_confirmation_factors(signal)

    if confirmations:
        confirmation_text = "\n".join(
            f"  ✅ {name}"
            for name in confirmations[:12]
        )
    else:
        confirmation_text = "  No confirmed factors supplied"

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
    ]

    # Hide Target when no actual target value exists.
    if _display(target) != "Not available":
        fields.append(
            f"• Target: {_format_number(target)}"
        )

    # Hide Stop Loss when no actual stop-loss value exists.
    if _display(stop_loss) != "Not available":
        fields.append(
            f"• Stop Loss: {_format_number(stop_loss)}"
        )

    fields.extend([
        "",
        "📊 SETUP SCORE",
        f"• Final Score: {_format_percent(score)}",
        f"• Base Score: {_format_percent(base_score)}",
        f"• Risk Fit: {_format_percent(risk_fit)}",
        f"• Lot Size: {_display(lot_size)}",
        "",
        "✅ CONFIRMATION FACTORS",
        confirmation_text,
        "",
        f"🕒 {time_label}: {signal_time}",
        f"🆔 Signal ID: {signal_id}",
        "",
        "⚠️ Educational signal only.",
        "Review market conditions and risk before trading.",
        "━━━━━━━━━━━━━━━━━━━━",
    ])

    return "\n".join(fields)


# ---------------------------------------------------------------------
# SIGNAL ACTION CHANGE TRACKER
# ---------------------------------------------------------------------

def _ensure_signal_state_table(conn):
    """Create persistent per-market action state table if required."""

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mm_notification_signal_state (
            market TEXT PRIMARY KEY,
            last_action TEXT NOT NULL,
            last_signal_id TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )


def _action_changed(conn, market, action, signal_id):
    """Return True only for the first action or a CALL/PUT transition.

    Repeated CALL BUY -> CALL BUY and PUT BUY -> PUT BUY
    are suppressed.

    PostgreSQL UPSERT makes the state transition atomic.
    """

    result = conn.execute(
        """
        INSERT INTO mm_notification_signal_state (
            market,
            last_action,
            last_signal_id,
            updated_at
        )
        VALUES (%s, %s, %s, NOW())

        ON CONFLICT (market)
        DO UPDATE SET
            last_action = EXCLUDED.last_action,
            last_signal_id = EXCLUDED.last_signal_id,
            updated_at = NOW()

        WHERE mm_notification_signal_state.last_action
              IS DISTINCT FROM EXCLUDED.last_action

        RETURNING last_action
        """,
        (
            market,
            action,
            str(signal_id),
        ),
    ).fetchone()

    return result is not None


# ---------------------------------------------------------------------
# OUTBOX INSERTION
# ---------------------------------------------------------------------

def enqueue_signal_notification(signal: dict):
    """Queue only first or changed CALL BUY / PUT BUY signals."""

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

    # Validate message before writing to database.
    _signal_message(signal, signal_id)

    market = _get_market(signal)

    with get_db_connection() as conn:

        _ensure_signal_state_table(conn)

        # Prevent an already queued signal ID from changing state.
        existing = conn.execute(
            """
            SELECT signal_id
            FROM mm_signal_outbox
            WHERE signal_id = %s
            """,
            (str(signal_id),),
        ).fetchone()

        if existing:
            log.info(
                "Duplicate signal ID ignored. SignalID=%s",
                signal_id,
            )
            return False

        # First signal or actual CALL/PUT transition only.
        changed = _action_changed(
            conn,
            market,
            action,
            signal_id,
        )

        if not changed:
            log.info(
                "Same action suppressed. Market=%s Action=%s SignalID=%s",
                market,
                action,
                signal_id,
            )
            return False

        conn.execute(
            """
            INSERT INTO mm_signal_outbox (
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
            """,
            (
                str(signal_id),
                json.dumps(signal, default=str),
            ),
        )

    log.info(
        "Action transition queued. Market=%s Action=%s SignalID=%s",
        market,
        action,
        signal_id,
    )

    return True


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
    """Deliver one queued signal to Telegram recipients."""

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

    signal = _normalize_signal(payload, signal_id)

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

    body = _signal_message(signal, signal_id)

    users = get_all_telegram_users()
    recipients = _sync_google_sheet_users_to_pg(users)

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

        log.info("Telegram notification worker started.")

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
                log.exception(
                    "Telegram notification worker cycle failed"
                )
                worked = False

            self._stop.wait(3 if worked else 8)


notification_worker = NotificationWorker()

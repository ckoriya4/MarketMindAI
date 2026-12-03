
import json
import threading
import logging

from .database import get_user_db_connection
from .telegram_service import send_telegram_message


log = logging.getLogger("marketmind.notifications")


# =========================================================
# SAFE FIELD HELPERS
# =========================================================

def _get_value(data, *keys, default=None):
    """
    Return the first non-empty value from possible field names.
    """

    if not isinstance(data, dict):
        return default

    for key in keys:
        value = data.get(key)

        if value is not None and str(value).strip():
            return value

    return default


def _display(value, default="Not available"):
    """
    Format missing values safely.
    """

    if value is None:
        return default

    result = str(value).strip()

    if not result or result.lower() in ("none", "null", "nan"):
        return default

    return result


def _normalize_signal(signal, signal_id=None):
    """
    Normalize signal fields before sending Telegram notification.
    """

    if isinstance(signal, str):
        try:
            signal = json.loads(signal)
        except (ValueError, TypeError):
            signal = {}

    if not isinstance(signal, dict):
        signal = {}

    signal = dict(signal)

    # Always prefer the database outbox ID.
    unique_id = (
        signal_id
        or _get_value(
            signal,
            "unique_id",
            "signal_id",
            "id",
        )
    )

    # Trading symbol may be stored under different names.
    trading_symbol = _get_value(
        signal,
        "trading_symbol",
        "tradingsymbol",
        "tradingSymbol",
        "instrument_symbol",
        "kite_symbol",
        "option_symbol",
        "symbol",
    )

    # Store normalized fields.
    if unique_id is not None:
        signal["unique_id"] = str(unique_id)

    if trading_symbol is not None:
        signal["trading_symbol"] = str(trading_symbol)

    return signal


# =========================================================
# SIGNAL MESSAGE
# =========================================================

def _signal_message(signal, signal_id=None):
    """
    Build Telegram message with guaranteed signal ID
    and all available signal details.
    """

    signal = _normalize_signal(signal, signal_id)

    unique_id = _display(
        signal.get("unique_id")
    )

    trading_symbol = _display(
        signal.get("trading_symbol")
    )

    action = _display(
        _get_value(signal, "action", "signal", "recommendation")
    )

    score = _display(
        _get_value(signal, "score", "final_score")
    )

    base_score = _display(
        _get_value(signal, "base_score")
    )

    expiry = _display(
        _get_value(signal, "expiry", "expiry_date")
    )

    strike = _display(
        _get_value(signal, "strike", "strike_price")
    )

    option_type = _display(
        _get_value(signal, "option_type", "instrument_type")
    )

    initial_ltp = _display(
        _get_value(
            signal,
            "initial_ltp",
            "entry_ltp",
            "ltp",
            "price",
        )
    )

    oi = _display(
        _get_value(signal, "oi", "total_oi")
    )

    oi_change = _display(
        _get_value(signal, "oi_change")
    )

    oi_change_pct = _display(
        _get_value(signal, "oi_change_pct")
    )

    fields = [
        "📊 MARKETMIND AI - NEW SIGNAL",
        "",
        f"Signal ID: {unique_id}",
        f"Symbol: {trading_symbol}",
        "",
        f"Action: {action}",
        f"Score: {score}%",
        f"Base Score: {base_score}%",
        "",
        f"Expiry: {expiry}",
        f"Strike: {strike} {option_type}",
        f"Initial LTP: {initial_ltp}",
        "",
        f"OI: {oi}",
        f"OI Change: {oi_change} ({oi_change_pct}%)",
        "",
        "Educational signal only; not investment advice.",
    ]

    if unique_id == "Not available":
        log.warning(
            "Signal ID missing from notification payload."
        )

    if trading_symbol == "Not available":
        log.warning(
            "Trading symbol missing from notification payload. "
            "Available fields: %s",
            list(signal.keys()),
        )

    return "\n".join(fields)


# =========================================================
# ADD SIGNAL TO OUTBOX
# =========================================================

def enqueue_signal_notification(signal: dict):
    """
    Persist one notification event after successful Excel write.
    Duplicate unique_id is ignored.
    """

    if not isinstance(signal, dict):
        raise ValueError("Signal notification payload must be a dictionary.")

    signal = _normalize_signal(signal)

    signal_id = signal.get("unique_id")

    if not signal_id:
        raise ValueError(
            "Cannot enqueue notification: signal unique_id is missing."
        )

    # Keep canonical ID in JSON payload as well.
    signal["unique_id"] = str(signal_id)

    with get_user_db_connection() as conn:
        conn.execute(
            """
            INSERT INTO mm_signal_outbox(
                signal_id,
                payload,
                status,
                created_at
            )
            VALUES (%s, %s::jsonb, 'pending', NOW())
            ON CONFLICT (signal_id) DO NOTHING
            """,
            (
                str(signal_id),
                json.dumps(signal, default=str),
            ),
        )

    log.info(
        "Signal notification queued. SignalID=%s Symbol=%s",
        signal_id,
        signal.get("trading_symbol", "Not available"),
    )


# =========================================================
# PROCESS ONE SIGNAL
# TELEGRAM ONLY
# =========================================================

def _deliver_one():

    # -----------------------------------------------------
    # CLAIM ONE OUTBOX EVENT
    # -----------------------------------------------------

    with get_user_db_connection() as conn:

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

    # -----------------------------------------------------
    # BUILD MESSAGE
    # -----------------------------------------------------

    signal = _normalize_signal(
        payload,
        signal_id=signal_id,
    )

    body = _signal_message(
        signal,
        signal_id=signal_id,
    )

    # -----------------------------------------------------
    # CREATE TELEGRAM DELIVERY ROWS ONLY
    # -----------------------------------------------------

    with get_user_db_connection() as conn:

        conn.execute(
            """
            INSERT INTO mm_notification_deliveries(
                signal_id,
                user_id,
                channel,
                destination,
                status
            )
            SELECT
                %s,
                u.id,
                'telegram',
                t.chat_id,
                'pending'
            FROM mm_users u
            INNER JOIN mm_user_telegram t
                ON t.user_id = u.id
            WHERE u.is_active = TRUE
              AND u.telegram_verified = TRUE
            ON CONFLICT (
                signal_id,
                user_id,
                channel
            ) DO NOTHING
            """,
            (signal_id,),
        )

    # -----------------------------------------------------
    # LOAD PENDING TELEGRAM DELIVERIES
    # -----------------------------------------------------

    with get_user_db_connection() as conn:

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

    # -----------------------------------------------------
    # SEND TELEGRAM NOTIFICATIONS
    # -----------------------------------------------------

    for item in deliveries:

        try:

            send_telegram_message(
                int(item["destination"]),
                body,
            )

            with get_user_db_connection() as conn:
                conn.execute(
                    """
                    UPDATE mm_notification_deliveries
                    SET status = 'sent',
                        sent_at = NOW(),
                        last_error = NULL
                    WHERE id = %s
                    """,
                    (item["id"],),
                )

            log.info(
                "Telegram signal notification sent. "
                "DeliveryID=%s SignalID=%s Symbol=%s",
                item["id"],
                signal_id,
                signal.get("trading_symbol", "Not available"),
            )

        except Exception as exc:

            log.exception(
                "Telegram notification delivery failed: %s",
                item["id"],
            )

            with get_user_db_connection() as conn:
                conn.execute(
                    """
                    UPDATE mm_notification_deliveries
                    SET status = 'retry',
                        attempts = attempts + 1,
                        last_error = %s,
                        next_attempt_at =
                            NOW() + INTERVAL '2 minutes'
                    WHERE id = %s
                    """,
                    (
                        str(exc)[:1000],
                        item["id"],
                    ),
                )

    # -----------------------------------------------------
    # UPDATE SIGNAL STATUS
    # -----------------------------------------------------

    with get_user_db_connection() as conn:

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
                    WHEN %s = 0 THEN NOW()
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

    return True


# =========================================================
# BACKGROUND NOTIFICATION WORKER
# =========================================================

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

            self._stop.wait(
                3 if worked else 8
            )


notification_worker = NotificationWorker()

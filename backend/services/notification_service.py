
import json
import threading
import logging

from .database import get_user_db_connection
from .telegram_service import send_telegram_message


log = logging.getLogger("marketmind.notifications")


# =========================================================
# SIGNAL MESSAGE
# =========================================================

def _signal_message(signal):
    fields = [
        "MarketMind AI - New Signal",
        f"Signal: {signal.get('action')}",
        f"Score: {signal.get('score')}%",
        f"Base Score: {signal.get('base_score')}%",
        f"Expiry: {signal.get('expiry')}",
        (
            f"Strike: {signal.get('strike')} "
            f"{signal.get('option_type')}"
        ),
        f"Symbol: {signal.get('trading_symbol')}",
        f"Initial LTP: {signal.get('initial_ltp')}",
        f"OI: {signal.get('oi')}",
        (
            f"OI Change: {signal.get('oi_change')} "
            f"({signal.get('oi_change_pct')}%)"
        ),
        f"Signal ID: {signal.get('unique_id')}",
        "Educational signal only; not investment advice.",
    ]

    return "\n".join(str(x) for x in fields)


# =========================================================
# ADD SIGNAL TO OUTBOX
# =========================================================

def enqueue_signal_notification(signal: dict):
    """
    Persist one notification event after successful Excel write.
    Duplicate unique_id is ignored.
    """

    signal_id = str(signal["unique_id"])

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
                signal_id,
                json.dumps(signal, default=str),
            ),
        )


# =========================================================
# PROCESS ONE SIGNAL
# TELEGRAM ONLY
# =========================================================

def _deliver_one():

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

        signal_id = event["signal_id"]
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

    body = _signal_message(payload)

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
                "Telegram signal notification sent. DeliveryID=%s",
                item["id"],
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

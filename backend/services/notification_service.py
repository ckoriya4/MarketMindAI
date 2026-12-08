"""PostgreSQL outbox + Google Sheets Telegram recipient delivery."""
import json
import logging
import threading

from .database import get_db_connection
from .user_excel_store import get_all_telegram_users
from .telegram_service import send_telegram_message

log = logging.getLogger("marketmind.notifications")
# This is deliberately not a valid password hash. Google Sheets remains the
# credential source; the PostgreSQL row is a compatibility identity mirror
# required by the existing mm_notification_deliveries.user_id foreign key.
MIRROR_PASSWORD_SENTINEL = "!GOOGLE_SHEETS_AUTH_ONLY_NO_LOGIN!"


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
    return default if not result or result.lower() in ("none", "null", "nan") else result


def _normalize_signal(signal, signal_id=None):
    if isinstance(signal, str):
        try:
            signal = json.loads(signal)
        except (ValueError, TypeError):
            signal = {}
    if not isinstance(signal, dict):
        signal = {}
    signal = dict(signal)
    unique_id = signal_id or _get_value(signal, "unique_id", "signal_id", "id")
    symbol = _get_value(signal, "trading_symbol", "tradingsymbol", "tradingSymbol",
                        "instrument_symbol", "kite_symbol", "option_symbol", "symbol")
    if unique_id is not None:
        signal["unique_id"] = str(unique_id)
    if symbol is not None:
        signal["trading_symbol"] = str(symbol)
    return signal


def _signal_message(signal, signal_id=None):
    signal = _normalize_signal(signal, signal_id)
    fields = [
        "📊 MARKETMIND AI - NEW SIGNAL", "",
        f"Signal ID: {_display(signal.get('unique_id'))}",
        f"Symbol: {_display(signal.get('trading_symbol'))}", "",
        f"Action: {_display(_get_value(signal, 'action', 'signal', 'recommendation'))}",
        f"Score: {_display(_get_value(signal, 'score', 'final_score'))}%",
        f"Base Score: {_display(signal.get('base_score'))}%", "",
        f"Expiry: {_display(_get_value(signal, 'expiry', 'expiry_date'))}",
        f"Strike: {_display(signal.get('strike'))} {_display(_get_value(signal, 'option_type', 'instrument_type'))}",
        f"Initial LTP: {_display(_get_value(signal, 'initial_ltp', 'entry_ltp', 'ltp', 'price'))}", "",
        f"OI: {_display(_get_value(signal, 'oi', 'total_oi'))}",
        f"OI Change: {_display(signal.get('oi_change'))} ({_display(signal.get('oi_change_pct'))}%)", "",
        "Educational signal only; not investment advice.",
    ]
    return "\n".join(fields)


def enqueue_signal_notification(signal: dict):
    if not isinstance(signal, dict):
        raise ValueError("Signal notification payload must be a dictionary.")
    signal = _normalize_signal(signal)
    signal_id = signal.get("unique_id")
    if not signal_id:
        raise ValueError("Cannot enqueue notification: signal unique_id is missing.")
    with get_db_connection() as conn:
        conn.execute(
            """
            INSERT INTO mm_signal_outbox(signal_id, payload, status, created_at)
            VALUES (%s, %s::jsonb, 'pending', NOW())
            ON CONFLICT (signal_id) DO NOTHING
            """,
            (str(signal_id), json.dumps(signal, default=str)),
        )
    log.info("Signal notification queued. SignalID=%s", signal_id)


def _sync_google_sheet_users_to_pg(users):
    """Maintain a minimal PostgreSQL identity mirror for the existing FK.

    Match existing accounts by phone so historical mm_users IDs remain stable.
    New mirror IDs are allocated by PostgreSQL; no Google Sheets password hash
    is copied into PostgreSQL.
    """
    mapped = []
    if not users:
        return mapped
    with get_db_connection() as conn:
        for user in users:
            row = conn.execute(
                """
                INSERT INTO mm_users(
                    full_name, email, phone, password_hash,
                    email_verified, phone_verified, telegram_verified, is_active
                )
                VALUES (%s, %s, %s, %s, FALSE, FALSE, TRUE, TRUE)
                ON CONFLICT (phone) DO UPDATE SET
                    full_name = EXCLUDED.full_name,
                    email = EXCLUDED.email,
                    telegram_verified = TRUE,
                    is_active = TRUE
                RETURNING id
                """,
                (user.get("full_name") or "MarketMind User",
                 user.get("email"), user["phone"], MIRROR_PASSWORD_SENTINEL),
            ).fetchone()
            item = dict(user)
            item["_pg_user_id"] = int(row["id"])
            mapped.append(item)
    return mapped


def _deliver_one():
    with get_db_connection() as conn:
        event = conn.execute(
            """
            SELECT signal_id, payload
            FROM mm_signal_outbox
            WHERE (
                status IN ('pending', 'retry')
                AND (next_attempt_at IS NULL OR next_attempt_at <= NOW())
            ) OR (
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
        signal_id, payload = str(event["signal_id"]), event["payload"]
        conn.execute(
            "UPDATE mm_signal_outbox SET status='processing', attempts=attempts+1 WHERE signal_id=%s",
            (signal_id,),
        )

    signal = _normalize_signal(payload, signal_id)
    body = _signal_message(signal, signal_id)
    recipients = _sync_google_sheet_users_to_pg(get_all_telegram_users())

    with get_db_connection() as conn:
        for user in recipients:
            conn.execute(
                """
                INSERT INTO mm_notification_deliveries(
                    signal_id, user_id, channel, destination, status
                )
                VALUES (%s, %s, 'telegram', %s, 'pending')
                ON CONFLICT (signal_id, user_id, channel) DO NOTHING
                """,
                (signal_id, int(user["_pg_user_id"]), str(user["telegram_chat_id"])),
            )

    with get_db_connection() as conn:
        deliveries = conn.execute(
            """
            SELECT id, destination
            FROM mm_notification_deliveries
            WHERE signal_id=%s AND channel='telegram'
              AND status IN ('pending','retry')
              AND (next_attempt_at IS NULL OR next_attempt_at <= NOW())
            ORDER BY id
            """,
            (signal_id,),
        ).fetchall()

    for item in deliveries:
        try:
            send_telegram_message(int(item["destination"]), body)
            with get_db_connection() as conn:
                conn.execute(
                    """
                    UPDATE mm_notification_deliveries
                    SET status='sent', sent_at=NOW(), last_error=NULL,
                        next_attempt_at=NULL
                    WHERE id=%s
                    """,
                    (item["id"],),
                )
        except Exception as exc:
            log.exception("Telegram notification delivery failed: %s", item["id"])
            with get_db_connection() as conn:
                conn.execute(
                    """
                    UPDATE mm_notification_deliveries
                    SET status='retry', attempts=attempts+1, last_error=%s,
                        next_attempt_at=NOW()+INTERVAL '2 minutes'
                    WHERE id=%s
                    """,
                    (str(exc)[:1000], item["id"]),
                )

    with get_db_connection() as conn:
        remaining = conn.execute(
            """
            SELECT COUNT(*) AS n FROM mm_notification_deliveries
            WHERE signal_id=%s AND channel='telegram'
              AND status IN ('pending','retry')
            """,
            (signal_id,),
        ).fetchone()["n"]
        conn.execute(
            """
            UPDATE mm_signal_outbox
            SET status=%s,
                next_attempt_at=CASE WHEN %s=0 THEN NULL ELSE NOW()+INTERVAL '2 minutes' END,
                completed_at=CASE WHEN %s=0 THEN NOW() ELSE completed_at END
            WHERE signal_id=%s
            """,
            ("sent" if remaining == 0 else "retry", remaining, remaining, signal_id),
        )
    return True


class NotificationWorker:
    def __init__(self):
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="mm-notifications", daemon=True)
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
                log.exception("Telegram notification worker cycle failed")
                worked = False
            self._stop.wait(3 if worked else 8)


notification_worker = NotificationWorker()

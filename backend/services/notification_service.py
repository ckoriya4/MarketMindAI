
"""PostgreSQL outbox + Google Sheets Telegram delivery.

Only confirmed WMA8/SMA8 gap + MACD(6,26,9) gap + volume
events from actual completed NIFTY_FUT 15-minute Kite candles
can generate Telegram notifications.

CALL BUY:
    WMA8 - SMA8 >= 2
    MACD line - MACD signal >= 2
    Volume >= 2,000,000
    Closest listed ITM NIFTY CE

PUT BUY:
    SMA8 - WMA8 >= 2
    MACD signal - MACD line >= 2
    Volume >= 2,000,000
    Closest listed ITM NIFTY PE

PostgreSQL persists the last notified direction.
Repeated same-direction signals are suppressed across candles
and application restarts. A new notification is queued only
for the first valid direction or a CALL/PUT direction change.

HOLD does not reset the last notified direction.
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
CANDLE_SECONDS = 15 * 60

MIN_MA_GAP = 2.0
MIN_MACD_GAP = 2.0
MIN_VOLUME = 2_000_000

MACD_PERIODS = "6,26,9"

OPTION_SYMBOL = "NIFTY"
OPTION_MAX_AGE_SECONDS = 90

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
    """Create event history and persistent directional state tables."""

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

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mm_wma_macd_volume_state (
            instrument TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            last_action TEXT NOT NULL,
            last_candle_time BIGINT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (instrument, timeframe)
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

    if (
        not isinstance(candle_time, int)
        or isinstance(candle_time, bool)
        or candle_time <= 0
    ):
        raise ValueError("Completed candle timestamp is invalid.")

    if candle_time + CANDLE_SECONDS > datetime.now(IST).timestamp():
        raise ValueError("Signal candle is not completed yet.")

    if payload.get("macd_periods") != MACD_PERIODS:
        raise ValueError("MACD must use 6,26,9.")

    names = (
        "sma8",
        "wma8",
        "ma_gap",
        "macd",
        "macd_signal",
        "macd_gap",
        "volume",
        "minimum_volume",
    )

    values = {
        name: payload.get(name)
        for name in names
    }

    if not all(numeric(value) for value in values.values()):
        raise ValueError("One or more indicator values are invalid.")

    if values["sma8"] <= 0 or values["wma8"] <= 0:
        raise ValueError("MA values must be positive.")

    if values["volume"] < 0:
        raise ValueError("Volume cannot be negative.")

    if values["minimum_volume"] != MIN_VOLUME:
        raise ValueError("Minimum volume threshold must be 2,000,000.")

    # Independently verify the supplied gaps.
    calculated_ma_gap = values["wma8"] - values["sma8"]
    calculated_macd_gap = values["macd"] - values["macd_signal"]

    if not math.isclose(
        values["ma_gap"],
        calculated_ma_gap,
        rel_tol=1e-9,
        abs_tol=1e-6,
    ):
        raise ValueError("WMA8/SMA8 gap is inconsistent.")

    if not math.isclose(
        values["macd_gap"],
        calculated_macd_gap,
        rel_tol=1e-9,
        abs_tol=1e-6,
    ):
        raise ValueError("MACD gap is inconsistent.")

    # Independently verify directional conditions.
    call_conditions = (
        calculated_ma_gap >= MIN_MA_GAP
        and calculated_macd_gap >= MIN_MACD_GAP
        and values["volume"] >= MIN_VOLUME
    )

    put_conditions = (
        calculated_ma_gap <= -MIN_MA_GAP
        and calculated_macd_gap <= -MIN_MACD_GAP
        and values["volume"] >= MIN_VOLUME
    )

    if call_conditions:
        action = "CALL BUY"
    elif put_conditions:
        action = "PUT BUY"
    else:
        raise ValueError(
            "MA gap, MACD gap and volume conditions are not all satisfied."
        )

    if _normalize_action(payload.get("action")) != action:
        raise ValueError("Signal action does not match validated conditions.")

    # Validate the actual Kite ITM option contract attached by the monitor.
    option = payload.get("option_contract")

    if not isinstance(option, dict):
        raise ValueError("Actual Kite ITM option details are required.")

    expected_type = "CE" if action == "CALL BUY" else "PE"

    if option.get("symbol") != OPTION_SYMBOL:
        raise ValueError("Option underlying must be NIFTY.")

    if option.get("instrument_type") != expected_type:
        raise ValueError("Option type does not match signal direction.")

    exchange = option.get("exchange")
    trading_symbol = option.get("tradingsymbol")
    expiry = option.get("expiry")
    strike = option.get("strike")
    option_ltp = option.get("ltp")
    spot = option.get("spot")
    quote_time = option.get("quote_time")
    spot_quote_time = option.get("spot_quote_time")

    if not isinstance(exchange, str) or not exchange.strip():
        raise ValueError("Option exchange is missing.")

    if not isinstance(trading_symbol, str) or not trading_symbol.strip():
        raise ValueError("Kite option trading symbol is missing.")

    if not isinstance(expiry, str) or not expiry.strip():
        raise ValueError("Option expiry is missing.")

    if not all(numeric(v) for v in (
        strike,
        option_ltp,
        spot,
        quote_time,
        spot_quote_time,
    )):
        raise ValueError("Option quote details are invalid.")

    if strike <= 0 or option_ltp <= 0 or spot <= 0:
        raise ValueError("Option strike, LTP and spot must be positive.")

    if quote_time <= 0 or spot_quote_time <= 0:
        raise ValueError("Kite quote timestamps are invalid.")

    # CALL CE must be below spot; PUT PE must be above spot.
    if action == "CALL BUY" and not strike < spot:
        raise ValueError("CALL option is not ITM.")

    if action == "PUT BUY" and not strike > spot:
        raise ValueError("PUT option is not ITM.")

    signal_time = payload.get("signal_time")

    return {
        "notification_type": "WMA_MACD_VOLUME",
        "source": "kite",
        "instrument": SYMBOL,
        "timeframe": TIMEFRAME,

        "candle_time": candle_time,
        "signal_time": signal_time,

        "sma8": float(values["sma8"]),
        "wma8": float(values["wma8"]),
        "ma_gap": float(calculated_ma_gap),

        "macd_periods": MACD_PERIODS,
        "macd": float(values["macd"]),
        "macd_signal": float(values["macd_signal"]),
        "macd_gap": float(calculated_macd_gap),

        "volume": float(values["volume"]),
        "minimum_volume": MIN_VOLUME,

        "ma_gap_confirmed": True,
        "macd_gap_confirmed": True,
        "volume_confirmed": True,

        "option_contract": {
            "symbol": OPTION_SYMBOL,
            "exchange": exchange,
            "tradingsymbol": trading_symbol,
            "instrument_type": expected_type,
            "strike": float(strike),
            "expiry": expiry,
            "ltp": float(option_ltp),
            "quote_time": int(quote_time),
            "spot": float(spot),
            "spot_quote_time": int(spot_quote_time),
            "selection": "CLOSEST_ITM",
        },

        "action": action,
        "event_id": (
            f"{SYMBOL}:{TIMEFRAME}:{action}:{candle_time}"
        ),
    }


# ---------------------------------------------------------------------
# TELEGRAM MESSAGE
# ---------------------------------------------------------------------

def _signal_message(signal, signal_id=None):
    action = _normalize_action(signal.get("action"))

    if action not in ALLOWED_ACTIONS:
        raise ValueError("Unsupported notification action.")

    option = signal["option_contract"]

    if action == "CALL BUY":
        heading = "🟢 BULLISH CONFIRMED: CALL BUY"
        gap_direction = "WMA8 - SMA8"
        macd_direction = "MACD - Signal"
    else:
        heading = "🔴 BEARISH CONFIRMED: PUT BUY"
        gap_direction = "SMA8 - WMA8"
        macd_direction = "Signal - MACD"

    ma_gap = abs(signal["ma_gap"])
    macd_gap = abs(signal["macd_gap"])

    return "\n".join([
        "━━━━━━━━━━━━━━━━━━━━",
        "📊 MARKETMIND AI",
        "🚨 WMA + MACD + VOLUME SIGNAL",
        "━━━━━━━━━━━━━━━━━━━━",
        "",
        heading,
        "",
        "📌 FUTURES SIGNAL",
        f"• Instrument: {SYMBOL}",
        f"• Timeframe: {TIMEFRAME}",
        f"• Candle: {_format_signal_time(signal.get('signal_time'))}",
        "",
        "📈 MA GAP CONFIRMATION",
        f"• WMA8: {_format_number(signal['wma8'])}",
        f"• SMA8: {_format_number(signal['sma8'])}",
        f"• {gap_direction}: {_format_number(ma_gap)} points",
        f"• Required: >= {MIN_MA_GAP:.2f} points",
        "• Status: CONFIRMED",
        "",
        f"📉 MACD CONFIRMATION ({MACD_PERIODS})",
        f"• MACD Line: {_format_number(signal['macd'], 4)}",
        f"• Signal Line: {_format_number(signal['macd_signal'], 4)}",
        f"• {macd_direction}: {_format_number(macd_gap, 4)} points",
        f"• Required: >= {MIN_MACD_GAP:.2f} points",
        "• Status: CONFIRMED",
        "",
        "📊 VOLUME CONFIRMATION",
        f"• Current Volume: {_format_number(signal['volume'], 0)}",
        f"• Required: >= {MIN_VOLUME:,.0f}",
        "• Status: CONFIRMED",
        "",
        "🎯 ACTUAL KITE ITM OPTION",
        f"• Contract: {option['tradingsymbol']}",
        f"• Exchange: {option['exchange']}",
        f"• Option: {option['instrument_type']}",
        f"• Strike: {_format_number(option['strike'], 0)}",
        f"• Expiry: {option['expiry']}",
        f"• Actual Option LTP: ₹{_format_number(option['ltp'])}",
        f"• NIFTY Spot: {_format_number(option['spot'])}",
        f"• Selection: Closest listed ITM",
        "",
        f"📍 Signal: {action}",
        f"🆔 Signal ID: {signal_id or signal.get('event_id')}",
        "",
        "ℹ️ Based on actual Kite completed 15-minute candles.",
        "⚠️ Review market conditions and risk before trading.",
        "━━━━━━━━━━━━━━━━━━━━",
    ])


# ---------------------------------------------------------------------
# EVENT TRANSITION + POSTGRESQL OUTBOX
# ---------------------------------------------------------------------

def enqueue_wma_macd_volume_notification(payload):
    """Queue only the first directional signal or a direction change."""

    signal = _validate_event(payload)
    signal_id = str(uuid.uuid4())

    # Build the message before committing an event.
    _signal_message(signal, signal_id)

    with get_db_connection() as conn:
        _ensure_notification_tables(conn)

        # Serialize all signal transitions for this instrument/timeframe.
        # This prevents two monitor instances from queueing the same transition.
        conn.execute(
            """
            SELECT pg_advisory_xact_lock(
                hashtext(%s),
                hashtext(%s)
            )
            """,
            (SYMBOL, TIMEFRAME),
        )

        state = conn.execute(
            """
            SELECT last_action, last_candle_time
            FROM mm_wma_macd_volume_state
            WHERE instrument = %s
              AND timeframe = %s
            FOR UPDATE
            """,
            (SYMBOL, TIMEFRAME),
        ).fetchone()

        previous_action = state["last_action"] if state else None
        previous_candle_time = (
            int(state["last_candle_time"])
            if state else None
        )

        # Do not allow old or repeated candle data to create a transition.
        if (
            previous_candle_time is not None
            and signal["candle_time"] <= previous_candle_time
        ):
            log.info(
                "Old/repeated candle suppressed. Action=%s Candle=%s LastCandle=%s",
                signal["action"],
                signal["candle_time"],
                previous_candle_time,
            )
            return False

        # Same direction continues: no new Telegram notification.
        # HOLD does not reset this state because HOLD is never enqueued.
        if previous_action == signal["action"]:
            log.info(
                "Same directional signal suppressed. Action=%s Candle=%s",
                signal["action"],
                signal["candle_time"],
            )
            return False

        # First valid action or opposite direction: create unique event.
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
                "Duplicate transition event suppressed. EventID=%s",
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

        # Persist the last notified action in the same transaction.
        conn.execute(
            """
            INSERT INTO mm_wma_macd_volume_state (
                instrument,
                timeframe,
                last_action,
                last_candle_time,
                updated_at
            )
            VALUES (%s, %s, %s, %s, NOW())
            ON CONFLICT (instrument, timeframe)
            DO UPDATE SET
                last_action = EXCLUDED.last_action,
                last_candle_time = EXCLUDED.last_candle_time,
                updated_at = NOW()
            """,
            (
                SYMBOL,
                TIMEFRAME,
                signal["action"],
                signal["candle_time"],
            ),
        )

    log.info(
        "WMA/MACD/Volume directional transition queued. "
        "Previous=%s New=%s Candle=%s SignalID=%s",
        previous_action or "NONE",
        signal["action"],
        signal["candle_time"],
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
    """Mark invalid/legacy event as processed without NULL timestamps."""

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
            f"Invalid signal event: {str(exc)[:200]}",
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

        # mm_signal_outbox.next_attempt_at is NOT NULL.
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

        log.info("WMA/MACD/Volume Telegram worker started.")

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


"""PostgreSQL outbox + Google Sheets Telegram recipient delivery.

Supported notifications:
    CALL BUY
    PUT BUY

Notifications are sent only:
    - For the first valid CALL BUY / PUT BUY signal per market.
    - When the action changes from CALL BUY to PUT BUY.
    - When the action changes from PUT BUY to CALL BUY.

WMA confirmation:
    Actual Kite NIFTY_FUT completed 15-minute candles.
    WMA gap = WMA8 - MA8.
    >= 5  : CALL BUY
    <= -5 : PUT BUY
    Otherwise: HOLD
    Missing data: WAITING

WMA confirmation never overrides the primary trade action.
"""

import json
import logging
import math
import threading

from datetime import datetime
from zoneinfo import ZoneInfo

from .database import get_db_connection
from .user_excel_store import get_all_telegram_users
from .telegram_service import send_telegram_message
from .chart_service import get_chart_data
from .chart_indicators import enrich


log = logging.getLogger("marketmind.notifications")

IST = ZoneInfo("Asia/Kolkata")

ALLOWED_ACTIONS = {
    "CALL BUY",
    "PUT BUY",
}

MIRROR_PASSWORD_SENTINEL = "!GOOGLE_SHEETS_AUTH_ONLY_NO_LOGIN!"

WMA_SYMBOL = "NIFTY_FUT"
WMA_TIMEFRAME = "15m"
WMA_CANDLE_SECONDS = 15 * 60


# ---------------------------------------------------------------------
# GENERAL HELPERS
# ---------------------------------------------------------------------

def numeric(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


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
    if not numeric(value):
        return "Not available"

    return f"{float(value):,.{decimals}f}"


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
# ACTUAL KITE WMA CONFIRMATION
# ---------------------------------------------------------------------

def _get_wma_confirmation():
    """Calculate frontend-style WMA confirmation from actual Kite candles.

    Uses the same instrument and timeframe as trade_setups.py:
        NIFTY_FUT
        15m

    Only completed candles are used.
    Missing or invalid data returns WAITING.
    """

    result = {
        "wma_instrument": WMA_SYMBOL,
        "wma_timeframe": WMA_TIMEFRAME,
        "ma8": None,
        "wma8": None,
        "wma_gap": None,
        "wma_signal": "WAITING",
        "wma_source": "kite",
    }

    try:
        now_epoch = datetime.now(IST).timestamp()

        chart = get_chart_data(
            symbol=WMA_SYMBOL,
            timeframe=WMA_TIMEFRAME,
            count=500,
            session=False,
        )

        if not isinstance(chart, dict):
            raise ValueError("Chart response unavailable")

        if (
            chart.get("source") != "kite"
            or chart.get("symbol") != WMA_SYMBOL
        ):
            raise ValueError("Actual Kite NIFTY futures data required")

        candles = chart.get("candles")

        if not isinstance(candles, list):
            raise ValueError("Kite candle history unavailable")

        # Match trade_setups.py: use completed 15-minute candles only.
        completed_candles = [
            candle
            for candle in candles
            if (
                isinstance(candle, dict)
                and numeric(candle.get("time"))
                and candle["time"] + WMA_CANDLE_SECONDS <= now_epoch
            )
        ]

        if len(completed_candles) < 8:
            raise ValueError("Insufficient completed candles for MA8/WMA8")

        computed = enrich(
            {
                "candles": completed_candles,
                "timeframe": WMA_TIMEFRAME,
                "indicators": {},
            },
            volume_supported=True,
        )

        indicators = computed.get("indicators", {})

        ma8 = indicators.get("ma8")
        wma8 = indicators.get("wma8")

        if not numeric(ma8) or not numeric(wma8):
            raise ValueError("MA8/WMA8 values unavailable")

        # Same frontend calculation:
        # gap = WMA8 - MA8
        gap = float(wma8) - float(ma8)

        if abs(gap) < 0.000001:
            wma_signal = "EQUAL"
        elif gap >= 5:
            wma_signal = "CALL BUY"
        elif gap <= -5:
            wma_signal = "PUT BUY"
        else:
            wma_signal = "HOLD"

        result.update({
            "ma8": float(ma8),
            "wma8": float(wma8),
            "wma_gap": float(gap),
            "wma_signal": wma_signal,
        })

        log.info(
            "WMA confirmation calculated. Instrument=%s Timeframe=%s "
            "MA8=%.2f WMA8=%.2f Gap=%.2f Signal=%s",
            WMA_SYMBOL,
            WMA_TIMEFRAME,
            ma8,
            wma8,
            gap,
            wma_signal,
        )

    except Exception as exc:
        result["wma_reason"] = str(exc)[:300]

        log.warning(
            "WMA confirmation unavailable. Instrument=%s Timeframe=%s Error=%s",
            WMA_SYMBOL,
            WMA_TIMEFRAME,
            str(exc)[:300],
        )

    return result


def _attach_wma_confirmation(signal):
    """Attach a fresh WMA snapshot to the notification payload."""

    signal.update(_get_wma_confirmation())

    return signal


def _get_wma_message_lines(signal):
    """Build a separate WMA section without changing the primary action."""

    ma8 = signal.get("ma8")
    wma8 = signal.get("wma8")
    gap = signal.get("wma_gap")

    wma_signal = _display(
        signal.get("wma_signal"),
        default="WAITING",
    )

    lines = [
        "",
        "📉 WMA CONFIRMATION",
        f"• Instrument: {WMA_SYMBOL}",
        f"• Timeframe: {WMA_TIMEFRAME}",
    ]

    if numeric(ma8) and numeric(wma8) and numeric(gap):
        lines.extend([
            f"• MA8: {_format_number(ma8)}",
            f"• WMA8: {_format_number(wma8)}",
            f"• WMA Gap: {_format_number(gap)}",
            f"• WMA Signal: {wma_signal}",
        ])
    else:
        lines.extend([
            "• MA8: Not available",
            "• WMA8: Not available",
            "• WMA Gap: Not available",
            "• WMA Signal: WAITING",
        ])

    lines.append(
        "• Note: WMA confirmation is separate from the main trade action."
    )

    return lines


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
    """Display only explicitly confirmed setup factors."""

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

    if _display(target) != "Not available":
        fields.append(
            f"• Target: {_format_number(target)}"
        )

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
    ])

    # Separate WMA section. Does not override the main action.
    fields.extend(_get_wma_message_lines(signal))

    fields.extend([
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
    """Return True only for the first action or a CALL/PUT transition."""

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

    # Attach actual Kite WMA snapshot to the payload.
    # If WMA data is unavailable, the signal still queues with WAITING.
    _attach_wma_confirmation(signal)

    # Validate message before writing to database.
    _signal_message(signal, signal_id)

    market = _get_market(signal)

    with get_db_connection() as conn:

        _ensure_signal_state_table(conn)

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
        "Action transition queued. Market=%s Action=%s SignalID=%s "
        "WMA=%s Gap=%s",
        market,
        action,
        signal_id,
        signal.get("wma_signal"),
        signal.get("wma_gap"),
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

def _schedule_outbox_retry(signal_id, reason=None):
    """Keep an undelivered signal in retry state."""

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
        "Outbox retry scheduled. SignalID=%s Reason=%s",
        signal_id,
        reason or "Delivery pending",
    )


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
            "Unsupported old outbox signal discarded. "
            "SignalID=%s Action=%s",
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

    # Fetch Telegram recipients from Google Sheets.
    users = get_all_telegram_users()
    recipients = _sync_google_sheet_users_to_pg(users)

    # Insert delivery records for the current recipients.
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

    # Check whether any delivery record exists for this signal.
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

    # Important: no recipients must NOT mark the outbox as sent.
    if total == 0:
        _schedule_outbox_retry(
            signal_id,
            "No verified Telegram recipients found in Google Sheets",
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
                "Telegram delivery successful. "
                "SignalID=%s DeliveryID=%s",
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

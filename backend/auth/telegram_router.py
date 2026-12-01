
import hashlib
import logging
import os
import secrets

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Header, HTTPException, Request

from ..services.database import get_user_db_connection
from ..services.telegram_service import send_telegram_message
from .security import make_otp, otp_digest


logger = logging.getLogger("marketmind.telegram.webhook")

router = APIRouter(
    prefix="/api/telegram",
    tags=["Telegram"],
)


@router.post("/webhook")
async def telegram_webhook(
    request: Request,
    telegram_secret: str = Header(
        default="",
        alias="X-Telegram-Bot-Api-Secret-Token",
    ),
):
    expected_secret = os.getenv(
        "TELEGRAM_WEBHOOK_SECRET",
        "",
    ).strip()

    if (
        not expected_secret
        or not secrets.compare_digest(
            telegram_secret,
            expected_secret,
        )
    ):
        raise HTTPException(
            403,
            "Invalid webhook secret.",
        )

    try:
        update = await request.json()

    except Exception:
        raise HTTPException(
            400,
            "Invalid Telegram update.",
        ) from None

    message = update.get("message") or {}
    chat = message.get("chat") or {}
    text = (message.get("text") or "").strip()

    if not text.startswith("/start"):
        return {"ok": True}

    # Registration is allowed only in a private bot conversation.
    if chat.get("type") != "private":
        return {"ok": True}

    chat_id = chat.get("id")
    parts = text.split(maxsplit=1)

    if not chat_id:
        return {"ok": True}

    if len(parts) != 2:
        send_telegram_message(
            int(chat_id),
            "Welcome to MarketMind AI.\n\n"
            "Please start registration from the MarketMind AI website "
            "using your personal registration link.",
        )

        return {"ok": True}

    raw_token = parts[1].strip()

    # Telegram start parameter is limited to 64 characters.
    if not raw_token or len(raw_token) > 64:
        send_telegram_message(
            int(chat_id),
            "Invalid registration link. Please register again "
            "from the MarketMind AI website.",
        )

        return {"ok": True}

    token_hash = hashlib.sha256(
        raw_token.encode("utf-8")
    ).hexdigest()

    otp = make_otp()
    salt = secrets.token_hex(16)

    try:
        with get_user_db_connection() as conn:

            pending = conn.execute(
                """
                SELECT
                    id,
                    telegram_chat_id,
                    otp_last_sent_at,
                    otp_send_count
                FROM mm_pending_registrations
                WHERE token_hash = %s
                  AND token_expires_at > NOW()
                FOR UPDATE
                """,
                (token_hash,),
            ).fetchone()

            if not pending:
                send_telegram_message(
                    int(chat_id),
                    "This registration link is invalid or expired. "
                    "Please register again on the website.",
                )

                return {"ok": True}

            # A registration link cannot be moved to another Telegram
            # account after it has already been connected.
            if (
                pending["telegram_chat_id"] is not None
                and int(pending["telegram_chat_id"]) != int(chat_id)
            ):
                send_telegram_message(
                    int(chat_id),
                    "This registration link has already been connected "
                    "to another Telegram account.",
                )

                return {"ok": True}

            if pending["otp_last_sent_at"] is not None:

                now = datetime.now(timezone.utc)

                if (
                    now - pending["otp_last_sent_at"]
                    < timedelta(seconds=60)
                ):
                    send_telegram_message(
                        int(chat_id),
                        "Your OTP was recently sent. Please check your "
                        "previous message and wait 60 seconds before retrying.",
                    )

                    return {"ok": True}

            if pending["otp_send_count"] >= 5:
                send_telegram_message(
                    int(chat_id),
                    "OTP resend limit reached. Please start a new "
                    "registration on the website.",
                )

                return {"ok": True}

            conn.execute(
                """
                UPDATE mm_pending_registrations
                SET
                    telegram_chat_id = %s,
                    otp_hash = %s,
                    otp_salt = %s,
                    otp_expires_at = NOW() + INTERVAL '10 minutes',
                    otp_attempts = 0,
                    otp_last_sent_at = NOW(),
                    otp_send_count = otp_send_count + 1
                WHERE id = %s
                """,
                (
                    int(chat_id),
                    otp_digest(otp, salt),
                    salt,
                    pending["id"],
                ),
            )

        # Send only after the database transaction commits.
        send_telegram_message(
            int(chat_id),
            "MarketMind AI - Registration OTP\n\n"
            f"Your verification code is: {otp}\n\n"
            "This code expires in 10 minutes.\n"
            "Do not share this code with anyone.",
        )

    except Exception:
        logger.exception(
            "Telegram registration OTP handling failed"
        )

        # Do not expose internal errors or tokens to Telegram.
        try:
            send_telegram_message(
                int(chat_id),
                "We could not send your OTP right now. "
                "Please try again after a minute.",
            )

        except Exception:
            logger.exception(
                "Could not send Telegram error message"
            )

    return {"ok": True}

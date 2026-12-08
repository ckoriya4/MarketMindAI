
import hashlib
import logging
import os
import secrets

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Header, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from ..services.user_excel_store import (
    get_pending_by_token,
    update_pending_telegram,
)
from ..services.telegram_service import send_telegram_message
from .security import make_otp, otp_digest


logger = logging.getLogger("marketmind.telegram.webhook")

router = APIRouter(
    prefix="/api/telegram",
    tags=["Telegram"],
)


def _send_message(chat_id: int, message: str) -> None:
    """Send a Telegram message."""
    send_telegram_message(chat_id, message)


def _utc_datetime(value):
    """Convert stored datetime values to timezone-aware UTC."""
    if value is None:
        return None

    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None

    if not isinstance(value, datetime):
        return None

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)

    return value.astimezone(timezone.utc)


@router.post("/webhook")
async def telegram_webhook(
    request: Request,
    telegram_secret: str = Header(
        default="",
        alias="X-Telegram-Bot-Api-Secret-Token",
    ),
):
    # --------------------------------------------------
    # 1. VERIFY TELEGRAM WEBHOOK SECRET
    # --------------------------------------------------

    expected_secret = os.getenv(
        "TELEGRAM_WEBHOOK_SECRET",
        "",
    ).strip()

    if (
        not expected_secret
        or not telegram_secret
        or not secrets.compare_digest(
            telegram_secret,
            expected_secret,
        )
    ):
        raise HTTPException(
            status_code=403,
            detail="Invalid webhook secret.",
        )

    # --------------------------------------------------
    # 2. READ TELEGRAM UPDATE
    # --------------------------------------------------

    try:
        update = await request.json()

        if not isinstance(update, dict):
            raise ValueError("Invalid update format.")

    except Exception:
        raise HTTPException(
            status_code=400,
            detail="Invalid Telegram update.",
        ) from None

    message = update.get("message") or {}
    chat = message.get("chat") or {}

    text = (message.get("text") or "").strip()

    if not text:
        return {"ok": True}

    # --------------------------------------------------
    # 3. ACCEPT ONLY /start COMMAND
    # --------------------------------------------------

    parts = text.split(maxsplit=1)
    command = parts[0].split("@", maxsplit=1)[0].lower()

    if command != "/start":
        return {"ok": True}

    # --------------------------------------------------
    # 4. ONLY PRIVATE TELEGRAM CHATS
    # --------------------------------------------------

    if chat.get("type") != "private":
        return {"ok": True}

    chat_id = chat.get("id")

    if not chat_id:
        return {"ok": True}

    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        return {"ok": True}

    # --------------------------------------------------
    # 5. HANDLE /start WITHOUT REGISTRATION TOKEN
    # --------------------------------------------------

    if len(parts) != 2:
        await run_in_threadpool(
            _send_message,
            chat_id,
            (
                "Welcome to MarketMind AI.\n\n"
                "To verify your account, please start registration "
                "from the MarketMind AI website and open your "
                "personal Telegram registration link."
            ),
        )

        return {"ok": True}

    raw_token = parts[1].strip()

    if not raw_token or len(raw_token) > 64:
        await run_in_threadpool(
            _send_message,
            chat_id,
            (
                "Invalid registration link.\n\n"
                "Please register again from the MarketMind AI website."
            ),
        )

        return {"ok": True}

    # --------------------------------------------------
    # 6. HASH REGISTRATION TOKEN
    # --------------------------------------------------

    token_hash = hashlib.sha256(
        raw_token.encode("utf-8")
    ).hexdigest()

    # --------------------------------------------------
    # 7. FIND PENDING REGISTRATION IN GOOGLE SHEETS
    # --------------------------------------------------

    try:
        pending = await run_in_threadpool(
            get_pending_by_token,
            token_hash,
        )

        if not pending:
            await run_in_threadpool(
                _send_message,
                chat_id,
                (
                    "This registration link is invalid or expired.\n\n"
                    "Please register again on the MarketMind AI website."
                ),
            )

            return {"ok": True}

        # --------------------------------------------------
        # 8. PREVENT TELEGRAM ACCOUNT REASSIGNMENT
        # --------------------------------------------------

        existing_chat = pending.get("telegram_chat_id")

        if (
            existing_chat
            and str(existing_chat) != str(chat_id)
        ):
            await run_in_threadpool(
                _send_message,
                chat_id,
                (
                    "This registration link has already been connected "
                    "to another Telegram account.\n\n"
                    "Please use your original Telegram account."
                ),
            )

            return {"ok": True}

        # --------------------------------------------------
        # 9. CHECK REGISTRATION TOKEN EXPIRY
        # --------------------------------------------------

        token_expires_at = _utc_datetime(
            pending.get("token_expires_at")
        )

        now = datetime.now(timezone.utc)

        if (
            token_expires_at
            and now >= token_expires_at
        ):
            await run_in_threadpool(
                _send_message,
                chat_id,
                (
                    "This registration link has expired.\n\n"
                    "Please register again on the website."
                ),
            )

            return {"ok": True}

        # --------------------------------------------------
        # 10. CHECK OTP RESEND COOLDOWN
        # --------------------------------------------------

        last_sent = _utc_datetime(
            pending.get("otp_last_sent_at")
        )

        if last_sent:
            elapsed = now - last_sent

            if elapsed < timedelta(seconds=60):
                await run_in_threadpool(
                    _send_message,
                    chat_id,
                    (
                        "Your OTP was recently sent.\n\n"
                        "Please check your previous Telegram message "
                        "and wait 60 seconds before requesting another OTP."
                    ),
                )

                return {"ok": True}

        # --------------------------------------------------
        # 11. CHECK MAXIMUM OTP SEND COUNT
        # --------------------------------------------------

        try:
            send_count = int(
                pending.get("otp_send_count") or 0
            )
        except (TypeError, ValueError):
            send_count = 0

        if send_count >= 5:
            await run_in_threadpool(
                _send_message,
                chat_id,
                (
                    "The maximum OTP resend limit has been reached.\n\n"
                    "Please start a new registration on the "
                    "MarketMind AI website."
                ),
            )

            return {"ok": True}

        # --------------------------------------------------
        # 12. GENERATE OTP
        # --------------------------------------------------

        otp = make_otp()
        salt = secrets.token_hex(16)

        otp_hash = otp_digest(
            otp,
            salt,
        )

        otp_expires_at = now + timedelta(minutes=10)

        # --------------------------------------------------
        # 13. SAVE TELEGRAM DETAILS IN GOOGLE SHEETS
        # --------------------------------------------------

        saved = await run_in_threadpool(
            update_pending_telegram,
            token_hash=token_hash,
            chat_id=chat_id,
            otp_hash=otp_hash,
            otp_salt=salt,
            otp_expires_at=otp_expires_at,
        )

        if not saved:
            await run_in_threadpool(
                _send_message,
                chat_id,
                (
                    "We could not connect your Telegram account "
                    "to this registration.\n\n"
                    "Please register again on the website."
                ),
            )

            return {"ok": True}

        # --------------------------------------------------
        # 14. SEND OTP THROUGH TELEGRAM
        # --------------------------------------------------

        await run_in_threadpool(
            _send_message,
            chat_id,
            (
                "MarketMind AI - Registration OTP\n\n"
                f"Your verification code is: {otp}\n\n"
                "This code expires in 10 minutes.\n"
                "You have a limited number of verification attempts.\n\n"
                "Do not share this code with anyone."
            ),
        )

        logger.info(
            "Registration OTP sent successfully through Telegram."
        )

    except Exception:
        logger.exception(
            "Telegram registration OTP handling failed."
        )

        try:
            await run_in_threadpool(
                _send_message,
                chat_id,
                (
                    "We could not process your OTP request right now.\n\n"
                    "Please try again after a minute."
                ),
            )

        except Exception:
            logger.exception(
                "Could not send Telegram error message."
            )

    return {"ok": True}

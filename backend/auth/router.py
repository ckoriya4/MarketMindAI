
"""MarketMind AI - Google Sheets-backed authentication API."""

import hashlib
import logging
import os
import re
import secrets

from datetime import datetime, timedelta, timezone
from threading import RLock
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field, field_validator

from ..services.user_excel_store import (
    create_pending_registration,
    get_pending_by_phone,
    complete_registration,
    increment_registration_attempts,
    get_user_by_phone,
    get_user_by_id,
    update_password,
    record_login,
    get_telegram_user_by_phone,
    get_password_reset,
    save_password_reset,
    increment_reset_attempts,
    delete_password_reset,
)

from ..services.telegram_service import send_telegram_message

from ..services.orb_login_replay import replay_today_orb_events

from .schemas import (
    RegisterRequest,
    VerifyRegistrationRequest,
    LoginRequest,
)

from .security import (
    create_access_token,
    decode_access_token,
    hash_password,
    verify_password,
    make_otp,
    otp_digest,
)


logger = logging.getLogger("marketmind.auth")

router = APIRouter(
    prefix="/api/auth",
    tags=["Authentication"],
)

AUTH_LOCK = RLock()

IST = ZoneInfo("Asia/Kolkata")


# =====================================================
# REQUEST MODELS
# =====================================================

class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class ForgotPasswordRequest(BaseModel):
    phone: str = Field(min_length=8, max_length=20)

    @field_validator("phone")
    @classmethod
    def normalize_phone(cls, value):
        return _clean_phone(value)


class ResetPasswordRequest(BaseModel):
    phone: str = Field(min_length=8, max_length=20)
    otp: str = Field(pattern=r"^\d{6}$")
    new_password: str = Field(min_length=8, max_length=128)

    @field_validator("phone")
    @classmethod
    def normalize_phone(cls, value):
        return _clean_phone(value)


# =====================================================
# HELPERS
# =====================================================

def _clean_phone(phone: str) -> str:
    """
    Keep only digits.

    +91 90234-95522 -> 919023495522
    919023495522    -> 919023495522
    """
    return re.sub(r"\D", "", str(phone or ""))


def _token_hash(token: str) -> str:
    return hashlib.sha256(
        token.encode("utf-8")
    ).hexdigest()


def _now():
    # Keep timezone-aware UTC for expiry comparisons.
    return datetime.now(timezone.utc)


def _as_utc(value):
    if value is None:
        return None

    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(
                value.replace("Z", "+00:00")
            )
        except ValueError:
            return None

    if not isinstance(value, datetime):
        return None

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)

    return value.astimezone(timezone.utc)


def _bot_link(token: str) -> str:
    username = os.getenv(
        "TELEGRAM_BOT_USERNAME",
        "",
    ).strip().lstrip("@")

    if not username:
        raise HTTPException(
            status_code=503,
            detail="Telegram bot username is not configured.",
        )

    return f"https://t.me/{username}?start={token}"


def _public_user(user):
    return {
        "id": user["id"],
        "full_name": user["full_name"],
        "email": user.get("email"),
        "phone": user["phone"],
        "email_verified": user.get("email_verified", False),
        "phone_verified": user.get("phone_verified", False),
        "telegram_verified": user.get("telegram_verified", False),
    }


def _generic_reset_response():
    return {
        "success": True,
        "message": (
            "If this account has a linked Telegram account, "
            "a password reset OTP will be sent there."
        ),
    }


# =====================================================
# AUTHENTICATED USER
# =====================================================

def current_user(
    authorization: str = Header(default=""),
):
    if not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail="Authentication required.",
        )

    token = authorization[7:].strip()

    try:
        user_id = decode_access_token(token)
    except Exception:
        raise HTTPException(
            status_code=401,
            detail="Session expired. Please log in again.",
        ) from None

    try:
        user = get_user_by_id(user_id)
    except Exception:
        logger.exception("Google Sheets user lookup failed.")
        raise HTTPException(
            status_code=503,
            detail="Unable to verify user session.",
        ) from None

    if not user or not user.get("is_active"):
        raise HTTPException(
            status_code=401,
            detail="User account is unavailable.",
        )

    return _public_user(user)


# =====================================================
# REGISTER
# =====================================================

@router.post("/register")
def register(data: RegisterRequest):

    full_name = data.full_name.strip()
    phone = _clean_phone(data.phone)

    if not full_name or not phone:
        raise HTTPException(
            status_code=400,
            detail="Name and phone number are required.",
        )

    if len(phone) < 8 or len(phone) > 15:
        raise HTTPException(
            status_code=400,
            detail="Please enter a valid phone number.",
        )

    raw_token = secrets.token_urlsafe(32)
    telegram_link = _bot_link(raw_token)

    try:
        password_hash = hash_password(data.password)

        with AUTH_LOCK:
            create_pending_registration(
                full_name=full_name,
                phone=phone,
                password_hash=password_hash,
                token_hash=_token_hash(raw_token),
                token_expires_at=_now() + timedelta(minutes=15),
            )

    except ValueError as exc:
        if str(exc) == "PHONE_ALREADY_REGISTERED":
            raise HTTPException(
                status_code=409,
                detail="This phone number is already registered.",
            ) from None

        if str(exc) == "REGISTRATION_ALREADY_PENDING":
            raise HTTPException(
                status_code=409,
                detail=(
                    "A registration is already pending "
                    "for this phone."
                ),
            ) from None

        logger.exception("Registration validation failed.")
        raise HTTPException(
            status_code=400,
            detail="Unable to create registration.",
        ) from None

    except Exception:
        logger.exception("Google Sheets registration creation failed.")
        raise HTTPException(
            status_code=503,
            detail=(
                "Unable to start registration. "
                "Please try again."
            ),
        ) from None

    return {
        "message": (
            "Open Telegram and start the bot "
            "to receive your OTP."
        ),
        "verification_method": "telegram",
        "telegram_link": telegram_link,
        "phone": phone,
    }


# =====================================================
# VERIFY REGISTRATION
# =====================================================

@router.post("/verify")
def verify_registration(data: VerifyRegistrationRequest):

    phone = _clean_phone(data.phone)

    try:
        with AUTH_LOCK:

            row = get_pending_by_phone(phone)

            if not row:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "No pending registration found. "
                        "Please register again."
                    ),
                )

            if not row.get("telegram_chat_id"):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Please open the Telegram link "
                        "and press Start first."
                    ),
                )

            if not row.get("otp_hash") or not row.get("otp_salt"):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "OTP has not been generated. "
                        "Start the Telegram bot."
                    ),
                )

            attempts = int(row.get("otp_attempts") or 0)

            if attempts >= 5:
                raise HTTPException(
                    status_code=429,
                    detail=(
                        "Too many incorrect attempts. "
                        "Please register again."
                    ),
                )

            expiry = _as_utc(row.get("otp_expires_at"))

            if not expiry or expiry <= _now():
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Telegram OTP expired. "
                        "Please register again."
                    ),
                )

            expected_digest = otp_digest(
                data.otp,
                row["otp_salt"],
            )

            valid = secrets.compare_digest(
                expected_digest,
                row["otp_hash"],
            )

            if not valid:
                increment_registration_attempts(phone)
                raise HTTPException(
                    status_code=400,
                    detail="Invalid Telegram OTP.",
                )

            user = complete_registration(phone)

            if not user:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Registration could not be completed. "
                        "Please register again."
                    ),
                )

    except HTTPException:
        raise

    except ValueError as exc:
        if str(exc) == "PHONE_ALREADY_REGISTERED":
            raise HTTPException(
                status_code=409,
                detail="This phone number is already registered.",
            ) from None

        logger.exception("Registration completion failed.")
        raise HTTPException(
            status_code=503,
            detail="Could not complete registration.",
        ) from None

    except Exception:
        logger.exception(
            "Google Sheets registration verification failed."
        )
        raise HTTPException(
            status_code=503,
            detail="Could not complete registration.",
        ) from None

    return {
        "access_token": create_access_token(user["id"]),
        "token_type": "bearer",
        "user": _public_user(user),
    }


# =====================================================
# LOGIN + HISTORICAL ORB + AUTO PAPER TRADE BACKFILL
# =====================================================

@router.post("/login")
def login(data: LoginRequest):

    phone = _clean_phone(data.identifier)

    if len(phone) < 8 or len(phone) > 15:
        raise HTTPException(
            status_code=401,
            detail="Invalid phone number or password.",
        )

    try:
        user = get_user_by_phone(phone)

    except Exception:
        logger.exception("Google Sheets login lookup failed.")
        raise HTTPException(
            status_code=503,
            detail="Login service temporarily unavailable.",
        ) from None

    password_valid = False

    if user:
        try:
            password_valid = verify_password(
                data.password,
                user.get("password_hash", ""),
            )
        except Exception:
            logger.exception(
                "Password verification failed for user_id=%s",
                user.get("id"),
            )

    if (
        not user
        or not user.get("is_active")
        or not password_valid
    ):
        try:
            record_login(
                user["id"] if user else None,
                phone,
                "FAILED",
            )
        except Exception:
            logger.exception(
                "Failed to record unsuccessful login."
            )

        raise HTTPException(
            status_code=401,
            detail="Invalid phone number or password.",
        )

    if not user.get("telegram_verified"):
        try:
            record_login(
                user["id"],
                phone,
                "BLOCKED - NOT VERIFIED",
            )
        except Exception:
            logger.exception(
                "Failed to record blocked login."
            )

        raise HTTPException(
            status_code=403,
            detail=(
                "Please complete Telegram verification "
                "before logging in."
            ),
        )

    try:
        with AUTH_LOCK:
            record_login(
                user["id"],
                phone,
                "SUCCESS",
            )

    except Exception:
        logger.exception(
            "Failed to record successful login."
        )
        raise HTTPException(
            status_code=503,
            detail=(
                "Unable to complete login. "
                "Please try again."
            ),
        ) from None

    # Capture the successful login time in Indian Standard Time.
    login_time = datetime.now(IST)

    # Create token before replay/backfill. Those tasks must never
    # turn a valid login into a failed login.
    access_token = create_access_token(
        user["id"]
    )

    # Resolve this user's Telegram chat ID.
    chat_id = None

    try:
        telegram_account = get_telegram_user_by_phone(
            phone
        )

        chat_id = (
            telegram_account.get("telegram_chat_id")
            if telegram_account
            else None
        )

    except Exception:
        logger.exception(
            "Unable to resolve Telegram account after login. "
            "UserID=%s",
            user["id"],
        )

    # -------------------------------------------------
    # STEP 1: BACKFILL TODAY'S ORB HISTORY
    # -------------------------------------------------
    #
    # This must happen before Auto Paper Trading backfill
    # and before Telegram replay, so both can read today's
    # historical ORB events.
    #
    try:
        from ..services.trade_excel_recorder_service import (
            backfill_today_orb_events,
        )

        orb_result = backfill_today_orb_events(
            login_time=login_time,
        )

        logger.info(
            "Login ORB history backfill completed. "
            "UserID=%s Result=%s",
            user["id"],
            orb_result,
        )

    except Exception:
        logger.exception(
            "Login ORB history backfill failed. UserID=%s",
            user["id"],
        )

    # -------------------------------------------------
    # STEP 2: BACKFILL AUTO PAPER TRADES FOR THIS USER
    # -------------------------------------------------
    #
    # Function checks this user's Auto Trading setting.
    # It must not create trades for other users.
    #
    try:
        from ..services.auto_paper_trading import (
            backfill_auto_paper_trading_for_user,
        )

        auto_result = backfill_auto_paper_trading_for_user(
            user_id=user["id"],
            login_time=login_time,
        )

        logger.info(
            "Login Auto Paper Trading backfill completed. "
            "UserID=%s Result=%s",
            user["id"],
            auto_result,
        )

    except Exception:
        logger.exception(
            "Login Auto Paper Trading backfill failed. "
            "UserID=%s",
            user["id"],
        )

    # -------------------------------------------------
    # STEP 3: REPLAY TODAY'S ORB EVENTS TO THIS USER
    # -------------------------------------------------
    #
    # Replay is sent only to this user's Telegram chat.
    # Historical events must not be added to the global
    # Telegram broadcast queue.
    #
    if chat_id:
        try:
            replayed = replay_today_orb_events(
                chat_id=chat_id,
                login_time=login_time,
            )

            logger.info(
                "Login ORB replay completed. "
                "UserID=%s Date=%s LoginTime=%s Delivered=%s",
                user["id"],
                login_time.date().isoformat(),
                login_time.strftime("%H:%M:%S"),
                replayed,
            )

        except Exception:
            logger.exception(
                "ORB replay failed after successful login. "
                "UserID=%s",
                user["id"],
            )

    else:
        logger.warning(
            "ORB replay skipped: no Telegram chat ID. UserID=%s",
            user["id"],
        )

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user": _public_user(user),
    }


# =====================================================
# PROFILE
# =====================================================

@router.get("/me")
def me(user=Depends(current_user)):
    return {"user": user}


# =====================================================
# CHANGE PASSWORD
# =====================================================

@router.post("/change-password")
def change_password(
    data: ChangePasswordRequest,
    user=Depends(current_user),
):

    try:
        with AUTH_LOCK:

            account = get_user_by_id(user["id"])

            if not account or not account.get("is_active"):
                raise HTTPException(
                    status_code=401,
                    detail="User account is unavailable.",
                )

            try:
                password_valid = verify_password(
                    data.current_password,
                    account["password_hash"],
                )
            except Exception:
                password_valid = False

            if not password_valid:
                raise HTTPException(
                    status_code=400,
                    detail="Current password is incorrect.",
                )

            if data.current_password == data.new_password:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "New password must be different "
                        "from the current password."
                    ),
                )

            new_hash = hash_password(
                data.new_password
            )

            update_password(
                user["id"],
                new_hash,
            )

            delete_password_reset(
                user["id"]
            )

    except HTTPException:
        raise

    except Exception:
        logger.exception(
            "Google Sheets password change failed."
        )
        raise HTTPException(
            status_code=503,
            detail=(
                "Unable to change password. Please try again."
            ),
        ) from None

    return {
        "success": True,
        "message": "Password changed successfully.",
    }


# =====================================================
# FORGOT PASSWORD - SEND TELEGRAM OTP
# =====================================================

@router.post("/forgot-password/request")
def forgot_password_request(
    data: ForgotPasswordRequest,
):

    phone = _clean_phone(data.phone)
    generic_response = _generic_reset_response()

    try:
        account = get_telegram_user_by_phone(
            phone
        )

        if (
            not account
            or not account.get("telegram_chat_id")
        ):
            return generic_response

        user_id = account["id"]

        try:
            chat_id = int(
                account["telegram_chat_id"]
            )
        except (TypeError, ValueError):
            return generic_response

        with AUTH_LOCK:

            existing = get_password_reset(
                user_id
            )

            now = _now()

            if existing:
                last_sent = _as_utc(
                    existing.get("last_sent_at")
                )

                expiry = _as_utc(
                    existing.get("expires_at")
                )

                if (
                    last_sent
                    and now - last_sent
                    < timedelta(seconds=60)
                ):
                    return generic_response

                if (
                    expiry
                    and expiry > now
                    and int(
                        existing.get("send_count") or 0
                    ) >= 5
                ):
                    return generic_response

            otp = make_otp()
            salt = secrets.token_hex(16)
            digest = otp_digest(
                otp,
                salt,
            )

            save_password_reset(
                user_id=user_id,
                otp_hash=digest,
                otp_salt=salt,
                expires_at=now + timedelta(minutes=10),
            )

        try:
            send_telegram_message(
                chat_id,
                (
                    "MarketMind AI - Password Reset\n\n"
                    f"Your password reset OTP is: {otp}\n\n"
                    "This code expires in 10 minutes.\n"
                    "You have a maximum of 5 verification attempts.\n\n"
                    "Do not share this code with anyone."
                ),
            )

        except Exception:
            logger.exception(
                "Telegram password reset delivery failed "
                "for user_id=%s",
                user_id,
            )

            raise HTTPException(
                status_code=503,
                detail=(
                    "Telegram could not deliver your OTP. "
                    "Please try again after the resend cooldown."
                ),
            ) from None

        logger.info(
            "Password reset OTP sent through Telegram "
            "for user_id=%s",
            user_id,
        )

    except HTTPException:
        raise

    except Exception:
        logger.exception(
            "Google Sheets forgot-password request failed."
        )

        raise HTTPException(
            status_code=503,
            detail=(
                "Unable to request a password reset. "
                "Please try again."
            ),
        ) from None

    return generic_response


# =====================================================
# FORGOT PASSWORD - VERIFY OTP AND RESET
# =====================================================

@router.post("/forgot-password/reset")
def forgot_password_reset(
    data: ResetPasswordRequest,
):

    phone = _clean_phone(data.phone)

    try:
        with AUTH_LOCK:

            user = get_telegram_user_by_phone(
                phone
            )

            if not user:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Invalid or expired reset OTP. "
                        "Request a new OTP."
                    ),
                )

            user_id = user["id"]

            row = get_password_reset(
                user_id
            )

            if not row:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Invalid or expired reset OTP. "
                        "Request a new OTP."
                    ),
                )

            attempts = int(
                row.get("attempts") or 0
            )

            if attempts >= 5:
                raise HTTPException(
                    status_code=429,
                    detail=(
                        "Too many incorrect attempts. "
                        "Request a new OTP."
                    ),
                )

            expiry = _as_utc(
                row.get("expires_at")
            )

            if not expiry or expiry <= _now():
                delete_password_reset(
                    user_id
                )

                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Reset OTP expired. "
                        "Please request a new OTP."
                    ),
                )

            valid = secrets.compare_digest(
                otp_digest(
                    data.otp,
                    row["otp_salt"],
                ),
                row["otp_hash"],
            )

            if not valid:
                increment_reset_attempts(
                    user_id
                )

                raise HTTPException(
                    status_code=400,
                    detail="Invalid reset OTP.",
                )

            new_hash = hash_password(
                data.new_password
            )

            update_password(
                user_id,
                new_hash,
            )

            delete_password_reset(
                user_id
            )

    except HTTPException:
        raise

    except Exception:
        logger.exception(
            "Google Sheets password reset failed."
        )

        raise HTTPException(
            status_code=503,
            detail=(
                "Unable to reset password. Please try again."
            ),
        ) from None

    logger.info(
        "Password reset completed for user_id=%s",
        user_id,
    )

    return {
        "success": True,
        "message": (
            "Password reset successfully. Please log in."
        ),
    }


# =====================================================
# LOGOUT
# =====================================================

@router.post("/logout")
def logout(user=Depends(current_user)):
    return {"message": "Logged out."}

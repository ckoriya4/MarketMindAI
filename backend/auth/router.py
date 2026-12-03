
import hashlib
import logging
import os
import secrets

from datetime import timedelta

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from psycopg.errors import UniqueViolation

from ..services.database import get_user_db_connection
from ..services.telegram_service import send_telegram_message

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
    utc_now,
)

logger = logging.getLogger("marketmind.auth")

router = APIRouter(
    prefix="/api/auth",
    tags=["Authentication"],
)


# =====================================================
# REQUEST MODELS
# =====================================================

class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8, max_length=128)


class ForgotPasswordRequest(BaseModel):
    phone: str = Field(min_length=8, max_length=20)


class ResetPasswordRequest(BaseModel):
    phone: str = Field(min_length=8, max_length=20)
    otp: str = Field(pattern=r"^\d{6}$")
    new_password: str = Field(min_length=8, max_length=128)


# =====================================================
# HELPERS
# =====================================================

def _clean_phone(phone: str) -> str:
    return phone.strip().replace(" ", "").replace("-", "")


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _bot_link(token: str) -> str:
    username = os.getenv(
        "TELEGRAM_BOT_USERNAME", ""
    ).strip().lstrip("@")

    if not username:
        raise HTTPException(
            503,
            "Telegram bot username is not configured."
        )

    return f"https://t.me/{username}?start={token}"


def _ensure_password_reset_table(conn):
    """
    Create the reset OTP table in USER_DATABASE_URL if it
    does not already exist.
    """

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mm_password_reset_otps (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL UNIQUE,
            otp_hash TEXT NOT NULL,
            otp_salt TEXT NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            send_count INTEGER NOT NULL DEFAULT 1,
            last_sent_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS
        idx_mm_password_reset_otps_user_id
        ON mm_password_reset_otps(user_id)
        """
    )


# =====================================================
# AUTHENTICATED USER
# =====================================================

def current_user(authorization: str = Header(default="")):

    if not authorization.startswith("Bearer "):
        raise HTTPException(
            401,
            "Authentication required."
        )

    try:
        user_id = decode_access_token(
            authorization[7:].strip()
        )

    except Exception:
        raise HTTPException(
            401,
            "Session expired. Please log in again."
        ) from None

    try:
        with get_user_db_connection() as conn:

            user = conn.execute(
                """
                SELECT
                    id,
                    full_name,
                    email,
                    phone,
                    email_verified,
                    phone_verified,
                    telegram_verified,
                    is_active,
                    created_at
                FROM mm_users
                WHERE id = %s
                  AND is_active = TRUE
                """,
                (user_id,),
            ).fetchone()

    except Exception:
        logger.exception(
            "Current user lookup failed"
        )

        raise HTTPException(
            503,
            "Unable to verify user session."
        ) from None

    if not user:
        raise HTTPException(
            401,
            "User account is unavailable."
        )

    return user


# =====================================================
# REGISTER
# =====================================================

@router.post("/register")
def register(data: RegisterRequest):

    full_name = data.full_name.strip()
    phone = _clean_phone(data.phone)
    password_hash = hash_password(data.password)

    raw_token = secrets.token_urlsafe(32)
    hashed_token = _token_hash(raw_token)

    try:
        with get_user_db_connection() as conn:

            conn.execute(
                """
                DELETE FROM mm_pending_registrations
                WHERE token_expires_at <= NOW()
                """
            )

            existing = conn.execute(
                """
                SELECT id
                FROM mm_users
                WHERE phone = %s
                LIMIT 1
                """,
                (phone,),
            ).fetchone()

            if existing:
                raise HTTPException(
                    409,
                    "This phone number is already registered."
                )

            pending = conn.execute(
                """
                SELECT id
                FROM mm_pending_registrations
                WHERE phone = %s
                LIMIT 1
                """,
                (phone,),
            ).fetchone()

            if pending:
                raise HTTPException(
                    409,
                    "A registration is already pending for this phone."
                )

            conn.execute(
                """
                INSERT INTO mm_pending_registrations (
                    full_name,
                    phone,
                    password_hash,
                    token_hash,
                    token_expires_at,
                    created_at
                )
                VALUES (
                    %s, %s, %s, %s,
                    NOW() + INTERVAL '15 minutes',
                    NOW()
                )
                """,
                (
                    full_name,
                    phone,
                    password_hash,
                    hashed_token,
                ),
            )

    except HTTPException:
        raise

    except UniqueViolation:
        raise HTTPException(
            409,
            "This phone number already has a registration."
        ) from None

    except Exception:
        logger.exception(
            "Registration creation failed"
        )

        raise HTTPException(
            503,
            "Unable to start registration. Please try again."
        ) from None

    return {
        "message": "Open Telegram and start the bot to receive your OTP.",
        "verification_method": "telegram",
        "telegram_link": _bot_link(raw_token),
        "phone": phone,
    }


# =====================================================
# VERIFY REGISTRATION
# =====================================================

@router.post("/verify")
def verify_registration(data: VerifyRegistrationRequest):

    phone = _clean_phone(data.phone)
    verification_error = None
    user = None

    try:
        with get_user_db_connection() as conn:

            row = conn.execute(
                """
                SELECT
                    id,
                    full_name,
                    phone,
                    password_hash,
                    telegram_chat_id,
                    otp_hash,
                    otp_salt,
                    otp_expires_at,
                    otp_attempts
                FROM mm_pending_registrations
                WHERE phone = %s
                FOR UPDATE
                """,
                (phone,),
            ).fetchone()

            if not row:
                verification_error = (
                    400,
                    "No pending registration found. Please register again."
                )

            elif not row["telegram_chat_id"]:
                verification_error = (
                    400,
                    "Please open the Telegram link and press Start first."
                )

            elif not row["otp_hash"] or not row["otp_salt"]:
                verification_error = (
                    400,
                    "OTP has not been generated. Start the Telegram bot."
                )

            elif row["otp_attempts"] >= 5:
                verification_error = (
                    429,
                    "Too many incorrect attempts. Please register again."
                )

            else:

                valid = (
                    row["otp_expires_at"] is not None
                    and row["otp_expires_at"] > utc_now()
                    and secrets.compare_digest(
                        otp_digest(data.otp, row["otp_salt"]),
                        row["otp_hash"],
                    )
                )

                if not valid:

                    conn.execute(
                        """
                        UPDATE mm_pending_registrations
                        SET otp_attempts = otp_attempts + 1
                        WHERE id = %s
                        """,
                        (row["id"],),
                    )

                    verification_error = (
                        400,
                        "Invalid or expired Telegram OTP."
                    )

                else:

                    user = conn.execute(
                        """
                        INSERT INTO mm_users (
                            full_name,
                            email,
                            phone,
                            password_hash,
                            email_verified,
                            phone_verified,
                            telegram_verified,
                            is_active,
                            created_at
                        )
                        VALUES (
                            %s, NULL, %s, %s,
                            FALSE, FALSE, TRUE, TRUE, NOW()
                        )
                        RETURNING
                            id,
                            full_name,
                            email,
                            phone,
                            email_verified,
                            phone_verified,
                            telegram_verified
                        """,
                        (
                            row["full_name"],
                            row["phone"],
                            row["password_hash"],
                        ),
                    ).fetchone()

                    conn.execute(
                        """
                        INSERT INTO mm_user_telegram (
                            user_id,
                            chat_id,
                            linked_at,
                            created_at
                        )
                        VALUES (%s, %s, NOW(), NOW())
                        """,
                        (
                            user["id"],
                            row["telegram_chat_id"],
                        ),
                    )

                    conn.execute(
                        """
                        DELETE FROM mm_pending_registrations
                        WHERE id = %s
                        """,
                        (row["id"],),
                    )

    except UniqueViolation:
        raise HTTPException(
            409,
            "This phone number or Telegram account is already registered."
        ) from None

    except Exception:
        logger.exception(
            "Telegram registration verification failed"
        )

        raise HTTPException(
            503,
            "Could not complete registration."
        ) from None

    if verification_error:
        raise HTTPException(
            verification_error[0],
            verification_error[1],
        )

    return {
        "access_token": create_access_token(user["id"]),
        "token_type": "bearer",
        "user": user,
    }


# =====================================================
# LOGIN
# =====================================================

@router.post("/login")
def login(data: LoginRequest):

    phone = _clean_phone(data.identifier)

    try:
        with get_user_db_connection() as conn:

            user = conn.execute(
                """
                SELECT
                    id,
                    full_name,
                    email,
                    phone,
                    password_hash,
                    email_verified,
                    phone_verified,
                    telegram_verified,
                    is_active
                FROM mm_users
                WHERE phone = %s
                LIMIT 1
                """,
                (phone,),
            ).fetchone()

    except Exception:
        logger.exception(
            "Login database lookup failed"
        )

        raise HTTPException(
            503,
            "Login service temporarily unavailable."
        ) from None

    if (
        not user
        or not user["is_active"]
        or not verify_password(
            data.password,
            user["password_hash"]
        )
    ):
        raise HTTPException(
            401,
            "Invalid phone number or password."
        )

    if not (
        user["telegram_verified"]
        or user["email_verified"]
        or user["phone_verified"]
    ):
        raise HTTPException(
            403,
            "Please complete Telegram verification before logging in."
        )

    public_user = {
        key: user[key]
        for key in (
            "id",
            "full_name",
            "email",
            "phone",
            "email_verified",
            "phone_verified",
            "telegram_verified",
        )
    }

    return {
        "access_token": create_access_token(user["id"]),
        "token_type": "bearer",
        "user": public_user,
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
        with get_user_db_connection() as conn:

            _ensure_password_reset_table(conn)

            account = conn.execute(
                """
                SELECT password_hash
                FROM mm_users
                WHERE id = %s
                  AND is_active = TRUE
                FOR UPDATE
                """,
                (user["id"],),
            ).fetchone()

            if not account:
                raise HTTPException(
                    401,
                    "User account is unavailable."
                )

            if not verify_password(
                data.current_password,
                account["password_hash"],
            ):
                raise HTTPException(
                    400,
                    "Current password is incorrect."
                )

            if data.current_password == data.new_password:
                raise HTTPException(
                    400,
                    "New password must be different from the current password."
                )

            conn.execute(
                """
                UPDATE mm_users
                SET password_hash = %s
                WHERE id = %s
                  AND is_active = TRUE
                """,
                (
                    hash_password(data.new_password),
                    user["id"],
                ),
            )

            conn.execute(
                """
                DELETE FROM mm_password_reset_otps
                WHERE user_id = %s
                """,
                (user["id"],),
            )

    except HTTPException:
        raise

    except Exception:
        logger.exception(
            "Password change failed"
        )

        raise HTTPException(
            503,
            "Unable to change password. Please try again."
        ) from None

    return {
        "success": True,
        "message": "Password changed successfully."
    }


# =====================================================
# FORGOT PASSWORD - SEND TELEGRAM OTP
# =====================================================

@router.post("/forgot-password/request")
def forgot_password_request(data: ForgotPasswordRequest):

    phone = _clean_phone(data.phone)

    generic_response = {
        "success": True,
        "message": (
            "If this account has a linked Telegram account, "
            "a password reset OTP will be sent there."
        ),
    }

    otp = None
    chat_id = None
    user_id = None

    try:

        # ---------------------------------------------
        # FIND THE EXISTING LINKED TELEGRAM ACCOUNT
        # ---------------------------------------------

        with get_user_db_connection() as conn:

            _ensure_password_reset_table(conn)

            account = conn.execute(
                """
                SELECT
                    u.id,
                    t.chat_id
                FROM mm_users u
                INNER JOIN mm_user_telegram t
                    ON t.user_id = u.id
                WHERE u.phone = %s
                  AND u.is_active = TRUE
                  AND u.telegram_verified = TRUE
                LIMIT 1
                """,
                (phone,),
            ).fetchone()

            if not account or not account["chat_id"]:
                logger.warning(
                    "Password reset requested but no linked Telegram account was found."
                )
                return generic_response

            user_id = account["id"]
            chat_id = int(account["chat_id"])

            # -----------------------------------------
            # CHECK RESEND LIMITS
            # -----------------------------------------

            existing = conn.execute(
                """
                SELECT
                    id,
                    last_sent_at,
                    send_count,
                    expires_at
                FROM mm_password_reset_otps
                WHERE user_id = %s
                FOR UPDATE
                """,
                (user_id,),
            ).fetchone()

            now = utc_now()

            if existing:

                last_sent = existing["last_sent_at"]

                if (
                    last_sent is not None
                    and now - last_sent < timedelta(seconds=60)
                ):
                    logger.info(
                        "Password reset OTP resend blocked by 60-second cooldown."
                    )
                    return generic_response

                # A fresh OTP cycle is allowed after expiry.
                if (
                    existing["expires_at"] > now
                    and existing["send_count"] >= 5
                ):
                    logger.warning(
                        "Password reset OTP resend limit reached."
                    )
                    return generic_response

            # -----------------------------------------
            # GENERATE OTP
            # -----------------------------------------

            otp = make_otp()
            salt = secrets.token_hex(16)
            digest = otp_digest(otp, salt)

            # -----------------------------------------
            # SAVE OTP IN USER DATABASE
            # -----------------------------------------

            conn.execute(
                """
                INSERT INTO mm_password_reset_otps (
                    user_id,
                    otp_hash,
                    otp_salt,
                    expires_at,
                    attempts,
                    send_count,
                    last_sent_at,
                    created_at
                )
                VALUES (
                    %s,
                    %s,
                    %s,
                    NOW() + INTERVAL '10 minutes',
                    0,
                    1,
                    NOW(),
                    NOW()
                )
                ON CONFLICT (user_id)
                DO UPDATE SET
                    otp_hash = EXCLUDED.otp_hash,
                    otp_salt = EXCLUDED.otp_salt,
                    expires_at = EXCLUDED.expires_at,
                    attempts = 0,
                    send_count = CASE
                        WHEN mm_password_reset_otps.expires_at <= NOW()
                        THEN 1
                        ELSE mm_password_reset_otps.send_count + 1
                    END,
                    last_sent_at = NOW(),
                    created_at = NOW()
                """,
                (
                    user_id,
                    digest,
                    salt,
                ),
            )

        # ---------------------------------------------
        # DATABASE TRANSACTION HAS COMMITTED
        # NOW SEND DIRECTLY TO THE SAVED TELEGRAM CHAT
        # ---------------------------------------------

        try:

            send_telegram_message(
                chat_id,
                "MarketMind AI - Password Reset\n\n"
                f"Your password reset OTP is: {otp}\n\n"
                "This code expires in 10 minutes.\n"
                "You have a maximum of 5 verification attempts.\n\n"
                "Do not share this code with anyone.",
            )

            logger.info(
                "Password reset OTP successfully sent through Telegram for user_id=%s",
                user_id,
            )

        except Exception:

            logger.exception(
                "TELEGRAM DELIVERY FAILED for password reset user_id=%s",
                user_id,
            )

            # Remove the undelivered OTP so the user can request
            # another one without being locked out by cooldown.
            try:

                with get_user_db_connection() as conn:

                    conn.execute(
                        """
                        DELETE FROM mm_password_reset_otps
                        WHERE user_id = %s
                          AND otp_hash = %s
                        """,
                        (
                            user_id,
                            digest,
                        ),
                    )

            except Exception:

                logger.exception(
                    "Could not remove undelivered password reset OTP."
                )

            raise HTTPException(
                503,
                "Telegram could not deliver your OTP. Please try again."
            ) from None

    except HTTPException:
        raise

    except Exception:

        logger.exception(
            "Forgot password request failed."
        )

        raise HTTPException(
            503,
            "Unable to request a password reset. Please check the server logs."
        ) from None

    return generic_response


# =====================================================
# FORGOT PASSWORD - VERIFY OTP AND RESET
# =====================================================

@router.post("/forgot-password/reset")
def forgot_password_reset(data: ResetPasswordRequest):

    phone = _clean_phone(data.phone)

    verification_error = None
    user_id = None

    try:

        with get_user_db_connection() as conn:

            _ensure_password_reset_table(conn)

            row = conn.execute(
                """
                SELECT
                    r.id AS reset_id,
                    r.otp_hash,
                    r.otp_salt,
                    r.expires_at,
                    r.attempts,
                    u.id AS user_id
                FROM mm_password_reset_otps r
                INNER JOIN mm_users u
                    ON u.id = r.user_id
                WHERE u.phone = %s
                  AND u.is_active = TRUE
                  AND u.telegram_verified = TRUE
                FOR UPDATE OF r, u
                """,
                (phone,),
            ).fetchone()

            if not row:

                verification_error = (
                    400,
                    "Invalid or expired reset OTP. Request a new OTP."
                )

            elif row["attempts"] >= 5:

                verification_error = (
                    429,
                    "Too many incorrect attempts. Request a new OTP."
                )

            elif row["expires_at"] <= utc_now():

                conn.execute(
                    """
                    DELETE FROM mm_password_reset_otps
                    WHERE id = %s
                    """,
                    (row["reset_id"],),
                )

                verification_error = (
                    400,
                    "Reset OTP expired. Please request a new OTP."
                )

            else:

                valid = secrets.compare_digest(
                    otp_digest(
                        data.otp,
                        row["otp_salt"],
                    ),
                    row["otp_hash"],
                )

                if not valid:

                    conn.execute(
                        """
                        UPDATE mm_password_reset_otps
                        SET attempts = attempts + 1
                        WHERE id = %s
                        """,
                        (row["reset_id"],),
                    )

                    verification_error = (
                        400,
                        "Invalid reset OTP."
                    )

                else:

                    user_id = row["user_id"]

                    conn.execute(
                        """
                        UPDATE mm_users
                        SET password_hash = %s
                        WHERE id = %s
                          AND is_active = TRUE
                        """,
                        (
                            hash_password(data.new_password),
                            user_id,
                        ),
                    )

                    conn.execute(
                        """
                        DELETE FROM mm_password_reset_otps
                        WHERE id = %s
                        """,
                        (row["reset_id"],),
                    )

    except HTTPException:
        raise

    except Exception:

        logger.exception(
            "Password reset failed."
        )

        raise HTTPException(
            503,
            "Unable to reset password. Please try again."
        ) from None

    # Raise only AFTER the transaction commits.
    # Otherwise the attempt counter or expired-row deletion
    # would be rolled back.
    if verification_error:

        raise HTTPException(
            verification_error[0],
            verification_error[1],
        )

    logger.info(
        "Password reset completed successfully for user_id=%s",
        user_id,
    )

    return {
        "success": True,
        "message": "Password reset successfully. Please log in."
    }


# =====================================================
# LOGOUT
# =====================================================

@router.post("/logout")
def logout(user=Depends(current_user)):
    return {"message": "Logged out."}

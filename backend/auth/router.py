
import hashlib
import logging
import os
import secrets

from fastapi import APIRouter, Depends, Header, HTTPException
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
# CURRENT USER
# =====================================================

def current_user(authorization: str = Header(default="")):

    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "Authentication required.")

    token = authorization[7:].strip()

    try:
        user_id = decode_access_token(token)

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
                    telegram_verified
                FROM mm_users
                WHERE id = %s
                  AND is_active = TRUE
                """,
                (user_id,),
            ).fetchone()

    except Exception:
        logger.exception("Current user lookup failed")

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
# TOKEN HASH
# =====================================================

def _token_hash(token: str) -> str:

    return hashlib.sha256(
        token.encode("utf-8")
    ).hexdigest()


# =====================================================
# TELEGRAM BOT LINK
# =====================================================

def _bot_link(token: str) -> str:

    username = os.getenv(
        "TELEGRAM_BOT_USERNAME",
        ""
    ).strip().lstrip("@")

    if not username:
        raise HTTPException(
            503,
            "Telegram bot username is not configured."
        )

    return f"https://t.me/{username}?start={token}"


# =====================================================
# REGISTER
# =====================================================

@router.post("/register")
def register(data: RegisterRequest):

    full_name = data.full_name.strip()
    phone = data.phone.strip()

    password_hash = hash_password(data.password)

    raw_token = secrets.token_urlsafe(32)
    hashed_token = _token_hash(raw_token)

    try:
        with get_user_db_connection() as conn:

            # Remove expired pending registrations.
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
                    "A registration is already pending for this phone. "
                    "Wait for it to expire or try again later."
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
                    %s,
                    %s,
                    %s,
                    %s,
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
        logger.exception("Registration creation failed")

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
# VERIFY TELEGRAM OTP
# =====================================================

@router.post("/verify")
def verify_registration(data: VerifyRegistrationRequest):

    phone = data.phone.strip()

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
                raise HTTPException(
                    400,
                    "No pending registration found. Please register again."
                )

            if not row["telegram_chat_id"]:
                raise HTTPException(
                    400,
                    "Please open the Telegram link and press Start first."
                )

            if not row["otp_hash"] or not row["otp_salt"]:
                raise HTTPException(
                    400,
                    "OTP has not been generated. Start the Telegram bot."
                )

            if row["otp_attempts"] >= 5:
                raise HTTPException(
                    429,
                    "Too many incorrect attempts. Please register again."
                )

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

                raise HTTPException(
                    400,
                    "Invalid or expired Telegram OTP."
                )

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
                    %s,
                    NULL,
                    %s,
                    %s,
                    FALSE,
                    FALSE,
                    TRUE,
                    TRUE,
                    NOW()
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

    except HTTPException:
        raise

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

    return {
        "access_token": create_access_token(user["id"]),
        "token_type": "bearer",
        "user": user,
    }


# =====================================================
# LOGIN - PHONE + PASSWORD
# =====================================================

@router.post("/login")
def login(data: LoginRequest):

    phone = data.identifier.strip()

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
        logger.exception("Login database lookup failed")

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

    # Existing verified accounts remain able to log in.
    # New accounts use Telegram verification.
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
# GET CURRENT USER
# =====================================================

@router.get("/me")
def me(user=Depends(current_user)):

    return {
        "user": user
    }


# =====================================================
# LOGOUT
# =====================================================

@router.post("/logout")
def logout(user=Depends(current_user)):

    return {
        "message": "Logged out."
    }

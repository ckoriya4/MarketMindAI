
"""
MarketMind AI - Excel Authentication Storage

Workbook:
backend/authentication/MarketMindAI_Users.xlsx

Sheets:
1. Registered Users
2. Pending Registrations
3. Login History
4. Password Reset

Passwords and OTPs are stored as hashes, never as plain text.
All timestamps are stored in UTC.

IMPORTANT:
- Use one backend worker.
- Use persistent storage on Render.
- Do not use this Excel workbook as a multi-worker database.
"""

import os
import threading
import secrets
import hmac
import logging

from pathlib import Path
from datetime import datetime, timezone

from openpyxl import Workbook, load_workbook


logger = logging.getLogger("marketmind.user_excel_store")


# =========================================================
# CONFIGURATION
# =========================================================

BASE_DIR = Path(__file__).resolve().parents[1]

# Default location:
# backend/authentication/MarketMindAI_Users.xlsx
#
# On Render, set AUTH_EXCEL_DIR to a mounted persistent
# directory, for example /var/data/authentication.

EXCEL_DIR = Path(
    os.getenv(
        "AUTH_EXCEL_DIR",
        str(BASE_DIR / "authentication"),
    )
)

EXCEL_FILE = EXCEL_DIR / "MarketMindAI_Users.xlsx"
TEMP_FILE = EXCEL_DIR / "MarketMindAI_Users.tmp.xlsx"

LOCK = threading.RLock()


USER_HEADERS = [
    "User ID",
    "Full Name",
    "Email",
    "Phone",
    "Password Hash",
    "Email Verified",
    "Phone Verified",
    "Telegram Verified",
    "Is Active",
    "Created At",
    "Last Login",
]

PENDING_HEADERS = [
    "Registration ID",
    "Full Name",
    "Phone",
    "Password Hash",
    "Token Hash",
    "Token Expires At",
    "Telegram Chat ID",
    "OTP Hash",
    "OTP Salt",
    "OTP Expires At",
    "OTP Attempts",
    "Created At",
    "OTP Last Sent At",
    "OTP Send Count",
]

LOGIN_HEADERS = [
    "Login ID",
    "User ID",
    "Phone",
    "Login Date",
    "Login Status",
]

RESET_HEADERS = [
    "Reset ID",
    "User ID",
    "OTP Hash",
    "OTP Salt",
    "Expires At",
    "Attempts",
    "Send Count",
    "Last Sent At",
    "Created At",
]


# =========================================================
# GENERAL HELPERS
# =========================================================

def now_utc():
    return datetime.now(timezone.utc)


def _new_id():
    return secrets.token_hex(16)


def _next_user_id(ws):
    """Generate a numeric ID compatible with the JWT security module."""
    highest = 0

    for row in range(2, ws.max_row + 1):
        value = ws.cell(row, 1).value

        try:
            highest = max(highest, int(value))
        except (TypeError, ValueError):
            continue

    return highest + 1


def _as_utc(value):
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


def _save(wb):
    EXCEL_DIR.mkdir(parents=True, exist_ok=True)

    try:
        wb.save(TEMP_FILE)
        os.replace(TEMP_FILE, EXCEL_FILE)
    finally:
        try:
            wb.close()
        except Exception:
            pass


def _open():
    initialize()
    return load_workbook(EXCEL_FILE)


def _find_by_value(ws, column, value):
    for row in range(2, ws.max_row + 1):
        current = ws.cell(row, column).value

        if str(current) == str(value):
            return row

    return None


def _ensure_headers(ws, expected):
    existing = [
        ws.cell(1, index + 1).value
        for index in range(len(expected))
    ]

    if not any(existing):
        for index, header in enumerate(expected, start=1):
            ws.cell(1, index).value = header
        return

    # Existing workbooks may have the earlier version of
    # Pending Registrations without the two resend columns.
    for index, header in enumerate(expected, start=1):
        current = ws.cell(1, index).value

        if current is None:
            ws.cell(1, index).value = header
        elif current != header:
            raise RuntimeError(
                f"Unexpected column structure in sheet "
                f"'{ws.title}' at column {index}: "
                f"expected '{header}', found '{current}'."
            )


# =========================================================
# INITIALIZE WORKBOOK
# =========================================================

def initialize():
    with LOCK:
        EXCEL_DIR.mkdir(parents=True, exist_ok=True)

        if not EXCEL_FILE.exists():
            wb = Workbook()

            users = wb.active
            users.title = "Registered Users"
            users.append(USER_HEADERS)

            pending = wb.create_sheet("Pending Registrations")
            pending.append(PENDING_HEADERS)

            login = wb.create_sheet("Login History")
            login.append(LOGIN_HEADERS)

            reset = wb.create_sheet("Password Reset")
            reset.append(RESET_HEADERS)

            _save(wb)

            logger.info(
                "Created authentication workbook: %s",
                EXCEL_FILE,
            )
            return

        # Validate existing workbook and add the two new
        # pending-registration columns if necessary.
        wb = load_workbook(EXCEL_FILE)

        required_sheets = {
            "Registered Users": USER_HEADERS,
            "Pending Registrations": PENDING_HEADERS,
            "Login History": LOGIN_HEADERS,
            "Password Reset": RESET_HEADERS,
        }

        changed = False

        for sheet_name, headers in required_sheets.items():
            if sheet_name not in wb.sheetnames:
                ws = wb.create_sheet(sheet_name)
                ws.append(headers)
                changed = True
            else:
                ws = wb[sheet_name]
                before = [
                    ws.cell(1, index + 1).value
                    for index in range(len(headers))
                ]

                _ensure_headers(ws, headers)

                after = [
                    ws.cell(1, index + 1).value
                    for index in range(len(headers))
                ]

                if before != after:
                    changed = True

        if changed:
            _save(wb)
        else:
            wb.close()


# =========================================================
# USER AND PENDING ROW CONVERSION
# =========================================================

def _user_dict(ws, row):
    return {
        "id": int(ws.cell(row, 1).value),
        "full_name": ws.cell(row, 2).value,
        "email": ws.cell(row, 3).value,
        "phone": ws.cell(row, 4).value,
        "password_hash": ws.cell(row, 5).value,
        "email_verified": bool(ws.cell(row, 6).value),
        "phone_verified": bool(ws.cell(row, 7).value),
        "telegram_verified": bool(ws.cell(row, 8).value),
        "is_active": bool(ws.cell(row, 9).value),
        "created_at": ws.cell(row, 10).value,
        "last_login": ws.cell(row, 11).value,
    }


def _pending_dict(ws, row):
    return {
        "id": ws.cell(row, 1).value,
        "full_name": ws.cell(row, 2).value,
        "phone": ws.cell(row, 3).value,
        "password_hash": ws.cell(row, 4).value,
        "token_hash": ws.cell(row, 5).value,
        "token_expires_at": ws.cell(row, 6).value,
        "telegram_chat_id": ws.cell(row, 7).value,
        "otp_hash": ws.cell(row, 8).value,
        "otp_salt": ws.cell(row, 9).value,
        "otp_expires_at": ws.cell(row, 10).value,
        "otp_attempts": ws.cell(row, 11).value or 0,
        "created_at": ws.cell(row, 12).value,
        "otp_last_sent_at": ws.cell(row, 13).value,
        "otp_send_count": ws.cell(row, 14).value or 0,
    }


# =========================================================
# CREATE PENDING REGISTRATION
# =========================================================

def create_pending_registration(
    full_name,
    phone,
    password_hash,
    token_hash,
    token_expires_at,
):
    with LOCK:
        wb = _open()

        users = wb["Registered Users"]
        pending = wb["Pending Registrations"]

        if _find_by_value(users, 4, phone):
            wb.close()
            raise ValueError("PHONE_ALREADY_REGISTERED")

        if _find_by_value(pending, 3, phone):
            wb.close()
            raise ValueError("REGISTRATION_ALREADY_PENDING")

        registration_id = _new_id()

        pending.append([
            registration_id,
            full_name,
            phone,
            password_hash,
            token_hash,
            token_expires_at,
            None,
            None,
            None,
            None,
            0,
            now_utc(),
            None,
            0,
        ])

        _save(wb)

        return registration_id


# =========================================================
# GET PENDING REGISTRATION BY PHONE
# =========================================================

def get_pending_by_phone(phone):
    with LOCK:
        wb = _open()

        try:
            ws = wb["Pending Registrations"]
            row = _find_by_value(ws, 3, phone)

            if not row:
                return None

            return _pending_dict(ws, row)

        finally:
            wb.close()


# =========================================================
# GET PENDING REGISTRATION BY TOKEN HASH
# =========================================================

def get_pending_by_token(token_hash):
    with LOCK:
        wb = _open()

        try:
            ws = wb["Pending Registrations"]
            row = _find_by_value(ws, 5, token_hash)

            if not row:
                return None

            pending = _pending_dict(ws, row)

            expiry = _as_utc(pending["token_expires_at"])

            if not expiry or expiry <= now_utc():
                return None

            return pending

        finally:
            wb.close()


# Compatibility helper for older code.
def get_pending_registration(phone=None, token_hash=None):
    if token_hash is not None:
        return get_pending_by_token(token_hash)

    if phone is not None:
        return get_pending_by_phone(phone)

    return None


# =========================================================
# UPDATE TELEGRAM DETAILS AND OTP
# =========================================================

def update_pending_telegram(
    token_hash=None,
    chat_id=None,
    otp_hash=None,
    otp_salt=None,
    otp_expires_at=None,
    phone=None,
):
    """
    Update a pending registration using its token hash.

    The phone argument remains supported for compatibility
    with older callers.
    """

    with LOCK:
        wb = _open()

        try:
            ws = wb["Pending Registrations"]

            if token_hash is not None:
                row = _find_by_value(ws, 5, token_hash)
            elif phone is not None:
                row = _find_by_value(ws, 3, phone)
            else:
                return False

            if not row:
                return False

            pending = _pending_dict(ws, row)

            token_expiry = _as_utc(
                pending["token_expires_at"]
            )

            if not token_expiry or token_expiry <= now_utc():
                return False

            existing_chat = pending["telegram_chat_id"]

            if (
                existing_chat
                and str(existing_chat) != str(chat_id)
            ):
                return False

            ws.cell(row, 7).value = str(chat_id)
            ws.cell(row, 8).value = otp_hash
            ws.cell(row, 9).value = otp_salt
            ws.cell(row, 10).value = otp_expires_at
            ws.cell(row, 11).value = 0
            ws.cell(row, 13).value = now_utc()

            current_count = int(
                ws.cell(row, 14).value or 0
            )
            ws.cell(row, 14).value = current_count + 1

            _save(wb)
            return True

        finally:
            try:
                wb.close()
            except Exception:
                pass


# =========================================================
# INCREMENT REGISTRATION OTP ATTEMPTS
# =========================================================

def increment_registration_attempts(phone):
    with LOCK:
        wb = _open()

        try:
            ws = wb["Pending Registrations"]
            row = _find_by_value(ws, 3, phone)

            if not row:
                return False

            current = int(ws.cell(row, 11).value or 0)

            if current >= 5:
                return False

            ws.cell(row, 11).value = current + 1

            _save(wb)
            return True

        finally:
            try:
                wb.close()
            except Exception:
                pass


# =========================================================
# COMPLETE REGISTRATION
# =========================================================

def complete_registration(phone):
    with LOCK:
        wb = _open()

        try:
            pending = wb["Pending Registrations"]
            users = wb["Registered Users"]

            row = _find_by_value(pending, 3, phone)

            if not row:
                return None

            if _find_by_value(users, 4, phone):
                raise ValueError("PHONE_ALREADY_REGISTERED")

            user_id = _next_user_id(users)

            user_row = [
                user_id,
                pending.cell(row, 2).value,
                None,
                phone,
                pending.cell(row, 4).value,
                False,
                False,
                True,
                True,
                now_utc(),
                None,
            ]

            users.append(user_row)
            pending.delete_rows(row, 1)

            _save(wb)

            return {
                "id": user_id,
                "full_name": user_row[1],
                "email": None,
                "phone": phone,
                "email_verified": False,
                "phone_verified": False,
                "telegram_verified": True,
                "is_active": True,
            }

        finally:
            try:
                wb.close()
            except Exception:
                pass


# =========================================================
# GET USER BY PHONE
# =========================================================

def get_user_by_phone(phone):
    with LOCK:
        wb = _open()

        try:
            ws = wb["Registered Users"]
            row = _find_by_value(ws, 4, phone)

            if not row:
                return None

            return _user_dict(ws, row)

        finally:
            wb.close()


# =========================================================
# GET USER BY ID
# =========================================================

def get_user_by_id(user_id):
    with LOCK:
        wb = _open()

        try:
            ws = wb["Registered Users"]
            row = _find_by_value(ws, 1, user_id)

            if not row:
                return None

            return _user_dict(ws, row)

        finally:
            wb.close()


# =========================================================
# GET TELEGRAM-VERIFIED USER BY PHONE
# =========================================================

def get_telegram_user_by_phone(phone):
    user = get_user_by_phone(phone)

    if not user:
        return None

    if not user["telegram_verified"]:
        return None

    # The Telegram chat ID is stored in the Registered Users
    # sheet in column 12 in the current workbook layout.
    # Older workbooks may not contain this column.
    with LOCK:
        wb = _open()

        try:
            ws = wb["Registered Users"]
            row = _find_by_value(ws, 4, phone)

            if not row:
                return None

            chat_id = (
                ws.cell(row, 12).value
                if ws.max_column >= 12
                else None
            )

            user["telegram_chat_id"] = chat_id
            return user

        finally:
            wb.close()


# =========================================================
# UPDATE USER PASSWORD
# =========================================================

def update_password(user_id, password_hash):
    with LOCK:
        wb = _open()

        try:
            ws = wb["Registered Users"]
            row = _find_by_value(ws, 1, user_id)

            if not row:
                return False

            ws.cell(row, 5).value = password_hash

            _save(wb)
            return True

        finally:
            try:
                wb.close()
            except Exception:
                pass


# =========================================================
# RECORD LOGIN
# =========================================================

def record_login(user_id, phone, status):
    with LOCK:
        wb = _open()

        try:
            login = wb["Login History"]
            users = wb["Registered Users"]

            login.append([
                _new_id(),
                user_id,
                phone,
                now_utc(),
                status,
            ])

            if status == "SUCCESS" and user_id is not None:
                row = _find_by_value(users, 1, user_id)

                if row:
                    users.cell(row, 11).value = now_utc()

            _save(wb)

        finally:
            try:
                wb.close()
            except Exception:
                pass


# =========================================================
# UPDATE USER ACTIVE STATUS
# =========================================================

def set_user_active(user_id, active):
    with LOCK:
        wb = _open()

        try:
            ws = wb["Registered Users"]
            row = _find_by_value(ws, 1, user_id)

            if not row:
                return False

            ws.cell(row, 9).value = bool(active)

            _save(wb)
            return True

        finally:
            try:
                wb.close()
            except Exception:
                pass


# =========================================================
# PASSWORD RESET LOOKUP
# =========================================================

def get_password_reset(user_id):
    with LOCK:
        wb = _open()

        try:
            ws = wb["Password Reset"]
            row = _find_by_value(ws, 2, user_id)

            if not row:
                return None

            return {
                "id": ws.cell(row, 1).value,
                "user_id": ws.cell(row, 2).value,
                "otp_hash": ws.cell(row, 3).value,
                "otp_salt": ws.cell(row, 4).value,
                "expires_at": ws.cell(row, 5).value,
                "attempts": ws.cell(row, 6).value or 0,
                "send_count": ws.cell(row, 7).value or 0,
                "last_sent_at": ws.cell(row, 8).value,
                "created_at": ws.cell(row, 9).value,
            }

        finally:
            wb.close()


# =========================================================
# SAVE PASSWORD RESET OTP
# =========================================================

def save_password_reset(
    user_id,
    otp_hash,
    otp_salt,
    expires_at,
):
    with LOCK:
        wb = _open()

        try:
            ws = wb["Password Reset"]
            row = _find_by_value(ws, 2, user_id)
            now = now_utc()

            if row:
                old_expiry = _as_utc(
                    ws.cell(row, 5).value
                )
                old_count = int(
                    ws.cell(row, 7).value or 0
                )

                if not old_expiry or old_expiry <= now:
                    send_count = 1
                else:
                    send_count = old_count + 1

                values = [
                    otp_hash,
                    otp_salt,
                    expires_at,
                    0,
                    send_count,
                    now,
                    now,
                ]

                for index, value in enumerate(values, start=3):
                    ws.cell(row, index).value = value

            else:
                ws.append([
                    _new_id(),
                    user_id,
                    otp_hash,
                    otp_salt,
                    expires_at,
                    0,
                    1,
                    now,
                    now,
                ])

            _save(wb)

        finally:
            try:
                wb.close()
            except Exception:
                pass


# =========================================================
# INCREMENT PASSWORD RESET ATTEMPTS
# =========================================================

def increment_reset_attempts(user_id):
    with LOCK:
        wb = _open()

        try:
            ws = wb["Password Reset"]
            row = _find_by_value(ws, 2, user_id)

            if not row:
                return False

            attempts = int(ws.cell(row, 6).value or 0)

            if attempts >= 5:
                return False

            ws.cell(row, 6).value = attempts + 1

            _save(wb)
            return True

        finally:
            try:
                wb.close()
            except Exception:
                pass


# =========================================================
# DELETE PASSWORD RESET
# =========================================================

def delete_password_reset(user_id):
    with LOCK:
        wb = _open()

        try:
            ws = wb["Password Reset"]
            row = _find_by_value(ws, 2, user_id)

            if not row:
                return False

            ws.delete_rows(row, 1)

            _save(wb)
            return True

        finally:
            try:
                wb.close()
            except Exception:
                pass


# =========================================================
# STARTUP
# =========================================================

initialize()

logger.info(
    "Authentication Excel storage initialized: %s",
    EXCEL_FILE,
)

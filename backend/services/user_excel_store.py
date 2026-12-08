
"""MarketMind AI - Google Sheets-backed authentication storage.

Required environment:
  GOOGLE_SHEET_ID
  GOOGLE_SERVICE_ACCOUNT_JSON

All timestamps are stored/displayed in Indian Standard Time (IST, UTC+05:30).
Timezone-aware UTC comparisons are used internally for OTP expiry and cooldowns.
Existing UTC timestamps are supported when reading old records.
"""

import json
import logging
import os
import re
import threading

from datetime import datetime, timezone, timedelta

import gspread
from google.oauth2.service_account import Credentials


log = logging.getLogger("marketmind.google_sheets_store")
LOCK = threading.RLock()

IST = timezone(timedelta(hours=5, minutes=30), name="IST")


SHEETS = {
    "Registered Users": [
        "User ID", "Full Name", "Email", "Phone", "Password Hash",
        "Email Verified", "Phone Verified", "Telegram Verified",
        "Is Active", "Created At", "Last Login", "Telegram Chat ID",
    ],
    "Pending Registrations": [
        "Full Name", "Phone", "Password Hash", "Token Hash",
        "Token Expires At", "Telegram Chat ID", "OTP Hash", "OTP Salt",
        "OTP Expires At", "OTP Attempts", "Created At",
        "OTP Last Sent At", "OTP Send Count",
    ],
    "Login History": [
        "Timestamp", "User ID", "Phone", "Status",
    ],
    "Password Reset": [
        "User ID", "OTP Hash", "OTP Salt", "Expires At",
        "Attempts", "Last Sent At", "Send Count",
    ],
}


_client = None
_spreadsheet = None
_worksheets = {}


# =====================================================
# TIME HELPERS
# =====================================================

def _now():
    """Return current timezone-aware UTC time for calculations."""
    return datetime.now(timezone.utc)


def _now_ist():
    """Return current timezone-aware Indian Standard Time."""
    return datetime.now(IST)


def current_time():
    """Return current IST time without timezone information."""
    return _now_ist().replace(tzinfo=None)


def _sheet_time(value=None):
    """
    Convert a datetime into an ISO timestamp in IST.

    Example:
        2026-12-08T14:42:00+05:30
    """
    if value is None:
        value = _now()

    if isinstance(value, str):
        value = _parse_time(value)

    if not isinstance(value, datetime):
        raise ValueError("Invalid datetime value.")

    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)

    return value.astimezone(IST).isoformat(timespec="seconds")


def _parse_time(value):
    """
    Parse old UTC or new IST timestamps.

    Explicit offsets are respected.
    Legacy timezone-naive timestamps are interpreted as IST.
    The returned datetime is always UTC-aware.
    """
    if value is None or value == "":
        return None

    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(
                str(value).strip().replace("Z", "+00:00")
            )
        except (TypeError, ValueError):
            return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)

    return dt.astimezone(timezone.utc)


# =====================================================
# PHONE NORMALIZATION
# =====================================================

def _normalize_phone(phone):
    """
    Normalize phone numbers for matching.

    Examples:
        +91 90234-95522 -> 919023495522
        919023495522    -> 919023495522
        9023495522      -> 9023495522

    This does not automatically add a country code.
    """
    return re.sub(r"\D", "", str(phone or ""))


# =====================================================
# GOOGLE SHEETS CONNECTION
# =====================================================

def _sheet_client():
    global _client, _spreadsheet, _worksheets

    if _spreadsheet is not None:
        return _spreadsheet

    raw = os.getenv(
        "GOOGLE_SERVICE_ACCOUNT_JSON",
        "",
    ).strip()

    sheet_id = os.getenv(
        "GOOGLE_SHEET_ID",
        "",
    ).strip()

    if not raw or not sheet_id:
        raise RuntimeError(
            "Google Sheets is not configured. "
            "Set GOOGLE_SHEET_ID and GOOGLE_SERVICE_ACCOUNT_JSON."
        )

    try:
        info = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            "GOOGLE_SERVICE_ACCOUNT_JSON must contain valid JSON."
        ) from exc

    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
    ]

    credentials = Credentials.from_service_account_info(
        info,
        scopes=scopes,
    )

    _client = gspread.authorize(credentials)
    _spreadsheet = _client.open_by_key(sheet_id)

    return _spreadsheet


def _ws(name):
    with LOCK:
        if name in _worksheets:
            return _worksheets[name]

        book = _sheet_client()
        expected = SHEETS[name]

        try:
            ws = book.worksheet(name)

        except gspread.WorksheetNotFound:
            ws = book.add_worksheet(
                title=name,
                rows=1000,
                cols=max(20, len(expected)),
            )

            ws.update(
                values=[expected],
                range_name="A1",
            )

        current = ws.row_values(1)

        if not current:
            ws.update(
                values=[expected],
                range_name="A1",
            )

        else:
            missing = [
                header
                for header in expected
                if header not in current
            ]

            if missing:
                ws.update(
                    values=[current + missing],
                    range_name="A1",
                )

        _worksheets[name] = ws

        return ws


def initialize():
    """Verify that all authentication worksheets are available."""
    for name in SHEETS:
        _ws(name)

    log.info(
        "Google Sheets authentication tabs are ready."
    )


# =====================================================
# SHEET DATA HELPERS
# =====================================================

def _records(name):
    ws = _ws(name)

    return ws.get_all_records(
        default_blank="",
        value_render_option="UNFORMATTED_VALUE",
    )


def _headers(name):
    return _ws(name).row_values(1)


def _same_value(column, current, target):
    if current is None:
        return False

    if column == "Phone":
        return (
            _normalize_phone(current)
            == _normalize_phone(target)
        )

    if column == "User ID":
        try:
            return int(float(current)) == int(float(target))
        except (TypeError, ValueError):
            return str(current).strip() == str(target).strip()

    return str(current).strip() == str(target).strip()


def _matching_rows(name, column, value):
    """
    Return all matching rows with their actual worksheet row numbers.
    """
    matches = []

    for row_number, row in enumerate(
        _records(name),
        start=2,
    ):
        if _same_value(
            column,
            row.get(column, ""),
            value,
        ):
            matches.append((row_number, row))

    return matches


def _find(name, column, value):
    """
    Return the latest matching record.

    Choosing the latest pending registration avoids selecting
    an older duplicate phone-number record.
    """
    matches = _matching_rows(
        name,
        column,
        value,
    )

    if not matches:
        return None, None

    return matches[-1]


def _append(name, data):
    headers = _headers(name)

    values = [
        data.get(header, "")
        for header in headers
    ]

    # RAW preserves ISO timestamps exactly as written.
    _ws(name).append_row(
        values,
        value_input_option="RAW",
    )

    return True


def _update(name, row_number, data):
    headers = _headers(name)

    old = _ws(name).row_values(row_number)

    values = old + [""] * (
        len(headers) - len(old)
    )

    for key, value in data.items():
        if key in headers:
            values[headers.index(key)] = (
                "" if value is None else value
            )

    _ws(name).update(
        values=[values[:len(headers)]],
        range_name=f"A{row_number}",
        value_input_option="RAW",
    )


def _delete(name, row_number):
    _ws(name).delete_rows(row_number)


# =====================================================
# VALUE CONVERSION
# =====================================================

def _bool(value, default=False):
    if isinstance(value, bool):
        return value

    if value in ("", None):
        return default

    return str(value).strip().lower() in (
        "true", "1", "yes", "y",
    )


def _int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


# =====================================================
# RECORD MAPPERS
# =====================================================

def _user(row):
    if not row:
        return None

    return {
        "id": _int(
            row.get("User ID"),
            row.get("User ID"),
        ),
        "full_name": row.get("Full Name") or "",
        "email": row.get("Email") or None,
        "phone": _normalize_phone(
            row.get("Phone")
        ),
        "password_hash": row.get("Password Hash") or "",
        "email_verified": _bool(
            row.get("Email Verified")
        ),
        "phone_verified": _bool(
            row.get("Phone Verified")
        ),
        "telegram_verified": _bool(
            row.get("Telegram Verified")
        ),
        "is_active": _bool(
            row.get("Is Active"),
            True,
        ),
        "created_at": row.get("Created At"),
        "last_login": row.get("Last Login"),
        "telegram_chat_id": (
            str(row.get("Telegram Chat ID") or "").strip()
            or None
        ),
    }


def _pending(row):
    if not row:
        return None

    return {
        "full_name": row.get("Full Name"),
        "phone": _normalize_phone(
            row.get("Phone")
        ),
        "password_hash": row.get("Password Hash"),
        "token_hash": row.get("Token Hash"),
        "token_expires_at": _parse_time(
            row.get("Token Expires At")
        ),
        "telegram_chat_id": (
            str(row.get("Telegram Chat ID") or "").strip()
            or None
        ),
        "otp_hash": row.get("OTP Hash") or None,
        "otp_salt": row.get("OTP Salt") or None,
        "otp_expires_at": _parse_time(
            row.get("OTP Expires At")
        ),
        "otp_attempts": _int(
            row.get("OTP Attempts")
        ),
        "created_at": _parse_time(
            row.get("Created At")
        ),
        "otp_last_sent_at": _parse_time(
            row.get("OTP Last Sent At")
        ),
        "otp_send_count": _int(
            row.get("OTP Send Count")
        ),
    }


def _reset(row):
    if not row:
        return None

    return {
        "user_id": _int(
            row.get("User ID"),
            row.get("User ID"),
        ),
        "otp_hash": row.get("OTP Hash"),
        "otp_salt": row.get("OTP Salt"),
        "expires_at": _parse_time(
            row.get("Expires At")
        ),
        "attempts": _int(
            row.get("Attempts")
        ),
        "last_sent_at": _parse_time(
            row.get("Last Sent At")
        ),
        "send_count": _int(
            row.get("Send Count")
        ),
    }


# =====================================================
# USER ID
# =====================================================

def _next_user_id():
    ids = []

    for row in _records("Registered Users"):
        try:
            ids.append(
                int(float(row.get("User ID")))
            )
        except (TypeError, ValueError):
            pass

    return max(ids, default=0) + 1


# =====================================================
# REGISTRATION
# =====================================================

def create_pending_registration(
    full_name,
    phone,
    password_hash,
    token_hash,
    token_expires_at,
):
    phone = _normalize_phone(phone)

    if not phone:
        raise ValueError("INVALID_PHONE")

    with LOCK:

        registered_matches = _matching_rows(
            "Registered Users",
            "Phone",
            phone,
        )

        if registered_matches:
            raise ValueError(
                "PHONE_ALREADY_REGISTERED"
            )

        pending_matches = _matching_rows(
            "Pending Registrations",
            "Phone",
            phone,
        )

        now = _now()

        # Remove expired pending registrations for this phone.
        # Keep active pending registrations unchanged.
        for row_number, row in reversed(pending_matches):
            expiry = _parse_time(
                row.get("Token Expires At")
            )

            if expiry and expiry > now:
                raise ValueError(
                    "REGISTRATION_ALREADY_PENDING"
                )

            _delete(
                "Pending Registrations",
                row_number,
            )

        _append(
            "Pending Registrations",
            {
                "Full Name": full_name,
                "Phone": phone,
                "Password Hash": password_hash,
                "Token Hash": token_hash,
                "Token Expires At": _sheet_time(
                    token_expires_at
                ),
                "Telegram Chat ID": "",
                "OTP Hash": "",
                "OTP Salt": "",
                "OTP Expires At": "",
                "OTP Attempts": 0,
                "Created At": _sheet_time(now),
                "OTP Last Sent At": "",
                "OTP Send Count": 0,
            },
        )


def get_pending_by_phone(phone):
    phone = _normalize_phone(phone)

    with LOCK:
        _, row = _find(
            "Pending Registrations",
            "Phone",
            phone,
        )

        return _pending(row)


def get_pending_by_token(token_hash):
    with LOCK:
        _, row = _find(
            "Pending Registrations",
            "Token Hash",
            token_hash,
        )

        return _pending(row)


def get_pending_registration(
    phone=None,
    token_hash=None,
):
    if token_hash:
        return get_pending_by_token(token_hash)

    if phone:
        return get_pending_by_phone(phone)

    return None


# =====================================================
# TELEGRAM OTP
# =====================================================

def update_pending_telegram(
    token_hash,
    chat_id,
    otp_hash,
    otp_salt,
    otp_expires_at,
):
    with LOCK:

        row_number, row = _find(
            "Pending Registrations",
            "Token Hash",
            token_hash,
        )

        if not row_number:
            return False

        now = _now()

        token_expiry = _parse_time(
            row.get("Token Expires At")
        )

        if not token_expiry or token_expiry <= now:
            return False

        last_sent = _parse_time(
            row.get("OTP Last Sent At")
        )

        send_count = _int(
            row.get("OTP Send Count")
        )

        if (
            last_sent
            and now - last_sent < timedelta(seconds=60)
        ):
            return False

        if send_count >= 5:
            return False

        old_chat = str(
            row.get("Telegram Chat ID") or ""
        ).strip()

        if old_chat and old_chat != str(chat_id):
            return False

        _update(
            "Pending Registrations",
            row_number,
            {
                "Telegram Chat ID": str(chat_id),
                "OTP Hash": otp_hash,
                "OTP Salt": otp_salt,
                "OTP Expires At": _sheet_time(
                    otp_expires_at
                ),
                "OTP Attempts": 0,
                "OTP Last Sent At": _sheet_time(now),
                "OTP Send Count": send_count + 1,
            },
        )

        return True


def increment_registration_attempts(phone):
    phone = _normalize_phone(phone)

    with LOCK:
        row_number, row = _find(
            "Pending Registrations",
            "Phone",
            phone,
        )

        if not row_number:
            return False

        _update(
            "Pending Registrations",
            row_number,
            {
                "OTP Attempts": (
                    _int(row.get("OTP Attempts")) + 1
                )
            },
        )

        return True


# =====================================================
# COMPLETE REGISTRATION
# =====================================================

def complete_registration(phone):
    phone = _normalize_phone(phone)

    with LOCK:

        row_number, row = _find(
            "Pending Registrations",
            "Phone",
            phone,
        )

        if not row_number:
            return None

        if _find(
            "Registered Users",
            "Phone",
            phone,
        )[0]:
            raise ValueError(
                "PHONE_ALREADY_REGISTERED"
            )

        now = _now()

        token_expiry = _parse_time(
            row.get("Token Expires At")
        )

        otp_expiry = _parse_time(
            row.get("OTP Expires At")
        )

        if (
            not token_expiry
            or token_expiry <= now
            or not otp_expiry
            or otp_expiry <= now
            or not row.get("Telegram Chat ID")
            or not row.get("OTP Hash")
            or not row.get("OTP Salt")
            or _int(row.get("OTP Attempts")) >= 5
        ):
            return None

        user_id = _next_user_id()

        user_row = {
            "User ID": user_id,
            "Full Name": row.get("Full Name"),
            "Email": "",
            "Phone": phone,
            "Password Hash": row.get("Password Hash"),
            "Email Verified": False,
            "Phone Verified": False,
            "Telegram Verified": True,
            "Is Active": True,
            "Created At": _sheet_time(now),
            "Last Login": "",
            "Telegram Chat ID": str(
                row.get("Telegram Chat ID")
            ),
        }

        _append(
            "Registered Users",
            user_row,
        )

        _delete(
            "Pending Registrations",
            row_number,
        )

        return _user(user_row)


# =====================================================
# USER LOOKUP
# =====================================================

def get_user_by_phone(phone):
    phone = _normalize_phone(phone)

    with LOCK:
        _, row = _find(
            "Registered Users",
            "Phone",
            phone,
        )

        return _user(row)


def get_user_by_id(user_id):
    with LOCK:
        _, row = _find(
            "Registered Users",
            "User ID",
            user_id,
        )

        return _user(row)


def get_telegram_user_by_phone(phone):
    user = get_user_by_phone(phone)

    if user and user.get("telegram_verified"):
        return user

    return None


# =====================================================
# PASSWORD
# =====================================================

def update_password(user_id, password_hash):
    with LOCK:
        row_number, _ = _find(
            "Registered Users",
            "User ID",
            user_id,
        )

        if not row_number:
            return False

        _update(
            "Registered Users",
            row_number,
            {
                "Password Hash": password_hash,
            },
        )

        return True


# =====================================================
# LOGIN HISTORY
# =====================================================

def record_login(user_id, phone, status):
    with LOCK:

        now = _now()

        _append(
            "Login History",
            {
                "Timestamp": _sheet_time(now),
                "User ID": user_id or "",
                "Phone": _normalize_phone(phone),
                "Status": status,
            },
        )

        if user_id is not None and status == "SUCCESS":

            row_number, _ = _find(
                "Registered Users",
                "User ID",
                user_id,
            )

            if row_number:
                _update(
                    "Registered Users",
                    row_number,
                    {
                        "Last Login": _sheet_time(now),
                    },
                )

        return True


def set_user_active(user_id, is_active):
    with LOCK:
        row_number, _ = _find(
            "Registered Users",
            "User ID",
            user_id,
        )

        if not row_number:
            return False

        _update(
            "Registered Users",
            row_number,
            {
                "Is Active": bool(is_active),
            },
        )

        return True


# =====================================================
# PASSWORD RESET
# =====================================================

def get_password_reset(user_id):
    with LOCK:
        _, row = _find(
            "Password Reset",
            "User ID",
            user_id,
        )

        return _reset(row)


def save_password_reset(
    user_id,
    otp_hash,
    otp_salt,
    expires_at,
):
    with LOCK:

        row_number, row = _find(
            "Password Reset",
            "User ID",
            user_id,
        )

        now = _now()

        if row_number:

            last_sent = _parse_time(
                row.get("Last Sent At")
            )

            expiry = _parse_time(
                row.get("Expires At")
            )

            count = _int(
                row.get("Send Count")
            )

            if (
                last_sent
                and now - last_sent < timedelta(seconds=60)
            ):
                raise ValueError("RESET_COOLDOWN")

            if (
                expiry
                and expiry > now
                and count >= 5
            ):
                raise ValueError("RESET_SEND_LIMIT")

            _update(
                "Password Reset",
                row_number,
                {
                    "OTP Hash": otp_hash,
                    "OTP Salt": otp_salt,
                    "Expires At": _sheet_time(expires_at),
                    "Attempts": 0,
                    "Last Sent At": _sheet_time(now),
                    "Send Count": count + 1,
                },
            )

        else:

            _append(
                "Password Reset",
                {
                    "User ID": user_id,
                    "OTP Hash": otp_hash,
                    "OTP Salt": otp_salt,
                    "Expires At": _sheet_time(expires_at),
                    "Attempts": 0,
                    "Last Sent At": _sheet_time(now),
                    "Send Count": 1,
                },
            )

        return True


def increment_reset_attempts(user_id):
    with LOCK:

        row_number, row = _find(
            "Password Reset",
            "User ID",
            user_id,
        )

        if not row_number:
            return False

        _update(
            "Password Reset",
            row_number,
            {
                "Attempts": (
                    _int(row.get("Attempts")) + 1
                )
            },
        )

        return True


def delete_password_reset(user_id):
    with LOCK:

        row_number, _ = _find(
            "Password Reset",
            "User ID",
            user_id,
        )

        if not row_number:
            return False

        _delete(
            "Password Reset",
            row_number,
        )

        return True


# =====================================================
# TELEGRAM NOTIFICATION RECIPIENTS
# =====================================================

def get_all_telegram_users():
    """Return active, verified Telegram notification destinations."""

    users = []

    for row in _records("Registered Users"):

        if (
            _bool(row.get("Is Active"), True)
            and _bool(row.get("Telegram Verified"))
        ):

            chat_id = str(
                row.get("Telegram Chat ID") or ""
            ).strip()

            if chat_id:

                users.append(
                    {
                        "id": _int(
                            row.get("User ID"),
                            row.get("User ID"),
                        ),
                        "full_name": (
                            row.get("Full Name") or ""
                        ),
                        "email": (
                            row.get("Email") or None
                        ),
                        "phone": _normalize_phone(
                            row.get("Phone")
                        ),
                        "telegram_verified": True,
                        "is_active": True,
                        "telegram_chat_id": chat_id,
                    }
                )

    return users


# =====================================================
# INITIALIZATION
# =====================================================

initialize()

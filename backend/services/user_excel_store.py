
"""MarketMind AI - Excel-backed authentication storage.

Workbook:
    backend/authentication/MarketMindAI_Users.xlsx

Sheets:
    Registered Users
    Pending Registrations
    Login History
    Password Reset

All timestamps are stored as UTC timezone-naive datetimes because
Excel/openpyxl does not support timezone-aware datetime objects.
"""

import logging
import os
import secrets
import tempfile

from datetime import datetime, timezone, timedelta
from pathlib import Path
from threading import RLock

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill


logger = logging.getLogger("marketmind.user_excel_store")

LOCK = RLock()


# ============================================================
# FILE PATHS
# ============================================================

BASE_DIR = Path(__file__).resolve().parent.parent

AUTH_DIR = Path(
    os.getenv(
        "AUTH_EXCEL_DIR",
        str(BASE_DIR / "authentication"),
    )
)

AUTH_FILE = AUTH_DIR / "MarketMindAI_Users.xlsx"


# ============================================================
# WORKSHEET HEADERS
# ============================================================

HEADERS = {
    "Registered Users": [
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
        "Telegram Chat ID",
    ],

    "Pending Registrations": [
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
    ],

    "Login History": [
        "Timestamp",
        "User ID",
        "Phone",
        "Status",
    ],

    "Password Reset": [
        "User ID",
        "OTP Hash",
        "OTP Salt",
        "Expires At",
        "Attempts",
        "Last Sent At",
        "Send Count",
    ],
}


# ============================================================
# TIME HELPERS
# ============================================================

def current_time():
    """Return UTC time without timezone information for Excel."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _excel_datetime(value):
    """Convert datetime values to UTC-naive Excel-compatible values."""

    if value is None:
        return None

    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)

        return value

    return value


def _make_excel_timezone_safe(wb):
    """Remove timezone information from every datetime/time cell."""

    from datetime import time

    for worksheet in wb.worksheets:
        for row in worksheet.iter_rows():
            for cell in row:
                value = cell.value

                if isinstance(value, datetime):
                    cell.value = _excel_datetime(value)

                elif isinstance(value, time) and value.tzinfo is not None:
                    cell.value = value.replace(tzinfo=None)


def _as_utc(value):
    """Interpret Excel naive timestamps as UTC."""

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


# ============================================================
# WORKBOOK INITIALIZATION
# ============================================================

def _style_header(ws):
    for cell in ws[1]:
        cell.font = Font(
            bold=True,
            color="FFFFFF",
        )

        cell.fill = PatternFill(
            fill_type="solid",
            fgColor="17365D",
        )

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions


def _ensure_headers(ws, expected_headers):
    """Add missing headers without deleting existing columns."""

    existing = [
        str(cell.value).strip()
        if cell.value is not None
        else ""
        for cell in ws[1]
    ]

    if not any(existing):
        for index, header in enumerate(expected_headers, start=1):
            ws.cell(row=1, column=index, value=header)

        _style_header(ws)
        return True

    changed = False

    for header in expected_headers:
        if header not in existing:
            next_column = len(existing) + 1

            ws.cell(
                row=1,
                column=next_column,
                value=header,
            )

            existing.append(header)
            changed = True

    if changed:
        _style_header(ws)

    return changed


def initialize():
    """Create workbook and migrate missing worksheet headers."""

    with LOCK:

        AUTH_DIR.mkdir(
            parents=True,
            exist_ok=True,
        )

        if AUTH_FILE.exists():
            wb = load_workbook(AUTH_FILE)
        else:
            wb = Workbook()

            default_sheet = wb.active
            wb.remove(default_sheet)

        changed = False

        for sheet_name, headers in HEADERS.items():

            if sheet_name not in wb.sheetnames:
                ws = wb.create_sheet(sheet_name)

                for index, header in enumerate(headers, start=1):
                    ws.cell(
                        row=1,
                        column=index,
                        value=header,
                    )

                _style_header(ws)
                changed = True

            else:
                ws = wb[sheet_name]

                if _ensure_headers(ws, headers):
                    changed = True

        if changed or not AUTH_FILE.exists():
            _save(wb)
        else:
            wb.close()

        logger.info(
            "Authentication workbook ready: %s",
            AUTH_FILE,
        )


# ============================================================
# SAVE / OPEN
# ============================================================

def _save(wb):
    """Save safely using a temporary file and atomic replacement."""

    AUTH_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    temp_path = None

    try:
        _make_excel_timezone_safe(wb)

        with tempfile.NamedTemporaryFile(
            suffix=".xlsx",
            prefix="MarketMindAI_Users_",
            dir=AUTH_DIR,
            delete=False,
        ) as temp_file:

            temp_path = Path(temp_file.name)

        wb.save(temp_path)

        os.replace(
            temp_path,
            AUTH_FILE,
        )

    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink(missing_ok=True)

        try:
            wb.close()
        except Exception:
            pass


def _open():
    """Open workbook. Caller must hold LOCK."""

    if not AUTH_FILE.exists():
        initialize()

    return load_workbook(AUTH_FILE)


def _save_and_close(wb):
    _save(wb)


# ============================================================
# GENERAL ROW HELPERS
# ============================================================

def _headers(ws):
    return {
        str(cell.value).strip(): cell.column
        for cell in ws[1]
        if cell.value is not None
    }


def _row_dict(ws, row_number):
    header_map = _headers(ws)

    result = {}

    for name, column in header_map.items():
        result[name] = ws.cell(
            row=row_number,
            column=column,
        ).value

    return result


def _get(row, *names, default=None):
    for name in names:
        if name in row:
            return row[name]

    return default


def _find_row(ws, column_name, value):
    """Return matching row number or None."""

    header_map = _headers(ws)

    column = header_map.get(column_name)

    if not column:
        return None

    target = str(value)

    for row_number in range(2, ws.max_row + 1):
        current = ws.cell(
            row=row_number,
            column=column,
        ).value

        if current is not None and str(current) == target:
            return row_number

    return None


def _write_row(ws, row_number, values):
    header_map = _headers(ws)

    for name, value in values.items():
        column = header_map.get(name)

        if column:
            ws.cell(
                row=row_number,
                column=column,
                value=_excel_datetime(value),
            )


def _append_row(ws, values):
    row_number = ws.max_row + 1

    _write_row(
        ws,
        row_number,
        values,
    )

    return row_number


def _to_bool(value):
    if isinstance(value, bool):
        return value

    if isinstance(value, (int, float)):
        return bool(value)

    return str(value).strip().lower() in (
        "true",
        "1",
        "yes",
        "y",
    )


# ============================================================
# USER ID
# ============================================================

def _next_user_id(ws):
    """Generate the next numeric user ID."""

    header_map = _headers(ws)
    column = header_map.get("User ID")

    if not column:
        raise RuntimeError("User ID column is missing.")

    highest = 0

    for row_number in range(2, ws.max_row + 1):
        value = ws.cell(
            row=row_number,
            column=column,
        ).value

        try:
            highest = max(highest, int(value))
        except (TypeError, ValueError):
            continue

    return highest + 1


# ============================================================
# USER CONVERSION
# ============================================================

def _user_dict(row):
    if not row:
        return None

    user_id = row.get("User ID")

    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        # Legacy non-numeric IDs are retained, but the existing
        # JWT security module expects numeric user IDs.
        pass

    return {
        "id": user_id,
        "full_name": row.get("Full Name") or "",
        "email": row.get("Email"),
        "phone": row.get("Phone") or "",
        "password_hash": row.get("Password Hash") or "",
        "email_verified": _to_bool(
            row.get("Email Verified", False)
        ),
        "phone_verified": _to_bool(
            row.get("Phone Verified", False)
        ),
        "telegram_verified": _to_bool(
            row.get("Telegram Verified", False)
        ),
        "is_active": _to_bool(
            row.get("Is Active", True)
        ),
        "created_at": row.get("Created At"),
        "last_login": row.get("Last Login"),
        "telegram_chat_id": row.get("Telegram Chat ID"),
    }


def _pending_dict(row):
    if not row:
        return None

    return {
        "full_name": row.get("Full Name"),
        "phone": row.get("Phone"),
        "password_hash": row.get("Password Hash"),
        "token_hash": row.get("Token Hash"),
        "token_expires_at": row.get("Token Expires At"),
        "telegram_chat_id": row.get("Telegram Chat ID"),
        "otp_hash": row.get("OTP Hash"),
        "otp_salt": row.get("OTP Salt"),
        "otp_expires_at": row.get("OTP Expires At"),
        "otp_attempts": int(row.get("OTP Attempts") or 0),
        "created_at": row.get("Created At"),
        "otp_last_sent_at": row.get("OTP Last Sent At"),
        "otp_send_count": int(row.get("OTP Send Count") or 0),
    }


def _reset_dict(row):
    if not row:
        return None

    return {
        "user_id": row.get("User ID"),
        "otp_hash": row.get("OTP Hash"),
        "otp_salt": row.get("OTP Salt"),
        "expires_at": row.get("Expires At"),
        "attempts": int(row.get("Attempts") or 0),
        "last_sent_at": row.get("Last Sent At"),
        "send_count": int(row.get("Send Count") or 0),
    }


# ============================================================
# PENDING REGISTRATION
# ============================================================

def create_pending_registration(
    full_name,
    phone,
    password_hash,
    token_hash,
    token_expires_at,
):
    with LOCK:

        wb = _open()

        try:
            users_ws = wb["Registered Users"]
            pending_ws = wb["Pending Registrations"]

            if _find_row(users_ws, "Phone", phone):
                raise ValueError("PHONE_ALREADY_REGISTERED")

            if _find_row(pending_ws, "Phone", phone):
                raise ValueError("REGISTRATION_ALREADY_PENDING")

            now = current_time()

            _append_row(
                pending_ws,
                {
                    "Full Name": full_name,
                    "Phone": phone,
                    "Password Hash": password_hash,
                    "Token Hash": token_hash,
                    "Token Expires At": _excel_datetime(
                        token_expires_at
                    ),
                    "Telegram Chat ID": None,
                    "OTP Hash": None,
                    "OTP Salt": None,
                    "OTP Expires At": None,
                    "OTP Attempts": 0,
                    "Created At": now,
                    "OTP Last Sent At": None,
                    "OTP Send Count": 0,
                },
            )

            _save_and_close(wb)

        except Exception:
            try:
                wb.close()
            except Exception:
                pass
            raise


def get_pending_by_phone(phone):
    with LOCK:

        wb = _open()

        try:
            ws = wb["Pending Registrations"]

            row_number = _find_row(
                ws,
                "Phone",
                phone,
            )

            if not row_number:
                return None

            return _pending_dict(
                _row_dict(ws, row_number)
            )

        finally:
            wb.close()


def get_pending_by_token(token_hash):
    with LOCK:

        wb = _open()

        try:
            ws = wb["Pending Registrations"]

            row_number = _find_row(
                ws,
                "Token Hash",
                token_hash,
            )

            if not row_number:
                return None

            return _pending_dict(
                _row_dict(ws, row_number)
            )

        finally:
            wb.close()


# Backwards-compatible function name.
def get_pending_registration(phone=None, token_hash=None):

    if token_hash:
        return get_pending_by_token(token_hash)

    if phone:
        return get_pending_by_phone(phone)

    return None


# ============================================================
# TELEGRAM REGISTRATION OTP
# ============================================================

def update_pending_telegram(
    token_hash,
    chat_id,
    otp_hash,
    otp_salt,
    otp_expires_at,
):
    """Save Telegram chat binding and registration OTP.

    Enforces resend cooldown and send-count limits inside
    the workbook lock.
    """

    with LOCK:

        wb = _open()

        try:
            ws = wb["Pending Registrations"]

            row_number = _find_row(
                ws,
                "Token Hash",
                token_hash,
            )

            if not row_number:
                return False

            row = _row_dict(ws, row_number)

            token_expiry = _as_utc(
                row.get("Token Expires At")
            )

            if not token_expiry or token_expiry <= datetime.now(
                timezone.utc
            ):
                return False

            now = datetime.now(timezone.utc)

            last_sent = _as_utc(
                row.get("OTP Last Sent At")
            )

            send_count = int(
                row.get("OTP Send Count") or 0
            )

            if last_sent and now - last_sent < timedelta(seconds=60):
                return False

            if send_count >= 5:
                return False

            existing_chat_id = row.get("Telegram Chat ID")

            if (
                existing_chat_id is not None
                and str(existing_chat_id) != str(chat_id)
            ):
                return False

            _write_row(
                ws,
                row_number,
                {
                    "Telegram Chat ID": str(chat_id),
                    "OTP Hash": otp_hash,
                    "OTP Salt": otp_salt,
                    "OTP Expires At": _excel_datetime(
                        otp_expires_at
                    ),
                    "OTP Attempts": 0,
                    "OTP Last Sent At": now,
                    "OTP Send Count": send_count + 1,
                },
            )

            _save_and_close(wb)

            return True

        except Exception:
            try:
                wb.close()
            except Exception:
                pass
            raise


def increment_registration_attempts(phone):
    with LOCK:

        wb = _open()

        try:
            ws = wb["Pending Registrations"]

            row_number = _find_row(
                ws,
                "Phone",
                phone,
            )

            if not row_number:
                return False

            attempts_column = _headers(ws).get(
                "OTP Attempts"
            )

            current = int(
                ws.cell(
                    row=row_number,
                    column=attempts_column,
                ).value or 0
            )

            ws.cell(
                row=row_number,
                column=attempts_column,
                value=current + 1,
            )

            _save_and_close(wb)

            return True

        except Exception:
            try:
                wb.close()
            except Exception:
                pass
            raise


# ============================================================
# COMPLETE REGISTRATION
# ============================================================

def complete_registration(phone):
    """Move a verified pending registration into Registered Users."""

    with LOCK:

        wb = _open()

        try:
            pending_ws = wb["Pending Registrations"]
            users_ws = wb["Registered Users"]

            pending_row = _find_row(
                pending_ws,
                "Phone",
                phone,
            )

            if not pending_row:
                return None

            pending = _pending_dict(
                _row_dict(pending_ws, pending_row)
            )

            if _find_row(users_ws, "Phone", phone):
                raise ValueError("PHONE_ALREADY_REGISTERED")

            token_expiry = _as_utc(
                pending["token_expires_at"]
            )

            otp_expiry = _as_utc(
                pending["otp_expires_at"]
            )

            now = datetime.now(timezone.utc)

            if not token_expiry or token_expiry <= now:
                return None

            if not otp_expiry or otp_expiry <= now:
                return None

            if not pending["telegram_chat_id"]:
                return None

            if not pending["otp_hash"] or not pending["otp_salt"]:
                return None

            if pending["otp_attempts"] >= 5:
                return None

            user_id = _next_user_id(users_ws)

            _append_row(
                users_ws,
                {
                    "User ID": user_id,
                    "Full Name": pending["full_name"],
                    "Email": None,
                    "Phone": phone,
                    "Password Hash": pending["password_hash"],
                    "Email Verified": False,
                    "Phone Verified": False,
                    "Telegram Verified": True,
                    "Is Active": True,
                    "Created At": current_time(),
                    "Last Login": None,
                    "Telegram Chat ID": str(
                        pending["telegram_chat_id"]
                    ),
                },
            )

            pending_ws.delete_rows(
                pending_row,
                1,
            )

            user = {
                "id": user_id,
                "full_name": pending["full_name"],
                "email": None,
                "phone": phone,
                "password_hash": pending["password_hash"],
                "email_verified": False,
                "phone_verified": False,
                "telegram_verified": True,
                "is_active": True,
                "telegram_chat_id": str(
                    pending["telegram_chat_id"]
                ),
            }

            _save_and_close(wb)

            return user

        except Exception:
            try:
                wb.close()
            except Exception:
                pass
            raise


# ============================================================
# USER LOOKUPS
# ============================================================

def get_user_by_phone(phone):
    with LOCK:

        wb = _open()

        try:
            ws = wb["Registered Users"]

            row_number = _find_row(
                ws,
                "Phone",
                phone,
            )

            if not row_number:
                return None

            return _user_dict(
                _row_dict(ws, row_number)
            )

        finally:
            wb.close()


def get_user_by_id(user_id):
    with LOCK:

        wb = _open()

        try:
            ws = wb["Registered Users"]

            row_number = _find_row(
                ws,
                "User ID",
                user_id,
            )

            if not row_number:
                return None

            return _user_dict(
                _row_dict(ws, row_number)
            )

        finally:
            wb.close()


def get_telegram_user_by_phone(phone):
    """Return account information required for Telegram password reset."""

    user = get_user_by_phone(phone)

    if not user:
        return None

    if not user.get("telegram_verified"):
        return None

    return user


# ============================================================
# UPDATE PASSWORD
# ============================================================

def update_password(user_id, password_hash):
    with LOCK:

        wb = _open()

        try:
            ws = wb["Registered Users"]

            row_number = _find_row(
                ws,
                "User ID",
                user_id,
            )

            if not row_number:
                return False

            _write_row(
                ws,
                row_number,
                {
                    "Password Hash": password_hash,
                },
            )

            _save_and_close(wb)

            return True

        except Exception:
            try:
                wb.close()
            except Exception:
                pass
            raise


# ============================================================
# LOGIN HISTORY
# ============================================================

def record_login(user_id, phone, status):
    """Record login attempt and update Last Login on success."""

    with LOCK:

        wb = _open()

        try:
            history_ws = wb["Login History"]

            _append_row(
                history_ws,
                {
                    "Timestamp": current_time(),
                    "User ID": user_id,
                    "Phone": phone,
                    "Status": status,
                },
            )

            if user_id is not None and status == "SUCCESS":

                users_ws = wb["Registered Users"]

                user_row = _find_row(
                    users_ws,
                    "User ID",
                    user_id,
                )

                if user_row:
                    _write_row(
                        users_ws,
                        user_row,
                        {
                            "Last Login": current_time(),
                        },
                    )

            _save_and_close(wb)

            return True

        except Exception:
            try:
                wb.close()
            except Exception:
                pass
            raise


# ============================================================
# ACCOUNT STATUS
# ============================================================

def set_user_active(user_id, is_active):
    with LOCK:

        wb = _open()

        try:
            ws = wb["Registered Users"]

            row_number = _find_row(
                ws,
                "User ID",
                user_id,
            )

            if not row_number:
                return False

            _write_row(
                ws,
                row_number,
                {
                    "Is Active": bool(is_active),
                },
            )

            _save_and_close(wb)

            return True

        except Exception:
            try:
                wb.close()
            except Exception:
                pass
            raise


# ============================================================
# PASSWORD RESET LOOKUP
# ============================================================

def get_password_reset(user_id):
    with LOCK:

        wb = _open()

        try:
            ws = wb["Password Reset"]

            row_number = _find_row(
                ws,
                "User ID",
                user_id,
            )

            if not row_number:
                return None

            return _reset_dict(
                _row_dict(ws, row_number)
            )

        finally:
            wb.close()


# ============================================================
# SAVE PASSWORD RESET OTP
# ============================================================

def save_password_reset(
    user_id,
    otp_hash,
    otp_salt,
    expires_at,
):
    """Create or replace a reset OTP while preserving send count."""

    with LOCK:

        wb = _open()

        try:
            ws = wb["Password Reset"]

            row_number = _find_row(
                ws,
                "User ID",
                user_id,
            )

            now = datetime.now(timezone.utc)

            if row_number:

                existing = _reset_dict(
                    _row_dict(ws, row_number)
                )

                last_sent = _as_utc(
                    existing.get("last_sent_at")
                )

                if (
                    last_sent
                    and now - last_sent < timedelta(seconds=60)
                ):
                    raise ValueError("RESET_COOLDOWN")

                expiry = _as_utc(
                    existing.get("expires_at")
                )

                send_count = int(
                    existing.get("send_count") or 0
                )

                if (
                    expiry
                    and expiry > now
                    and send_count >= 5
                ):
                    raise ValueError("RESET_SEND_LIMIT")

                _write_row(
                    ws,
                    row_number,
                    {
                        "OTP Hash": otp_hash,
                        "OTP Salt": otp_salt,
                        "Expires At": _excel_datetime(
                            expires_at
                        ),
                        "Attempts": 0,
                        "Last Sent At": now,
                        "Send Count": send_count + 1,
                    },
                )

            else:

                _append_row(
                    ws,
                    {
                        "User ID": user_id,
                        "OTP Hash": otp_hash,
                        "OTP Salt": otp_salt,
                        "Expires At": _excel_datetime(
                            expires_at
                        ),
                        "Attempts": 0,
                        "Last Sent At": now,
                        "Send Count": 1,
                    },
                )

            _save_and_close(wb)

            return True

        except Exception:
            try:
                wb.close()
            except Exception:
                pass
            raise


# ============================================================
# RESET ATTEMPTS
# ============================================================

def increment_reset_attempts(user_id):
    with LOCK:

        wb = _open()

        try:
            ws = wb["Password Reset"]

            row_number = _find_row(
                ws,
                "User ID",
                user_id,
            )

            if not row_number:
                return False

            attempts_column = _headers(ws).get(
                "Attempts"
            )

            current = int(
                ws.cell(
                    row=row_number,
                    column=attempts_column,
                ).value or 0
            )

            ws.cell(
                row=row_number,
                column=attempts_column,
                value=current + 1,
            )

            _save_and_close(wb)

            return True

        except Exception:
            try:
                wb.close()
            except Exception:
                pass
            raise


# ============================================================
# DELETE PASSWORD RESET
# ============================================================

def delete_password_reset(user_id):
    with LOCK:

        wb = _open()

        try:
            ws = wb["Password Reset"]

            row_number = _find_row(
                ws,
                "User ID",
                user_id,
            )

            if not row_number:
                return False

            ws.delete_rows(
                row_number,
                1,
            )

            _save_and_close(wb)

            return True

        except Exception:
            try:
                wb.close()
            except Exception:
                pass
            raise


# ============================================================
# INITIALIZE ON IMPORT
# ============================================================

initialize()

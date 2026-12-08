"""Google Sheets-backed authentication storage for MarketMind AI.

Required environment:
  GOOGLE_SHEET_ID
  GOOGLE_SERVICE_ACCOUNT_JSON  (complete service-account JSON string)

Share the spreadsheet with the service account's client_email as Editor.
This module intentionally preserves the public function names used by
backend/auth/router.py and backend/auth/telegram_router.py.
"""
import json
import logging
import os
import threading
from datetime import datetime, timezone, timedelta

import gspread
from google.oauth2.service_account import Credentials

log = logging.getLogger("marketmind.google_sheets_store")
LOCK = threading.RLock()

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
    "Login History": ["Timestamp", "User ID", "Phone", "Status"],
    "Password Reset": [
        "User ID", "OTP Hash", "OTP Salt", "Expires At",
        "Attempts", "Last Sent At", "Send Count",
    ],
}

_client = None
_spreadsheet = None
_worksheets = {}


def _now():
    return datetime.now(timezone.utc)


def current_time():
    return _now().replace(tzinfo=None)


def _parse_time(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _sheet_client():
    global _client, _spreadsheet, _worksheets
    if _spreadsheet is not None:
        return _spreadsheet
    raw = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    sheet_id = os.getenv("GOOGLE_SHEET_ID", "").strip()
    if not raw or not sheet_id:
        raise RuntimeError(
            "Google Sheets is not configured. Set GOOGLE_SHEET_ID and GOOGLE_SERVICE_ACCOUNT_JSON."
        )
    try:
        info = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON must contain valid JSON.") from exc
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    credentials = Credentials.from_service_account_info(info, scopes=scopes)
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
            ws = book.add_worksheet(title=name, rows=1000, cols=max(20, len(expected)))
            ws.update(values=[expected], range_name="A1")
        current = ws.row_values(1)
        if not current:
            ws.update(values=[expected], range_name="A1")
        else:
            missing = [h for h in expected if h not in current]
            if missing:
                ws.update(
                    values=[current + missing],
                    range_name="A1",
                )
        _worksheets[name] = ws
        return ws


def initialize():
    for name in SHEETS:
        _ws(name)
    log.info("Google Sheets authentication tabs are ready.")


def _records(name):
    ws = _ws(name)
    return ws.get_all_records(default_blank="", value_render_option="UNFORMATTED_VALUE")


def _headers(name):
    return _ws(name).row_values(1)


def _find(name, column, value):
    target = str(value)
    headers = _headers(name)
    if column not in headers:
        return None, None
    index = headers.index(column)
    for row_number, row in enumerate(_records(name), start=2):
        current = row.get(column, "")
        if current is not None and str(current) == target:
            return row_number, row
    return None, None


def _append(name, data):
    headers = _headers(name)
    values = [data.get(h, "") for h in headers]
    _ws(name).append_row(values, value_input_option="USER_ENTERED")
    return len(_records(name)) + 1


def _update(name, row_number, data):
    headers = _headers(name)
    old = _ws(name).row_values(row_number)
    values = old + [""] * (len(headers) - len(old))
    for key, value in data.items():
        if key in headers:
            values[headers.index(key)] = "" if value is None else value
    _ws(name).update(
        values=[values[:len(headers)]],
        range_name=f"A{row_number}",
        value_input_option="USER_ENTERED",
    )


def _delete(name, row_number):
    _ws(name).delete_rows(row_number)


def _bool(value, default=False):
    if isinstance(value, bool):
        return value
    if value in ("", None):
        return default
    return str(value).strip().lower() in ("true", "1", "yes", "y")


def _int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _user(row):
    if not row:
        return None
    return {
        "id": _int(row.get("User ID"), row.get("User ID")),
        "full_name": row.get("Full Name") or "",
        "email": row.get("Email") or None,
        "phone": str(row.get("Phone") or ""),
        "password_hash": row.get("Password Hash") or "",
        "email_verified": _bool(row.get("Email Verified")),
        "phone_verified": _bool(row.get("Phone Verified")),
        "telegram_verified": _bool(row.get("Telegram Verified")),
        "is_active": _bool(row.get("Is Active"), True),
        "created_at": row.get("Created At"),
        "last_login": row.get("Last Login"),
        "telegram_chat_id": str(row.get("Telegram Chat ID") or "") or None,
    }


def _pending(row):
    if not row:
        return None
    return {
        "full_name": row.get("Full Name"),
        "phone": str(row.get("Phone") or ""),
        "password_hash": row.get("Password Hash"),
        "token_hash": row.get("Token Hash"),
        "token_expires_at": _parse_time(row.get("Token Expires At")),
        "telegram_chat_id": str(row.get("Telegram Chat ID") or "") or None,
        "otp_hash": row.get("OTP Hash") or None,
        "otp_salt": row.get("OTP Salt") or None,
        "otp_expires_at": _parse_time(row.get("OTP Expires At")),
        "otp_attempts": _int(row.get("OTP Attempts")),
        "created_at": _parse_time(row.get("Created At")),
        "otp_last_sent_at": _parse_time(row.get("OTP Last Sent At")),
        "otp_send_count": _int(row.get("OTP Send Count")),
    }


def _reset(row):
    if not row:
        return None
    return {
        "user_id": _int(row.get("User ID"), row.get("User ID")),
        "otp_hash": row.get("OTP Hash"),
        "otp_salt": row.get("OTP Salt"),
        "expires_at": _parse_time(row.get("Expires At")),
        "attempts": _int(row.get("Attempts")),
        "last_sent_at": _parse_time(row.get("Last Sent At")),
        "send_count": _int(row.get("Send Count")),
    }


def _next_user_id():
    ids = []
    for row in _records("Registered Users"):
        try:
            ids.append(int(row.get("User ID")))
        except (TypeError, ValueError):
            pass
    return max(ids, default=0) + 1


def create_pending_registration(full_name, phone, password_hash, token_hash, token_expires_at):
    with LOCK:
        if _find("Registered Users", "Phone", phone)[0]:
            raise ValueError("PHONE_ALREADY_REGISTERED")
        if _find("Pending Registrations", "Phone", phone)[0]:
            raise ValueError("REGISTRATION_ALREADY_PENDING")
        _append("Pending Registrations", {
            "Full Name": full_name, "Phone": phone,
            "Password Hash": password_hash, "Token Hash": token_hash,
            "Token Expires At": token_expires_at.isoformat(),
            "Telegram Chat ID": "", "OTP Hash": "", "OTP Salt": "",
            "OTP Expires At": "", "OTP Attempts": 0,
            "Created At": _now().isoformat(), "OTP Last Sent At": "",
            "OTP Send Count": 0,
        })


def get_pending_by_phone(phone):
    return _pending(_find("Pending Registrations", "Phone", phone)[1])


def get_pending_by_token(token_hash):
    return _pending(_find("Pending Registrations", "Token Hash", token_hash)[1])


def get_pending_registration(phone=None, token_hash=None):
    return get_pending_by_token(token_hash) if token_hash else get_pending_by_phone(phone) if phone else None


def update_pending_telegram(token_hash, chat_id, otp_hash, otp_salt, otp_expires_at):
    with LOCK:
        row_number, row = _find("Pending Registrations", "Token Hash", token_hash)
        if not row_number:
            return False
        token_expiry = _parse_time(row.get("Token Expires At"))
        now = _now()
        if not token_expiry or token_expiry <= now:
            return False
        last_sent = _parse_time(row.get("OTP Last Sent At"))
        send_count = _int(row.get("OTP Send Count"))
        if last_sent and now - last_sent < timedelta(seconds=60):
            return False
        if send_count >= 5:
            return False
        old_chat = row.get("Telegram Chat ID")
        if old_chat and str(old_chat) != str(chat_id):
            return False
        _update("Pending Registrations", row_number, {
            "Telegram Chat ID": str(chat_id), "OTP Hash": otp_hash,
            "OTP Salt": otp_salt, "OTP Expires At": otp_expires_at.isoformat(),
            "OTP Attempts": 0, "OTP Last Sent At": now.isoformat(),
            "OTP Send Count": send_count + 1,
        })
        return True


def increment_registration_attempts(phone):
    with LOCK:
        row_number, row = _find("Pending Registrations", "Phone", phone)
        if not row_number:
            return False
        _update("Pending Registrations", row_number, {
            "OTP Attempts": _int(row.get("OTP Attempts")) + 1
        })
        return True


def complete_registration(phone):
    with LOCK:
        row_number, row = _find("Pending Registrations", "Phone", phone)
        if not row_number:
            return None
        if _find("Registered Users", "Phone", phone)[0]:
            raise ValueError("PHONE_ALREADY_REGISTERED")
        now = _now()
        token_exp = _parse_time(row.get("Token Expires At"))
        otp_exp = _parse_time(row.get("OTP Expires At"))
        if (not token_exp or token_exp <= now or not otp_exp or otp_exp <= now
                or not row.get("Telegram Chat ID") or not row.get("OTP Hash")
                or not row.get("OTP Salt") or _int(row.get("OTP Attempts")) >= 5):
            return None
        user_id = _next_user_id()
        user_row = {
            "User ID": user_id, "Full Name": row.get("Full Name"),
            "Email": "", "Phone": phone, "Password Hash": row.get("Password Hash"),
            "Email Verified": False, "Phone Verified": False,
            "Telegram Verified": True, "Is Active": True,
            "Created At": now.isoformat(), "Last Login": "",
            "Telegram Chat ID": str(row.get("Telegram Chat ID")),
        }
        _append("Registered Users", user_row)
        _delete("Pending Registrations", row_number)
        return _user(user_row)


def get_user_by_phone(phone):
    return _user(_find("Registered Users", "Phone", phone)[1])


def get_user_by_id(user_id):
    return _user(_find("Registered Users", "User ID", user_id)[1])


def get_telegram_user_by_phone(phone):
    user = get_user_by_phone(phone)
    return user if user and user.get("telegram_verified") else None


def update_password(user_id, password_hash):
    with LOCK:
        row_number, _ = _find("Registered Users", "User ID", user_id)
        if not row_number:
            return False
        _update("Registered Users", row_number, {"Password Hash": password_hash})
        return True


def record_login(user_id, phone, status):
    with LOCK:
        _append("Login History", {
            "Timestamp": _now().isoformat(), "User ID": user_id or "",
            "Phone": phone or "", "Status": status,
        })
        if user_id is not None and status == "SUCCESS":
            row_number, _ = _find("Registered Users", "User ID", user_id)
            if row_number:
                _update("Registered Users", row_number, {"Last Login": _now().isoformat()})
        return True


def set_user_active(user_id, is_active):
    with LOCK:
        row_number, _ = _find("Registered Users", "User ID", user_id)
        if not row_number:
            return False
        _update("Registered Users", row_number, {"Is Active": bool(is_active)})
        return True


def get_password_reset(user_id):
    return _reset(_find("Password Reset", "User ID", user_id)[1])


def save_password_reset(user_id, otp_hash, otp_salt, expires_at):
    with LOCK:
        row_number, row = _find("Password Reset", "User ID", user_id)
        now = _now()
        if row_number:
            last_sent = _parse_time(row.get("Last Sent At"))
            expires = _parse_time(row.get("Expires At"))
            count = _int(row.get("Send Count"))
            if last_sent and now - last_sent < timedelta(seconds=60):
                raise ValueError("RESET_COOLDOWN")
            if expires and expires > now and count >= 5:
                raise ValueError("RESET_SEND_LIMIT")
            _update("Password Reset", row_number, {
                "OTP Hash": otp_hash, "OTP Salt": otp_salt,
                "Expires At": expires_at.isoformat(), "Attempts": 0,
                "Last Sent At": now.isoformat(), "Send Count": count + 1,
            })
        else:
            _append("Password Reset", {
                "User ID": user_id, "OTP Hash": otp_hash, "OTP Salt": otp_salt,
                "Expires At": expires_at.isoformat(), "Attempts": 0,
                "Last Sent At": now.isoformat(), "Send Count": 1,
            })
        return True


def increment_reset_attempts(user_id):
    with LOCK:
        row_number, row = _find("Password Reset", "User ID", user_id)
        if not row_number:
            return False
        _update("Password Reset", row_number, {"Attempts": _int(row.get("Attempts")) + 1})
        return True


def delete_password_reset(user_id):
    with LOCK:
        row_number, _ = _find("Password Reset", "User ID", user_id)
        if not row_number:
            return False
        _delete("Password Reset", row_number)
        return True


def get_all_telegram_users():
    """Return active, verified Telegram destinations for signal notifications."""
    users = []
    for row in _records("Registered Users"):
        if _bool(row.get("Is Active"), True) and _bool(row.get("Telegram Verified")):
            chat_id = str(row.get("Telegram Chat ID") or "").strip()
            if chat_id:
                users.append({
                    "id": _int(row.get("User ID"), row.get("User ID")),
                    "full_name": row.get("Full Name") or "",
                    "email": row.get("Email") or None,
                    "phone": str(row.get("Phone") or ""),
                    "telegram_verified": True,
                    "is_active": True,
                    "telegram_chat_id": chat_id,
                })
    return users


initialize()

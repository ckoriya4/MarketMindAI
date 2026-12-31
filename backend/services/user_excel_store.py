
"""MarketMind AI - Google Sheets-backed authentication and strategy storage.

Required environment:
  GOOGLE_SHEET_ID
  GOOGLE_SERVICE_ACCOUNT_JSON

Timestamps are stored/displayed in IST. Legacy UTC timestamps remain supported.

Storage:
- Authentication and user records use Google Sheets.
- ORB and WMA strategy records use their dedicated Google Sheets tabs.
- Auto Paper Trading settings remain per-user and independent.
"""

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone, timedelta

import gspread
from google.oauth2.service_account import Credentials


log = logging.getLogger("marketmind.google_sheets_store")
LOCK = threading.RLock()
IST = timezone(timedelta(hours=5, minutes=30), name="IST")


# =====================================================
# GOOGLE SHEETS WORKSHEET DEFINITIONS
# =====================================================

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

    "Auto Paper Trading": [
        "Record Type",
        "User ID",
        "Enabled",
        "Event ID",
        "Trading Date",
        "Signal Time",
        "Action",
        "Trading Symbol",
        "Option Type",
        "Strike",
        "Expiry",
        "Lot Size",
        "Buy Price",
        "Buy Time",
        "Sell Price",
        "Sell Time",
        "Quantity",
        "P&L",
        "Status",
        "Updated At",
    ],

    # -------------------------------------------------
    # NIFTY INDEX ORB DAILY STATE
    # -------------------------------------------------

    "NIFTY ATM ORB": [
        "Trading Date",
        "Symbol",
        "ATM Spot",
        "ATM Strike",
        "Expiry",
        "CE Symbol",
        "CE Token",
        "CE Exchange",
        "PE Symbol",
        "PE Token",
        "PE Exchange",

        "Opening Candle Start",
        "Opening Candle End",
        "CE Opening High",
        "CE Opening Low",
        "PE Opening High",
        "PE Opening Low",
        "CE Last Processed 5m Candle",
        "PE Last Processed 5m Candle",
        "Last Notified Signal",
        "CE Last LTP",
        "PE Last LTP",
        "CE Cycle State",
        "PE Cycle State",
        "CE Last Breakout Candle",
        "PE Last Breakout Candle",
        "CE Last Range Return Candle",
        "PE Last Range Return Candle",
        "CE Last Breakout Side",
        "PE Last Breakout Side",

        "Index Instrument",
        "Index Token",
        "Index Exchange",
        "NIFTY Opening High",
        "NIFTY Opening Low",
        "Opening Range Candle Time",
        "Last Index LTP",
        "Last Index Quote Time",
        "ORB Cycle State",
        "Last Breakout Side",
        "Last Breakout Time",
        "Last Breakout LTP",
        "Last Range Return Time",
        "Last Range Return LTP",
        "Last Processed Index Quote Time",
        "Last ORB Event ID",

        "State",
        "Updated At",
        "Opening Range Notification Sent",
    ],

    # -------------------------------------------------
    # ORB TELEGRAM DELIVERY QUEUE
    # -------------------------------------------------

    "Strategy Telegram Queue": [
        "Event ID",
        "Event Type",
        "Trading Date",
        "Message",
        "Payload JSON",
        "Status",
        "Attempts",
        "Last Error",
        "Created At",
        "Updated At",
    ],

    # -------------------------------------------------
    # ORB BUY SIGNAL HISTORY
    # -------------------------------------------------

    "ORB Signal History": [
        "Event ID",
        "Trading Date",
        "Signal Time",
        "Action",
        "Option Type",
        "ATM Strike",
        "Expiry",
        "Trading Symbol",
        "Opening High",
        "Opening Low",
        "Breakout Side",
        "Breakout Candle Time",
        "Breakout Candle Close",
        "Buy Price",
        "Option LTP",
        "NIFTY Spot",
    ],

    # -------------------------------------------------
    # WMA SIGNAL HISTORY
    # -------------------------------------------------

    "WMA Signal History": [
        "Event ID",
        "Trading Date",
        "Signal Time",
        "Action",
        "Instrument",
        "Instrument Token",
        "Timeframe",
        "Candle Time",
        "Candle Close",
        "WMA8",
        "SMA8",
        "WMA8 - SMA8",
        "MACD Line",
        "MACD Signal",
        "MACD Line - Signal",
        "Volume",
    ],

    # -------------------------------------------------
    # WMA DAILY STATE
    # -------------------------------------------------

    "WMA Signal State": [
        "Trading Date",
        "Last Processed 15m Candle",
        "Last Notified Signal",
        "Updated At",
    ],
}


_client = None
_spreadsheet = None
_worksheets = {}
_headers_cache = {}
_records_cache = {}

_RECORD_CACHE_SECONDS = 2.0
_LOGIN_HISTORY_CLEANED_DATE = None


# =====================================================
# GOOGLE API RETRY AND CACHE HELPERS
# =====================================================

def _api_call(func, *args, **kwargs):
    """Retry quota and transient server errors with bounded backoff."""
    delays = (1, 2, 4, 8, 12)

    for attempt in range(len(delays) + 1):
        try:
            return func(*args, **kwargs)

        except gspread.exceptions.APIError as exc:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
            message = str(exc)

            retryable = (
                status == 429
                or status in (500, 502, 503, 504)
                or "[429]" in message
            )

            if not retryable or attempt >= len(delays):
                raise

            delay = delays[attempt]

            log.warning(
                "Google Sheets API temporary error (%s). "
                "Retry %s/%s in %s seconds.",
                status or message,
                attempt + 1,
                len(delays),
                delay,
            )

            time.sleep(delay)


def _invalidate(name=None):
    """Invalidate cached worksheet records after a write."""
    if name is None:
        _records_cache.clear()
    else:
        _records_cache.pop(name, None)


# =====================================================
# TIME HELPERS
# =====================================================

def _now():
    return datetime.now(timezone.utc)


def _now_ist():
    return datetime.now(IST)


def current_time():
    """Return current IST time without timezone information."""
    return _now_ist().replace(tzinfo=None)


def _sheet_time(value=None):
    """Convert a datetime into an ISO timestamp in IST."""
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
    """Parse UTC/IST timestamps and return a UTC-aware datetime."""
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

    # Legacy naive timestamps are interpreted as IST.
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)

    return dt.astimezone(timezone.utc)


# =====================================================
# NORMALIZATION / CONVERSION
# =====================================================

def _normalize_phone(phone):
    return re.sub(r"\D", "", str(phone or ""))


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


# =====================================================
# GOOGLE SHEETS CONNECTION
# =====================================================

def _sheet_client():
    """Create and cache the authenticated spreadsheet connection."""
    global _client, _spreadsheet

    with LOCK:
        if _spreadsheet is not None:
            return _spreadsheet

        raw = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
        sheet_id = os.getenv("GOOGLE_SHEET_ID", "").strip()

        if not raw or not sheet_id:
            raise RuntimeError(
                "Google Sheets is not configured. Set GOOGLE_SHEET_ID "
                "and GOOGLE_SERVICE_ACCOUNT_JSON."
            )

        try:
            info = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                "GOOGLE_SERVICE_ACCOUNT_JSON must contain valid JSON."
            ) from exc

        credentials = Credentials.from_service_account_info(
            info,
            scopes=["https://www.googleapis.com/auth/spreadsheets"],
        )

        _client = gspread.authorize(credentials)
        _spreadsheet = _api_call(_client.open_by_key, sheet_id)

        return _spreadsheet


def _load_worksheet_index():
    """
    Fetch worksheet metadata once. This avoids a separate worksheet lookup
    request for every worksheet name.
    """
    if _worksheets:
        return

    book = _sheet_client()

    for worksheet in _api_call(book.worksheets):
        _worksheets[worksheet.title] = worksheet


def _ws(name):
    """Return a cached worksheet and verify its header only once per process."""
    with LOCK:
        if name not in SHEETS:
            raise KeyError(f"Unknown worksheet: {name}")

        _load_worksheet_index()

        if name not in _worksheets:
            expected = SHEETS[name]

            worksheet = _api_call(
                _sheet_client().add_worksheet,
                title=name,
                rows=1000,
                cols=max(20, len(expected)),
            )

            _worksheets[name] = worksheet

            _api_call(
                worksheet.update,
                values=[expected],
                range_name="A1",
            )

            _headers_cache[name] = list(expected)
            _invalidate(name)

            log.info("Created Google Sheets worksheet: %s", name)

            return worksheet

        worksheet = _worksheets[name]

        if name not in _headers_cache:
            current = _api_call(worksheet.row_values, 1)

            if not current:
                _api_call(
                    worksheet.update,
                    values=[SHEETS[name]],
                    range_name="A1",
                )

                current = list(SHEETS[name])

            else:
                missing = [
                    header
                    for header in SHEETS[name]
                    if header not in current
                ]

                if missing:
                    current = current + missing

                    _api_call(
                        worksheet.update,
                        values=[current],
                        range_name="A1",
                    )

                    log.info(
                        "Added missing headers to worksheet %s: %s",
                        name,
                        missing,
                    )

            _headers_cache[name] = current

        return worksheet


def initialize():
    """
    Explicitly initialize all configured tabs.

    Intentionally NOT called at module import time.
    """
    with LOCK:
        _load_worksheet_index()

        for name in SHEETS:
            _ws(name)

    log.info("Google Sheets tabs are ready.")


# =====================================================
# SHEET DATA HELPERS
# =====================================================

def _headers(name):
    _ws(name)
    return list(_headers_cache[name])


def _records(name, force=False):
    """
    Read worksheet records with a small in-process cache.

    Cache is invalidated immediately after this module performs a write.
    """
    with LOCK:
        worksheet = _ws(name)
        cached = _records_cache.get(name)
        now = time.monotonic()

        if (
            not force
            and cached is not None
            and now - cached["time"] < _RECORD_CACHE_SECONDS
        ):
            return [dict(row) for row in cached["rows"]]

        rows = _api_call(
            worksheet.get_all_records,
            default_blank="",
            value_render_option="UNFORMATTED_VALUE",
        )

        clean_rows = [dict(row) for row in rows]

        _records_cache[name] = {
            "time": time.monotonic(),
            "rows": clean_rows,
        }

        return [dict(row) for row in clean_rows]


def _same_value(column, current, target):
    if current is None:
        return False

    if column == "Phone":
        return _normalize_phone(current) == _normalize_phone(target)

    if column == "User ID":
        try:
            return int(float(current)) == int(float(target))
        except (TypeError, ValueError):
            return str(current).strip() == str(target).strip()

    return str(current).strip() == str(target).strip()


def _matching_rows(name, column, value):
    return [
        (row_number, row)
        for row_number, row in enumerate(_records(name), start=2)
        if _same_value(column, row.get(column, ""), value)
    ]


def _find(name, column, value):
    """Return the latest matching record and its worksheet row number."""
    matches = _matching_rows(name, column, value)
    return matches[-1] if matches else (None, None)


def _append(name, data):
    headers = _headers(name)
    values = [data.get(header, "") for header in headers]

    _api_call(
        _ws(name).append_row,
        values,
        value_input_option="RAW",
    )

    _invalidate(name)

    return True


def _update(name, row_number, data):
    headers = _headers(name)
    worksheet = _ws(name)
    old_values = _api_call(worksheet.row_values, row_number)

    values = old_values + [""] * max(0, len(headers) - len(old_values))

    for key, value in data.items():
        if key in headers:
            values[headers.index(key)] = "" if value is None else value

    _api_call(
        worksheet.update,
        values=[values[:len(headers)]],
        range_name=f"A{row_number}",
        value_input_option="RAW",
    )

    _invalidate(name)


def _delete(name, row_number):
    _api_call(_ws(name).delete_rows, row_number)
    _invalidate(name)


# =====================================================
# RECORD MAPPERS
# =====================================================

def _user(row):
    if not row:
        return None

    return {
        "id": _int(row.get("User ID"), row.get("User ID")),
        "full_name": row.get("Full Name") or "",
        "email": row.get("Email") or None,
        "phone": _normalize_phone(row.get("Phone")),
        "password_hash": row.get("Password Hash") or "",
        "email_verified": _bool(row.get("Email Verified")),
        "phone_verified": _bool(row.get("Phone Verified")),
        "telegram_verified": _bool(row.get("Telegram Verified")),
        "is_active": _bool(row.get("Is Active"), True),
        "created_at": row.get("Created At"),
        "last_login": row.get("Last Login"),
        "telegram_chat_id": (
            str(row.get("Telegram Chat ID") or "").strip() or None
        ),
    }


def _pending(row):
    if not row:
        return None

    return {
        "full_name": row.get("Full Name"),
        "phone": _normalize_phone(row.get("Phone")),
        "password_hash": row.get("Password Hash"),
        "token_hash": row.get("Token Hash"),
        "token_expires_at": _parse_time(row.get("Token Expires At")),
        "telegram_chat_id": (
            str(row.get("Telegram Chat ID") or "").strip() or None
        ),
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


# =====================================================
# USER ID
# =====================================================

def _next_user_id():
    ids = []

    for row in _records("Registered Users"):
        try:
            ids.append(int(float(row.get("User ID"))))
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
        if _matching_rows("Registered Users", "Phone", phone):
            raise ValueError("PHONE_ALREADY_REGISTERED")

        pending_matches = _matching_rows(
            "Pending Registrations",
            "Phone",
            phone,
        )

        now = _now()

        for row_number, row in reversed(pending_matches):
            expiry = _parse_time(row.get("Token Expires At"))

            if expiry and expiry > now:
                raise ValueError("REGISTRATION_ALREADY_PENDING")

            _delete("Pending Registrations", row_number)

        _append(
            "Pending Registrations",
            {
                "Full Name": full_name,
                "Phone": phone,
                "Password Hash": password_hash,
                "Token Hash": token_hash,
                "Token Expires At": _sheet_time(token_expires_at),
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
    with LOCK:
        _, row = _find(
            "Pending Registrations",
            "Phone",
            _normalize_phone(phone),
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


def get_pending_registration(phone=None, token_hash=None):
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
        token_expiry = _parse_time(row.get("Token Expires At"))

        if not token_expiry or token_expiry <= now:
            return False

        last_sent = _parse_time(row.get("OTP Last Sent At"))
        send_count = _int(row.get("OTP Send Count"))

        if last_sent and now - last_sent < timedelta(seconds=60):
            return False

        if send_count >= 5:
            return False

        old_chat = str(row.get("Telegram Chat ID") or "").strip()

        if old_chat and old_chat != str(chat_id):
            return False

        _update(
            "Pending Registrations",
            row_number,
            {
                "Telegram Chat ID": str(chat_id),
                "OTP Hash": otp_hash,
                "OTP Salt": otp_salt,
                "OTP Expires At": _sheet_time(otp_expires_at),
                "OTP Attempts": 0,
                "OTP Last Sent At": _sheet_time(now),
                "OTP Send Count": send_count + 1,
            },
        )

        return True


def increment_registration_attempts(phone):
    with LOCK:
        row_number, row = _find(
            "Pending Registrations",
            "Phone",
            _normalize_phone(phone),
        )

        if not row_number:
            return False

        _update(
            "Pending Registrations",
            row_number,
            {"OTP Attempts": _int(row.get("OTP Attempts")) + 1},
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

        if _find("Registered Users", "Phone", phone)[0]:
            raise ValueError("PHONE_ALREADY_REGISTERED")

        now = _now()
        token_expiry = _parse_time(row.get("Token Expires At"))
        otp_expiry = _parse_time(row.get("OTP Expires At"))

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
            "Telegram Chat ID": str(row.get("Telegram Chat ID")),
        }

        _append("Registered Users", user_row)
        _delete("Pending Registrations", row_number)

        return _user(user_row)


# =====================================================
# USER LOOKUP
# =====================================================

def get_user_by_phone(phone):
    with LOCK:
        _, row = _find(
            "Registered Users",
            "Phone",
            _normalize_phone(phone),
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
# PASSWORD / USER STATUS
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
            {"Password Hash": password_hash},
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
            {"Is Active": bool(is_active)},
        )

        return True


# =====================================================
# LOGIN HISTORY
# =====================================================

def _cleanup_old_login_history():
    """
    Keep only today's IST login history.

    Old rows are deleted in one Sheets batchUpdate request.
    """
    global _LOGIN_HISTORY_CLEANED_DATE

    today = _now_ist().date()

    if _LOGIN_HISTORY_CLEANED_DATE == today:
        return

    with LOCK:
        if _LOGIN_HISTORY_CLEANED_DATE == today:
            return

        rows = _records("Login History", force=True)
        delete_row_numbers = []

        for row_number, row in enumerate(rows, start=2):
            parsed = _parse_time(row.get("Timestamp"))

            if not parsed or parsed.astimezone(IST).date() != today:
                delete_row_numbers.append(row_number)

        if delete_row_numbers:
            ranges = []
            start = previous = delete_row_numbers[0]

            for row_number in delete_row_numbers[1:]:
                if row_number == previous + 1:
                    previous = row_number
                else:
                    ranges.append((start, previous))
                    start = previous = row_number

            ranges.append((start, previous))

            requests = []

            for first_row, last_row in reversed(ranges):
                requests.append({
                    "deleteDimension": {
                        "range": {
                            "sheetId": _ws("Login History").id,
                            "dimension": "ROWS",
                            "startIndex": first_row - 1,
                            "endIndex": last_row,
                        }
                    }
                })

            _api_call(
                _sheet_client().batch_update,
                {"requests": requests},
            )

            _invalidate("Login History")

        _LOGIN_HISTORY_CLEANED_DATE = today


def record_login(user_id, phone, status):
    with LOCK:
        _cleanup_old_login_history()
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
                    {"Last Login": _sheet_time(now)},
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


def save_password_reset(user_id, otp_hash, otp_salt, expires_at):
    with LOCK:
        row_number, row = _find(
            "Password Reset",
            "User ID",
            user_id,
        )

        now = _now()

        if row_number:
            last_sent = _parse_time(row.get("Last Sent At"))
            expiry = _parse_time(row.get("Expires At"))
            count = _int(row.get("Send Count"))

            if last_sent and now - last_sent < timedelta(seconds=60):
                raise ValueError("RESET_COOLDOWN")

            if expiry and expiry > now and count >= 5:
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
            {"Attempts": _int(row.get("Attempts")) + 1},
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

        _delete("Password Reset", row_number)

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
            chat_id = str(row.get("Telegram Chat ID") or "").strip()

            if chat_id:
                users.append({
                    "id": _int(row.get("User ID"), row.get("User ID")),
                    "full_name": row.get("Full Name") or "",
                    "email": row.get("Email") or None,
                    "phone": _normalize_phone(row.get("Phone")),
                    "telegram_verified": True,
                    "is_active": True,
                    "telegram_chat_id": chat_id,
                })

    return users


# =====================================================
# ALL ACTIVE USERS - AUTO PAPER TRADING
# =====================================================

def get_all_active_users():
    """
    Return every active registered user.
    Telegram verification is NOT required.
    """
    users = []

    for row in _records("Registered Users", force=True):
        user = _user(row)

        if (
            user
            and user.get("is_active")
            and user.get("id") is not None
        ):
            users.append(user)

    return users


# =====================================================
# AUTO PAPER TRADING SETTINGS
# =====================================================

def get_auto_paper_trading_enabled(user_id):
    """
    Return whether Auto Paper Trading is enabled for this user.

    Default is OFF. Each user has an independent setting.
    """
    if user_id is None:
        return False

    with LOCK:
        rows = _records("Auto Paper Trading", force=True)

        for row in reversed(rows):
            if (
                str(row.get("Record Type", "")).strip().upper() == "SETTING"
                and _same_value(
                    "User ID",
                    row.get("User ID"),
                    user_id,
                )
            ):
                return _bool(row.get("Enabled"), False)

        return False


def set_auto_paper_trading_enabled(user_id, enabled):
    """
    Save an individual user's Auto Paper Trading ON/OFF setting.

    Setting rows are stored in the separate Auto Paper Trading worksheet.
    Trade rows use Record Type = TRADE.
    """
    if user_id is None:
        raise ValueError("INVALID_USER_ID")

    with LOCK:
        rows = _records("Auto Paper Trading", force=True)

        for row_number, row in enumerate(rows, start=2):
            if (
                str(row.get("Record Type", "")).strip().upper() == "SETTING"
                and _same_value(
                    "User ID",
                    row.get("User ID"),
                    user_id,
                )
            ):
                _update(
                    "Auto Paper Trading",
                    row_number,
                    {
                        "Enabled": bool(enabled),
                        "Updated At": _sheet_time(),
                    },
                )

                return True

        _append(
            "Auto Paper Trading",
            {
                "Record Type": "SETTING",
                "User ID": user_id,
                "Enabled": bool(enabled),
                "Updated At": _sheet_time(),
            },
        )

        return True

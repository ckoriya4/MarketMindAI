
"""MarketMind AI - Independent Google Sheets Kite session manager.

This module verifies and manages the shared Zerodha session.
It does not modify the existing kite_client.py or kite_login.py.
"""

import os
import threading
from pathlib import Path

from dotenv import load_dotenv
from kiteconnect import KiteConnect

from .kite_session_sheet import (
    read_session,
    save_session,
    delete_session,
)


BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env", override=False)


class GoogleSheetKiteSessionManager:

    def __init__(self):
        self.api_key = ""
        self.kite = None
        self.access_token = ""
        self.profile = None
        self.is_connected = False
        self._lock = threading.RLock()

    def _load_api_key(self):
        load_dotenv(BASE_DIR / ".env", override=False)

        self.api_key = os.getenv(
            "KITE_API_KEY", ""
        ).strip()

        if not self.api_key:
            raise RuntimeError(
                "KITE_API_KEY is not configured."
            )

    def _clear(self):
        self.kite = None
        self.access_token = ""
        self.profile = None
        self.is_connected = False

    def connect(self, access_token=None):
        """Verify a token with Zerodha and cache its live connection."""

        with self._lock:
            try:
                self._load_api_key()

                if access_token is None:
                    session = read_session()

                    if not session:
                        self._clear()
                        return False

                    access_token = session.get(
                        "access_token", ""
                    )

                token = str(access_token or "").strip()

                if not token:
                    self._clear()
                    return False

                client = KiteConnect(
                    api_key=self.api_key,
                    timeout=15,
                )

                client.set_access_token(token)

                # Zerodha verification happens before saving.
                profile = client.profile()

                if not isinstance(profile, dict):
                    raise RuntimeError(
                        "Invalid Zerodha profile response."
                    )

                user_id = str(
                    profile.get("user_id", "")
                ).strip()

                if not user_id:
                    raise RuntimeError(
                        "Zerodha user ID is missing."
                    )

                if access_token is not None:
                    save_session(token, user_id)

                self.kite = client
                self.access_token = token
                self.profile = profile
                self.is_connected = True

                print(
                    "[GoogleSheetKite] Connected:",
                    user_id,
                )

                return True

            except Exception as exc:
                self._clear()

                print(
                    "[GoogleSheetKite] Connection failed:",
                    str(exc),
                )

                return False

    def reconnect(self):
        """Load and verify the token saved in Google Sheets."""

        return self.connect()

    def get_status(self):
        with self._lock:
            return {
                "connected": self.is_connected,
                "has_access_token": bool(self.access_token),
                "user_id": (
                    self.profile.get("user_id")
                    if self.profile else None
                ),
                "mode": (
                    "Live Zerodha"
                    if self.is_connected
                    else "Login required"
                ),
            }

    def replace_token(self, access_token):
        """Verify a newly generated token and replace the Sheet token."""

        return self.connect(access_token)

    def logout(self):
        with self._lock:
            try:
                delete_session()
                self._clear()
                return True

            except Exception as exc:
                print(
                    "[GoogleSheetKite] Logout failed:",
                    str(exc),
                )
                return False


google_sheet_kite_manager = GoogleSheetKiteSessionManager()

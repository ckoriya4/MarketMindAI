
"""MarketMind AI - Google Sheets-backed shared Kite client manager.

Keeps the existing kite_manager interface compatible with all services,
while storing the shared Zerodha session in a dedicated Google Sheet.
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


class KiteClientManager:

    def __init__(self):
        self.api_key = ""
        self.api_secret = ""
        self.access_token = ""
        self.kite = None
        self.is_connected = False
        self.profile = None

        self._lock = threading.RLock()

        # Compatibility: some existing services use .lock.
        self.lock = self._lock

        self._load_config()

        # Restore the previously saved shared session.
        self._init_client()

    def _load_config(self):
        load_dotenv(BASE_DIR / ".env", override=False)

        self.api_key = os.getenv(
            "KITE_API_KEY", ""
        ).strip()

        self.api_secret = os.getenv(
            "KITE_API_SECRET", ""
        ).strip()

    def _clear_connection(self):
        self.kite = None
        self.access_token = ""
        self.is_connected = False
        self.profile = None

    def _init_client(self):
        """Restore and verify the shared token from Google Sheets."""

        with self._lock:
            self._load_config()

            if not self.api_key:
                self._clear_connection()
                print("[KiteClient] KITE_API_KEY missing.")
                return False

            try:
                session = read_session()

                if not session:
                    self._clear_connection()
                    print(
                        "[KiteClient] No saved Kite session "
                        "in Google Sheets."
                    )
                    return False

                token = str(
                    session.get("access_token", "")
                ).strip()

                if not token:
                    self._clear_connection()
                    print(
                        "[KiteClient] Google Sheet token is empty."
                    )
                    return False

                return self._connect_with_token(
                    token,
                    save_to_sheet=False,
                )

            except Exception as exc:
                self._clear_connection()
                print(
                    "[KiteClient] Google Sheet session restore failed:",
                    str(exc),
                )
                return False

    def _connect_with_token(self, token, save_to_sheet):
        """Verify token with Zerodha, optionally replacing Sheet session."""

        token = str(token or "").strip()

        if not self.api_key or not token:
            self._clear_connection()
            print("[KiteClient] API key or access token missing.")
            return False

        try:
            client = KiteConnect(
                api_key=self.api_key,
                timeout=15,
            )

            client.set_access_token(token)

            # Verify with Zerodha before storing or activating the session.
            profile = client.profile()

            if not isinstance(profile, dict):
                raise ValueError("Invalid Kite profile response.")

            user_id = str(
                profile.get("user_id", "")
            ).strip()

            if not user_id:
                raise ValueError(
                    "Kite user ID missing from profile response."
                )

            # Only a newly generated, verified token is saved.
            if save_to_sheet:
                save_session(token, user_id)

            self.kite = client
            self.access_token = token
            self.is_connected = True
            self.profile = profile

            print(
                "[KiteClient] Connected as " + user_id
            )

            return True

        except Exception as exc:
            self._clear_connection()
            print(
                "[KiteClient] Token verification failed:",
                str(exc),
            )
            return False

    def set_access_token(self, token):
        """Accept a newly generated Zerodha token and replace Sheet session."""

        with self._lock:
            self._load_config()

            return self._connect_with_token(
                token,
                save_to_sheet=True,
            )

    def get_status(self):
        """Return current shared Kite connection status."""

        with self._lock:
            self._load_config()

            return {
                "has_api_key": bool(self.api_key),
                "has_access_token": bool(self.access_token),
                "is_connected": self.is_connected,
                "mode": (
                    "Live Zerodha"
                    if self.is_connected
                    else "Login required"
                ),
                "user_id": (
                    self.profile.get("user_id")
                    if self.profile else None
                ),
            }

    def reconnect(self):
        """Reload and verify the session saved in Google Sheets."""

        return self._init_client()

    def logout(self):
        """Remove the shared Sheet session and clear the live connection."""

        with self._lock:
            try:
                delete_session()
                self._clear_connection()

                print(
                    "[KiteClient] Google Sheets Kite session deleted."
                )

                return True

            except Exception as exc:
                print(
                    "[KiteClient] Google Sheet token deletion failed:",
                    str(exc),
                )
                return False


kite_manager = KiteClientManager()

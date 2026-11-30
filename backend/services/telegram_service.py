
import os
import logging
import requests

logger = logging.getLogger("marketmind.telegram")

TELEGRAM_API = "https://api.telegram.org"


def _bot_token():
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured.")
    return token


def send_telegram_message(chat_id: int, message: str):
    token = _bot_token()

    response = requests.post(
        f"{TELEGRAM_API}/bot{token}/sendMessage",
        json={
            "chat_id": chat_id,
            "text": message,
        },
        timeout=15,
    )

    response.raise_for_status()
    result = response.json()

    if not result.get("ok"):
        raise RuntimeError("Telegram rejected the message.")

    return result


def configure_telegram_webhook():
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
    webhook_url = os.getenv("TELEGRAM_WEBHOOK_URL", "").strip()

    if not token or not secret or not webhook_url:
        logger.warning(
            "Telegram webhook not configured. "
            "Check Telegram environment variables."
        )
        return False

    response = requests.post(
        f"{TELEGRAM_API}/bot{token}/setWebhook",
        json={
            "url": webhook_url,
            "secret_token": secret,
            "allowed_updates": ["message"],
        },
        timeout=20,
    )

    response.raise_for_status()
    result = response.json()

    if not result.get("ok"):
        raise RuntimeError("Telegram webhook setup failed.")

    logger.info("Telegram webhook configured successfully.")
    return True

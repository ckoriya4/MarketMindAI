"""Replay today's missed NIFTY ORB events to the user logging in.

- Reads ORB Event History from Google Sheets.
- Sends only today's events from 09:15 IST until login time.
- Sends events only to the logging-in user's Telegram chat.
- Does not use PostgreSQL.
- Does not replay WMA events.
"""

import logging

from datetime import datetime, time
from zoneinfo import ZoneInfo

from .user_excel_store import LOCK, _records
from .orb_google_sheets import (
    ORB_EVENT_HISTORY_TAB,
    mark_event_sent,
    send_once,
    sent_event_ids,
)


logger = logging.getLogger("marketmind.orb_login_replay")

IST = ZoneInfo("Asia/Kolkata")

MARKET_OPEN_TIME = time(9, 15)

ORB_EVENT_TYPES = {
    "ORB_SIGNAL",
    "RETURN_TO_RANGE",
    "ORB_RETURN_TO_RANGE",
    "OPENING_RANGE",
    "ORB_OPENING_RANGE",
    "OPENING_RANGE_NOTIFICATION",
}


def _parse_event_time(value):
    """Parse a Google Sheets event timestamp and convert it to IST."""

    if value is None:
        return None

    value = str(value).strip()

    if not value:
        return None

    try:
        parsed = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=IST)
        else:
            parsed = parsed.astimezone(IST)

        return parsed

    except (TypeError, ValueError):
        logger.warning(
            "Skipping ORB history row with invalid event time: %s",
            value,
        )
        return None


def get_today_orb_events_until(
    login_time=None,
):
    """Return today's ORB events between 09:15 and login time.

    Events are returned in chronological order.
    Events occurring after login time are excluded.
    """

    if login_time is None:
        login_time = datetime.now(IST)

    elif login_time.tzinfo is None:
        login_time = login_time.replace(tzinfo=IST)

    else:
        login_time = login_time.astimezone(IST)

    # Before market opening, there cannot be any ORB signals.
    if login_time.time() < MARKET_OPEN_TIME:
        return []

    trading_date = login_time.date().isoformat()

    try:
        with LOCK:
            records = _records(ORB_EVENT_HISTORY_TAB)

    except Exception:
        logger.exception(
            "Unable to read ORB Event History from Google Sheets."
        )
        raise

    events = []
    seen_event_ids = set()

    for row in records:

        row_date = str(
            row.get("Trading Date") or ""
        ).strip()

        if row_date != trading_date:
            continue

        event_type = str(
            row.get("Event Type") or ""
        ).strip().upper()

        if event_type not in ORB_EVENT_TYPES:
            continue

        event_time = _parse_event_time(
            row.get("Event Time")
        )

        if event_time is None:
            continue

        # Do not include events from another date.
        if event_time.date() != login_time.date():
            continue

        # Do not include anything before market opening.
        if event_time.time() < MARKET_OPEN_TIME:
            continue

        # Do not include events that occurred after login.
        if event_time > login_time:
            continue

        event_id = str(
            row.get("Event ID") or ""
        ).strip()

        if not event_id or event_id in seen_event_ids:
            continue

        message = str(
            row.get("Message") or ""
        ).strip()

        if not message:
            continue

        seen_event_ids.add(event_id)

        events.append({
            "event_id": event_id,
            "event_type": event_type,
            "event_time": event_time,
            "message": message,
        })

    # Oldest event first: Opening Range -> Breakout -> Return to Range.
    events.sort(
        key=lambda item: (
            item["event_time"],
            item["event_id"],
        )
    )

    return events


def replay_today_orb_events(
    chat_id,
    login_time=None,
):
    """Send today's missed ORB events to one user's Telegram chat.

    This function intentionally does not broadcast to all users.
    """

    if not chat_id:
        logger.warning(
            "ORB replay skipped because Telegram chat ID is missing."
        )
        return 0

    try:
        chat_id = int(chat_id)

    except (TypeError, ValueError):
        logger.warning(
            "ORB replay skipped because Telegram chat ID is invalid."
        )
        return 0

    if login_time is None:
        login_time = datetime.now(IST)

    elif login_time.tzinfo is None:
        login_time = login_time.replace(tzinfo=IST)

    else:
        login_time = login_time.astimezone(IST)

    # No replay before market opening.
    if login_time.time() < MARKET_OPEN_TIME:
        logger.info(
            "ORB replay skipped. Login occurred before 09:15 IST."
        )
        return 0

    already_sent = sent_event_ids(chat_id)
    events = [
        event for event in get_today_orb_events_until(login_time)
        if event["event_id"] not in already_sent
    ]

    if not events:
        logger.info(
            "No previous ORB events to replay. Date=%s ChatID=%s",
            login_time.date().isoformat(),
            chat_id,
        )
        return 0

    delivered = 0

    for event in events:

        event_time = event["event_time"]

        replay_message = (
            "📌 MARKETMIND AI - MISSED ORB SIGNAL\n\n"
            f"Date: {event_time.strftime('%d-%m-%Y')}\n"
            f"Signal Time: {event_time.strftime('%I:%M:%S %p')} IST\n"
            f"Event: {event['event_type']}\n\n"
            f"{event['message']}"
        )

        try:
            if not send_once(event["event_id"], chat_id, replay_message):
                continue
            mark_event_sent(event["event_id"], chat_id)

            delivered += 1

            logger.info(
                "ORB replay delivered. EventID=%s ChatID=%s Time=%s",
                event["event_id"],
                chat_id,
                event_time.isoformat(),
            )

        except Exception:
            # One failed message should not stop the remaining replay.
            logger.exception(
                "ORB replay failed. EventID=%s ChatID=%s",
                event["event_id"],
                chat_id,
            )

    logger.info(
        "ORB login replay completed. Date=%s ChatID=%s "
        "TotalEvents=%s Delivered=%s",
        login_time.date().isoformat(),
        chat_id,
        len(events),
        delivered,
    )

    return delivered
    
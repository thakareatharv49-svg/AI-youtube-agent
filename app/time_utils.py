"""Timezone helpers for all publishing schedules.

The UI accepts wall-clock values as Indian Standard Time. SQLite stores
timezone-naive ISO strings whose documented meaning is always Asia/Kolkata.
"""
from datetime import datetime
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def parse_ist_datetime(value: str) -> datetime:
    if not value or not value.strip():
        raise ValueError("A publishing date and time are required.")
    parsed = datetime.fromisoformat(value.strip())
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=IST)
    return parsed.astimezone(IST)


def to_ist_storage(value: datetime) -> str:
    return value.astimezone(IST).replace(tzinfo=None).isoformat(timespec="seconds")


def now_ist_storage() -> str:
    return datetime.now(IST).replace(tzinfo=None).isoformat(timespec="seconds")

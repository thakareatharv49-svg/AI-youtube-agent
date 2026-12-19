"""Timezone helpers for all publishing schedules.

The UI accepts wall-clock values as Indian Standard Time. SQLite stores
timezone-naive ISO strings whose documented meaning is always UTC+05:30.
A fixed offset is correct for India (which does not observe daylight saving)
and avoids requiring an IANA timezone database on Windows.
"""
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30), name="IST")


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

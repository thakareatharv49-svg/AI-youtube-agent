from datetime import datetime, timezone, timedelta

import pytest

from app.time_utils import IST, now_ist_storage, parse_ist_datetime, to_ist_storage


def test_naive_datetime_is_interpreted_as_indian_standard_time():
    value = parse_ist_datetime("2027-01-15T18:45")
    assert value.tzinfo == IST
    assert value.isoformat() == "2027-01-15T18:45:00+05:30"
    assert to_ist_storage(value) == "2027-01-15T18:45:00"


def test_aware_datetime_is_converted_to_indian_standard_time():
    value = parse_ist_datetime("2027-01-15T13:15:00+00:00")
    assert value.isoformat() == "2027-01-15T18:45:00+05:30"
    assert to_ist_storage(value) == "2027-01-15T18:45:00"


def test_empty_or_invalid_datetime_is_rejected():
    with pytest.raises(ValueError):
        parse_ist_datetime("")
    with pytest.raises(ValueError):
        parse_ist_datetime("not-a-date")


def test_scheduler_storage_clock_is_ist_wall_time():
    stored = now_ist_storage()
    parsed = datetime.fromisoformat(stored).replace(tzinfo=IST)
    assert parsed.utcoffset() == timedelta(hours=5, minutes=30)

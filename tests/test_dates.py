import time
from datetime import date

import pytest

from rosk.core import dates


@pytest.mark.parametrize("tz, day", [("Europe/Tallinn", 25), ("UTC", 24), ("America/New_York", 24)])
def test_local_day_of_a_utc_timestamp(monkeypatch, tz, day):
    monkeypatch.setenv("TZ", tz)
    time.tzset()
    try:
        assert dates.local_day("2026-12-24T22:30:00.000Z") == date(2026, 12, day)
    finally:
        monkeypatch.undo()
        time.tzset()
    assert dates.local_day(None) is None and dates.local_day("nonsense") is None

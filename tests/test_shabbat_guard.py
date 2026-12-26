import datetime as dt
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import shabbat_guard  # noqa: E402

from shabbat_elevator_tracker.calendar import ShabbatCalendar  # noqa: E402


@pytest.mark.parametrize("when, blocked", [
    ("2026-12-25T11:59", False), ("2026-12-25T12:00", True), ("2026-12-26T20:59", True),
    ("2026-12-26T21:00", False), ("2026-12-27T00:00", False)])
def test_no_deploy_from_friday_noon_to_saturday_nine(when, blocked):
    assert shabbat_guard.blocked(dt.datetime.fromisoformat(when).replace(tzinfo=shabbat_guard.TZ)) is blocked


@pytest.mark.parametrize("lat, lon", [(32.08, 34.78), (33.28, 35.58), (29.56, 34.95)])  # Tel Aviv, Metula, Eilat
def test_nine_is_after_shabbat_in_every_week_of_the_year(lat, lon):
    cal = ShabbatCalendar(latitude=lat, longitude=lon, timezone="Asia/Jerusalem")
    for week in range(53):
        noon = dt.datetime(2026, 1, 3, 12, tzinfo=shabbat_guard.TZ) + dt.timedelta(weeks=week)
        end = dt.datetime.fromtimestamp(cal.current_span(noon.timestamp()).end, shabbat_guard.TZ)
        if end.date() == noon.date():  # not a holiday that goes on into Sunday
            assert end < noon.replace(hour=20, minute=45), end

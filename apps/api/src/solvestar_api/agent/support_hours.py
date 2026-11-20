"""The first-response deadline of a conversation handed to the support team, counted in the
tenant's support hours (DESIGN.md §11): a handoff on Friday at 3 p.m. with 4 hours to answer
and a 9-to-5 week is due on Monday at 11 a.m.

Hours are wall-clock times in the tenant's time zone; arithmetic is in UTC, so a day when the
clocks change has the hours it really has.
"""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from solvestar_api.tenants.config import SupportConfig

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MAX_DAYS = 400  # support hours on at least one day a week always end the search well before


def first_response_due(start: datetime, support: SupportConfig) -> datetime:
    """When `first_response_hours` of support hours have passed since `start` (aware)."""
    zone = ZoneInfo(support.timezone)
    left = timedelta(hours=support.first_response_hours)
    day = start.astimezone(zone).date()
    for _ in range(MAX_DAYS):
        span = support.hours.get(DAYS[day.weekday()])  # type: ignore[call-overload]
        if span:
            opens, closes = (_at(day, part, zone) for part in span.split("-"))
            begin = max(opens, start.astimezone(UTC))
            if begin < closes:
                if begin + left <= closes:
                    return begin + left
                left -= closes - begin
        day += timedelta(days=1)
    raise ValueError("No support hours found")  # unreachable: validated config


def _at(day: date, clock: str, zone: ZoneInfo) -> datetime:
    hours, minutes = (int(part) for part in clock.split(":"))
    if hours == 24:  # "24:00": the end of the day
        return datetime.combine(day + timedelta(days=1), time(0), zone).astimezone(UTC)
    return datetime.combine(day, time(hours, minutes), zone).astimezone(UTC)

"""The first-response deadline in support hours (DESIGN.md §11)."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from solvestar_api.agent.support_hours import first_response_due
from solvestar_api.tenants.config import SupportConfig

LA = ZoneInfo("America/Los_Angeles")
WEEKDAYS = {day: "09:00-17:00" for day in ("mon", "tue", "wed", "thu", "fri")}
SUPPORT = SupportConfig(timezone="America/Los_Angeles", hours=WEEKDAYS, first_response_hours=4)


def _la(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=LA)


@pytest.mark.parametrize(
    ("start", "due"),
    [
        ("2026-11-18 10:00", "2026-11-18 14:00"),  # Wednesday morning: the same afternoon
        ("2026-11-18 15:00", "2026-11-19 11:00"),  # 2 hours today, 2 tomorrow
        ("2026-11-20 15:00", "2026-11-23 11:00"),  # Friday afternoon: Monday morning
        ("2026-11-21 12:00", "2026-11-23 13:00"),  # Saturday: from Monday's opening
        ("2026-11-18 06:30", "2026-11-18 13:00"),  # before opening: from 9
        ("2026-11-18 17:00", "2026-11-19 13:00"),  # at closing: from tomorrow's opening
        ("2026-11-18 13:00", "2026-11-18 17:00"),  # exactly at closing
        ("2026-03-06 15:00", "2026-03-09 11:00"),  # over the weekend the clocks go forward
    ],
)
def test_the_deadline_counts_only_support_hours(start: str, due: str) -> None:
    assert first_response_due(_la(start), SUPPORT) == _la(due)


def test_a_start_in_another_zone_and_shorter_days() -> None:
    support = SUPPORT.model_copy(
        update={"hours": {"sat": "10:00-12:00"}, "first_response_hours": 3}
    )
    start = datetime.fromisoformat("2026-11-20T23:00:00+00:00")  # Friday 3 p.m. in LA

    # 2 hours on Saturday, the third the next Saturday.
    assert first_response_due(start, support) == _la("2026-11-28 11:00")


@pytest.mark.parametrize(
    ("hours", "message"),
    [
        ({"mon": "9-17"}, "expected HH:MM-HH:MM"),
        ({"mon": "17:00-09:00"}, "must start before it ends"),
        ({}, "at least one day"),
    ],
)
def test_bad_support_hours_are_rejected(hours: dict[str, str], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        SupportConfig(timezone="America/Los_Angeles", hours=hours, first_response_hours=4)  # type: ignore[arg-type]


def test_an_unknown_time_zone_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown time zone"):
        SupportConfig(timezone="Mars/Olympus", hours=WEEKDAYS, first_response_hours=4)  # type: ignore[arg-type]

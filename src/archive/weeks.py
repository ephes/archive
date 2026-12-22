"""ISO weeks in the archive's time zone, as shown on the site and in the week JSON."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from django.utils import timezone

WEEK_TOKEN_RE = re.compile(r"^(\d{4})-W(\d{2})$")


@dataclass(frozen=True)
class WeekPage:
    token: str
    year: int
    week: int
    starts_on: date
    ends_on: date

    @property
    def label(self) -> str:
        return f"Week {self.week}, {self.year}"


def _build_week_page(year: int, week: int) -> WeekPage:
    return WeekPage(
        token=f"{year:04d}-W{week:02d}",
        year=year,
        week=week,
        starts_on=date.fromisocalendar(year, week, 1),
        ends_on=date.fromisocalendar(year, week, 7),
    )


def to_week_page(value: datetime) -> WeekPage:
    year, week, _ = timezone.localtime(value).isocalendar()
    return _build_week_page(year, week)


def week_page_from_token(token: str) -> WeekPage:
    match = WEEK_TOKEN_RE.match(token)
    if match is None:
        raise ValueError("Invalid week token")

    return _build_week_page(int(match.group(1)), int(match.group(2)))


def week_bounds(page: WeekPage) -> tuple[datetime, datetime]:
    tz = timezone.get_current_timezone()
    starts_at = timezone.make_aware(datetime.combine(page.starts_on, time.min), tz)
    ends_at = timezone.make_aware(datetime.combine(page.ends_on + timedelta(days=1), time.min), tz)
    return starts_at, ends_at

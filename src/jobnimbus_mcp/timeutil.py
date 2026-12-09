"""Date handling.

JobNimbus stores dates as Unix timestamps in seconds. Tools accept ISO 8601 text and show local times in
the configured time zone (America/New_York by default).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .errors import InputError

Clock = Callable[[], datetime]
"""Returns the current time as an aware datetime. Tests inject a fixed clock."""

_MILLISECOND_THRESHOLD = 100_000_000_000
"""Timestamps above this are milliseconds (year 5138 in seconds), so they get divided by 1000."""


def utc_now() -> datetime:
    return datetime.now(UTC)


def parse_when(value: str, tz: ZoneInfo, *, end_of_day: bool = False, default_time: time | None = None) -> datetime:
    """Parse an ISO 8601 date or datetime into an aware datetime.

    Args:
        value: `2026-12-05`, `20261205`, `2026-12-05T14:30`, `2026-12-05 14:30:00`, or any of these with an
            offset or `Z`.
        tz: Zone for values without an offset.
        end_of_day: For a bare date, return 23:59:59 instead of 00:00:00. Use it for inclusive upper bounds.
        default_time: For a bare date, use this local time instead. Overrides `end_of_day`.

    Raises:
        InputError: The text is not ISO 8601.
    """
    text = value.strip()
    if not text:
        raise InputError("Date is empty. Use ISO 8601, for example 2026-12-05 or 2026-12-05T14:30.")

    # A calendar date has no time part. A trailing Z on a bare date means the date in UTC.
    core, zone = (text[:-1], ZoneInfo("UTC")) if text[-1:] in {"Z", "z"} else (text, tz)
    if not any(sep in core for sep in ("T", "t", " ", ":")):
        try:
            day = date.fromisoformat(core)
        except ValueError:
            day = None
        if day is not None:
            if default_time is not None:
                clock = default_time
            elif end_of_day:
                clock = time(23, 59, 59)
            else:
                clock = time(0, 0)
            return datetime.combine(day, clock, tzinfo=zone)

    try:
        parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text[-1:] in {"Z", "z"} else text)
    except ValueError as exc:
        raise InputError(
            f"{value!r} is not an ISO 8601 date. Use, for example, 2026-12-05 or 2026-12-05T14:30."
        ) from exc
    return parsed.replace(tzinfo=tz) if parsed.tzinfo is None else parsed


def parse_date_only(value: str) -> date | None:
    """Return the calendar date when `value` is just a date (`2026-12-05`, `20261205`), else None."""
    text = value.strip()
    if not text or any(sep in text for sep in ("T", "t", " ", ":")):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def to_epoch(moment: datetime) -> int:
    """Convert an aware datetime to Unix seconds."""
    if moment.tzinfo is None:
        raise ValueError("to_epoch needs an aware datetime")
    return int(moment.timestamp())


def from_epoch(value: object, tz: ZoneInfo) -> datetime | None:
    """Convert a JobNimbus timestamp to an aware local datetime. Returns None for 0, null, or junk."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if value <= 0:
        return None
    seconds = value / 1000 if value > _MILLISECOND_THRESHOLD else value
    try:
        return datetime.fromtimestamp(seconds, tz=tz)
    except (OverflowError, OSError, ValueError):
        return None


def from_epoch_date_field(value: object, tz: ZoneInfo) -> datetime | date | None:
    """Convert a custom date field. A value at exactly 00:00 UTC is a calendar date, not a moment.

    JobNimbus stores date-only custom fields as midnight UTC. Converting that to America/New_York would show
    the previous evening, so those values come back as a plain `date`.
    """
    moment = from_epoch(value, tz)
    if moment is None:
        return None
    utc_moment = moment.astimezone(UTC)
    if (utc_moment.hour, utc_moment.minute, utc_moment.second) == (0, 0, 0):
        return utc_moment.date()
    return moment


def format_local(moment: datetime | None, *, with_time: bool = True) -> str:
    """Render `2026-12-05 14:30` (or `2026-12-05`) for Markdown output."""
    if moment is None:
        return "not set"
    return moment.strftime("%Y-%m-%d %H:%M") if with_time else moment.strftime("%Y-%m-%d")


def whole_days_between(earlier: datetime, later: datetime) -> int:
    """Whole days from `earlier` to `later`, never negative."""
    return max(0, (later - earlier) // timedelta(days=1))


def ensure_order(start: datetime | None, end: datetime | None, *, label: str) -> None:
    """Raise InputError when a date range runs backwards."""
    if start is not None and end is not None and start > end:
        raise InputError(f"The {label} range starts after it ends. Swap the two dates.")

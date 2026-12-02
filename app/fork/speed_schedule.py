import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ALWAYS = "always"
WINDOW = "window"
MODES = (ALWAYS, WINDOW)
DEFAULT_ZONE = "Asia/Tehran"
MINUTES_PER_DAY = 1440
EVERY_DAY = 127
ISO_DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
API_DAY_ORDER = ("sat", "sun", "mon", "tue", "wed", "thu", "fri")
LOOKAHEAD_DAYS = 8
HHMM = re.compile(r"^([01][0-9]|2[0-3]):([0-5][0-9])$")


class ScheduleError(ValueError):
    pass


class ZoneUnavailable(ScheduleError):
    pass


@dataclass(frozen=True)
class Schedule:
    schedule_mode: str = ALWAYS
    window_start_minute: int | None = None
    window_end_minute: int | None = None
    days_mask: int = EVERY_DAY
    timezone: str = DEFAULT_ZONE
    enabled: bool = True


def load_zone(name: str | None) -> ZoneInfo | None:
    if not name or not isinstance(name, str):
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def zone_error(rule) -> str | None:
    if load_zone(rule.timezone) is None:
        return f"the time zone {rule.timezone!r} cannot be loaded"
    return None


def parse_hhmm(text: str) -> int:
    found = HHMM.match(text) if isinstance(text, str) else None
    if found is None:
        raise ScheduleError(f"{text!r} is not a time of day as HH:MM between 00:00 and 23:59")
    return int(found.group(1)) * 60 + int(found.group(2))


def format_hhmm(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def days_to_mask(days: Iterable[str]) -> int:
    listed = list(days)
    if not listed:
        raise ScheduleError("a window needs at least one day")
    if len(set(listed)) != len(listed):
        raise ScheduleError("a day is listed more than once")
    mask = 0
    for day in listed:
        if day not in ISO_DAY_NAMES:
            raise ScheduleError(f"{day!r} is not one of {', '.join(API_DAY_ORDER)}")
        mask |= 1 << ISO_DAY_NAMES.index(day)
    return mask


def mask_to_days(mask: int) -> list[str]:
    return [day for day in API_DAY_ORDER if mask & (1 << ISO_DAY_NAMES.index(day))]


def window_schedule(start: str, end: str, days: Iterable[str], timezone: str = DEFAULT_ZONE) -> Schedule:
    start_minute = parse_hhmm(start)
    end_minute = parse_hhmm(end)
    if start_minute == end_minute:
        raise ScheduleError("a window cannot start and end at the same minute; use always instead")
    mask = days_to_mask(days)
    if load_zone(timezone) is None:
        raise ScheduleError(f"the time zone {timezone!r} cannot be loaded")
    return Schedule(WINDOW, start_minute, end_minute, mask, timezone)


def _utc(instant: datetime) -> datetime:
    if instant.tzinfo is None:
        raise ScheduleError("instants must carry a time zone")
    return instant.astimezone(UTC)


def _day_runs(rule, day: date) -> bool:
    return bool(rule.days_mask & (1 << day.weekday()))


def _wall(day: date, minute: int, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, time(minute // 60, minute % 60), tzinfo=zone).astimezone(UTC)


def _bounds(rule, day: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    start = rule.window_start_minute
    end = rule.window_end_minute
    end_day = day if end > start else day + timedelta(days=1)
    return _wall(day, start, zone), _wall(end_day, end, zone)


def _zone_of(rule) -> ZoneInfo:
    zone = load_zone(rule.timezone)
    if zone is None:
        raise ZoneUnavailable(f"the time zone {rule.timezone!r} cannot be loaded")
    return zone


def _local_day(instant: datetime, zone: ZoneInfo) -> date:
    return instant.astimezone(zone).date()


def active_at(rule, instant: datetime) -> bool:
    if not rule.enabled:
        return False
    if rule.schedule_mode == ALWAYS:
        return True
    zone = _zone_of(rule)
    moment = _utc(instant)
    today = _local_day(moment, zone)
    for day in (today - timedelta(days=1), today):
        if not _day_runs(rule, day):
            continue
        start, end = _bounds(rule, day, zone)
        if start <= moment < end:
            return True
    return False


def next_change(rule, instant: datetime) -> datetime | None:
    if not rule.enabled or rule.schedule_mode == ALWAYS:
        return None
    zone = load_zone(rule.timezone)
    if zone is None:
        return None
    moment = _utc(instant)
    today = _local_day(moment, zone)
    upcoming = []
    for offset in range(-1, LOOKAHEAD_DAYS):
        day = today + timedelta(days=offset)
        if not _day_runs(rule, day):
            continue
        upcoming.extend(bound for bound in _bounds(rule, day, zone) if bound > moment)
    return min(upcoming, default=None)


def describe(rule) -> dict:
    if rule.schedule_mode == ALWAYS:
        return {"mode": ALWAYS, "timezone": rule.timezone}
    return {
        "mode": WINDOW,
        "start": format_hhmm(rule.window_start_minute),
        "end": format_hhmm(rule.window_end_minute),
        "days": mask_to_days(rule.days_mask),
        "timezone": rule.timezone,
    }

"""AutoSchedule tag schedules: when the VM schedule runbooks keep a VM on.

The runbooks of the Automation account auto-vm-scheduler (prod-platops-sub)
are the only automated power control for Azure VMs. Schedule-VMs starts, or
stops and deallocates, every VM tagged AutoSchedule = BusinessHours-EU, and
Schedule-VM-UK every VM tagged BusinessHours-UK, on weekly weekday schedules.
This module maps a tag value to its weekly schedule and turns a schedule into
UTC intervals.

A schedule is local wall-clock time in an IANA time zone, so its UTC hours
move when daylight saving starts and ends. Zones resolve through zoneinfo. A
host without a time zone database (Windows without the tzdata package, a
slim container) falls back to built-in rules for UTC, the fixed Etc/GMT zones
and the European zones that follow the EU daylight-saving rule, so the
defaults resolve wherever Flux runs.

Nothing here touches a database or the network.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone, tzinfo
import hashlib
import json
import re
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

AUTO_SCHEDULE_TAG = "AutoSchedule"
WEEKDAYS: tuple[str, ...] = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
UTC = timezone.utc
MAX_SCHEDULES = 200
MAX_TAG_LENGTH = 256
MAX_NOTE_LENGTH = 500

_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)
_CLOCK = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")
_ETC_GMT = re.compile(r"Etc/GMT([+-])([0-9]{1,2})")
_UTC_NAMES = frozenset({"UTC", "Etc/UTC", "Etc/GMT", "GMT", "Etc/Universal", "Etc/Zulu"})

Interval = tuple[datetime, datetime]


# -- time zones ------------------------------------------------------------------

# Zones that follow the EU rule: summer time from 01:00 UTC on the last Sunday
# of March to 01:00 UTC on the last Sunday of October. The value is the
# standard offset in hours. Used only when the host has no zone database;
# tests/test_vm_schedules.py checks each one against zoneinfo where it can.
_EU_RULE_ZONES: dict[str, int] = {
    "Europe/Dublin": 0, "Europe/Lisbon": 0, "Europe/London": 0,
    "Europe/Amsterdam": 1, "Europe/Berlin": 1, "Europe/Brussels": 1,
    "Europe/Budapest": 1, "Europe/Copenhagen": 1, "Europe/Luxembourg": 1,
    "Europe/Madrid": 1, "Europe/Oslo": 1, "Europe/Paris": 1, "Europe/Prague": 1,
    "Europe/Rome": 1, "Europe/Stockholm": 1, "Europe/Vienna": 1,
    "Europe/Warsaw": 1, "Europe/Zurich": 1,
    "Europe/Athens": 2, "Europe/Bucharest": 2, "Europe/Helsinki": 2,
    "Europe/Riga": 2, "Europe/Sofia": 2, "Europe/Tallinn": 2, "Europe/Vilnius": 2,
}


def _last_sunday(year: int, month: int) -> date:
    following = date(year + (month == 12), month % 12 + 1, 1)
    last = following - _DAY
    return last - timedelta(days=(last.weekday() + 1) % 7)


class EuRuleZone(tzinfo):
    """A European zone without a zone database.

    Its standard offset, plus an hour from 01:00 UTC on the last Sunday of
    March to 01:00 UTC on the last Sunday of October. Follows PEP 495 as
    zoneinfo does: in the hour the clocks skip and the hour they repeat,
    fold=0 reads the offset in force before the change and fold=1 the offset
    after it.
    """

    def __init__(self, key: str, standard_hours: int) -> None:
        self.key = key
        self._standard = timedelta(hours=standard_hours)

    def __repr__(self) -> str:
        return f"EuRuleZone({self.key!r})"

    def _summer(self, year: int) -> tuple[datetime, datetime]:
        """Naive UTC start and end of summer time in ``year``."""
        return (
            datetime.combine(_last_sunday(year, 3), time(1)),
            datetime.combine(_last_sunday(year, 10), time(1)),
        )

    def utcoffset(self, dt: datetime | None) -> timedelta:
        if dt is None:
            return self._standard
        wall = dt.replace(tzinfo=None, fold=0)
        start, end = self._summer(wall.year)
        summer = self._standard + _HOUR
        skipped = start + self._standard  # the first wall time that does not exist
        repeated = end + self._standard  # the first wall time that occurs twice
        if wall < skipped:
            return self._standard
        if wall < skipped + _HOUR:
            return summer if dt.fold else self._standard
        if wall < repeated:
            return summer
        if wall < repeated + _HOUR:
            return self._standard if dt.fold else summer
        return self._standard

    def dst(self, dt: datetime | None) -> timedelta:
        return self.utcoffset(dt) - self._standard

    def tzname(self, dt: datetime | None) -> str:
        return self.key

    def fromutc(self, dt: datetime) -> datetime:
        if dt.tzinfo is not self:
            raise ValueError("fromutc: dt.tzinfo is not self")
        utc = dt.replace(tzinfo=None)
        start, end = self._summer(utc.year)
        if start <= utc < end:
            return (utc + self._standard + _HOUR).replace(tzinfo=self, fold=0)
        # The hour after summer time ends repeats wall times: the second pass is fold=1.
        fold = 1 if end <= utc < end + _HOUR else 0
        return (utc + self._standard).replace(tzinfo=self, fold=fold)


def _zone_database(key: str) -> tzinfo | None:
    """The zone from the host's time zone database, or None without one."""
    try:
        return ZoneInfo(key)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def _fallback_zone(key: str) -> tzinfo | None:
    if key in _UTC_NAMES:
        return UTC
    match = _ETC_GMT.fullmatch(key)
    if match is not None:
        hours = int(match.group(2))
        # POSIX-style names: Etc/GMT+8 is eight hours behind UTC.
        if match.group(1) == "+" and hours <= 12:
            return timezone(-timedelta(hours=hours), key)
        if match.group(1) == "-" and hours <= 14:
            return timezone(timedelta(hours=hours), key)
        return None
    standard = _EU_RULE_ZONES.get(key)
    return EuRuleZone(key, standard) if standard is not None else None


def resolve_zone(name: Any) -> tzinfo:
    """The tzinfo for an IANA time zone name. Raises ValueError when unknown."""
    key = str(name or "").strip()
    if not key:
        raise ValueError("timeZone must name an IANA time zone, such as Europe/Vienna.")
    zone = _zone_database(key) or _fallback_zone(key)
    if zone is None:
        raise ValueError(f"Unknown time zone '{key[:64]}'. Use an IANA name such as Europe/Vienna.")
    return zone


# -- schedules -------------------------------------------------------------------


@dataclass(frozen=True)
class Schedule:
    """One AutoSchedule tag value's weekly schedule, in local time."""

    tag_value: str
    days: tuple[str, ...]
    start: time
    stop: time
    time_zone: str
    note: str = ""

    @property
    def overnight(self) -> bool:
        """The VMs stop the next local day."""
        return self.stop < self.start

    def as_json(self) -> dict[str, Any]:
        return {
            "tagValue": self.tag_value,
            "days": list(self.days),
            "start": f"{self.start:%H:%M}",
            "stop": f"{self.stop:%H:%M}",
            "timeZone": self.time_zone,
            "note": self.note,
        }


# The facts read from production on 2026-09-12.
DEFAULT_SCHEDULES: tuple[Schedule, ...] = (
    Schedule(
        "BusinessHours-EU", WEEKDAYS[:5], time(7), time(19), "Europe/Vienna",
        "Runbook Schedule-VMs: schedules Weekday-Start-0700 and Weekday-Stop-1900.",
    ),
    Schedule(
        "BusinessHours-UK", WEEKDAYS[:5], time(8), time(18), "Europe/London",
        "Runbook Schedule-VM-UK: schedules UK-Weekday-Start-0800 and UK-Weekday-Stop-1800.",
    ),
)


def tag_key(value: Any) -> str:
    """Tag values compare trimmed and ignoring case."""
    return ("" if value is None else str(value)).strip().casefold()


def sort_schedules(items: Iterable[Schedule]) -> tuple[Schedule, ...]:
    return tuple(sorted(items, key=lambda item: (tag_key(item.tag_value), item.tag_value)))


def _clock(value: Any, name: str) -> time:
    match = _CLOCK.fullmatch(("" if value is None else str(value)).strip())
    if match is None:
        raise ValueError(f"{name} must be a 24-hour time, HH:MM.")
    return time(int(match.group(1)), int(match.group(2)))


def parse_schedule(
    raw: Any, tag_value: Any = None, *, check_zone: bool = True
) -> Schedule:
    """A schedule from its JSON shape. Raises ValueError with the reason.

    ``tag_value`` overrides the body's tagValue (the admin API takes it from
    the path). ``check_zone`` False skips resolving the time zone, for
    mappings already stored.
    """
    if not isinstance(raw, Mapping):
        raise ValueError("A schedule must be a JSON object.")
    source = raw.get("tagValue") if tag_value is None else tag_value
    tag = "" if source is None else str(source).strip()
    if not tag:
        raise ValueError("tagValue must not be blank.")
    if len(tag) > MAX_TAG_LENGTH or "\r" in tag or "\n" in tag:
        raise ValueError(f"tagValue must be one line of at most {MAX_TAG_LENGTH} characters.")
    days = raw.get("days")
    choices = ", ".join(WEEKDAYS)
    if isinstance(days, (str, bytes)) or not isinstance(days, Sequence) or not days:
        raise ValueError(f"days must list at least one of {choices}.")
    by_key = {day.casefold(): day for day in WEEKDAYS}
    chosen: set[str] = set()
    for day in days:
        name = by_key.get(str(day).strip().casefold())
        if name is None:
            raise ValueError(f"'{str(day)[:20]}' is not a day: use {choices}.")
        chosen.add(name)
    start = _clock(raw.get("start"), "start")
    stop = _clock(raw.get("stop"), "stop")
    if start == stop:
        raise ValueError("start and stop must differ.")
    zone = str(raw.get("timeZone") or "").strip()
    if check_zone:
        resolve_zone(zone)
    elif not zone:
        raise ValueError("timeZone must name an IANA time zone, such as Europe/Vienna.")
    note = "" if raw.get("note") is None else str(raw.get("note"))
    if len(note) > MAX_NOTE_LENGTH:
        raise ValueError(f"note must be at most {MAX_NOTE_LENGTH} characters.")
    return Schedule(tag, tuple(day for day in WEEKDAYS if day in chosen), start, stop, zone, note)


def parse_schedules(items: Any, *, check_zone: bool = True) -> tuple[Schedule, ...]:
    """A whole mapping. Tag values must be unique ignoring case."""
    if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
        raise ValueError("schedules must be a list.")
    if len(items) > MAX_SCHEDULES:
        raise ValueError(f"A mapping holds at most {MAX_SCHEDULES} schedules.")
    seen: set[str] = set()
    parsed: list[Schedule] = []
    for index, item in enumerate(items):
        try:
            schedule = parse_schedule(item, check_zone=check_zone)
        except ValueError as error:
            raise ValueError(f"schedules[{index}]: {error}") from None
        key = tag_key(schedule.tag_value)
        if key in seen:
            raise ValueError(
                f"schedules[{index}]: the tag value '{schedule.tag_value}' is listed twice "
                "(tag values match ignoring case)."
            )
        seen.add(key)
        parsed.append(schedule)
    return sort_schedules(parsed)


def with_schedule(items: Iterable[Schedule], schedule: Schedule) -> tuple[Schedule, ...]:
    """The mapping with ``schedule`` added, or replacing its tag value in any case."""
    key = tag_key(schedule.tag_value)
    return sort_schedules([item for item in items if tag_key(item.tag_value) != key] + [schedule])


def without_schedule(items: Iterable[Schedule], tag_value: Any) -> tuple[Schedule, ...]:
    key = tag_key(tag_value)
    return sort_schedules(item for item in items if tag_key(item.tag_value) != key)


def schedules_sha256(items: Iterable[Schedule]) -> str:
    """SHA-256 of the rules a rollup applies: every field but the note, in
    tag order. Upper-case hex, like the manual exclusion lists."""
    canonical = [
        {key: value for key, value in item.as_json().items() if key != "note"}
        for item in sort_schedules(items)
    ]
    text = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest().upper()


@dataclass(frozen=True)
class ScheduleConfig:
    """The mapping in force: the documented defaults, or the stored one."""

    schedules: tuple[Schedule, ...]
    source: str = "default"
    updated_by: str = ""
    updated_at: datetime | None = None
    _by_tag: dict[str, Schedule] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "_by_tag", {tag_key(item.tag_value): item for item in self.schedules}
        )

    @property
    def sha256(self) -> str:
        return schedules_sha256(self.schedules)

    def lookup(self, tag_value: Any) -> Schedule | None:
        key = tag_key(tag_value)
        return self._by_tag.get(key) if key else None


def schedule_payload(config: ScheduleConfig) -> dict[str, Any]:
    return {
        "source": config.source,
        "sha256": config.sha256,
        "updatedBy": config.updated_by or None,
        "updatedAt": config.updated_at.isoformat() if config.updated_at is not None else None,
        "items": [item.as_json() for item in config.schedules],
    }


def schedule_admin_payload(config: ScheduleConfig) -> dict[str, Any]:
    """The mapping in force and the defaults (GET /api/admin/vm-schedules)."""
    return schedule_payload(config) | {
        "defaults": [item.as_json() for item in DEFAULT_SCHEDULES],
        "weekdays": list(WEEKDAYS),
    }


def default_config() -> ScheduleConfig:
    return ScheduleConfig(DEFAULT_SCHEDULES, "default")


# -- intervals -------------------------------------------------------------------


def wall_time(day: date, clock: time, zone: tzinfo) -> datetime:
    """A local wall-clock time as an aware UTC datetime.

    A time the clocks skip (spring forward) or show twice (fall back) is read
    with fold=0, at the offset in force before the change: 01:30 on the day
    London springs forward is 01:30 UTC, and 01:30 on the day it falls back is
    00:30 UTC, the first of the two.
    """
    return datetime.combine(day, clock, tzinfo=zone).astimezone(UTC)


def merge_intervals(intervals: Iterable[Interval]) -> list[Interval]:
    merged: list[Interval] = []
    for low, high in sorted(item for item in intervals if item[0] < item[1]):
        if merged and low <= merged[-1][1]:
            if high > merged[-1][1]:
                merged[-1] = (merged[-1][0], high)
        else:
            merged.append((low, high))
    return merged


def overlap_seconds(low: datetime, high: datetime, intervals: Sequence[Interval]) -> float:
    """Seconds of [low, high) inside merged, sorted ``intervals``."""
    total = 0.0
    for start, end in intervals:
        if start >= high:
            break
        if end > low:
            total += (min(high, end) - max(low, start)).total_seconds()
    return total


def widen(intervals: Iterable[Interval], margin: timedelta) -> list[Interval]:
    return merge_intervals((low - margin, high + margin) for low, high in intervals)


def schedule_intervals(schedule: Schedule, start: datetime, end: datetime) -> list[Interval]:
    """Merged UTC intervals in [start, end) when the schedule keeps VMs on.

    Days are the schedule's local weekdays. An overnight schedule (stop
    before start) runs into the next local day. Raises ValueError when the
    time zone cannot be resolved.
    """
    zone = resolve_zone(schedule.time_zone)
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    local_day = start.astimezone(zone).date() - _DAY
    last_day = end.astimezone(zone).date()
    found: list[Interval] = []
    while local_day <= last_day:
        if WEEKDAYS[local_day.weekday()] in schedule.days:
            on = wall_time(local_day, schedule.start, zone)
            off = wall_time(local_day + _DAY if schedule.overnight else local_day, schedule.stop, zone)
            low, high = max(on, start), min(off, end)
            if low < high:
                found.append((low, high))
        local_day += _DAY
    return merge_intervals(found)

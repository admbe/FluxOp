"""Powered-on hours: the VM power-state sampler and its daily rollup.

Often enough to catch servers on and get actionable data on powered-on
hours: the flux-vm-power-sampler WebJob runs every 15 minutes:

* one Azure Resource Graph query reads every VM (VM_POWER_QUERY), normalized
  by normalize_vm_rows;
* each run's samples go to vm_power_state_samples, kept for 35 days, and each
  VM's latest names to vm_power_vms;
* rollup_day turns a UTC day's samples into the permanent per-VM rows of
  vm_power_on_hours_daily and the fleet row of vm_power_fleet_daily: observed
  on-hours estimated from the samples, scheduled on-hours from the
  AutoSchedule tag (api.vm_schedules), and the flags.

PostgreSQL only: the sampler never opens DuckDB, takes no writer lease and
publishes no snapshot. Billed hours come from the servers job, which stores
per-VM daily compute hours (billed_vm_day_rows) beside its month rows.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping, Sequence
from uuid import uuid4

from . import vm_schedules as schedules
from .power_state import normalize_power_state

UTC = timezone.utc
SOURCE = "VmPowerSampler"
SCOPE = "configured-subscriptions"
LEASE = "vm-power-sampler"
# settings.job starts the WebJob at minutes 7, 22, 37 and 52: "0 7/15 * * * *".
CADENCE = timedelta(minutes=15)
CRON_MINUTE_OFFSET = 7
SAMPLE_RETENTION_DAYS = 35
# api.jobs.EXIT_PARTIAL: the run stored nothing, or not everything.
EXIT_WARNING = 2

# Azure bills VM compute while the VM is allocated: running, stopping and
# stopped. Starting, deallocating and deallocated are not billed.
RUNNING_STATES = frozenset({"running"})
STOPPED_ALLOCATED_STATES = frozenset({"stopping", "stopped"})
ON_STATES = RUNNING_STATES | STOPPED_ALLOCATED_STATES
# A runbook start or stop takes minutes, and Resource Graph shows the new power
# state minutes later. So the schedule is widened by this much on each side
# before on-time counts as outside it, and a VM still on this long after a
# scheduled stop did not stop.
SCHEDULE_GRACE = timedelta(minutes=30)
# An untagged VM is on all day when sampled for at least this long and off for
# no more than one sample interval.
FULL_DAY_MIN_COVERAGE = timedelta(hours=20)
# A day is rolled up again until this long after it ends, so its last samples
# and a late scheduled stop are counted.
LATE_WINDOW = SCHEDULE_GRACE + 3 * CADENCE
FLAGS: tuple[str, ...] = (
    "runningOutsideSchedule",
    "didNotStop",
    "untagged24x7",
    "unknownScheduleTag",
)
_DAY = timedelta(days=1)

# Only what the rollup needs. tags comes whole: Resource Graph returns tag names
# as stored, and the AutoSchedule name is matched ignoring case in Python.
VM_POWER_QUERY = """
Resources
| where type =~ 'microsoft.compute/virtualmachines'
| project id, name, subscriptionId, resourceGroup, location,
    powerState = tostring(properties.extended.instanceView.powerState.code),
    vmSize = tostring(properties.hardwareProfile.vmSize),
    tags
| order by id asc
""".strip()


# -- samples ---------------------------------------------------------------------


@dataclass(frozen=True)
class VmSample:
    """One VM as one sampler run saw it."""

    resource_id: str
    name: str
    subscription_id: str
    subscription_name: str
    resource_group: str
    location: str
    vm_size: str
    power_state: str
    auto_schedule: str
    tag_key: str


def auto_schedule_tag(tags: Any) -> tuple[str, str]:
    """The AutoSchedule tag as (name as returned, trimmed value), or ("", "").

    Azure treats tag names case-insensitively but Resource Graph returns them
    as stored, so the name is matched ignoring case, the exact spelling first.
    """
    if not isinstance(tags, Mapping):
        return "", ""
    wanted = schedules.AUTO_SCHEDULE_TAG
    for key in sorted(tags, key=lambda name: (str(name) != wanted, str(name))):
        if str(key).strip().casefold() == wanted.casefold():
            value = tags[key]
            return str(key), ("" if value is None else str(value)).strip()
    return "", ""


def normalize_vm_rows(
    rows: Iterable[Mapping[str, Any]],
    subscriptions: Iterable[Mapping[str, Any]],
) -> list[VmSample]:
    """VM_POWER_QUERY rows as samples: ids lower-cased, the power state
    normalized, one sample per VM."""
    labels = {
        str(item.get("subscriptionId") or "").lower(): str(
            item.get("label") or item.get("subscriptionId") or ""
        )
        for item in subscriptions
    }
    found: dict[str, VmSample] = {}
    for raw in rows:
        resource_id = str(raw.get("id") or "").strip().lower()
        if not resource_id or resource_id in found:
            continue
        subscription_id = str(raw.get("subscriptionId") or "").strip().lower()
        tag_name, tag_value = auto_schedule_tag(raw.get("tags"))
        found[resource_id] = VmSample(
            resource_id=resource_id,
            name=str(raw.get("name") or resource_id.rsplit("/", 1)[-1]),
            subscription_id=subscription_id,
            subscription_name=labels.get(subscription_id, subscription_id),
            resource_group=str(raw.get("resourceGroup") or ""),
            location=str(raw.get("location") or ""),
            vm_size=str(raw.get("vmSize") or ""),
            power_state=normalize_power_state(raw.get("powerState")),
            auto_schedule=tag_value,
            tag_key=tag_name,
        )
    return list(found.values())


def fetch_vm_power_rows(provider: Any, integration: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every VM in the integration's subscriptions from one Resource Graph
    query, paged 1,000 rows at a time, through ManagedIdentityArgProvider's
    request path: the inventory's endpoint, token and error handling."""
    subscription_ids = [
        str(item["subscriptionId"])
        for item in integration.get("subscriptions", [])
        if item.get("subscriptionId")
    ]
    return provider._query(
        subscription_ids=subscription_ids,
        query=VM_POWER_QUERY,
        access_token=provider._access_token(),
    )


# -- rollup ----------------------------------------------------------------------


@dataclass(frozen=True)
class SampleRow:
    """One VM in one stored sample run."""

    sampled_at: datetime
    resource_id: str
    power_state: str
    auto_schedule: str = ""
    vm_size: str = ""


@dataclass
class _VmDay:
    sample_count: int = 0
    coverage: float = 0.0
    on: float = 0.0
    running: float = 0.0
    stopped: float = 0.0
    windows: list[tuple[datetime, datetime, str]] = field(default_factory=list)
    states: list[tuple[datetime, str]] = field(default_factory=list)
    latest: SampleRow | None = None


@dataclass(frozen=True)
class DayRollup:
    day: date
    computed_at: datetime
    cadence_minutes: int
    schedule_sha256: str
    fleet: dict[str, Any]
    vms: list[dict[str, Any]]


def utc_day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time(0), tzinfo=UTC)
    return start, start + _DAY


def sample_windows(
    times: Sequence[datetime], cadence: timedelta = CADENCE
) -> list[schedules.Interval]:
    """The time each sample run stands for. ``times`` must be sorted.

    A run stands for the time from halfway back to the run before it to
    halfway on to the run after it, never more than one cadence either side.
    On schedule each run covers 15 minutes, one missed run is bridged by its
    two neighbours, and a longer gap stays uncovered except for 15 minutes at
    each end.
    """
    windows: list[schedules.Interval] = []
    for index, moment in enumerate(times):
        low, high = moment - cadence, moment + cadence
        if index:
            low = max(low, moment - (moment - times[index - 1]) / 2)
        if index + 1 < len(times):
            high = min(high, moment + (times[index + 1] - moment) / 2)
        windows.append((low, high))
    return windows


def _state_before(states: Sequence[tuple[datetime, str]], moment: datetime, cadence: timedelta) -> str | None:
    """The VM's state at its last sample in (moment - 2 cadences, moment]."""
    found = None
    for sampled_at, state in states:
        if sampled_at > moment:
            break
        if sampled_at > moment - 2 * cadence:
            found = state
    return found


def _state_after(states: Sequence[tuple[datetime, str]], moment: datetime, cadence: timedelta) -> str | None:
    """The VM's state at its first sample in [moment, moment + 2 cadences)."""
    for sampled_at, state in states:
        if sampled_at >= moment + 2 * cadence:
            return None
        if sampled_at >= moment:
            return state
    return None


def _plan(
    schedule: schedules.Schedule, start: datetime, end: datetime
) -> tuple[list[schedules.Interval], list[schedules.Interval], list[datetime]]:
    """A schedule around one UTC day: its on-intervals, the same widened by
    the grace, and its scheduled stops within the day."""
    around = schedules.schedule_intervals(schedule, start - _DAY, end + _DAY)
    stops = [high for _, high in around if start <= high < end]
    return around, schedules.widen(around, SCHEDULE_GRACE), stops


def _id_segment(resource_id: str, name: str) -> str:
    parts = resource_id.split("/")
    for index, part in enumerate(parts[:-1]):
        if part.lower() == name:
            return parts[index + 1]
    return ""


def rollup_day(
    day: date,
    samples: Iterable[SampleRow],
    attributes: Mapping[str, Mapping[str, Any]],
    config: schedules.ScheduleConfig,
    *,
    computed_at: datetime,
    cadence: timedelta = CADENCE,
) -> DayRollup | None:
    """One UTC day's per-VM rows and fleet row, or None when no sample run
    falls in the day.

    ``samples`` should reach two cadences before the day and LATE_WINDOW past
    it: runs just outside the day cover its edges, and the stop checks look
    past it. Per VM:

    * on-hours: the windows of runs that saw it running, stopping or stopped
      (still allocated), clipped to the day; coverage: every window that saw
      it. A VM counts on the day only when a run inside the day saw it.
    * scheduled hours: the schedule of its AutoSchedule tag on its last
      sample of the day, within its coverage, so a sampling gap never reads
      as time off. None without a known schedule.
    * running outside schedule: on for at least half a cadence outside the
      schedule widened by SCHEDULE_GRACE.
    * did not stop: on at its last sample up to a scheduled stop and still on
      at its first sample from SCHEDULE_GRACE after it. Without either
      sample the stop is not judged.
    * untagged 24x7: no AutoSchedule value, sampled at least
      FULL_DAY_MIN_COVERAGE and off for at most one cadence.
    * unknown schedule tag: an AutoSchedule value with no schedule.
    """
    start, end = utc_day_bounds(day)
    runs: dict[datetime, dict[str, SampleRow]] = {}
    for sample in samples:
        runs.setdefault(sample.sampled_at, {})[sample.resource_id] = sample
    times = sorted(runs)
    if not any(start <= moment < end for moment in times):
        return None

    coverage = 0.0
    sample_count = max_on = max_running = 0
    vms: dict[str, _VmDay] = {}
    for moment, (low, high) in zip(times, sample_windows(times, cadence)):
        low, high = max(low, start), min(high, end)
        seconds = max(0.0, (high - low).total_seconds())
        coverage += seconds
        in_day = start <= moment < end
        run = runs[moment]
        if in_day:
            sample_count += 1
            max_on = max(max_on, sum(1 for item in run.values() if item.power_state in ON_STATES))
            max_running = max(
                max_running, sum(1 for item in run.values() if item.power_state in RUNNING_STATES)
            )
        for resource_id, item in run.items():
            vm = vms.setdefault(resource_id, _VmDay())
            vm.states.append((moment, item.power_state))
            if in_day:
                vm.sample_count += 1
                vm.latest = item
            if seconds <= 0:
                continue
            vm.coverage += seconds
            vm.windows.append((low, high, item.power_state))
            if item.power_state in RUNNING_STATES:
                vm.on += seconds
                vm.running += seconds
            elif item.power_state in STOPPED_ALLOCATED_STATES:
                vm.on += seconds
                vm.stopped += seconds

    plans: dict[str, tuple[list[schedules.Interval], list[schedules.Interval], list[datetime]]] = {}
    half_cadence = cadence.total_seconds() / 2
    rows: list[dict[str, Any]] = []
    for resource_id in sorted(vms):
        vm = vms[resource_id]
        if vm.latest is None:
            continue
        tag = vm.latest.auto_schedule
        schedule = config.lookup(tag)
        scheduled: float | None = None
        outside: float | None = None
        did_not_stop = False
        if schedule is not None:
            key = schedules.tag_key(schedule.tag_value)
            if key not in plans:
                plans[key] = _plan(schedule, start, end)
            on_time, widened, stops = plans[key]
            scheduled = sum(
                schedules.overlap_seconds(low, high, on_time) for low, high, _ in vm.windows
            )
            outside = sum(
                (high - low).total_seconds() - schedules.overlap_seconds(low, high, widened)
                for low, high, state in vm.windows
                if state in ON_STATES
            )
            did_not_stop = any(
                _state_before(vm.states, stop, cadence) in ON_STATES
                and _state_after(vm.states, stop + SCHEDULE_GRACE, cadence) in ON_STATES
                for stop in stops
            )
        names = attributes.get(resource_id, {})
        rows.append({
            "resourceId": resource_id,
            "name": str(names.get("name") or resource_id.rsplit("/", 1)[-1]),
            "subscriptionId": str(names.get("subscriptionId") or _id_segment(resource_id, "subscriptions")),
            "subscriptionName": str(names.get("subscriptionName") or ""),
            "resourceGroup": str(names.get("resourceGroup") or _id_segment(resource_id, "resourcegroups")),
            "location": str(names.get("location") or ""),
            "vmSize": vm.latest.vm_size or str(names.get("vmSize") or ""),
            "autoSchedule": tag,
            "scheduleKnown": schedule is not None,
            "sampleCount": vm.sample_count,
            "coverageHours": vm.coverage / 3600,
            "onHours": vm.on / 3600,
            "runningHours": vm.running / 3600,
            "stoppedAllocatedHours": vm.stopped / 3600,
            "scheduledHours": None if scheduled is None else scheduled / 3600,
            "onOutsideScheduleHours": None if outside is None else outside / 3600,
            "runningOutsideSchedule": outside is not None and outside >= half_cadence,
            "didNotStop": did_not_stop,
            "untagged24x7": (
                not tag
                and vm.coverage >= FULL_DAY_MIN_COVERAGE.total_seconds()
                and vm.coverage - vm.on <= cadence.total_seconds()
            ),
            "unknownScheduleTag": bool(tag) and schedule is None,
        })

    fleet: dict[str, Any] = {
        "sampleCount": sample_count,
        "coverageHours": coverage / 3600,
        "vmCount": len(rows),
        "taggedVmCount": sum(1 for row in rows if row["autoSchedule"]),
        "onVmHours": sum(row["onHours"] for row in rows),
        "runningVmHours": sum(row["runningHours"] for row in rows),
        "stoppedAllocatedVmHours": sum(row["stoppedAllocatedHours"] for row in rows),
        "scheduledVmHours": sum(row["scheduledHours"] or 0.0 for row in rows),
        "maxOn": max_on,
        "maxRunning": max_running,
    }
    fleet.update({flag: sum(1 for row in rows if row[flag]) for flag in FLAGS})
    return DayRollup(
        day=day,
        computed_at=computed_at,
        cadence_minutes=int(cadence.total_seconds() // 60),
        schedule_sha256=config.sha256,
        fleet=fleet,
        vms=rows,
    )


def days_to_roll(sampled_at: datetime, previous_day_stored: bool) -> list[date]:
    """The UTC days a run rolls up: today, and yesterday while its late window
    is open or while it has no rollup."""
    moment = sampled_at.astimezone(UTC)
    today = moment.date()
    start, _ = utc_day_bounds(today)
    if moment - start < LATE_WINDOW + CADENCE or not previous_day_stored:
        return [today - _DAY, today]
    return [today]


def rollup_from_store(
    store: Any, day: date, config: schedules.ScheduleConfig, *, computed_at: datetime
) -> DayRollup | None:
    start, end = utc_day_bounds(day)
    samples = store.vm_power_samples_between(start - 2 * CADENCE, end + LATE_WINDOW)
    if not samples:
        return None
    return rollup_day(day, samples, store.vm_power_vm_attributes(), config, computed_at=computed_at)


# -- the sampler run -------------------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(UTC)


def describe_samples(
    sampled_at: datetime, samples: Sequence[VmSample], config: schedules.ScheduleConfig
) -> str:
    """The run message: counts only, and the tag names and values seen."""
    states = Counter(sample.power_state for sample in samples)
    other = len(samples) - states["running"] - states["stopped"] - states["deallocated"]
    known: Counter[str] = Counter()
    unknown: Counter[str] = Counter()
    untagged = 0
    for sample in samples:
        schedule = config.lookup(sample.auto_schedule)
        if not sample.auto_schedule:
            untagged += 1
        elif schedule is None:
            unknown[sample.auto_schedule] += 1
        else:
            known[schedule.tag_value] += 1
    parts = [f"{name} {count:,}" for name, count in sorted(known.items())]
    parts.append(f"untagged {untagged:,}")
    unknown_text = f"no known schedule {sum(unknown.values()):,}"
    if unknown:
        listed = ", ".join(f"{value} {count:,}" for value, count in unknown.most_common(3))
        unknown_text += f" ({listed}{', …' if len(unknown) > 3 else ''})"
    parts.append(unknown_text)
    spellings = Counter(sample.tag_key for sample in samples if sample.tag_key)
    names = ", ".join(f"{name} {count:,}" for name, count in sorted(spellings.items())) or "none"
    return (
        f"Sampled {len(samples):,} VMs at {sampled_at:%Y-%m-%d %H:%M} UTC: running "
        f"{states['running']:,}, stopped (allocated) {states['stopped']:,}, deallocated "
        f"{states['deallocated']:,}, other {other:,}. AutoSchedule: {', '.join(parts)}; "
        f"tag names as returned: {names}."
    )


def describe_rollups(rollups: Sequence[DayRollup]) -> str:
    if not rollups:
        return " No day to roll up."
    return " Rolled up " + "; ".join(
        f"{rollup.day.isoformat()} (coverage {rollup.fleet['coverageHours']:.1f} h, "
        f"{sum(1 for vm in rollup.vms if any(vm[flag] for flag in FLAGS)):,} VMs flagged)"
        for rollup in rollups
    ) + "."


def run_sampler(
    store: Any,
    fetch: Callable[[Mapping[str, Any]], list[dict[str, Any]]],
    *,
    now: Callable[[], datetime] | None = None,
) -> int:
    """One sampler run, under the caller's singleton lease.

    Records the run in sync_source_runs (source VmPowerSampler). Returns 0
    when samples and rollups were stored; 1 when nothing was stored because
    of a failure; EXIT_WARNING when nothing was stored because the
    integration is off, has no subscriptions or Resource Graph returned no
    VMs (skipped), or when the samples were stored but the rollup failed
    (partial).
    """
    clock = now or _utc_now
    run_id = f"vm-power-sampler-{uuid4()}"
    store.begin_sync_source(run_id, SOURCE, SCOPE)

    def finish(status: str, rows: int, message: str, code: int) -> int:
        store.finish_sync_source(
            run_id, SOURCE, SCOPE, status, rows, message,
            retained_last_good=status in ("skipped", "failed"),
        )
        print(message, flush=True)
        return code

    try:
        integration = store.vm_power_integration()
        subscriptions = [
            item for item in integration["subscriptions"]
            if isinstance(item, Mapping) and item.get("subscriptionId")
        ]
        if not integration["enabled"]:
            return finish(
                "skipped", 0,
                "VM power-state sampling skipped: the Azure integration is disabled. Nothing was stored.",
                EXIT_WARNING,
            )
        if not subscriptions:
            return finish(
                "skipped", 0,
                "VM power-state sampling skipped: the Azure integration has no subscriptions. "
                "Nothing was stored.",
                EXIT_WARNING,
            )
        sampled_at = clock().astimezone(UTC).replace(microsecond=0)
        samples = normalize_vm_rows(fetch({**integration, "subscriptions": subscriptions}), subscriptions)
        if not samples:
            return finish(
                "skipped", 0,
                "VM power-state sampling skipped: Resource Graph returned no virtual machines, which "
                "reads as a collection gap. Nothing was stored.",
                EXIT_WARNING,
            )
        store.record_vm_power_samples(sampled_at, samples)
    except Exception as error:
        return finish("failed", 0, f"VM power-state sampling failed: {error}", 1)

    try:
        config = store.vm_power_schedule_config()
        rolled: list[DayRollup] = []
        previous_stored = store.vm_power_fleet_day_exists(sampled_at.date() - _DAY)
        for day in days_to_roll(sampled_at, previous_stored):
            rollup = rollup_from_store(store, day, config, computed_at=sampled_at)
            if rollup is not None:
                store.replace_vm_power_day(rollup)
                rolled.append(rollup)
        pruned = store.prune_vm_power_samples(sampled_at - timedelta(days=SAMPLE_RETENTION_DAYS))
    except Exception as error:
        return finish(
            "partial", len(samples),
            f"Sampled {len(samples):,} VMs at {sampled_at:%Y-%m-%d %H:%M} UTC and stored them, "
            f"but the daily rollup failed: {error}",
            EXIT_WARNING,
        )
    message = (
        describe_samples(sampled_at, samples, config)
        + describe_rollups(rolled)
        + f" Pruned {pruned:,} samples older than {SAMPLE_RETENTION_DAYS} days."
    )
    return finish("succeeded", len(samples), message, 0)


# -- billed hours ----------------------------------------------------------------


def billed_vm_day_rows(totals: Iterable[Any]) -> list[dict[str, Any]]:
    """Per-VM, per-UTC-day billed compute hours from the servers job's
    VmDayTotal rows: every VM-day with more than zero hours, before the
    manual VM list."""
    return [
        {
            "snapshotDate": total.day,
            "resourceId": total.resource_id,
            "computeHours": float(total.quantity),
        }
        for total in totals
        if total.quantity > 0
    ]

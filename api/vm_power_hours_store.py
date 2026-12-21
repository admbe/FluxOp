"""Powered-on hours storage on the PostgreSQL operational plane.

The power-state samples (35 days), each VM's latest names, the permanent
per-VM and fleet daily rollups and the AutoSchedule mapping. Like
vm_power_state_daily they live in PostgreSQL, outside the analytical history
DuckDB prunes. FluxDatabase
inherits this mixin; the host provides ``operational_connect``.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
import json
from typing import Any, Iterable, Mapping, Sequence

from . import vm_power_hours as power_hours
from . import vm_schedules as schedules

_CONFIG_ID = "autoschedule"
_BATCH_ROWS = 500
# Every table a sampler run reads or writes.
_SAMPLER_TABLES: tuple[str, ...] = (
    "azure_integration", "sync_source_runs", "vm_power_state_samples", "vm_power_vms",
    "vm_power_on_hours_daily", "vm_power_fleet_daily", "vm_power_schedule_config",
)
_SAMPLE_COLUMNS: tuple[str, ...] = (
    "sampled_at", "resource_id", "power_state", "auto_schedule", "vm_size",
)
_VM_COLUMNS: tuple[str, ...] = (
    "resource_id", "name", "subscription_id", "subscription_name", "resource_group",
    "location", "vm_size", "auto_schedule", "first_seen_at", "last_seen_at",
)
_DAY_FIELDS: tuple[tuple[str, str], ...] = (
    ("resource_id", "resourceId"),
    ("name", "name"),
    ("subscription_id", "subscriptionId"),
    ("subscription_name", "subscriptionName"),
    ("resource_group", "resourceGroup"),
    ("location", "location"),
    ("vm_size", "vmSize"),
    ("auto_schedule", "autoSchedule"),
    ("schedule_known", "scheduleKnown"),
    ("sample_count", "sampleCount"),
    ("coverage_hours", "coverageHours"),
    ("on_hours", "onHours"),
    ("running_hours", "runningHours"),
    ("stopped_allocated_hours", "stoppedAllocatedHours"),
    ("scheduled_hours", "scheduledHours"),
    ("on_outside_schedule_hours", "onOutsideScheduleHours"),
    ("running_outside_schedule", "runningOutsideSchedule"),
    ("did_not_stop", "didNotStop"),
    ("untagged_24x7", "untagged24x7"),
    ("unknown_schedule_tag", "unknownScheduleTag"),
)
_FLEET_FIELDS: tuple[tuple[str, str], ...] = (
    ("sample_count", "sampleCount"),
    ("coverage_hours", "coverageHours"),
    ("vm_count", "vmCount"),
    ("tagged_vm_count", "taggedVmCount"),
    ("on_vm_hours", "onVmHours"),
    ("running_vm_hours", "runningVmHours"),
    ("stopped_allocated_vm_hours", "stoppedAllocatedVmHours"),
    ("scheduled_vm_hours", "scheduledVmHours"),
    ("max_on", "maxOn"),
    ("max_running", "maxRunning"),
    ("running_outside_schedule", "runningOutsideSchedule"),
    ("did_not_stop", "didNotStop"),
    ("untagged_24x7", "untagged24x7"),
    ("unknown_schedule_tag", "unknownScheduleTag"),
)
_FLAG_COLUMNS: tuple[tuple[str, str], ...] = (
    ("running_outside_schedule", "runningOutsideSchedule"),
    ("did_not_stop", "didNotStop"),
    ("untagged_24x7", "untagged24x7"),
    ("unknown_schedule_tag", "unknownScheduleTag"),
)


def _month_start(value: date) -> date:
    return date(value.year, value.month, 1)


def _insert_rows(
    db: Any, table: str, columns: Sequence[str], rows: Sequence[Sequence[Any]]
) -> None:
    """Multi-row INSERTs in bounded batches: one round trip per batch."""
    if not rows:
        return
    placeholder = "(" + ", ".join("?" for _ in columns) + ")"
    for start in range(0, len(rows), _BATCH_ROWS):
        batch = rows[start : start + _BATCH_ROWS]
        db.execute(
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES "
            + ", ".join(placeholder for _ in batch),
            [value for row in batch for value in row],
        )


def _utc_now() -> datetime:
    from .database import utc_now

    return utc_now()


def _utc(value: Any) -> datetime | None:
    """A stored timestamp as an aware UTC datetime. DuckDB hands TIMESTAMPTZ
    back in the session's zone, PostgreSQL in UTC."""
    if value is None:
        return None
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return moment.astimezone(timezone.utc) if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _as_date(value: Any) -> date | None:
    """A DB date that never raises: malformed values come back None to skip."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _placeholders(count: int) -> str:
    return ", ".join("?" for _ in range(count))


class VmPowerHoursMixin:
    """Powered-on hours reads and writes. The host provides ``operational_connect``."""

    # -- the sampler -----------------------------------------------------------

    def vm_power_tables_ready(self) -> bool:
        """True when every table the sampler uses exists.

        The web process creates the operational tables at startup
        (init_operational). Replaying that schema takes an advisory lock and,
        on PostgreSQL, ALTER locks, so the 15-minute sampler replays it only
        when this is False rather than 96 times a day.
        """
        try:
            with self.operational_connect(read_only=True) as db:  # type: ignore[attr-defined]
                row = db.execute(
                    "SELECT count(DISTINCT table_name) FROM information_schema.tables "
                    f"WHERE table_name IN ({_placeholders(len(_SAMPLER_TABLES))})",
                    list(_SAMPLER_TABLES),
                ).fetchone()
        except Exception:
            # No database file yet (development) or no connection: let init decide.
            return False
        return bool(row) and int(row[0] or 0) == len(_SAMPLER_TABLES)

    def vm_power_integration(self) -> dict[str, Any]:
        """The Azure integration's switch, identity and subscriptions, read
        straight from the operational store. integration() is not used: it
        also builds source freshness, which opens the analytical database."""
        with self.operational_connect(read_only=True) as db:  # type: ignore[attr-defined]
            row = db.execute(
                "SELECT enabled, auth_mode, tenant_id, subscriptions_json "
                "FROM azure_integration WHERE id = 'azure'"
            ).fetchone()
        if row is None:
            return {"enabled": False, "authMode": "", "tenantId": "", "subscriptions": []}
        subscriptions = json.loads(row[3] or "[]")
        return {
            "enabled": bool(row[0]),
            "authMode": str(row[1] or ""),
            "tenantId": str(row[2] or ""),
            "subscriptions": subscriptions if isinstance(subscriptions, list) else [],
        }

    def record_vm_power_samples(
        self, sampled_at: datetime, samples: Sequence[power_hours.VmSample]
    ) -> None:
        """One run's samples, and each VM's latest names, in one transaction."""
        sample_rows = [
            [sampled_at, item.resource_id, item.power_state, item.auto_schedule, item.vm_size]
            for item in samples
        ]
        vm_rows = [
            [item.resource_id, item.name, item.subscription_id, item.subscription_name,
             item.resource_group, item.location, item.vm_size, item.auto_schedule,
             sampled_at, sampled_at]
            for item in samples
        ]
        updates = ", ".join(
            f"{column} = excluded.{column}"
            for column in _VM_COLUMNS[1:]
            if column != "first_seen_at"
        )
        row_placeholder = f"({_placeholders(len(_VM_COLUMNS))})"
        with self.operational_connect() as db:  # type: ignore[attr-defined]
            _insert_rows(db, "vm_power_state_samples", _SAMPLE_COLUMNS, sample_rows)
            for index in range(0, len(vm_rows), _BATCH_ROWS):
                batch = vm_rows[index : index + _BATCH_ROWS]
                db.execute(
                    f"INSERT INTO vm_power_vms ({', '.join(_VM_COLUMNS)}) VALUES "
                    + ", ".join(row_placeholder for _ in batch)
                    + f" ON CONFLICT (resource_id) DO UPDATE SET {updates}",
                    [value for row in batch for value in row],
                )

    def vm_power_samples_between(
        self, start: datetime, end: datetime
    ) -> list[power_hours.SampleRow]:
        """Samples in [start, end), oldest first."""
        with self.operational_connect(read_only=True) as db:  # type: ignore[attr-defined]
            rows = db.execute(
                f"""
                SELECT {', '.join(_SAMPLE_COLUMNS)}
                FROM vm_power_state_samples
                WHERE sampled_at >= ? AND sampled_at < ?
                ORDER BY sampled_at, resource_id
                """,
                [start, end],
            ).fetchall()
        return [
            power_hours.SampleRow(
                sampled_at=_utc(row[0]),  # type: ignore[arg-type]
                resource_id=str(row[1]),
                power_state=str(row[2]),
                auto_schedule=str(row[3] or ""),
                vm_size=str(row[4] or ""),
            )
            for row in rows
        ]

    def vm_power_vm_attributes(self) -> dict[str, dict[str, Any]]:
        """Every VM the sampler has seen, by lower-cased resource id."""
        with self.operational_connect(read_only=True) as db:  # type: ignore[attr-defined]
            rows = db.execute(
                "SELECT resource_id, name, subscription_id, subscription_name, "
                "resource_group, location, vm_size FROM vm_power_vms"
            ).fetchall()
        return {
            str(row[0]): {
                "name": row[1], "subscriptionId": row[2], "subscriptionName": row[3],
                "resourceGroup": row[4], "location": row[5], "vmSize": row[6],
            }
            for row in rows
        }

    def vm_power_fleet_day_exists(self, day: date) -> bool:
        with self.operational_connect(read_only=True) as db:  # type: ignore[attr-defined]
            row = db.execute(
                "SELECT count(*) FROM vm_power_fleet_daily WHERE snapshot_date = ?", [day]
            ).fetchone()
        return bool(row and row[0])

    def replace_vm_power_day(self, rollup: power_hours.DayRollup) -> None:
        """Replace one UTC day's per-VM rows and fleet row, in one transaction."""
        day_columns = ["snapshot_date"] + [column for column, _ in _DAY_FIELDS]
        day_columns += ["schedule_sha256", "computed_at"]
        fleet_columns = ["snapshot_date", "cadence_minutes"] + [column for column, _ in _FLEET_FIELDS]
        fleet_columns += ["schedule_sha256", "computed_at"]
        with self.operational_connect() as db:  # type: ignore[attr-defined]
            db.execute("DELETE FROM vm_power_on_hours_daily WHERE snapshot_date = ?", [rollup.day])
            _insert_rows(
                db,
                "vm_power_on_hours_daily",
                day_columns,
                [
                    [rollup.day] + [vm[name] for _, name in _DAY_FIELDS]
                    + [rollup.schedule_sha256, rollup.computed_at]
                    for vm in rollup.vms
                ],
            )
            db.execute("DELETE FROM vm_power_fleet_daily WHERE snapshot_date = ?", [rollup.day])
            db.execute(
                f"INSERT INTO vm_power_fleet_daily ({', '.join(fleet_columns)}) "
                f"VALUES ({_placeholders(len(fleet_columns))})",
                [rollup.day, rollup.cadence_minutes]
                + [rollup.fleet[name] for _, name in _FLEET_FIELDS]
                + [rollup.schedule_sha256, rollup.computed_at],
            )

    def prune_vm_power_samples(self, cutoff: datetime) -> int:
        """Delete samples, and the sampler's own run records, older than
        ``cutoff``. Returns the number of samples deleted."""
        with self.operational_connect() as db:  # type: ignore[attr-defined]
            row = db.execute(
                "SELECT count(*) FROM vm_power_state_samples WHERE sampled_at < ?", [cutoff]
            ).fetchone()
            deleted = int(row[0] or 0) if row else 0
            if deleted:
                db.execute("DELETE FROM vm_power_state_samples WHERE sampled_at < ?", [cutoff])
            db.execute(
                "DELETE FROM sync_source_runs WHERE source = ? AND started_at < ?",
                [power_hours.SOURCE, cutoff],
            )
        return deleted

    # -- the AutoSchedule mapping ----------------------------------------------

    def vm_power_schedule_config(self) -> schedules.ScheduleConfig:
        """The stored mapping, or the documented defaults when none is stored.

        Stored time zones are not resolved here: a zone the host cannot
        resolve fails the rollup that needs it, with the zone in the message.
        """
        with self.operational_connect(read_only=True) as db:  # type: ignore[attr-defined]
            row = db.execute(
                "SELECT schedules_json, updated_by, updated_at "
                "FROM vm_power_schedule_config WHERE id = ?",
                [_CONFIG_ID],
            ).fetchone()
        if row is None:
            return schedules.default_config()
        return schedules.ScheduleConfig(
            schedules.parse_schedules(json.loads(row[0]), check_zone=False),
            "stored",
            str(row[1] or ""),
            _utc(row[2]),
        )

    def replace_vm_power_schedules(
        self, items: Iterable[schedules.Schedule], *, actor: str
    ) -> schedules.ScheduleConfig:
        """Store a whole mapping (an empty one included), as edited by ``actor`` now."""
        text = json.dumps(
            [item.as_json() for item in schedules.sort_schedules(items)],
            separators=(",", ":"),
        )
        with self.operational_connect() as db:  # type: ignore[attr-defined]
            db.execute("DELETE FROM vm_power_schedule_config WHERE id = ?", [_CONFIG_ID])
            db.execute(
                "INSERT INTO vm_power_schedule_config (id, schedules_json, updated_by, updated_at) "
                "VALUES (?, ?, ?, ?)",
                [_CONFIG_ID, text, actor, _utc_now()],
            )
        return self.vm_power_schedule_config()

    def reset_vm_power_schedules(self) -> schedules.ScheduleConfig:
        """Remove the stored mapping: the documented defaults apply again."""
        with self.operational_connect() as db:  # type: ignore[attr-defined]
            db.execute("DELETE FROM vm_power_schedule_config WHERE id = ?", [_CONFIG_ID])
        return schedules.default_config()

    # -- report reads ----------------------------------------------------------

    def vm_power_fleet_rows(self, start: date, end: date) -> list[dict[str, Any]]:
        """vm_power_fleet_daily between two dates, inclusive, oldest first."""
        columns = ["snapshot_date", "cadence_minutes"] + [column for column, _ in _FLEET_FIELDS]
        columns += ["schedule_sha256", "computed_at"]
        with self.operational_connect(read_only=True) as db:  # type: ignore[attr-defined]
            rows = db.execute(
                f"""
                SELECT {', '.join(columns)}
                FROM vm_power_fleet_daily
                WHERE snapshot_date BETWEEN ? AND ?
                ORDER BY snapshot_date
                """,
                [start, end],
            ).fetchall()
        result = []
        for row in rows:
            day = _as_date(row[0])
            if day is None:
                continue
            item: dict[str, Any] = {"date": day, "cadenceMinutes": int(row[1])}
            item.update({name: value for (_, name), value in zip(_FLEET_FIELDS, row[2:])})
            item["scheduleSha256"] = str(row[-2])
            item["computedAt"] = _utc(row[-1]).isoformat()  # type: ignore[union-attr]
            result.append(item)
        return result

    def vm_power_day_rows(
        self, start: date, end: date, resource_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Per-VM daily rows between two dates, inclusive, by day then VM."""
        columns = ["snapshot_date"] + [column for column, _ in _DAY_FIELDS]
        columns += ["schedule_sha256", "computed_at"]
        where = "snapshot_date BETWEEN ? AND ?"
        params: list[Any] = [start, end]
        if resource_id is not None:
            where += " AND resource_id = ?"
            params.append(resource_id)
        with self.operational_connect(read_only=True) as db:  # type: ignore[attr-defined]
            rows = db.execute(
                f"""
                SELECT {', '.join(columns)}
                FROM vm_power_on_hours_daily
                WHERE {where}
                ORDER BY snapshot_date, resource_id
                """,
                params,
            ).fetchall()
        result = []
        for row in rows:
            day = _as_date(row[0])
            if day is None:
                continue
            item: dict[str, Any] = {"date": day}
            item.update({name: value for (_, name), value in zip(_DAY_FIELDS, row[1:])})
            item["scheduleSha256"] = str(row[-2])
            item["computedAt"] = _utc(row[-1]).isoformat()  # type: ignore[union-attr]
            result.append(item)
        return result

    def vm_power_vm_month_totals(self, start: date, end: date) -> list[dict[str, Any]]:
        """Per VM between two dates: summed hours, day counts per flag, and
        the names, size and tag of its last day. Unordered."""
        flag_counts = ", ".join(
            f"count(*) FILTER (WHERE {column})" for column, _ in _FLAG_COLUMNS
        )
        with self.operational_connect(read_only=True) as db:  # type: ignore[attr-defined]
            totals = db.execute(
                f"""
                SELECT resource_id, count(*), sum(sample_count), sum(coverage_hours),
                       sum(on_hours), sum(running_hours), sum(stopped_allocated_hours),
                       sum(scheduled_hours), {flag_counts}
                FROM vm_power_on_hours_daily
                WHERE snapshot_date BETWEEN ? AND ?
                GROUP BY resource_id
                """,
                [start, end],
            ).fetchall()
            latest = db.execute(
                """
                SELECT day.resource_id, day.name, day.subscription_id, day.subscription_name,
                       day.resource_group, day.location, day.vm_size, day.auto_schedule,
                       day.schedule_known
                FROM vm_power_on_hours_daily AS day
                JOIN (
                    SELECT resource_id, max(snapshot_date) AS last_day
                    FROM vm_power_on_hours_daily
                    WHERE snapshot_date BETWEEN ? AND ?
                    GROUP BY resource_id
                ) AS newest
                  ON newest.resource_id = day.resource_id AND newest.last_day = day.snapshot_date
                """,
                [start, end],
            ).fetchall()
        names = {
            str(row[0]): {
                "name": row[1], "subscriptionId": row[2], "subscriptionName": row[3],
                "resourceGroup": row[4], "location": row[5], "vmSize": row[6],
                "autoSchedule": row[7], "scheduleKnown": bool(row[8]),
            }
            for row in latest
        }
        return [
            {
                "resourceId": str(row[0]),
                "days": int(row[1]),
                "sampleCount": int(row[2] or 0),
                "coverageHours": float(row[3] or 0),
                "onHours": float(row[4] or 0),
                "runningHours": float(row[5] or 0),
                "stoppedAllocatedHours": float(row[6] or 0),
                "scheduledHours": None if row[7] is None else float(row[7]),
                "flags": {name: int(value or 0) for (_, name), value in zip(_FLAG_COLUMNS, row[8:])},
            }
            | names.get(str(row[0]), {})
            for row in totals
        ]

    def vm_power_months(self) -> list[date]:
        """Months with a fleet rollup, newest first."""
        with self.operational_connect(read_only=True) as db:  # type: ignore[attr-defined]
            rows = db.execute("SELECT DISTINCT snapshot_date FROM vm_power_fleet_daily").fetchall()
        days = [_as_date(row[0]) for row in rows]
        return sorted({_month_start(day) for day in days if day is not None}, reverse=True)

    def vm_power_latest_sample_at(self) -> datetime | None:
        with self.operational_connect(read_only=True) as db:  # type: ignore[attr-defined]
            row = db.execute("SELECT max(sampled_at) FROM vm_power_state_samples").fetchone()
        return _utc(row[0]) if row else None

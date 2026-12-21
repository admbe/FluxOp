"""SQL guest signals from the Log Analytics workspace (docs/SQL-DCR-SIGNALS.md).

Read-only LAW queries over the workspace Flux already reads for memory,
scoped to the classifier's SQL hosts. Every query degrades to
``unavailable`` (missing table, 403, throttle) — a workspace gap must
never fail the SQL report; the section renders the limitation instead.

Signals per SQL host:

* **Guest SQL counters** (needs the ``sqlserver-perf`` DCR data source —
  absent by default): Buffer cache hit ratio, Page life expectancy, User
  Connections, Batch Requests/sec, database Transactions/sec. Present =
  workload-intensity evidence; absent = the section says which DCR
  addition to deploy.
* **Heartbeat**: agent reporting in the last 24h — separates
  "deallocated" from "agent dead" for SQL VMs.
* **OOM veto**: ``kern`` OOM-killer rows in 30d — any hit vetoes
  downsize recommendations on that host.
* **ERRORLOG classes** (needs the ``sql-errorlog`` custom-log DCR —
  absent by default): io_stall, deadlock, login_storm, backup_failure,
  corruption. Counts per host over 7d plus a verdict.

Rows land in ``sql_extended_signals`` with kind ``guest`` via
``sql_posture_store.store_extended_signals`` (source ``guest``).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from .telemetry_log_analytics import LogAnalyticsQueryProvider

SOURCE = "guest"
KIND = "guest"
METHOD_VERSION = "sql-guest-signals-v1"
LEASE = "sql-guest-signals"

ERRORLOG_TABLE = "SQL_ErrorLog_CL"

# KQL object/counter fragments the sqlserver-perf DCR must collect. The
# Perf object names carry the instance (``MSSQLSERVER`` or ``MSSQL$NAME``),
# so matching is by substring, never equality.
GUEST_COUNTER_NEEDS = (
    "Buffer cache hit ratio",
    "Page life expectancy",
    "User Connections",
    "Batch Requests/sec",
    "Transactions/sec",
)

ERRORLOG_CLASSES = ("io_stall", "deadlock", "login_storm", "backup_failure", "corruption")

ERRORLOG_PATTERNS: dict[str, tuple[str, ...]] = {
    "io_stall": ("I/O requests taking longer than", "IO requests taking longer"),
    "deadlock": ("deadlock victim", "was deadlocked"),
    "login_storm": ("Login failed", "login failed"),
    "backup_failure": ("Backup failed", "BACKUP failed", "backup did not complete"),
    "corruption": ("torn page", "checksum", "corruption", "DBCC CHECKDB found"),
}


def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _kql_time(moment: datetime) -> str:
    return _utc(moment).strftime("%Y-%m-%dT%H:%M:%SZ")


def guest_counters_query(start: datetime, end: datetime) -> str:
    """5-minute SQL-counter presence per host: what the DCR actually lands."""
    wants = ", ".join(f'"{item}"' for item in GUEST_COUNTER_NEEDS)
    return (
        "Perf"
        f"| where TimeGenerated >= datetime({_kql_time(start)})"
        f" and TimeGenerated < datetime({_kql_time(end)})"
        "| where ObjectName startswith \"MSSQL\" or ObjectName startswith \"SQLServer\""
        f"| where CounterName in ({wants})"
        "| summarize Samples = count(), "
        "Counters = make_set(CounterName), "
        "LastSeen = max(TimeGenerated) "
        "by Host = tolower(_ResourceId)"
        "| order by Host asc"
    )


def heartbeat_query(start: datetime, end: datetime) -> str:
    """Latest heartbeat per computer in the window, with both identifiers.

    ``Computer`` is the hostname (what text-log rows carry); ``ResourceId``
    is the ARM id (what Flux joins on). The collector maps one to the other.
    """
    return (
        "Heartbeat"
        f"| where TimeGenerated >= datetime({_kql_time(start)})"
        f" and TimeGenerated < datetime({_kql_time(end)})"
        "| summarize LastHeartbeat = max(TimeGenerated) "
        "by Computer, ResourceId = tolower(ResourceId)"
        "| order by Computer asc"
    )


def oom_query(start: datetime, end: datetime) -> str:
    """kern OOM-killer rows in the window, per computer."""
    return (
        "Syslog"
        f"| where TimeGenerated >= datetime({_kql_time(start)})"
        f" and TimeGenerated < datetime({_kql_time(end)})"
        '| where Facility == "kern"'
        '| where SyslogMessage contains "Out of memory"'
        " or SyslogMessage contains \"oom-killer\""
        ' or SyslogMessage contains "Killed process"'
        "| summarize OomHits = count(), LastOom = max(TimeGenerated) "
        "by Computer = tolower(Computer)"
        "| order by Computer asc"
    )


def errorlog_query(start: datetime, end: datetime) -> str:
    """Raw ERRORLOG rows for local classification (capped, newest first)."""
    return (
        f"{ERRORLOG_TABLE}"
        f"| where TimeGenerated >= datetime({_kql_time(start)})"
        f" and TimeGenerated < datetime({_kql_time(end)})"
        "| take 5000"
    )


def classify_errorlog_message(text: Any) -> str | None:
    """First matching ERRORLOG class for a message, or None (noise)."""
    lowered = str(text or "").lower()
    for class_name, patterns in ERRORLOG_PATTERNS.items():
        if any(pattern.lower() in lowered for pattern in patterns):
            return class_name
    return None


def summarize_errorlog(rows: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per-host class counts + verdict from raw ERRORLOG rows.

    ``RawMessage``/``Host`` column names follow the DCR transform in
    docs/SQL-DCR-SIGNALS.md; rows missing both are skipped, never fatal.
    """
    per_host: dict[str, dict[str, Any]] = {}
    for row in rows:
        host = str(row.get("Host") or row.get("Computer") or "").strip().lower()
        if not host:
            continue
        class_name = classify_errorlog_message(row.get("RawMessage") or row.get("SyslogMessage"))
        entry = per_host.setdefault(host, {"counts": {name: 0 for name in ERRORLOG_CLASSES}, "samples": 0})
        entry["samples"] += 1
        if class_name:
            entry["counts"][class_name] += 1
    for entry in per_host.values():
        counts = entry["counts"]
        if counts["corruption"] or counts["io_stall"] >= 3:
            entry["verdict"] = "sick"
        elif counts["deadlock"] >= 5 or counts["login_storm"] >= 20 or counts["backup_failure"]:
            entry["verdict"] = "review"
        elif entry["samples"]:
            entry["verdict"] = "quiet"
        else:
            entry["verdict"] = "unknown"
    return per_host


def _table_rows(payload: Mapping[str, Any]) -> tuple[list[str], list[list[Any]]]:
    tables = payload.get("tables") or []
    if not tables:
        return [], []
    columns = [str(column.get("name") or "") for column in tables[0].get("columns") or []]
    return columns, [list(row) for row in tables[0].get("rows") or []]


def build_host_signals(
    sql_host_ids: Iterable[str],
    *,
    counter_rows: list[dict[str, Any]],
    heartbeats: Mapping[str, str],
    oom_hosts: Mapping[str, dict[str, Any]],
    errorlog: Mapping[str, dict[str, Any]],
    now: datetime,
) -> list[dict[str, Any]]:
    """One signal record per SQL host id; missing evidence reads unavailable."""
    counters = {str(row.get("Host") or "").lower(): row for row in counter_rows}
    signals = []
    for host_id in sorted({str(item).lower() for item in sql_host_ids if item}):
        counter = counters.get(host_id, {})
        needed = set(GUEST_COUNTER_NEEDS)
        have = set(counter.get("Counters") or [])
        heartbeat = heartbeats.get(host_id)
        oom = oom_hosts.get(host_id)
        errors = errorlog.get(host_id, {})
        signals.append(
            {
                "resourceId": host_id,
                "guestCounters": {
                    "status": "covered" if have else "unavailable",
                    "counters": sorted(have),
                    "missing": sorted(needed - have) if have else sorted(needed),
                    "samples": int(counter.get("Samples") or 0),
                    "lastSeen": str(counter.get("LastSeen") or ""),
                },
                "heartbeat": {
                    "status": "reporting" if heartbeat else "silent",
                    "lastHeartbeat": heartbeat or "",
                },
                "oom": {
                    "hits": int((oom or {}).get("OomHits") or 0),
                    "lastOom": str((oom or {}).get("LastOom") or ""),
                    "vetoDownsize": bool(oom),
                },
                "errorlog": {
                    "status": str(errors.get("verdict") or "unavailable"),
                    "counts": dict(errors.get("counts") or {}),
                    "samples": int(errors.get("samples") or 0),
                },
                "methodVersion": METHOD_VERSION,
                "observedAt": _utc(now).isoformat(timespec="seconds"),
            }
        )
    return signals


def collect(
    database: Any,
    settings: Any,
    run_id: str,
    *,
    provider: Any,
    sql_host_ids: list[str],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Query the four LAW signals; any failing query degrades that signal.

    Returns {"signals": [...], "unavailable": [reasons]} for the store row.
    """
    from . import sql_posture_store as store

    moment = _utc(now or datetime.now(timezone.utc))
    day = moment - timedelta(hours=24)
    week = moment - timedelta(days=7)
    month = moment - timedelta(days=30)
    unavailable: list[str] = []
    counter_rows: list[dict[str, Any]] = []
    heartbeats: dict[str, str] = {}
    oom_hosts: dict[str, dict[str, Any]] = {}
    errorlog: dict[str, dict[str, Any]] = {}

    def run_kql(kql: str, signal: str) -> tuple[list[str], list[list[Any]]]:
        try:
            columns, rows = _table_rows(provider.query(kql))
            return columns, rows
        except Exception as error:  # noqa: BLE001 - per signal degradation
            unavailable.append(f"{signal}: {str(error)[:200]}")
            return [], []

    columns, rows = run_kql(guest_counters_query(week, moment), "guest counters")
    if columns:
        index = {name: columns.index(name) for name in columns}
        for row in rows:
            counters = row[index["Counters"]] if "Counters" in index else []
            counter_rows.append(
                {
                    "Host": str(row[index["Host"]] if "Host" in index else "").lower(),
                    "Samples": row[index["Samples"]] if "Samples" in index else 0,
                    "Counters": list(counters) if isinstance(counters, list) else [],
                    "LastSeen": str(row[index["LastSeen"]] if "LastSeen" in index else ""),
                }
            )
    columns, rows = run_kql(heartbeat_query(day, moment), "heartbeat")
    computer_to_id: dict[str, str] = {}
    if columns and "Computer" in columns and "ResourceId" in columns and "LastHeartbeat" in columns:
        for row in rows:
            resource_id = str(row[columns.index("ResourceId")]).lower()
            computer_to_id[str(row[columns.index("Computer")]).lower()] = resource_id
            heartbeats[resource_id] = str(row[columns.index("LastHeartbeat")])
    columns, rows = run_kql(oom_query(month, moment), "oom")
    if columns and "Computer" in columns:
        # Syslog carries the hostname: remap to the ARM id like ERRORLOG.
        for row in rows:
            host_key = str(row[columns.index("Computer")]).lower()
            oom_hosts[computer_to_id.get(host_key, host_key)] = {
                "OomHits": row[columns.index("OomHits")] if "OomHits" in columns else 1,
                "LastOom": str(row[columns.index("LastOom")] if "LastOom" in columns else ""),
            }
    columns, rows = run_kql(errorlog_query(week, moment), "errorlog")
    if columns:
        raw_hosts = summarize_errorlog([dict(zip(columns, row)) for row in rows])
        # ERRORLOG rows carry the hostname; remap to the ARM id via the
        # Heartbeat computer mapping so they join SQL hosts. Unmapped names
        # stay under their raw key and simply match nothing.
        errorlog = {
            computer_to_id.get(host, host): entry for host, entry in raw_hosts.items()
        }

    signals = build_host_signals(
        sql_host_ids,
        counter_rows=counter_rows,
        heartbeats=heartbeats,
        oom_hosts=oom_hosts,
        errorlog=errorlog,
        now=moment,
    )
    stored = store.store_extended_signals(
        database,
        run_id=run_id,
        collected_at=moment,
        rows=[
            {"kind": store.KIND_GUEST, "resourceId": item["resourceId"], "record": item}
            for item in signals
        ],
        status="partial" if unavailable else "succeeded",
        calls=4 - len(unavailable),
        message=(
            f"SQL guest signals for {len(signals)} hosts"
            + (f"; unavailable: {'; '.join(unavailable)}" if unavailable else ".")
        ),
        source=store.SOURCE_GUEST,
        detail={"unavailable": unavailable},
    )
    return {"signals": len(signals), "stored": stored, "unavailable": unavailable}


def run_sql_guest(
    database: Any,
    *,
    credential_factory: Any,
    sql_host_ids: list[str],
    settings: Any,
    provider_factory: Any | None = None,
) -> dict[str, Any]:
    from .operational_store import SingletonLeaseUnavailable
    from filelock import Timeout

    workspace_id = str(settings.log_analytics_workspace_id or "").strip()
    if not workspace_id:
        return {"signals": 0, "stored": 0, "unavailable": ["workspace unconfigured"]}
    database.init()
    try:
        with database.singleton_lease(LEASE):
            run_id = database.start_telemetry_run(SOURCE)
            try:
                credential = credential_factory()
                provider = (
                    provider_factory(credential, workspace_id)
                    if provider_factory
                    else LogAnalyticsQueryProvider(credential, workspace_id)
                )
                result = collect(
                    database, settings, run_id,
                    provider=provider, sql_host_ids=sql_host_ids,
                )
                database.finish_telemetry_run(
                    run_id,
                    "succeeded" if not result["unavailable"] else "partial",
                    len(sql_host_ids),
                    f"SQL guest signals for {result['signals']} hosts.",
                )
                return result
            except Exception as error:  # noqa: BLE001 - recorded on the run
                database.finish_telemetry_run(run_id, "failed", 0, str(error)[:500])
                return {"signals": 0, "stored": 0, "unavailable": [str(error)[:200]]}
    except (SingletonLeaseUnavailable, Timeout):
        return {"signals": 0, "stored": 0, "unavailable": ["lease held"]}


def sql_guest_sync() -> int:
    """Entry point: ``python -m api.jobs sql-guest``. LAW failure contained —
    the SQL report renders the limitation, never a 500."""
    from .config import settings as _settings
    from .jobs import _credential, _with_publication, database as _database
    from .sql_posture_job import sql_vm_ids

    _database.init()
    try:
        result = run_sql_guest(
            _database,
            credential_factory=lambda: _credential(_database.integration()),
            sql_host_ids=sql_vm_ids(_database),
            settings=_settings,
        )
    except Exception as error:  # noqa: BLE001 - contained, report degrades
        print(f"SQL guest signals failed: {error}")
        return 1
    print(
        f"SQL guest signals for {result['signals']} hosts"
        + (f" ({'; '.join(result['unavailable'])})" if result["unavailable"] else ".")
    )
    return 0 if not result["unavailable"] else 2

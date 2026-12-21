"""DuckDB storage for Azure Virtual Desktop monitoring (docs/AVD-MONITORING.md).

Why DuckDB: AVD history is analytical (13 months of connections, host-hours
and events, far past Log Analytics' 30-day retention), the report joins it to
inventory, cost and VM telemetry in one read-only connection, and published
snapshots carry it to every web instance, the semantic layer and Ask Flux.

Rules: every write runs under ``database.writer_lease()``
around one ``database.connect()`` transaction; no primary key or ART index on
the fact tables (they grow past a million rows) -- idempotency is a windowed
delete + insert; the checkpoint advances in the same transaction as the data
it covers, so a failed window is re-collected, never skipped.

Tables:

* ``avd_source_runs``: one row per source per run -- ``inventory`` (Resource
  Graph + diagnostic settings) or a Log Analytics stream per workspace --
  with status (succeeded / partial / failed / forbidden / not_collected).
* ``avd_inventory``: the AVD estate per run, one generic row per resource
  (host pool, session host, application group, workspace, scaling plan,
  diagnostic settings, Log Analytics workspace). The newest good run is
  current; older runs are pruned after ``INVENTORY_RETENTION_DAYS``.
* ``avd_connections``: one row per connection, keyed by its Started event.
* ``avd_errors``: one row per WVDErrors event.
* ``avd_host_health_hourly``: one row per session host per hour (agent heartbeat).
* ``avd_autoscale_evaluations``: one row per scaling plan evaluation.
* ``avd_host_perf_hourly``: one row per session host per hour from the AVD
  Insights performance counters (empty until that DCR is deployed).

Checkpoints live in the shared ``telemetry_collection_checkpoints`` table
(source ``avd``, the Log Analytics workspace ARM id, the stream name).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping, Sequence

import duckdb

from . import avd

INVENTORY_RETENTION_DAYS = 35
SOURCE_INVENTORY = "inventory"
SOURCE_PROFILE_SHARES = "profile_shares"
_CHUNK = 500

# (column, SQL type, record key). The record key is the field name the
# parsers in api/avd.py produce.
_V, _T, _D, _I, _B = "VARCHAR", "TIMESTAMPTZ", "DOUBLE", "INTEGER", "BOOLEAN"

FACT_TABLES: dict[str, dict[str, Any]] = {
    avd.STREAM_CONNECTIONS: {
        "table": "avd_connections",
        "time": "started_at",
        "columns": (
            ("workspace_id", _V, "workspaceId"),
            ("correlation_id", _V, "correlationId"),
            ("host_pool_id", _V, "hostPoolId"),
            ("source_resource_id", _V, "sourceResourceId"),
            ("user_name", _V, "userName"),
            ("session_host_name", _V, "sessionHostName"),
            ("session_host_vm_id", _V, "sessionHostVmId"),
            ("host_pool_type", _V, "hostPoolType"),
            ("started_at", _T, "startedAt"),
            ("connected_at", _T, "connectedAt"),
            ("completed_at", _T, "completedAt"),
            ("last_seen_at", _T, "lastSeenAt"),
            ("outcome", _V, "outcome"),
            ("time_to_connect_ms", _D, "timeToConnectMs"),
            ("time_to_first_frame_ms", _D, "timeToFirstFrameMs"),
            ("session_seconds", _D, "sessionSeconds"),
            ("logon_ms", _D, "logonMs"),
            ("group_policy_ms", _D, "groupPolicyMs"),
            ("new_session", _B, "newSession"),
            ("shell_ready_ms", _D, "shellReadyMs"),
            ("profile_load_ms", _D, "profileLoadMs"),
            ("credential_prompt_ms", _D, "credentialPromptMs"),
            ("client_os", _V, "clientOs"),
            ("client_type", _V, "clientType"),
            ("client_version", _V, "clientVersion"),
            ("transport_type", _V, "transportType"),
            ("udp_type", _V, "udpType"),
            ("shortpath", _B, "shortpath"),
            ("gateway_region", _V, "gatewayRegion"),
            ("connection_type", _V, "connectionType"),
            ("resource_alias", _V, "resourceAlias"),
            ("error_count", _I, "errorCount"),
            ("first_error_symbolic", _V, "firstErrorSymbolic"),
            ("first_error_service", _B, "firstErrorService"),
            ("disconnect_symbolic", _V, "disconnectSymbolic"),
            ("rtt_p50_ms", _D, "rttP50Ms"),
            ("rtt_p95_ms", _D, "rttP95Ms"),
            ("bandwidth_p50_kbps", _D, "bandwidthP50Kbps"),
            ("network_samples", _I, "networkSamples"),
        ),
    },
    avd.STREAM_ERRORS: {
        "table": "avd_errors",
        "time": "occurred_at",
        "columns": (
            ("workspace_id", _V, "workspaceId"),
            ("occurred_at", _T, "occurredAt"),
            ("correlation_id", _V, "correlationId"),
            ("source_resource_id", _V, "sourceResourceId"),
            ("host_pool_id", _V, "hostPoolId"),
            ("user_name", _V, "userName"),
            ("activity_type", _V, "activityType"),
            ("source", _V, "source"),
            ("code", _V, "code"),
            ("code_symbolic", _V, "codeSymbolic"),
            ("message", _V, "message"),
            ("service_error", _B, "serviceError"),
            ("operation", _V, "operation"),
        ),
    },
    avd.STREAM_HOST_HEALTH: {
        "table": "avd_host_health_hourly",
        "time": "hour",
        "columns": (
            ("workspace_id", _V, "workspaceId"),
            ("hour", _T, "hour"),
            ("host_pool_id", _V, "hostPoolId"),
            ("session_host_name", _V, "sessionHostName"),
            ("vm_resource_id", _V, "vmResourceId"),
            ("samples", _I, "samples"),
            ("available_samples", _I, "availableSamples"),
            ("unavailable_samples", _I, "unavailableSamples"),
            ("shutdown_samples", _I, "shutdownSamples"),
            ("upgrading_samples", _I, "upgradingSamples"),
            ("last_status", _V, "lastStatus"),
            ("agent_version", _V, "agentVersion"),
            ("sxs_stack_version", _V, "sxsStackVersion"),
            ("os_version", _V, "osVersion"),
            ("allow_new_sessions", _B, "allowNewSessions"),
            ("upgrade_state", _V, "upgradeState"),
            ("upgrade_error", _V, "upgradeError"),
            ("last_heartbeat", _T, "lastHeartbeat"),
            ("max_active_sessions", _I, "maxActiveSessions"),
            ("max_inactive_sessions", _I, "maxInactiveSessions"),
            ("failed_check_samples", _I, "failedCheckSamples"),
            ("failed_checks_json", "JSON", "failedChecks"),
        ),
    },
    avd.STREAM_AUTOSCALE: {
        "table": "avd_autoscale_evaluations",
        "time": "evaluated_at",
        "columns": (
            ("workspace_id", _V, "workspaceId"),
            ("evaluated_at", _T, "evaluatedAt"),
            ("correlation_id", _V, "correlationId"),
            ("scaling_plan_id", _V, "scalingPlanId"),
            ("host_pool_id", _V, "hostPoolId"),
            ("result_type", _V, "resultType"),
            ("reason", _V, "reason"),
            ("schedule_name", _V, "scheduleName"),
            ("phase", _V, "phase"),
            ("max_session_limit", _I, "maxSessionLimit"),
            ("capacity_threshold_percent", _D, "capacityThresholdPercent"),
            ("min_active_hosts_percent", _D, "minActiveHostsPercent"),
            ("total_hosts", _I, "totalHosts"),
            ("unhealthy_hosts", _I, "unhealthyHosts"),
            ("excluded_hosts", _I, "excludedHosts"),
            ("active_hosts", _I, "activeHosts"),
            ("sessions", _I, "sessions"),
            ("occupancy_percent", _D, "occupancyPercent"),
            ("active_hosts_percent", _D, "activeHostsPercent"),
        ),
    },
    avd.STREAM_HOST_PERF: {
        "table": "avd_host_perf_hourly",
        "time": "hour",
        "columns": (
            ("workspace_id", _V, "workspaceId"),
            ("hour", _T, "hour"),
            ("vm_resource_id", _V, "vmResourceId"),
            ("computer", _V, "computer"),
            ("cpu_avg", _D, "cpuAvg"),
            ("cpu_max", _D, "cpuMax"),
            ("available_mb_avg", _D, "availableMbAvg"),
            ("available_mb_min", _D, "availableMbMin"),
            ("disk_queue_avg", _D, "diskQueueAvg"),
            ("input_delay_p95_ms", _D, "inputDelayP95Ms"),
            ("input_delay_max_ms", _D, "inputDelayMaxMs"),
            ("tcp_rtt_avg_ms", _D, "tcpRttAvgMs"),
            ("udp_rtt_avg_ms", _D, "udpRttAvgMs"),
            ("samples", _I, "samples"),
        ),
    },
}


def _fact_ddl(spec: Mapping[str, Any]) -> str:
    columns = ",\n    ".join(f"{name} {kind}" for name, kind, _ in spec["columns"])
    return (
        f"CREATE TABLE IF NOT EXISTS {spec['table']} (\n    {columns},\n"
        "    run_id VARCHAR NOT NULL,\n    collected_at TIMESTAMPTZ NOT NULL\n);"
    )


SCHEMA_SQL = "\n".join(
    [
        """
CREATE TABLE IF NOT EXISTS avd_source_runs (
    run_id VARCHAR NOT NULL,
    collected_at TIMESTAMPTZ NOT NULL,
    source VARCHAR NOT NULL,
    scope_id VARCHAR NOT NULL,
    status VARCHAR NOT NULL,
    item_count INTEGER NOT NULL,
    window_start TIMESTAMPTZ,
    window_end TIMESTAMPTZ,
    message VARCHAR NOT NULL,
    detail_json JSON NOT NULL,
    method_version VARCHAR NOT NULL
);
CREATE TABLE IF NOT EXISTS avd_inventory (
    run_id VARCHAR NOT NULL,
    collected_at TIMESTAMPTZ NOT NULL,
    kind VARCHAR NOT NULL,
    resource_id VARCHAR NOT NULL,
    host_pool_id VARCHAR NOT NULL,
    subscription_id VARCHAR NOT NULL,
    record_json JSON NOT NULL
);
CREATE TABLE IF NOT EXISTS avd_profile_shares (
    run_id VARCHAR NOT NULL,
    collected_at TIMESTAMPTZ NOT NULL,
    account_id VARCHAR NOT NULL,
    account_name VARCHAR NOT NULL,
    subscription_id VARCHAR NOT NULL,
    resource_group VARCHAR NOT NULL,
    location VARCHAR NOT NULL,
    sku VARCHAR NOT NULL,
    kind VARCHAR NOT NULL,
    share_name VARCHAR NOT NULL,
    provisioned_gib DOUBLE,
    used_gib DOUBLE,
    access_tier VARCHAR NOT NULL,
    tags_json JSON NOT NULL
);
""".strip(),
        *(_fact_ddl(spec) for spec in FACT_TABLES.values()),
    ]
)


def ensure_schema(db: Any) -> None:
    """Create the AVD tables; safe to run on every init."""
    from .avd_assessment import ensure_schema as ensure_assessment_schema

    db.execute(SCHEMA_SQL)
    ensure_assessment_schema(db)


def _chunks(values: Sequence[Any], size: int = _CHUNK) -> Iterable[Sequence[Any]]:
    for offset in range(0, len(values), size):
        yield values[offset : offset + size]


def _cell(kind: str, value: Any) -> Any:
    if kind == "JSON":
        return json.dumps(value if value is not None else [], default=str)
    return value


def _run_row(
    run_id: str,
    collected_at: datetime,
    source: str,
    scope_id: str,
    status: str,
    item_count: int,
    message: str,
    detail: Mapping[str, Any] | None,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
) -> list[Any]:
    return [
        run_id,
        collected_at,
        source,
        scope_id,
        status,
        int(item_count),
        window_start,
        window_end,
        message[:1000],
        json.dumps(dict(detail or {}), default=str),
        avd.METHOD_VERSION,
    ]


_RUN_INSERT = "INSERT INTO avd_source_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"


def record_source(
    database: Any,
    *,
    run_id: str,
    collected_at: datetime,
    source: str,
    scope_id: str = "",
    status: str,
    item_count: int = 0,
    message: str,
    detail: Mapping[str, Any] | None = None,
) -> None:
    """A source row with no data change (a failed, forbidden or skipped source)."""
    with database.writer_lease(), database.connect() as db:
        ensure_schema(db)
        db.execute(
            _RUN_INSERT,
            _run_row(run_id, collected_at, source, scope_id, status, item_count, message, detail),
        )


def store_inventory(
    database: Any,
    *,
    run_id: str,
    collected_at: datetime,
    records: Mapping[str, Iterable[Mapping[str, Any]]],
    status: str,
    message: str,
    detail: Mapping[str, Any] | None = None,
) -> int:
    """One run's AVD estate by kind, plus its source row, atomically. Older runs
    past the retention go; this run always stays."""
    rows: list[list[Any]] = []
    for kind, items in records.items():
        for item in items:
            resource_id = avd.lower_id(item.get("resourceId"))
            if not resource_id:
                continue
            rows.append(
                [
                    run_id,
                    collected_at,
                    kind,
                    resource_id,
                    avd.lower_id(item.get("hostPoolId")) or (resource_id if kind == avd.KIND_HOST_POOL else ""),
                    avd.lower_id(item.get("subscriptionId")),
                    json.dumps(dict(item), default=str),
                ]
            )
    cutoff = collected_at - timedelta(days=INVENTORY_RETENTION_DAYS)
    with database.writer_lease(), database.connect() as db:
        ensure_schema(db)
        db.execute("BEGIN TRANSACTION")
        try:
            for chunk in _chunks(rows):
                db.executemany("INSERT INTO avd_inventory VALUES (?, ?, ?, ?, ?, ?, ?)", chunk)
            db.execute(
                _RUN_INSERT,
                _run_row(run_id, collected_at, SOURCE_INVENTORY, "", status, len(rows), message, detail),
            )
            db.execute("DELETE FROM avd_inventory WHERE collected_at < ? AND run_id <> ?", [cutoff, run_id])
            db.execute(
                "DELETE FROM avd_source_runs WHERE source = ? AND collected_at < ?",
                [SOURCE_INVENTORY, cutoff],
            )
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
    return len(rows)


_PROFILE_COLUMNS = (
    ("account_id", "accountId"), ("account_name", "accountName"), ("subscription_id", "subscriptionId"),
    ("resource_group", "resourceGroup"), ("location", "location"), ("sku", "sku"), ("kind", "kind"),
    ("share_name", "shareName"), ("provisioned_gib", "provisionedGib"), ("used_gib", "usedGib"),
    ("access_tier", "accessTier"),
)


def store_profile_shares(
    database: Any,
    *,
    run_id: str,
    collected_at: datetime,
    records: Iterable[Mapping[str, Any]],
    status: str,
    message: str,
    detail: Mapping[str, Any] | None = None,
) -> int:
    """One run's file shares (quota and usage per share) plus its source row,
    atomically; runs past the inventory retention go."""
    rows = [
        [run_id, collected_at]
        + [str(item.get(key) or "") if column not in ("provisioned_gib", "used_gib") else item.get(key) for column, key in _PROFILE_COLUMNS]
        + [json.dumps(dict(item.get("tags") or {}), default=str)]
        for item in records
        if item.get("accountId")
    ]
    cutoff = collected_at - timedelta(days=INVENTORY_RETENTION_DAYS)
    with database.writer_lease(), database.connect() as db:
        ensure_schema(db)
        db.execute("BEGIN TRANSACTION")
        try:
            for chunk in _chunks(rows):
                db.executemany("INSERT INTO avd_profile_shares VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", chunk)
            db.execute(
                _RUN_INSERT,
                _run_row(run_id, collected_at, SOURCE_PROFILE_SHARES, "", status, len(rows), message, detail),
            )
            db.execute("DELETE FROM avd_profile_shares WHERE collected_at < ? AND run_id <> ?", [cutoff, run_id])
            db.execute(
                "DELETE FROM avd_source_runs WHERE source = ? AND collected_at < ?",
                [SOURCE_PROFILE_SHARES, cutoff],
            )
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
    return len(rows)


def load_profile_shares(database: Any) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Every share from the newest good profile-shares run, with that run."""
    with database.connect(read_only=True) as db:
        try:
            run = db.execute(
                """
                SELECT run_id, collected_at, status, item_count, message
                FROM avd_source_runs
                WHERE source = ? AND status IN ('succeeded', 'partial')
                ORDER BY collected_at DESC LIMIT 1
                """,
                [SOURCE_PROFILE_SHARES],
            ).fetchone()
            if not run:
                return [], None
            rows = db.execute(
                f"SELECT {', '.join(column for column, _ in _PROFILE_COLUMNS)}, tags_json FROM avd_profile_shares WHERE run_id = ?",
                [run[0]],
            ).fetchall()
        except duckdb.CatalogException:
            return [], None
    keys = [key for _, key in _PROFILE_COLUMNS]
    shares = []
    for row in rows:
        record = dict(zip(keys, row[: len(keys)]))
        record["tags"] = json.loads(row[len(keys)] or "{}")
        shares.append(record)
    return shares, {
        "runId": run[0],
        "collectedAt": avd.iso(run[1]),
        "status": run[2],
        "itemCount": int(run[3] or 0),
        "message": run[4] or "",
    }


def replace_stream_window(
    database: Any,
    *,
    stream: str,
    workspace_id: str,
    window_start: datetime,
    window_end: datetime,
    records: Sequence[Mapping[str, Any]],
    run_id: str,
    collected_at: datetime,
) -> int:
    """Replace one workspace's rows in [window_start, window_end), advance the
    stream checkpoint to ``window_end`` and record the window, atomically."""
    spec = FACT_TABLES[stream]
    columns = spec["columns"]
    names = [name for name, _, _ in columns] + ["run_id", "collected_at"]
    placeholders = ", ".join("?" for _ in names)
    insert = f"INSERT INTO {spec['table']} ({', '.join(names)}) VALUES ({placeholders})"
    rows = [
        [_cell(kind, record.get(key)) for _, kind, key in columns] + [run_id, collected_at]
        for record in records
    ]
    with database.writer_lease(), database.connect() as db:
        ensure_schema(db)
        # Insert-heavy path on a growing table: insertion order carries no
        # meaning and preserving it blocks spilling (see store_telemetry_samples).
        db.execute("SET preserve_insertion_order = false")
        db.execute("BEGIN TRANSACTION")
        try:
            db.execute(
                f"DELETE FROM {spec['table']} WHERE workspace_id = ? AND {spec['time']} >= ? AND {spec['time']} < ?",
                [workspace_id, window_start, window_end],
            )
            for chunk in _chunks(rows):
                db.executemany(insert, chunk)
            db.execute(
                """
                INSERT INTO telemetry_collection_checkpoints VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (source, source_resource_id, stream) DO UPDATE SET
                    collected_through = excluded.collected_through,
                    updated_at = excluded.updated_at,
                    status = excluded.status,
                    message = excluded.message
                """,
                [
                    avd.SOURCE,
                    workspace_id,
                    stream,
                    window_end,
                    collected_at,
                    "succeeded",
                    f"{len(rows):,} {stream} rows for {window_start.isoformat()} to {window_end.isoformat()}."[:500],
                ],
            )
            db.execute(
                _RUN_INSERT,
                _run_row(
                    run_id, collected_at, stream, workspace_id, "succeeded", len(rows),
                    f"{len(rows):,} rows.", None, window_start, window_end,
                ),
            )
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
    return len(rows)


def read_checkpoint(database: Any, workspace_id: str, stream: str) -> datetime | None:
    with database.connect(read_only=True) as db:
        try:
            row = db.execute(
                """
                SELECT collected_through FROM telemetry_collection_checkpoints
                WHERE source = ? AND source_resource_id = ? AND stream = ?
                """,
                [avd.SOURCE, workspace_id, stream],
            ).fetchone()
        except duckdb.CatalogException:
            return None
    return avd.utc(row[0]) if row and row[0] else None


def prune(database: Any, *, retention_days: int, now: datetime) -> dict[str, int]:
    """Drop fact rows and source-run rows past the retention (default 13 months)."""
    cutoff = now - timedelta(days=max(INVENTORY_RETENTION_DAYS, int(retention_days)))
    deleted: dict[str, int] = {}
    with database.writer_lease(), database.connect() as db:
        ensure_schema(db)
        for spec in FACT_TABLES.values():
            deleted[spec["table"]] = int(
                db.execute(f"DELETE FROM {spec['table']} WHERE {spec['time']} < ?", [cutoff]).fetchone()[0]
            )
        deleted["avd_source_runs"] = int(
            db.execute("DELETE FROM avd_source_runs WHERE collected_at < ?", [cutoff]).fetchone()[0]
        )
    return deleted


# ---------------------------------------------------------------- reads


def latest_inventory_run(database: Any) -> dict[str, Any] | None:
    """The newest succeeded/partial inventory run, or None before the first."""
    with database.connect(read_only=True) as db:
        try:
            row = db.execute(
                """
                SELECT run_id, collected_at, status, item_count, message, detail_json
                FROM avd_source_runs
                WHERE source = ? AND status IN ('succeeded', 'partial')
                ORDER BY collected_at DESC
                LIMIT 1
                """,
                [SOURCE_INVENTORY],
            ).fetchone()
        except duckdb.CatalogException:
            return None
    if not row:
        return None
    return {
        "runId": row[0],
        "collectedAt": avd.iso(row[1]),
        "status": row[2],
        "itemCount": int(row[3] or 0),
        "message": row[4] or "",
        "detail": json.loads(row[5] or "{}"),
    }


def load_inventory(database: Any, kinds: Iterable[str] | None = None) -> dict[str, list[dict[str, Any]]]:
    """The current estate by kind from the newest good inventory run."""
    run = latest_inventory_run(database)
    wanted = list(kinds or avd.INVENTORY_KINDS)
    result: dict[str, list[dict[str, Any]]] = {kind: [] for kind in wanted}
    if run is None:
        return result
    placeholders = ", ".join("?" for _ in wanted)
    with database.connect(read_only=True) as db:
        rows = db.execute(
            f"""
            SELECT kind, record_json FROM avd_inventory
            WHERE run_id = ? AND kind IN ({placeholders})
            ORDER BY kind, resource_id
            """,
            [run["runId"], *wanted],
        ).fetchall()
    for kind, record in rows:
        result.setdefault(kind, []).append(json.loads(record))
    return result


def stream_status(database: Any) -> list[dict[str, Any]]:
    """Per workspace and stream: checkpoint, last attempt and its status."""
    with database.connect(read_only=True) as db:
        try:
            checkpoints = db.execute(
                """
                SELECT source_resource_id, stream, collected_through, updated_at, status, message
                FROM telemetry_collection_checkpoints WHERE source = ?
                """,
                [avd.SOURCE],
            ).fetchall()
            attempts = db.execute(
                """
                SELECT scope_id, source,
                       arg_max(status, collected_at), arg_max(message, collected_at), max(collected_at)
                FROM avd_source_runs
                WHERE source <> ?
                GROUP BY scope_id, source
                """,
                [SOURCE_INVENTORY],
            ).fetchall()
        except duckdb.CatalogException:
            return []
    status: dict[tuple[str, str], dict[str, Any]] = {}
    for workspace, stream, through, updated, state, message in checkpoints:
        status[(workspace, stream)] = {
            "workspaceId": workspace,
            "stream": stream,
            "collectedThrough": avd.iso(through),
            "checkpointUpdatedAt": avd.iso(updated),
            "lastStatus": state,
            "lastMessage": message,
            "lastAttemptAt": avd.iso(updated),
        }
    for workspace, stream, state, message, at in attempts:
        entry = status.setdefault(
            (workspace, stream),
            {"workspaceId": workspace, "stream": stream, "collectedThrough": None, "checkpointUpdatedAt": None},
        )
        entry.update({"lastStatus": state, "lastMessage": message, "lastAttemptAt": avd.iso(at)})
    return sorted(status.values(), key=lambda item: (item["workspaceId"], item["stream"]))


def table_counts(database: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    with database.connect(read_only=True) as db:
        for spec in FACT_TABLES.values():
            try:
                counts[spec["table"]] = int(db.execute(f"SELECT count(*) FROM {spec['table']}").fetchone()[0])
            except duckdb.CatalogException:
                counts[spec["table"]] = 0
    return counts

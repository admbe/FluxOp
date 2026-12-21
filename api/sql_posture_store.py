"""DuckDB storage for the SQL posture section (docs/SQL-WORKLOADS.md).

Why DuckDB rather than PostgreSQL: the SQL report reads everything else
(inventory, costs, Advisor) from the analytical store in one read-only
connection, published snapshots carry these tables to every web instance
without a second data path, and Ask Flux / the workbook read the same
payload. Rows are small (a handful of servers, hundreds of events).

Rules: every mutable write goes through
``database.writer_lease()`` around one ``database.connect()`` transaction,
no ALTER on existing tables, no primary key or ART index (idempotency is an
explicit windowed delete + insert). Tables:

* ``sql_posture_source_runs`` one row per collection source per run
  (``servers`` and ``activity``): status, counts, calls, message, detail.
  The newest succeeded or partial run of a source is what the report shows,
  so a failed collection leaves the last good data in place.
* ``sql_server_posture`` one row per Azure SQL server per run with the
  normalised posture record as JSON and its ``collected_at``.
* ``sql_activity_events`` activity-log events on SQL resources, replaced per
  subscription and window, pruned past the retention (at least 35 days).
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping

import duckdb

from . import sql_posture as posture

_logger = logging.getLogger("flux.sql_posture")

SOURCE_SERVERS = "servers"
SOURCE_ACTIVITY = "activity"
SOURCE_EXTENDED = "extended"
SOURCE_GUEST = "guest"
RUN_RETENTION_DAYS = 35
_CHUNK = 500

# Extended-signal kinds in sql_extended_signals.
KIND_LICENSE = "license"
KIND_DATABASE = "database"
KIND_VM_DISK = "vm_disk"
KIND_GUEST = "guest"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sql_posture_source_runs (
    run_id VARCHAR NOT NULL,
    collected_at TIMESTAMPTZ NOT NULL,
    source VARCHAR NOT NULL,
    status VARCHAR NOT NULL,
    item_count INTEGER NOT NULL,
    calls INTEGER NOT NULL,
    message VARCHAR NOT NULL,
    detail_json JSON NOT NULL,
    method_version VARCHAR NOT NULL
);
CREATE TABLE IF NOT EXISTS sql_server_posture (
    run_id VARCHAR NOT NULL,
    collected_at TIMESTAMPTZ NOT NULL,
    server_id VARCHAR NOT NULL,
    subscription_id VARCHAR NOT NULL,
    posture_json JSON NOT NULL
);
CREATE TABLE IF NOT EXISTS sql_activity_events (
    subscription_id VARCHAR NOT NULL,
    resource_id VARCHAR NOT NULL,
    event_id VARCHAR NOT NULL,
    event_timestamp TIMESTAMPTZ NOT NULL,
    operation_name VARCHAR NOT NULL,
    status VARCHAR NOT NULL,
    caller VARCHAR NOT NULL,
    correlation_id VARCHAR NOT NULL,
    category VARCHAR NOT NULL,
    level VARCHAR NOT NULL,
    collected_at TIMESTAMPTZ NOT NULL,
    raw_json JSON NOT NULL
);
-- Extended SQL signals (license rows, per-database detail overflow, VM disk
-- findings, LAW guest signals): one generic table keyed by kind so each new
-- signal needs no migration. History prunes past the retention; the report
-- reads the newest run per kind.
CREATE TABLE IF NOT EXISTS sql_extended_signals (
    run_id VARCHAR NOT NULL,
    collected_at TIMESTAMPTZ NOT NULL,
    kind VARCHAR NOT NULL,
    resource_id VARCHAR NOT NULL,
    record_json JSON NOT NULL
);
"""


def ensure_schema(db: Any) -> None:
    """Create the posture tables; safe to run on every init."""
    db.execute(SCHEMA_SQL)


def _chunks(values: list[Any], size: int = _CHUNK) -> Iterable[list[Any]]:
    for offset in range(0, len(values), size):
        yield values[offset : offset + size]


def record_source(
    database: Any,
    *,
    run_id: str,
    collected_at: datetime,
    source: str,
    status: str,
    item_count: int,
    calls: int,
    message: str,
    detail: Mapping[str, Any] | None = None,
) -> None:
    with database.writer_lease(), database.connect() as db:
        ensure_schema(db)
        db.execute(
            "INSERT INTO sql_posture_source_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                run_id, collected_at, source, status, int(item_count), int(calls),
                message[:1000], json.dumps(dict(detail or {}), default=str), posture.METHOD_VERSION,
            ],
        )
        cutoff = collected_at - timedelta(days=RUN_RETENTION_DAYS)
        db.execute("DELETE FROM sql_posture_source_runs WHERE collected_at < ?", [cutoff])


def store_servers(
    database: Any,
    *,
    run_id: str,
    collected_at: datetime,
    records: Iterable[Mapping[str, Any]],
    status: str,
    calls: int,
    message: str,
    detail: Mapping[str, Any] | None = None,
) -> int:
    """Store one run's server records and its source row in one transaction;
    older runs' rows past the retention go, the newest run always stays."""
    rows = [
        [run_id, collected_at, str(item.get("resourceId") or "").lower(), str(item.get("subscriptionId") or "").lower(), json.dumps(item, default=str)]
        for item in records
    ]
    with database.writer_lease(), database.connect() as db:
        ensure_schema(db)
        db.execute("BEGIN TRANSACTION")
        try:
            for chunk in _chunks(rows):
                db.executemany("INSERT INTO sql_server_posture VALUES (?, ?, ?, ?, ?)", chunk)
            db.execute(
                "INSERT INTO sql_posture_source_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    run_id, collected_at, SOURCE_SERVERS, status, len(rows), int(calls),
                    message[:1000], json.dumps(dict(detail or {}), default=str), posture.METHOD_VERSION,
                ],
            )
            cutoff = collected_at - timedelta(days=RUN_RETENTION_DAYS)
            db.execute("DELETE FROM sql_server_posture WHERE collected_at < ? AND run_id <> ?", [cutoff, run_id])
            db.execute("DELETE FROM sql_posture_source_runs WHERE collected_at < ?", [cutoff])
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
    return len(rows)


def store_activity(
    database: Any,
    *,
    run_id: str,
    collected_at: datetime,
    window_start: datetime,
    window_end: datetime,
    events_by_subscription: Mapping[str, Iterable[Mapping[str, Any]]],
    retention_days: int,
    status: str,
    calls: int,
    message: str,
    detail: Mapping[str, Any] | None = None,
) -> int:
    """Replace each collected subscription's events in the window, prune past
    the retention and record the source row, atomically. Subscriptions absent
    from ``events_by_subscription`` (their calls failed) keep their rows."""
    rows: list[list[Any]] = []
    subscriptions = sorted(events_by_subscription)
    for subscription_id in subscriptions:
        for item in events_by_subscription[subscription_id]:
            timestamp = posture.utc(item.get("timestamp"))
            if timestamp is None:
                continue
            rows.append(
                [
                    subscription_id.lower(),
                    str(item.get("resourceId") or "").lower(),
                    str(item.get("eventId") or ""),
                    timestamp,
                    str(item.get("operation") or ""),
                    str(item.get("status") or ""),
                    str(item.get("caller") or ""),
                    str(item.get("correlationId") or ""),
                    str(item.get("category") or ""),
                    str(item.get("level") or ""),
                    collected_at,
                    json.dumps({**item, "timestamp": timestamp.isoformat()}, default=str),
                ]
            )
    cutoff = collected_at - timedelta(days=max(RUN_RETENTION_DAYS, int(retention_days)))
    with database.writer_lease(), database.connect() as db:
        ensure_schema(db)
        db.execute("BEGIN TRANSACTION")
        try:
            for subscription_id in subscriptions:
                db.execute(
                    "DELETE FROM sql_activity_events WHERE subscription_id = ? "
                    "AND event_timestamp >= ? AND event_timestamp <= ?",
                    [subscription_id.lower(), window_start, window_end],
                )
            for chunk in _chunks(rows):
                db.executemany(
                    "INSERT INTO sql_activity_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", chunk
                )
            db.execute("DELETE FROM sql_activity_events WHERE event_timestamp < ?", [cutoff])
            db.execute(
                "INSERT INTO sql_posture_source_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    run_id, collected_at, SOURCE_ACTIVITY, status, len(rows), int(calls),
                    message[:1000], json.dumps(dict(detail or {}), default=str), posture.METHOD_VERSION,
                ],
            )
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
    return len(rows)


def _source_row(row: Any) -> dict[str, Any]:
    return {
        "runId": row[0],
        "collectedAt": posture.iso(row[1]),
        "source": row[2],
        "status": row[3],
        "itemCount": int(row[4] or 0),
        "calls": int(row[5] or 0),
        "message": row[6] or "",
        "detail": json.loads(row[7] or "{}"),
        "methodVersion": row[8],
    }


def latest_source(database: Any, source: str, *, good_only: bool = True) -> dict[str, Any] | None:
    """The newest run row of a source (succeeded or partial when ``good_only``)."""
    statuses = ("succeeded", "partial") if good_only else ("succeeded", "partial", "failed")
    placeholders = ", ".join("?" for _ in statuses)
    with database.connect(read_only=True) as db:
        try:
            row = db.execute(
                f"""
                SELECT run_id, collected_at, source, status, item_count, calls, message,
                       detail_json, method_version
                FROM sql_posture_source_runs
                WHERE source = ? AND status IN ({placeholders})
                ORDER BY collected_at DESC
                LIMIT 1
                """,
                [source, *statuses],
            ).fetchone()
        except duckdb.CatalogException:
            return None
    return _source_row(row) if row else None


def load_current_servers(database: Any) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """The last good server collection and its records, or (None, [])."""
    source = latest_source(database, SOURCE_SERVERS)
    if source is None:
        return None, []
    with database.connect(read_only=True) as db:
        rows = db.execute(
            "SELECT posture_json, collected_at FROM sql_server_posture WHERE run_id = ? ORDER BY server_id",
            [source["runId"]],
        ).fetchall()
    records = []
    for row in rows:
        record = json.loads(row[0])
        record["collectedAt"] = posture.iso(row[1])
        records.append(record)
    return source, records


def load_activity_events(database: Any, *, start: datetime, end: datetime) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Stored events in the window and the last good activity run, or (None, [])."""
    source = latest_source(database, SOURCE_ACTIVITY)
    if source is None:
        return None, []
    with database.connect(read_only=True) as db:
        rows = db.execute(
            """
            SELECT event_id, resource_id, subscription_id, event_timestamp, operation_name, status,
                   caller, correlation_id, category, level, collected_at, raw_json
            FROM sql_activity_events
            WHERE event_timestamp >= ? AND event_timestamp <= ?
            ORDER BY event_timestamp DESC, event_id
            """,
            [start, end],
        ).fetchall()
    events = []
    for row in rows:
        raw = json.loads(row[11] or "{}")
        events.append(
            {
                "eventId": row[0],
                "resourceId": row[1],
                "subscriptionId": row[2],
                "timestamp": posture.utc(row[3]),
                "operation": row[4],
                "operationLabel": raw.get("operationLabel") or "",
                "status": row[5],
                "subStatus": raw.get("subStatus") or "",
                "caller": row[6],
                "correlationId": row[7],
                "category": row[8],
                "level": row[9],
                "collectedAt": posture.iso(row[10]),
            }
        )
    return source, events


def load_advisor_rows(database: Any) -> list[dict[str, Any]]:
    """Every current Advisor recommendation (all categories) for the SQL filter."""
    with database.connect(read_only=True) as db:
        try:
            rows = db.execute(
                """
                SELECT recommendation_id, resource_id, subscription_name, resource_type, category,
                       impact, problem, solution, last_updated, learn_more_link, recommendation_type_id
                FROM advisor_recommendations_current
                """
            ).fetchall()
        except duckdb.CatalogException:
            return []
    return [
        {
            "recommendationId": row[0],
            "resourceId": row[1],
            "subscriptionName": row[2],
            "resourceType": row[3],
            "category": row[4],
            "impact": row[5],
            "problem": row[6],
            "solution": row[7],
            "lastUpdated": row[8],
            "learnMoreLink": row[9],
            "recommendationTypeId": row[10],
        }
        for row in rows
    ]


def store_extended_signals(
    database: Any,
    *,
    run_id: str,
    collected_at: datetime,
    rows: Iterable[Mapping[str, Any]],
    status: str,
    calls: int,
    message: str,
    source: str = SOURCE_EXTENDED,
    detail: Mapping[str, Any] | None = None,
) -> int:
    """Store one run's extended rows (``kind``/``resource_id``/``record``)
    and its source row in one transaction; older rows past the retention
    go, the newest run always stays. A failed collection records nothing
    and the report keeps the last good run per kind."""
    items = [
        [
            run_id,
            collected_at,
            str(item.get("kind") or ""),
            str(item.get("resourceId") or "").lower(),
            json.dumps(dict(item.get("record") or {}), default=str),
        ]
        for item in rows
    ]
    with database.writer_lease(), database.connect() as db:
        ensure_schema(db)
        db.execute("BEGIN TRANSACTION")
        try:
            for chunk in _chunks(items):
                db.executemany(
                    "INSERT INTO sql_extended_signals VALUES (?, ?, ?, ?, ?)", chunk
                )
            db.execute(
                "INSERT INTO sql_posture_source_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    run_id, collected_at, source, status, len(items), int(calls),
                    message[:1000], json.dumps(dict(detail or {}), default=str),
                    posture.METHOD_VERSION,
                ],
            )
            cutoff = collected_at - timedelta(days=RUN_RETENTION_DAYS)
            db.execute(
                "DELETE FROM sql_extended_signals WHERE collected_at < ? AND run_id <> ?",
                [cutoff, run_id],
            )
            db.execute("DELETE FROM sql_posture_source_runs WHERE collected_at < ?", [cutoff])
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
    return len(items)


def load_extended_signals(
    database: Any, kinds: Iterable[str]
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """The last good extended run and its rows for ``kinds``, or (None, [])."""
    wanted = list(kinds)
    source = latest_source(database, SOURCE_EXTENDED)
    guest = latest_source(database, SOURCE_GUEST)
    candidates = [item for item in (source, guest) if item is not None]
    if not candidates:
        return None, []
    newest = max(candidates, key=lambda item: str(item.get("collectedAt") or ""))
    with database.connect(read_only=True) as db:
        try:
            rows = db.execute(
                f"""
                SELECT kind, resource_id, record_json, collected_at
                FROM sql_extended_signals
                WHERE run_id = ?
                  AND kind IN ({', '.join('?' for _ in wanted)})
                ORDER BY kind, resource_id
                """,
                [newest["runId"], *wanted],
            ).fetchall()
        except duckdb.CatalogException:
            return newest, []
    records = []
    for row in rows:
        try:
            record = json.loads(row[2] or "{}")
        except ValueError:
            continue
        record["kind"] = row[0]
        record["resourceId"] = row[1]
        record["collectedAt"] = posture.iso(row[3])
        records.append(record)
    return newest, records

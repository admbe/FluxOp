"""DuckDB tables for the dormant storage audit (docs/DORMANT-STORAGE.md).

One row per resource per run, so a verdict can be re-read as it was and a
later run can show what changed. ``storage_audit_runs`` records the run
itself; ``storage_audit_findings`` the resources and their evidence.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Iterable, Mapping

SOURCE = "storage_audit"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS storage_audit_runs (
    run_id VARCHAR PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL,
    completed_at TIMESTAMPTZ,
    status VARCHAR NOT NULL,
    message VARCHAR NOT NULL,
    subscriptions INTEGER NOT NULL,
    resources INTEGER NOT NULL,
    dormant INTEGER NOT NULL,
    suspect INTEGER NOT NULL,
    dormant_cost_30d DOUBLE,
    currency VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS storage_audit_findings (
    run_id VARCHAR NOT NULL,
    collected_at TIMESTAMPTZ NOT NULL,
    resource_id VARCHAR NOT NULL,
    name VARCHAR NOT NULL,
    resource_type VARCHAR NOT NULL,
    subscription_id VARCHAR NOT NULL,
    subscription_name VARCHAR NOT NULL,
    resource_group VARCHAR NOT NULL,
    region VARCHAR NOT NULL,
    sku VARCHAR NOT NULL,
    created_at TIMESTAMPTZ,
    size_bytes DOUBLE,
    detail_json JSON NOT NULL,
    status VARCHAR NOT NULL,
    evidence VARCHAR NOT NULL,
    missing_evidence VARCHAR NOT NULL,
    action VARCHAR NOT NULL,
    cost_30d DOUBLE,
    currency VARCHAR NOT NULL,
    PRIMARY KEY (run_id, resource_id)
);
"""


def ensure_schema(db: Any) -> None:
    for statement in _SCHEMA.strip().split(";\n\n"):
        if statement.strip():
            db.execute(statement)


def start_run(database: Any, *, run_id: str, started_at: datetime, subscriptions: int) -> None:
    with database.writer_lease(), database.connect() as db:
        ensure_schema(db)
        db.execute(
            "INSERT OR REPLACE INTO storage_audit_runs VALUES (?, ?, NULL, 'running', '', ?, 0, 0, 0, NULL, '')",
            [run_id, started_at, subscriptions],
        )


def store_findings(
    database: Any,
    *,
    run_id: str,
    collected_at: datetime,
    findings: Iterable[Mapping[str, Any]],
    currency: str = "USD",
) -> int:
    rows = []
    for item in findings:
        rows.append([
            run_id,
            collected_at,
            str(item.get("resourceId") or "").lower(),
            item.get("name") or "",
            item.get("resourceType") or "",
            item.get("subscriptionId") or "",
            item.get("subscriptionName") or "",
            item.get("resourceGroup") or "",
            item.get("region") or "",
            item.get("sku") or "",
            item.get("createdAt"),
            item.get("sizeBytes"),
            json.dumps(item.get("detail") or {}, separators=(",", ":"), default=str),
            item.get("status") or "",
            item.get("evidence") or "",
            item.get("missingEvidence") or "",
            item.get("action") or "",
            item.get("cost30"),
            item.get("currency") or currency,
        ])
    if not rows:
        return 0
    with database.writer_lease(), database.connect() as db:
        ensure_schema(db)
        db.execute("DELETE FROM storage_audit_findings WHERE run_id = ?", [run_id])
        db.executemany(
            "INSERT INTO storage_audit_findings VALUES (" + ", ".join("?" for _ in range(19)) + ")",
            rows,
        )
    return len(rows)


def finish_run(
    database: Any,
    *,
    run_id: str,
    completed_at: datetime,
    status: str,
    message: str,
    resources: int,
    dormant: int,
    suspect: int,
    dormant_cost: float | None,
    currency: str = "USD",
) -> None:
    with database.writer_lease(), database.connect() as db:
        ensure_schema(db)
        db.execute(
            """
            UPDATE storage_audit_runs
            SET completed_at = ?, status = ?, message = ?, resources = ?,
                dormant = ?, suspect = ?, dormant_cost_30d = ?, currency = ?
            WHERE run_id = ?
            """,
            [completed_at, status, message[:1000], resources, dormant, suspect, dormant_cost, currency, run_id],
        )


def latest_run(database: Any) -> dict[str, Any] | None:
    with database.connect(read_only=True) as db:
        try:
            row = db.execute(
                """
                SELECT run_id, started_at, completed_at, status, message, subscriptions,
                       resources, dormant, suspect, dormant_cost_30d, currency
                FROM storage_audit_runs WHERE status <> 'running'
                ORDER BY started_at DESC LIMIT 1
                """
            ).fetchone()
        except Exception:  # noqa: BLE001 - table absent before the first run
            return None
    if not row:
        return None
    return {
        "runId": row[0],
        "startedAt": row[1].isoformat() if row[1] else None,
        "completedAt": row[2].isoformat() if row[2] else None,
        "status": row[3],
        "message": row[4],
        "subscriptions": int(row[5] or 0),
        "resources": int(row[6] or 0),
        "dormant": int(row[7] or 0),
        "suspect": int(row[8] or 0),
        "dormantCost30d": row[9],
        "currency": row[10] or "USD",
    }


def findings(database: Any, run_id: str, *, status: str = "") -> list[dict[str, Any]]:
    clauses = ["run_id = ?"]
    params: list[Any] = [run_id]
    if status:
        clauses.append("status = ?")
        params.append(status)
    with database.connect(read_only=True) as db:
        try:
            rows = db.execute(
                f"""
                SELECT resource_id, name, resource_type, subscription_id, subscription_name,
                       resource_group, region, sku, created_at, size_bytes, detail_json,
                       status, evidence, missing_evidence, action, cost_30d, currency
                FROM storage_audit_findings
                WHERE {' AND '.join(clauses)}
                ORDER BY cost_30d DESC NULLS LAST, name
                """,
                params,
            ).fetchall()
        except Exception:  # noqa: BLE001 - before the first run
            return []
    result = []
    for row in rows:
        try:
            detail = json.loads(row[10] or "{}")
        except (TypeError, ValueError):
            detail = {}
        result.append({
            "resourceId": row[0],
            "name": row[1],
            "resourceType": row[2],
            "subscriptionId": row[3],
            "subscriptionName": row[4],
            "resourceGroup": row[5],
            "region": row[6],
            "sku": row[7],
            "createdAt": row[8].isoformat() if row[8] else None,
            "sizeBytes": row[9],
            "detail": detail,
            "status": row[11],
            "evidence": row[12],
            "missingEvidence": row[13],
            "action": row[14],
            "cost30": row[15],
            "currency": row[16],
        })
    return result

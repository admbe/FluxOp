"""DuckDB storage for the disk tier-down analysis (docs/DISK-TIERING.md).

Functions over ``FluxDatabase`` rather than a mixin, so the shared database
module only gains a schema hook. Every mutable write is wrapped in
``database.writer_lease()`` (file lock plus the operational advisory lock,
waited for up to FLUX_WRITER_LEASE_WAIT_SECONDS) around one
``database.connect()`` transaction. The lease is taken per store call --
once per collection round after its metric HTTP calls have returned, once
for the retention prune and once for the assessment run -- so a job that
collects for up to an hour holds it only for its short write bursts, never
across Azure calls. (Before 2026-09-13 the writes relied on connect()'s
own lease acquisition and logged "Mutable DuckDB open outside
OperationalStore writer lease" dozens of times per run.)

Tables, none with a primary key or ART index (no ART on tables
that grow; idempotency is an explicit windowed delete + insert):

* ``disk_io_hourly``  one row per disk-hour: mean, peak and sample count of
  the composite read/write IOPS and MiB/s.
* ``disk_lun_hourly`` one row per disk-hour of LUN latency and queue depth
  from the VM.
* ``disk_tier_runs`` / ``disk_tier_assessments`` each analysis run and its
  per-disk records; ``disk_tier_assessments_current`` is the newest run.

Checkpoints reuse ``telemetry_collection_checkpoints`` (source
``azure_monitor_disks``), written in the same transaction as the rows they
cover, as the LogicMonitor collector does.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence

import duckdb

from .disk_tiering import (
    ATTACHED,
    METHOD_VERSION,
    OPPORTUNITY_FAMILY,
    Thresholds,
    evaluate,
    sort_records,
    summarize,
)

_logger = logging.getLogger("flux.disk_tiering")

SOURCE = "azure_monitor_disks"
IO_STREAM = "disk_io_hourly"
LUN_STREAM = "disk_lun_hourly"
RUN_RETENTION = 20
VALUATION_SNAPSHOT_PREFIX = "disk-tiering:"
_CHUNK = 500

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS disk_io_hourly (
    disk_id VARCHAR NOT NULL,
    hour_start TIMESTAMPTZ NOT NULL,
    samples INTEGER NOT NULL,
    read_iops_avg DOUBLE,
    read_iops_peak DOUBLE,
    write_iops_avg DOUBLE,
    write_iops_peak DOUBLE,
    read_mbps_avg DOUBLE,
    read_mbps_peak DOUBLE,
    write_mbps_avg DOUBLE,
    write_mbps_peak DOUBLE,
    run_id VARCHAR NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS disk_lun_hourly (
    disk_id VARCHAR NOT NULL,
    vm_id VARCHAR NOT NULL,
    lun VARCHAR NOT NULL,
    hour_start TIMESTAMPTZ NOT NULL,
    samples INTEGER NOT NULL,
    latency_avg DOUBLE,
    latency_peak DOUBLE,
    queue_avg DOUBLE,
    queue_peak DOUBLE,
    run_id VARCHAR NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS disk_tier_runs (
    run_id VARCHAR NOT NULL,
    computed_at TIMESTAMPTZ NOT NULL,
    status VARCHAR NOT NULL,
    window_start TIMESTAMPTZ,
    window_end TIMESTAMPTZ,
    window_days INTEGER NOT NULL,
    disk_count INTEGER NOT NULL,
    priced_count INTEGER NOT NULL,
    currency VARCHAR NOT NULL,
    thresholds_json JSON NOT NULL,
    collection_json JSON NOT NULL,
    message VARCHAR NOT NULL,
    method_version VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS disk_tier_assessments (
    run_id VARCHAR NOT NULL,
    computed_at TIMESTAMPTZ NOT NULL,
    disk_id VARCHAR NOT NULL,
    disk_name VARCHAR NOT NULL,
    vm_id VARCHAR NOT NULL,
    subscription_id VARCHAR NOT NULL,
    subscription_name VARCHAR NOT NULL,
    resource_group VARCHAR NOT NULL,
    region VARCHAR NOT NULL,
    disk_group VARCHAR NOT NULL,
    status VARCHAR NOT NULL,
    current_sku VARCHAR NOT NULL,
    recommended_sku VARCHAR NOT NULL,
    proposed_tier VARCHAR NOT NULL,
    monthly_savings DOUBLE,
    annual_savings DOUBLE,
    currency VARCHAR NOT NULL,
    confidence_label VARCHAR NOT NULL,
    title VARCHAR NOT NULL,
    reason VARCHAR NOT NULL,
    opportunity_eligible BOOLEAN NOT NULL,
    record_json JSON NOT NULL
);

CREATE OR REPLACE VIEW disk_tier_assessments_current AS
SELECT assessment.*
FROM disk_tier_assessments AS assessment
JOIN (
    SELECT arg_max(run_id, computed_at) AS run_id
    FROM disk_tier_runs
    WHERE status IN ('succeeded', 'partial')
) AS latest ON latest.run_id = assessment.run_id;
"""


def ensure_schema(db: Any) -> None:
    """Create the disk tiering tables; safe to run on every init."""
    db.execute(SCHEMA_SQL)


# One branch of the opportunities pipeline (FluxDatabase.opportunities). Its
# columns follow opportunity_raw's first SELECT exactly.
OPPORTUNITY_BRANCH_SQL = """
                UNION ALL

                SELECT
                    'flux:' || assessment.disk_id || ':disk_tier_down' AS opportunity_id,
                    'flux_intelligence' AS source,
                    'disk_tier_down' AS kind,
                    'Cost' AS category,
                    'Medium' AS impact,
                    assessment.confidence_label AS confidence,
                    assessment.title,
                    assessment.reason,
                    assessment.disk_id AS resource_id,
                    assessment.vm_id AS related_resource_id,
                    COALESCE(NULLIF(resource.name, ''), assessment.disk_name) AS resource_name,
                    'microsoft.compute/disks' AS resource_type,
                    assessment.subscription_id,
                    COALESCE(
                        NULLIF(resource.subscription_name, ''),
                        assessment.subscription_name
                    ) AS subscription_name,
                    COALESCE(
                        NULLIF(resource.resource_group, ''),
                        assessment.resource_group
                    ) AS resource_group,
                    COALESCE(NULLIF(resource.region, ''), assessment.region) AS region,
                    assessment.monthly_savings AS estimated_monthly_savings,
                    assessment.annual_savings AS annual_savings_amount,
                    COALESCE(
                        NULLIF(assessment.currency, ''),
                        cost.currency,
                        ''
                    ) AS savings_currency,
                    cost.actual_cost,
                    cost.mtd_actual_cost,
                    cost.mtd_period_start,
                    cost.mtd_period_end,
                    assessment.current_sku,
                    assessment.recommended_sku,
                    NULL::TIMESTAMPTZ AS last_updated,
                    '' AS learn_more_link,
                    assessment.computed_at AS observed_at,
                    'disk_tier_down' AS family
                FROM disk_tier_assessments_current AS assessment
                LEFT JOIN resources_current AS resource
                  ON lower(resource.resource_id) = assessment.disk_id
                LEFT JOIN resource_costs AS cost
                  ON cost.resource_id = assessment.disk_id
                WHERE assessment.opportunity_eligible
"""


def opportunity_branch_sql(db: Any) -> str:
    """The branch when the current view exists on this connection, else "".

    The web reads a published snapshot that can predate this feature (or
    its first job run); an absent view must drop the branch, not fail every
    opportunities read.
    """
    try:
        present = db.execute(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_name = 'disk_tier_assessments_current'"
        ).fetchone()[0]
    except duckdb.Error:
        return ""
    return OPPORTUNITY_BRANCH_SQL if present else ""


# -- collection writes ---------------------------------------------------------------


def load_checkpoints(database: Any, stream: str) -> dict[str, datetime]:
    with database.connect(read_only=True) as db:
        rows = db.execute(
            """
            SELECT source_resource_id, collected_through
            FROM telemetry_collection_checkpoints
            WHERE source = ? AND stream = ?
            """,
            [SOURCE, stream],
        ).fetchall()
    return {str(row[0]).lower(): row[1] for row in rows}


def _chunks(values: Sequence[str], size: int = _CHUNK) -> Iterable[Sequence[str]]:
    for offset in range(0, len(values), size):
        yield values[offset : offset + size]


def store_round(
    database: Any,
    *,
    run_id: str,
    ingested_at: datetime,
    io_rows: Sequence[Mapping[str, Any]] = (),
    io_windows: Sequence[tuple[Sequence[str], datetime, datetime]] = (),
    lun_rows: Sequence[Mapping[str, Any]] = (),
    lun_windows: Sequence[tuple[Sequence[str], datetime, datetime]] = (),
    checkpoints: Sequence[tuple[str, str, datetime, str, str]] = (),
) -> int:
    """Replace each collected window and advance its checkpoints atomically.

    ``io_windows`` / ``lun_windows`` list (target ids, start, end) for every
    target whose window succeeded, including targets that returned no data:
    their rows for the window are replaced by what was just collected.
    """
    if not (io_rows or io_windows or lun_rows or lun_windows or checkpoints):
        return 0
    with database.writer_lease(), database.connect() as db:
        db.execute("BEGIN TRANSACTION")
        try:
            for table, key, windows in (
                ("disk_io_hourly", "disk_id", io_windows),
                ("disk_lun_hourly", "vm_id", lun_windows),
            ):
                for ids, start, end in windows:
                    for chunk in _chunks([str(item).lower() for item in ids]):
                        placeholders = ", ".join("?" for _ in chunk)
                        db.execute(
                            f"DELETE FROM {table} WHERE hour_start >= ? AND hour_start < ? "
                            f"AND {key} IN ({placeholders})",
                            [start, end, *chunk],
                        )
            if io_rows:
                db.executemany(
                    """
                    INSERT INTO disk_io_hourly (
                        disk_id, hour_start, samples, read_iops_avg, read_iops_peak,
                        write_iops_avg, write_iops_peak, read_mbps_avg, read_mbps_peak,
                        write_mbps_avg, write_mbps_peak, run_id, ingested_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        [
                            row["disk_id"], row["hour_start"], int(row["samples"]),
                            row.get("read_iops_avg"), row.get("read_iops_peak"),
                            row.get("write_iops_avg"), row.get("write_iops_peak"),
                            row.get("read_mbps_avg"), row.get("read_mbps_peak"),
                            row.get("write_mbps_avg"), row.get("write_mbps_peak"),
                            run_id, ingested_at,
                        ]
                        for row in io_rows
                    ],
                )
            if lun_rows:
                db.executemany(
                    """
                    INSERT INTO disk_lun_hourly (
                        disk_id, vm_id, lun, hour_start, samples, latency_avg,
                        latency_peak, queue_avg, queue_peak, run_id, ingested_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        [
                            row["disk_id"], row["vm_id"], row["lun"], row["hour_start"],
                            int(row["samples"]), row.get("latency_avg"),
                            row.get("latency_peak"), row.get("queue_avg"),
                            row.get("queue_peak"), run_id, ingested_at,
                        ]
                        for row in lun_rows
                    ],
                )
            if checkpoints:
                db.executemany(
                    """
                    INSERT INTO telemetry_collection_checkpoints VALUES (
                        ?, ?, ?, ?, ?, ?, ?
                    )
                    ON CONFLICT (source, source_resource_id, stream)
                    DO UPDATE SET
                        collected_through = excluded.collected_through,
                        updated_at = excluded.updated_at,
                        status = excluded.status,
                        message = excluded.message
                    """,
                    [
                        [SOURCE, str(target).lower(), stream, through, ingested_at, status, message[:500]]
                        for target, stream, through, status, message in checkpoints
                    ],
                )
            db.execute("COMMIT")
        except Exception:
            try:
                db.execute("ROLLBACK")
            except Exception as rollback_error:  # noqa: BLE001 - keep the original error
                _logger.warning("disk tiering rollback failed", exc_info=rollback_error)
            raise
    return len(io_rows) + len(lun_rows)


def prune_rollups(database: Any, *, cutoff: datetime) -> dict[str, int]:
    """One retention pass per run over both rollup tables."""
    counts: dict[str, int] = {}
    with database.writer_lease(), database.connect() as db:
        for table in ("disk_io_hourly", "disk_lun_hourly"):
            counts[table] = int(
                db.execute(f"DELETE FROM {table} WHERE hour_start < ?", [cutoff]).fetchone()[0]
            )
    return counts


_IO_STATISTICS_SQL = """
SELECT
    disk_id,
    count(*) AS hours,
    sum(read_iops_avg * samples)
        / nullif(sum(samples) FILTER (WHERE read_iops_avg IS NOT NULL), 0),
    sum(write_iops_avg * samples)
        / nullif(sum(samples) FILTER (WHERE write_iops_avg IS NOT NULL), 0),
    quantile_cont(read_iops_peak, 0.95),
    quantile_cont(write_iops_peak, 0.95),
    max(read_iops_peak),
    max(write_iops_peak),
    sum(read_mbps_avg * samples)
        / nullif(sum(samples) FILTER (WHERE read_mbps_avg IS NOT NULL), 0),
    sum(write_mbps_avg * samples)
        / nullif(sum(samples) FILTER (WHERE write_mbps_avg IS NOT NULL), 0),
    quantile_cont(read_mbps_peak, 0.95),
    quantile_cont(write_mbps_peak, 0.95),
    max(read_mbps_peak),
    max(write_mbps_peak)
FROM disk_io_hourly
WHERE hour_start >= ? AND hour_start < ? AND samples > 0
GROUP BY disk_id
"""

# A disk moved between VMs inside the window can carry two rows for one hour;
# collapse them before the percentiles.
_LUN_STATISTICS_SQL = """
SELECT
    disk_id,
    count(*) AS hours,
    quantile_cont(latency_avg, 0.95),
    quantile_cont(latency_peak, 0.95),
    quantile_cont(queue_avg, 0.95),
    quantile_cont(queue_peak, 0.95)
FROM (
    SELECT
        disk_id,
        hour_start,
        max(latency_avg) AS latency_avg,
        max(latency_peak) AS latency_peak,
        max(queue_avg) AS queue_avg,
        max(queue_peak) AS queue_peak
    FROM disk_lun_hourly
    WHERE hour_start >= ? AND hour_start < ? AND samples > 0
    GROUP BY disk_id, hour_start
)
GROUP BY disk_id
"""


def window_statistics(
    database: Any, *, start: datetime, end: datetime
) -> dict[str, dict[str, Any]]:
    """Per-disk workbook statistics over [start, end).

    Averages are the mean of 5-minute averages (hourly means weighted by
    their sample counts); P95 is the continuous 95th percentile of hourly
    peaks; max is the busiest hourly peak. Latency and queue depth P95 read
    hourly averages; their "spike" P95 reads hourly peaks.
    """
    with database.connect(read_only=True) as db:
        io_rows = db.execute(_IO_STATISTICS_SQL, [start, end]).fetchall()
        lun_rows = db.execute(_LUN_STATISTICS_SQL, [start, end]).fetchall()
    stats: dict[str, dict[str, Any]] = {}
    io_keys = (
        "readIopsAvg", "writeIopsAvg", "readIopsP95", "writeIopsP95",
        "readIopsMax", "writeIopsMax", "readMbpsAvg", "writeMbpsAvg",
        "readMbpsP95", "writeMbpsP95", "readMbpsMax", "writeMbpsMax",
    )
    for row in io_rows:
        item = stats.setdefault(str(row[0]), {"hours": 0, "latencyHours": 0})
        item["hours"] = int(row[1])
        item.update(dict(zip(io_keys, row[2:])))
    for row in lun_rows:
        item = stats.setdefault(str(row[0]), {"hours": 0, "latencyHours": 0})
        item["latencyHours"] = int(row[1])
        item.update(
            {
                "latencyP95": row[2],
                "latencySpikeP95": row[3],
                "queueP95": row[4],
                "queueSpikeP95": row[5],
            }
        )
    return stats


def load_price_rows(database: Any) -> list[dict[str, Any]]:
    """Managed-disk rows of the negotiated price sheet."""
    columns = (
        "meter_id", "meter_name", "service_family", "product",
        "unit_of_measure", "price_type", "unit_price", "currency",
        "effective_date",
    )
    with database.connect(read_only=True) as db:
        try:
            rows = db.execute(
                f"""
                SELECT {', '.join(columns)}
                FROM price_sheet_current
                WHERE lower(product) LIKE '%managed disk%'
                   OR lower(meter_name) LIKE '%disk%'
                """
            ).fetchall()
        except duckdb.CatalogException:
            return []
    return [dict(zip(columns, row)) for row in rows]


# -- analysis runs -------------------------------------------------------------------


def _valuation_row(run_id: str, computed_at: datetime, record: Mapping[str, Any]) -> list[Any]:
    premium_tier = record.get("premiumTier")
    standard_tier = record.get("standardTier")
    standard = record.get("standardMonthlyPrice")
    transactions = record.get("estimatedTransactionsMonthly") or 0.0
    target = round(float(standard) + float(transactions), 2) if standard is not None else None
    return [
        f"{VALUATION_SNAPSHOT_PREFIX}{run_id}",
        computed_at,
        record["diskId"],
        OPPORTUNITY_FAMILY,
        "flux_intelligence",
        # A governed gross value without a persistence-based confidence
        # score, as api/valuation.py labels it.
        "valued_no_confidence",
        record.get("monthlySavings"),
        None,
        record.get("currency") or "",
        "price_sheet_tier_difference",
        (
            f"Premium SSD P{premium_tier} list price minus the same-size Standard SSD "
            f"E{standard_tier} list price from the Flux price sheet (Consumption), less "
            "estimated Standard SSD transaction charges at the disk's average IOPS; "
            "see Reports > Disk tiering."
        ),
        "",
        "PriceSheet",
        None,
        None,
        None,
        METHOD_VERSION,
        record.get("premiumMonthlyPrice"),
        target,
        f"Premium SSD P{premium_tier} list price per disk-month from the Flux price sheet.",
        (
            f"Standard SSD E{standard_tier} list price per disk-month plus estimated "
            f"transactions of {transactions:,.2f} per month."
        ),
        "",
        "matched",
        None,
        record.get("hoursPerMonth"),
        record.get("standardMeterId") or "",
        record.get("standardMeterName") or "",
        record.get("standardProduct") or "",
        None,
        record.get("currentSku") or "",
        record.get("recommendedSku") or "",
        record.get("region") or "",
        "",
        "",
    ]


def store_assessment_run(
    database: Any,
    *,
    run: Mapping[str, Any],
    records: Sequence[Mapping[str, Any]],
) -> dict[str, int]:
    """Persist one analysis run, retire old runs, and republish its valuations.

    Valuation rows for the disk_tier_down family are replaced wholesale, so a
    disk that stopped qualifying (or no longer exists) leaves the governed
    valuation totals on the next run.
    """
    run_id = str(run["runId"])
    computed_at = run["computedAt"]
    assessment_rows = [
        [
            run_id, computed_at, record["diskId"], record.get("diskName") or "",
            record.get("vmId") or "", record.get("subscriptionId") or "",
            record.get("subscriptionName") or "", record.get("resourceGroup") or "",
            record.get("region") or "", record["group"], record["status"],
            record.get("currentSku") or "", record.get("recommendedSku") or "",
            record.get("proposedTier") or "", record.get("monthlySavings"),
            record.get("annualSavings"), record.get("currency") or "",
            record.get("confidence") or "", record.get("title") or "",
            record.get("reason") or "", bool(record.get("opportunityEligible")),
            json.dumps(record, default=str, separators=(",", ":")),
        ]
        for record in records
    ]
    valuation_rows = [
        _valuation_row(run_id, computed_at, record)
        for record in records
        if record.get("opportunityEligible")
    ]
    with database.writer_lease(), database.connect() as db:
        db.execute("BEGIN TRANSACTION")
        try:
            db.execute(
                "INSERT INTO disk_tier_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    run_id, computed_at, run["status"], run.get("windowStart"),
                    run.get("windowEnd"), int(run["windowDays"]), int(run["diskCount"]),
                    int(run["pricedCount"]), run.get("currency") or "",
                    json.dumps(run.get("thresholds") or {}, separators=(",", ":")),
                    json.dumps(run.get("collection") or {}, default=str, separators=(",", ":")),
                    str(run.get("message") or "")[:2000], METHOD_VERSION,
                ],
            )
            if assessment_rows:
                db.executemany(
                    "INSERT INTO disk_tier_assessments VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    assessment_rows,
                )
            retired = [
                str(row[0])
                for row in db.execute(
                    "SELECT run_id FROM disk_tier_runs ORDER BY computed_at DESC OFFSET ?",
                    [RUN_RETENTION],
                ).fetchall()
            ]
            for chunk in _chunks(retired):
                placeholders = ", ".join("?" for _ in chunk)
                db.execute(f"DELETE FROM disk_tier_assessments WHERE run_id IN ({placeholders})", list(chunk))
                db.execute(f"DELETE FROM disk_tier_runs WHERE run_id IN ({placeholders})", list(chunk))
            db.execute(
                "DELETE FROM opportunity_valuation_snapshots_v2 WHERE opportunity_type = ?",
                [OPPORTUNITY_FAMILY],
            )
            if valuation_rows:
                db.executemany(
                    """
                    INSERT INTO opportunity_valuation_snapshots_v2 (
                        snapshot_id, computed_at, resource_id,
                        opportunity_type, source, valuation_status,
                        monthly_gross, monthly_risk_adjusted, currency,
                        value_source, valuation_basis, cost_snapshot_id,
                        cost_type, cost_period_start, cost_period_end,
                        confidence, method_version, current_monthly_cost,
                        target_monthly_cost, current_cost_basis,
                        target_price_basis, target_price_snapshot_id,
                        target_price_status, target_hourly_price,
                        target_hours_per_month, target_meter_id,
                        target_meter_name, target_product_name,
                        target_price_effective_start, current_sku, target_sku,
                        price_region, operating_system, license_model
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
                    """,
                    valuation_rows,
                )
            db.execute("COMMIT")
        except Exception:
            try:
                db.execute("ROLLBACK")
            except Exception as rollback_error:  # noqa: BLE001 - keep the original error
                _logger.warning("disk tiering rollback failed", exc_info=rollback_error)
            raise
    refresh = getattr(database, "_refresh_opportunity_scores", None)
    if callable(refresh):
        # Rebuilds the materialized valuation table: a mutable open of its
        # own, so it takes the lease too (a separate short hold, not the
        # assessment transaction's).
        with database.writer_lease():
            refresh("valuation")
    return {"assessments": len(assessment_rows), "valuations": len(valuation_rows)}


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else (str(value) if value else None)


def load_current(database: Any) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """The newest successful run and its stored records, or (None, [])."""
    with database.connect(read_only=True) as db:
        try:
            run = db.execute(
                """
                SELECT run_id, computed_at, status, window_start, window_end,
                       window_days, disk_count, priced_count, currency,
                       thresholds_json, collection_json, message, method_version
                FROM disk_tier_runs
                WHERE status IN ('succeeded', 'partial')
                ORDER BY computed_at DESC
                LIMIT 1
                """
            ).fetchone()
        except duckdb.CatalogException:
            return None, []
        if run is None:
            return None, []
        rows = db.execute(
            "SELECT record_json FROM disk_tier_assessments WHERE run_id = ?",
            [run[0]],
        ).fetchall()
    info = {
        "runId": run[0],
        "computedAt": _iso(run[1]),
        "status": run[2],
        "windowStart": _iso(run[3]),
        "windowEnd": _iso(run[4]),
        "windowDays": run[5],
        "diskCount": run[6],
        "pricedCount": run[7],
        "currency": run[8] or "",
        "thresholds": json.loads(run[9] or "{}"),
        "collection": json.loads(run[10] or "{}"),
        "message": run[11] or "",
        "methodVersion": run[12],
    }
    return info, [json.loads(row[0]) for row in rows]


NOT_COLLECTED_LIMITATION = (
    "The disk tiering job (flux-disk-tiering) has not produced an assessment "
    "yet. It needs Monitoring Reader on the disks' subscriptions and a price "
    "sheet import; see docs/DISK-TIERING.md."
)


def build_report(
    database: Any,
    *,
    overrides: Mapping[str, float | None] | None = None,
    defaults: Thresholds | None = None,
) -> dict[str, Any]:
    """The Disk tiering report: run, thresholds, summary and every record.

    ``overrides`` re-sort the stored records under what-if thresholds, as
    changing the workbook's Inputs sheet does; window statistics and prices
    stay those of the run. Invalid overrides raise ValueError.
    """
    defaults = defaults or Thresholds.from_env()
    run, stored = load_current(database)
    overrides = {key: value for key, value in (overrides or {}).items() if value is not None}
    if run is None:
        applied = defaults.with_overrides(**overrides)
        return {
            "status": "not_collected",
            "run": None,
            "thresholds": applied.as_dict(),
            "defaults": defaults.as_dict(),
            "overridden": bool(overrides),
            "currency": "",
            "items": [],
            "summary": summarize([]),
            "limitations": [NOT_COLLECTED_LIMITATION],
        }
    run_thresholds = Thresholds.from_dict(run.get("thresholds"))
    applied = run_thresholds.with_overrides(**overrides)
    items = sort_records(evaluate(record, applied) for record in stored)
    collection = run.get("collection") or {}
    limitations: list[str] = []
    pending = int(collection.get("pendingDisks") or 0)
    if pending:
        limitations.append(
            f"Metric collection is still catching up on {pending:,} disk(s); their "
            f"statistics cover part of the {run.get('windowDays')}-day window until "
            "later runs complete it."
        )
    price_book = collection.get("priceBook") or {}
    if price_book.get("status") == "mixed_currency":
        limitations.append(
            "The price sheet holds managed-disk prices in more than one currency, so "
            "no saving is claimed (fail closed)."
        )
    elif price_book.get("status") == "empty":
        limitations.append(
            "No Premium or Standard SSD prices were found in the price sheet, so no "
            "saving is claimed."
        )
    unpriced = sum(
        1 for item in items if item.get("fitsStandardTier") and item.get("priceMissing")
    )
    if unpriced:
        limitations.append(
            f"{unpriced:,} disk(s) fit a Standard SSD tier but lack a usable price-sheet price, "
            "so no saving is claimed for them."
        )
    unguarded = sum(
        1
        for item in items
        if item.get("group") == ATTACHED and item.get("hours") and not item.get("latencyHours")
    )
    if unguarded:
        limitations.append(
            f"Latency and queue depth were not returned for {unguarded:,} attached "
            "disk(s); the guardrail treated them as passed."
        )
    limitations.append(
        "Standard SSD bursting is ignored and transaction charges are not capped, so "
        "the transaction estimate is a floor for busy disks."
    )
    currency = run.get("currency") or next(
        (item.get("currency") for item in items if item.get("currency")), ""
    )
    return {
        "status": "ok",
        "run": run,
        "thresholds": applied.as_dict(),
        "defaults": run_thresholds.as_dict(),
        "overridden": bool(overrides),
        "currency": currency,
        "items": items,
        "summary": summarize(items),
        "limitations": limitations,
    }

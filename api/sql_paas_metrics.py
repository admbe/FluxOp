"""Azure SQL PaaS utilization: databases, elastic pools, managed instances.

Flux rightsizing is VM-centric; the SQL PaaS estate (single databases,
elastic pools, managed instances) has no utilization evidence at all. This
module collects it through the same Azure Monitor metrics API the VM
telemetry uses (``metrics.monitor.azure.com``, hourly grain), stores it
with source ``azure_sql`` so the shared summaries tables, coverage
semantics, snapshots and the Inventory telemetry tiles work unchanged, and
evaluates it with pure functions the SQL report calls at read time.

Per-kind namespaces and metrics (unknown names fail safe: the provider
skips metrics that return no values):

* databases (``Microsoft.Sql/servers/databases``): cpu, IO, storage, DTU,
  workers — the DTU-to-vCore and idle-database evidence.
* elasticPools (``Microsoft.Sql/servers/elasticPools``): the same set at
  pool grain — the consolidation target evidence.
* managedInstances (``Microsoft.Sql/managedInstances``): cpu, IO and
  used-storage — the MI rightsizing evidence.

Storage runway needs a trend, but summaries keep only last/avg/max. The
provider therefore fits a least-squares slope over the storage series it
already holds and records ``slopePctPerDay`` + ``projectedFullDate`` in
the storage summary's ``lineage`` — no schema change, no new table.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from urllib.parse import urlencode
from urllib.request import Request
import re

from .telemetry import _percentile, _request_json, TelemetryError

SOURCE = "azure_sql"
METHOD_VERSION = "sql-paas-utilization-v1"
RUNWAY_METHOD_VERSION = "sql-storage-runway-v1"

API_VERSION = "2023-10-01"
METRICS_SCOPE = "https://metrics.monitor.azure.com/.default"
MAX_BATCH_SIZE = 50

NAMESPACE_DATABASES = "Microsoft.Sql/servers/databases"
NAMESPACE_POOLS = "Microsoft.Sql/servers/elasticPools"
NAMESPACE_MI = "Microsoft.Sql/managedInstances"

DB_METRICS = (
    "cpu_percent",
    "physical_data_read_percent",
    "log_write_percent",
    "storage_percent",
    "dtu_consumption_percent",
    "workers_percent",
)
POOL_METRICS = (
    "cpu_percent",
    "physical_data_read_percent",
    "log_write_percent",
    "storage_percent",
    "dtu_consumption_percent",
)
MI_METRICS = (
    "cpu_percent",
    "physical_data_read_percent",
    "log_write_percent",
    "storage_space_used_mb",
)

KIND_CONFIG: dict[str, dict[str, Any]] = {
    "database": {"namespace": NAMESPACE_DATABASES, "metrics": DB_METRICS},
    "elasticPool": {"namespace": NAMESPACE_POOLS, "metrics": POOL_METRICS},
    "managedInstance": {"namespace": NAMESPACE_MI, "metrics": MI_METRICS},
}

# Classification bands on P95 over the evidence window.
IDLE_CPU_P95 = 5.0
IDLE_IO_P95 = 2.0
IDLE_DTU_P95 = 5.0
LOW_CPU_P95 = 20.0
HOT_CPU_P95 = 80.0
HOT_WORKERS_P95 = 80.0
HOT_LOG_WRITE_P95 = 80.0
MIN_COVERAGE_PCT = 50.0

STATUS_IDLE = "idle"
STATUS_LOW = "low"
STATUS_BALANCED = "balanced"
STATUS_HOT = "hot"
STATUS_UNKNOWN = "unknown"


def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _region(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _series_values(metric: Mapping[str, Any]) -> tuple[list[float], list[str], list[float]]:
    """(values, timestamps, hours-since-start) from a metrics-API metric block."""
    values: list[float] = []
    stamps: list[str] = []
    for series in metric.get("timeseries", []):
        for point in series.get("data", []):
            value = next(
                (
                    point.get(key)
                    for key in ("average", "maximum", "total")
                    if point.get(key) is not None
                ),
                None,
            )
            if value is None:
                continue
            values.append(float(value))
            stamps.append(str(point.get("timeStamp") or ""))
    return values, stamps, [float(index) / 24.0 for index in range(len(values))]


def storage_runway(
    values: list[float], days: list[float], *, capacity_pct: float = 100.0
) -> dict[str, Any]:
    """Least-squares storage trend: slope %/day and projected full date.

    ``days`` is days-since-window-start parallel to ``values``. Fewer than
    3 points, no variance, or a flat/falling trend yields no projection —
    the caller renders "ample"/"falling" instead of a date.
    """
    points = [(day, value) for day, value in zip(days, values) if value is not None]
    if len(points) < 3:
        return {
            "slopePctPerDay": None, "projectedFullDate": None, "daysToFull": None,
            "basis": "insufficient_points",
        }
    n = len(points)
    mean_x = sum(day for day, _ in points) / n
    mean_y = sum(value for _, value in points) / n
    denom = sum((day - mean_x) ** 2 for day, _ in points)
    if denom <= 0:
        return {
            "slopePctPerDay": None, "projectedFullDate": None, "daysToFull": None,
            "basis": "no_variance",
        }
    slope = sum((day - mean_x) * (value - mean_y) for day, value in points) / denom
    slope = round(slope, 4)
    last = points[-1][1]
    if slope <= 0:
        return {
            "slopePctPerDay": slope,
            "projectedFullDate": None,
            "daysToFull": None,
            "basis": "falling" if slope < 0 else "flat",
        }
    days_left = (capacity_pct - last) / slope
    return {
        "slopePctPerDay": slope,
        "projectedFullDate": None if days_left < 0 else round(days_left, 1),
        "basis": "trend",
        "currentPct": round(last, 2),
        "daysToFull": round(days_left, 1) if days_left >= 0 else None,
    }


def runway_label(runway: Mapping[str, Any]) -> str:
    """Human band for a runway dict: breaching / watching / ample / falling."""
    days_left = runway.get("daysToFull")
    if runway.get("basis") == "falling":
        return "falling"
    if runway.get("basis") == "flat":
        return "stable"
    if days_left is None:
        return "unknown"
    if days_left <= 90:
        return "breaching"
    if days_left <= 365:
        return "watching"
    return "ample"


def classify_database(stats: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Utilization verdict for one database/MI from per-metric summaries.

    ``stats`` maps metric name -> {"p95", "average", "coveragePercent"}.
    Coverage below the floor yields ``unknown`` so thin evidence never
    calls a database idle.
    """
    coverages = [
        float(item["coveragePercent"])
        for item in stats.values()
        if isinstance(item, Mapping) and item.get("coveragePercent") is not None
    ]
    coverage = min(coverages) if coverages else 0.0
    if not stats or coverage < MIN_COVERAGE_PCT:
        return {
            "status": STATUS_UNKNOWN,
            "reasons": [f"Coverage {coverage:.0f}% below the {MIN_COVERAGE_PCT:.0f}% evidence floor."],
            "coveragePercent": round(coverage, 1),
        }
    get = lambda name: (stats.get(name) or {}).get("p95")
    cpu = get("cpu_percent")
    read = get("physical_data_read_percent")
    write = get("log_write_percent")
    dtu = get("dtu_consumption_percent")
    workers = get("workers_percent")
    reasons: list[str] = []
    if cpu is not None and cpu >= HOT_CPU_P95:
        reasons.append(f"CPU P95 {cpu:.1f}% at or above the {HOT_CPU_P95:.0f}% hot band.")
    if workers is not None and workers >= HOT_WORKERS_P95:
        reasons.append(f"Workers P95 {workers:.1f}% — worker pressure.")
    if write is not None and write >= HOT_LOG_WRITE_P95:
        reasons.append(f"Log-write P95 {write:.1f}% — write pressure.")
    if reasons:
        return {"status": STATUS_HOT, "reasons": reasons, "coveragePercent": round(coverage, 1)}
    idle = (
        (cpu is not None and cpu < IDLE_CPU_P95)
        and (read is not None and write is not None and (read + write) / 2 < IDLE_IO_P95)
        and (dtu is None or dtu < IDLE_DTU_P95)
    )
    if idle:
        return {
            "status": STATUS_IDLE,
            "reasons": [f"CPU P95 {cpu:.1f}%, IO under {IDLE_IO_P95:.0f}% — effectively unused."],
            "coveragePercent": round(coverage, 1),
        }
    if cpu is not None and cpu < LOW_CPU_P95:
        return {
            "status": STATUS_LOW,
            "reasons": [f"CPU P95 {cpu:.1f}% below the {LOW_CPU_P95:.0f}% low band."],
            "coveragePercent": round(coverage, 1),
        }
    return {
        "status": STATUS_BALANCED,
        "reasons": ["Within the balanced band on every governed metric."],
        "coveragePercent": round(coverage, 1),
    }


def pool_candidates(databases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Elastic-pool consolidation candidates from classified databases.

    Groups idle/low General Purpose single databases by logical server.
    Two or more on one server is a candidate; the summed DTU P95 sizes the
    pool conversation. Hyperscale and already-pooled databases never group.
    """
    by_server: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in databases:
        if item.get("status") not in (STATUS_IDLE, STATUS_LOW):
            continue
        if (item.get("edition") or "").lower() not in ("generalpurpose", "general_purpose", "gp"):
            continue
        if item.get("inPool"):
            continue
        server = str(item.get("serverId") or "").lower()
        if server:
            by_server[server].append(item)
    candidates = []
    for server_id, members in sorted(by_server.items()):
        if len(members) < 2:
            continue
        dtu = round(sum(float(item.get("dtuP95") or 0) for item in members), 1)
        candidates.append(
            {
                "serverId": server_id,
                "serverName": members[0].get("serverName") or server_id,
                "databaseCount": len(members),
                "databases": [item.get("databaseName") or item.get("resourceId") for item in members],
                "combinedDtuP95": dtu,
                "estimatedMonthlySavings": None,
                "rationale": (
                    f"{len(members)} idle/low General Purpose databases on one server; "
                    f"combined DTU P95 {dtu} — price one elastic pool against "
                    f"{len(members)} single-database bills."
                ),
                "methodVersion": METHOD_VERSION,
            }
        )
    return candidates


class SqlPaaSMetricsProvider:
    """Azure Monitor metrics for SQL PaaS, one namespace per resource kind."""

    def __init__(self, credential: Any, endpoint: str, days: int = 14):
        self.credential = credential
        self.endpoint = endpoint.rstrip("/")
        self.days = days

    @staticmethod
    def _batches(
        resources: list[dict[str, Any]],
    ) -> list[tuple[str, str, str, list[dict[str, Any]]]]:
        grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
        for resource in resources:
            kind = str(resource.get("kind") or "database")
            config = KIND_CONFIG.get(kind, KIND_CONFIG["database"])
            grouped[
                (
                    str(resource.get("subscriptionId") or "").strip(),
                    _region(resource.get("region")),
                    config["namespace"],
                )
            ].append({**resource, "_kind": kind, "_metrics": config["metrics"]})
        return [
            (subscription_id, region, namespace, items[offset : offset + MAX_BATCH_SIZE])
            for (subscription_id, region, namespace), items in grouped.items()
            for offset in range(0, len(items), MAX_BATCH_SIZE)
        ]

    def _summaries(
        self,
        resource_id: str,
        kind: str,
        metrics: list[dict[str, Any]],
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        summaries: list[dict[str, Any]] = []
        for metric in metrics:
            name = metric.get("name", {}).get("value", "")
            values, stamps, day_grid = _series_values(metric)
            if not values:
                continue
            expected = max(1, self.days * 24)
            summary: dict[str, Any] = {
                "resourceId": resource_id.lower(),
                "source": SOURCE,
                "metric": name,
                "unit": metric.get("unit", ""),
                "windowStart": start,
                "windowEnd": end,
                "sampleCount": len(values),
                "coveragePercent": min(100.0, len(values) / expected * 100),
                "average": sum(values) / len(values),
                "p95": _percentile(values, 0.95),
                "maximum": max(values),
                "lastValue": values[-1],
                "lastObservedAt": stamps[-1] if stamps else end.isoformat(),
                "aggregationMethod": f"Azure SQL {kind} hourly metrics over {self.days}d.",
                "lineage": {"sourceSystem": "Azure Monitor", "kind": kind, "method": METHOD_VERSION},
            }
            if name == "storage_percent":
                runway = storage_runway(values, day_grid)
                summary["lineage"] = {
                    **summary["lineage"],
                    "runway": {**runway, "method": RUNWAY_METHOD_VERSION},
                }
            summaries.append(summary)
        return summaries

    def fetch(
        self, resources: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        token = self.credential.get_token(f"{METRICS_SCOPE}/.default").token
        end = datetime.now(timezone.utc).replace(microsecond=0)
        start = end - timedelta(days=self.days)
        summaries: list[dict[str, Any]] = []
        attempts: list[dict[str, Any]] = []
        for subscription_id, region, namespace, batch in self._batches(resources):
            kinds = {item["_kind"] for item in batch}
            metric_names = sorted({name for item in batch for name in item["_metrics"]})
            if not subscription_id or not region:
                attempts.extend(
                    {
                        "resourceId": resource["resourceId"].lower(),
                        "source": SOURCE,
                        "status": "error",
                        "metricCount": 0,
                        "message": "A subscription ID and Azure region are required for batch metrics.",
                    }
                    for resource in batch
                )
                continue
            query = urlencode(
                {
                    "api-version": API_VERSION,
                    "metricnames": ",".join(metric_names),
                    "metricnamespace": namespace,
                    "starttime": start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "endtime": end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "interval": "PT1H",
                }
            )
            url = (
                f"{self.endpoint}/subscriptions/{subscription_id}/providers/"
                f"Microsoft.Insights/batch?{query}"
            )
            try:
                payload = _request_json(
                    Request(
                        url,
                        data=b"",
                        headers={"Authorization": f"Bearer {token}"},
                        method="POST",
                    ),
                    timeout=120,
                )
            except Exception as error:  # noqa: BLE001 - per batch, recorded
                attempts.extend(
                    {
                        "resourceId": resource["resourceId"].lower(),
                        "source": SOURCE,
                        "status": "error",
                        "metricCount": 0,
                        "message": f"Batch metrics failed ({sorted(kinds)}): {str(error)[:200]}",
                    }
                    for resource in batch
                )
                continue
            by_id = {str(item.get("resourceId") or "").lower(): item for item in payload.get("responses", [])}
            for resource in batch:
                key = str(resource.get("resourceId") or "").lower()
                block = by_id.get(key, {})
                metrics = block.get("value", []) if isinstance(block, dict) else []
                if isinstance(metrics, dict):
                    metrics = metrics.get("value", [])
                found = self._summaries(key, resource["_kind"], metrics or [], start, end)
                summaries.extend(found)
                attempts.append(
                    {
                        "resourceId": key,
                        "source": SOURCE,
                        "status": "covered" if found else "no_data",
                        "metricCount": len(found),
                        "message": (
                            f"{len(found)} SQL PaaS metrics over {self.days}d."
                            if found
                            else "No SQL PaaS metrics returned (paused/serverless or wrong kind)."
                        ),
                    }
                )
        return summaries, attempts


def sql_paas_targets(database: Any, limit: int = 500) -> list[dict[str, Any]]:
    """SQL PaaS metric targets: databases (not master), pools, managed instances."""
    with database.connect(read_only=True) as db:
        rows = db.execute(
            """
            SELECT resource_id, name, subscription_id, resource_group, region,
                   resource_type
            FROM resources_current
            WHERE resource_type IN (
                'microsoft.sql/servers/databases',
                'microsoft.sql/servers/elasticpools',
                'microsoft.sql/managedinstances'
            )
              AND lower(name) <> 'master'
            ORDER BY name
            LIMIT ?
            """,
            [limit],
        ).fetchall()
    kind_of = {
        "microsoft.sql/servers/databases": "database",
        "microsoft.sql/servers/elasticpools": "elasticPool",
        "microsoft.sql/managedinstances": "managedInstance",
    }
    return [
        {
            "resourceId": row[0],
            "name": row[1],
            "subscriptionId": row[2],
            "resourceGroup": row[3],
            "region": row[4],
            "kind": kind_of.get(str(row[5]).lower(), "database"),
        }
        for row in rows
    ]

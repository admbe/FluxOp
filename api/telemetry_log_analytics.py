"""Guest memory from the AMA Log Analytics workspace (source ``log_analytics``).

Right-sizing needs memory evidence before it will call a CPU-idle VM a
candidate, and the platform metrics cannot see inside the guest. The
Azure Monitor Agent lands memory counters in the central workspace's
``Perf`` table (verified 2026-09-13: ``Available MBytes``, ``Committed
Bytes`` and ``% Committed Bytes In Use`` on the Windows fleet, ``% Used
Memory`` on Linux, about one sample per minute per VM). This module reads
them the way the LogicMonitor collector reads its devices: a checkpointed
incremental window, raw 5-minute samples in ``telemetry_metric_samples``,
rolling 14-day summaries with hour-bucket coverage, and one attempt row
per VM per run.

Memory used percent per 5-minute bucket, in priority order:

1. Linux ``% Used Memory`` is the answer directly.
2. Windows ``100 x (1 - AvailableMB / SkuMemoryMB)`` where the physical
   size comes from the VM size's ``MemoryGB`` capability in the Azure
   Resource SKUs catalog (``Perf`` carries no total).
3. ``% Committed Bytes In Use`` only when the SKU size is unknown. It is
   the committed share of the commit limit (RAM plus page file), not of
   physical memory, so it is recorded as a fallback, never preferred.

Every sample and summary records which formula produced it. The provider
only ever emits ``Memory Used Percentage``: CPU stays with Azure Monitor
and LogicMonitor so the source-disagreement rule keeps one meaning.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import re
from typing import Any, Callable
from urllib.parse import quote, urlencode
from urllib.request import Request

from .telemetry import TelemetryError, _request_json

SOURCE = "log_analytics"
METRIC = "Memory Used Percentage"
UNIT = "Percent"
STREAM = "guest_memory"
LEASE = "telemetry-log-analytics"
METHOD = "checkpointed_incremental_v1"
BUCKET_MINUTES = 5

ENDPOINT = "https://api.loganalytics.io"
TOKEN_SCOPE = "https://api.loganalytics.io/.default"
SKU_API_VERSION = "2021-07-01"

FORMULA_LINUX = "linux_used_memory_percent"
FORMULA_SKU = "sku_memory_available_mbytes"
FORMULA_COMMITTED = "committed_bytes_in_use_fallback"
FORMULA_LABELS = {
    FORMULA_LINUX: "Linux % Used Memory",
    FORMULA_SKU: "100 - Available MBytes / SKU memory",
    FORMULA_COMMITTED: "% Committed Bytes In Use (fallback)",
}

# Counter and object names arrive in the VM's OS display language
# (2026-08-02: German-locale VMs report "Arbeitsspeicher"). Extend these
# lists for a new locale; the percentage fallback is matched by "%" alone.
MEMORY_OBJECTS = ("Memory", "Arbeitsspeicher")
AVAILABLE_MB_COUNTERS = ("Available MBytes", "Verfügbare MB")
LINUX_USED_COUNTER = "% Used Memory"

_COLUMNS = (
    "Bucket",
    "ResourceId",
    "AvailableMB",
    "CommittedPct",
    "UsedPct",
    "Samples",
)


def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def floor_bucket(moment: datetime) -> datetime:
    """Round down to the 5-minute grid so windows never split a bucket."""
    moment = _utc(moment)
    return moment.replace(
        minute=moment.minute - moment.minute % BUCKET_MINUTES,
        second=0,
        microsecond=0,
    )


def plan_windows(
    checkpoint: datetime | None,
    now: datetime,
    *,
    backfill_days: int = 14,
    maximum_hours: int = 26,
    chunk_hours: int = 24,
) -> list[tuple[datetime, datetime]]:
    """Collection windows for one run.

    First run: the whole backfill in chunks no longer than ``chunk_hours``
    (the query API caps rows and bytes per call). Later runs: one window
    from the checkpoint, capped at ``maximum_hours`` so a long outage is
    caught up over several runs instead of one oversized query.
    """
    end = floor_bucket(now)
    if checkpoint is None:
        cursor = end - timedelta(days=max(1, backfill_days))
        windows: list[tuple[datetime, datetime]] = []
        while cursor < end:
            chunk_end = min(end, cursor + timedelta(hours=max(1, chunk_hours)))
            windows.append((cursor, chunk_end))
            cursor = chunk_end
        return windows
    start = floor_bucket(checkpoint)
    if start >= end:
        return []
    return [(start, min(end, start + timedelta(hours=max(1, maximum_hours))))]


def _kql_time(moment: datetime) -> str:
    return _utc(moment).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_query(start: datetime, end: datetime) -> str:
    """One KQL query: 5-minute averages per VM, counters pivoted to columns.

    The pivot keeps the result to one row per VM per bucket (about 70k
    rows a day for 240 VMs) instead of one per counter, well inside the
    query API's 500k-row / 64 MB response limit.
    """
    objects = ", ".join(f'"{name}"' for name in MEMORY_OBJECTS)
    available = ", ".join(f'"{name}"' for name in AVAILABLE_MB_COUNTERS)
    return (
        "Perf"
        f"| where TimeGenerated >= datetime({_kql_time(start)})"
        f" and TimeGenerated < datetime({_kql_time(end)})"
        f"| where ObjectName in ({objects})"
        "| extend Kind = case("
        f'CounterName == "{LINUX_USED_COUNTER}", "used_pct", '
        f'CounterName in ({available}), "available_mb", '
        'CounterName contains "%", "committed_pct", '
        '"")'
        '| where Kind != ""'
        '| summarize AvailableMB = avgif(CounterValue, Kind == "available_mb"), '
        'CommittedPct = avgif(CounterValue, Kind == "committed_pct"), '
        'UsedPct = avgif(CounterValue, Kind == "used_pct"), '
        "Samples = count() "
        f"by Bucket = bin(TimeGenerated, {BUCKET_MINUTES}m), "
        "ResourceId = tolower(_ResourceId)"
        "| order by ResourceId asc, Bucket asc"
    )


_FRACTION = re.compile(r"(\.\d{6})\d+")


def _parse_time(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _utc(value)
    text = str(value).strip()
    if not text:
        return None
    # KQL renders seven fractional digits; fromisoformat accepts six.
    text = _FRACTION.sub(r"\1", text)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return _utc(datetime.fromisoformat(text))
    except ValueError:
        return None


def _float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return number


def parse_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Rows of the query response as dicts; raises on an unexpected shape."""
    tables = payload.get("tables") or []
    if not tables:
        return []
    table = tables[0]
    columns = [str(column.get("name") or "") for column in table.get("columns") or []]
    try:
        index = {name: columns.index(name) for name in _COLUMNS}
    except ValueError as error:
        raise TelemetryError(
            f"Unexpected Log Analytics response columns: {columns}"
        ) from error
    rows: list[dict[str, Any]] = []
    for row in table.get("rows") or []:
        resource_id = str(row[index["ResourceId"]] or "").strip().lower()
        bucket = _parse_time(row[index["Bucket"]])
        if not resource_id or bucket is None:
            continue
        rows.append(
            {
                "resourceId": resource_id,
                "bucket": bucket,
                "availableMb": _float(row[index["AvailableMB"]]),
                "committedPct": _float(row[index["CommittedPct"]]),
                "usedPct": _float(row[index["UsedPct"]]),
                "samples": int(_float(row[index["Samples"]]) or 0),
            }
        )
    return rows


def _clamp(value: float) -> float:
    return max(0.0, min(100.0, value))


def memory_used_percent(
    row: dict[str, Any], sku_memory_mb: float | None
) -> tuple[float, str] | None:
    """(value, formula) for one bucket, or None when nothing usable landed."""
    used = row.get("usedPct")
    if used is not None:
        return _clamp(used), FORMULA_LINUX
    available = row.get("availableMb")
    if available is not None and sku_memory_mb and sku_memory_mb > 0:
        return _clamp(100.0 * (1.0 - available / sku_memory_mb)), FORMULA_SKU
    committed = row.get("committedPct")
    if committed is not None:
        return _clamp(committed), FORMULA_COMMITTED
    return None


class LogAnalyticsQueryProvider:
    """Runs KQL against one workspace with the app's managed identity."""

    def __init__(self, credential: Any, workspace_id: str, endpoint: str = ENDPOINT):
        self.credential = credential
        self.workspace_id = workspace_id.strip()
        self.endpoint = endpoint.rstrip("/")
        self._token: str | None = None

    def _bearer(self) -> str:
        if self._token is None:
            self._token = self.credential.get_token(TOKEN_SCOPE).token
        return self._token

    def query(self, kql: str) -> dict[str, Any]:
        request = Request(
            f"{self.endpoint}/v1/workspaces/"
            f"{quote(self.workspace_id, safe='')}/query",
            data=json.dumps({"query": kql}).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self._bearer()}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        # 429/5xx retry with Retry-After lives in _request_json; a 403
        # (identity lacks Log Analytics Reader) surfaces as TelemetryError.
        return _request_json(request, timeout=180)


def _region_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def parse_sku_catalog(payload: dict[str, Any]) -> dict[str, float]:
    """VM size name (lowercase) -> physical memory in MB from a SKUs page."""
    catalog: dict[str, float] = {}
    for item in payload.get("value") or []:
        if str(item.get("resourceType") or "").lower() != "virtualmachines":
            continue
        name = str(item.get("name") or "").strip().lower()
        if not name:
            continue
        for capability in item.get("capabilities") or []:
            if str(capability.get("name") or "") != "MemoryGB":
                continue
            memory_gb = _float(capability.get("value"))
            if memory_gb and memory_gb > 0:
                catalog[name] = memory_gb * 1024.0
    return catalog


class VmSkuMemoryResolver:
    """Physical memory per VM size from the Azure Resource SKUs catalog.

    One catalog call per (subscription, region) per run, cached for the
    run. A failed catalog call is remembered so a region is not retried
    for every VM; the VMs in it fall back to the committed-bytes formula
    and the run message says so.
    """

    def __init__(self, credential: Any, endpoint: str = "https://management.azure.com"):
        self.credential = credential
        self.endpoint = endpoint.rstrip("/")
        self._catalogs: dict[tuple[str, str], dict[str, float]] = {}
        self.errors: dict[tuple[str, str], str] = {}
        self._token: str | None = None

    def _bearer(self) -> str:
        if self._token is None:
            self._token = self.credential.get_token(f"{self.endpoint}/.default").token
        return self._token

    def _fetch(self, subscription_id: str, region: str) -> dict[str, float]:
        url = (
            f"{self.endpoint}/subscriptions/{quote(subscription_id, safe='')}"
            "/providers/Microsoft.Compute/skus?"
            + urlencode(
                {
                    "api-version": SKU_API_VERSION,
                    "$filter": f"location eq '{region}'",
                }
            )
        )
        catalog: dict[str, float] = {}
        while url:
            payload = _request_json(
                Request(url, headers={"Authorization": f"Bearer {self._bearer()}"}),
                timeout=120,
            )
            catalog.update(parse_sku_catalog(payload))
            url = str(payload.get("nextLink") or "")
        return catalog

    def catalog(self, subscription_id: str, region: str) -> dict[str, float]:
        key = (str(subscription_id or "").lower(), _region_key(region))
        if not key[0] or not key[1]:
            return {}
        if key in self._catalogs:
            return self._catalogs[key]
        if key in self.errors:
            return {}
        try:
            self._catalogs[key] = self._fetch(*key)
        except Exception as error:  # noqa: BLE001 - recorded, formula falls back
            self.errors[key] = str(error)[:300]
            return {}
        return self._catalogs[key]

    def memory_mb(self, subscription_id: str, region: str, sku: str) -> float | None:
        name = str(sku or "").strip().lower()
        if not name:
            return None
        return self.catalog(subscription_id, region).get(name)


class StaticSkuMemoryResolver:
    """Resolver over a fixed size table (tests and offline use)."""

    def __init__(self, memory_mb_by_sku: dict[str, float]):
        self._table = {key.lower(): float(value) for key, value in memory_mb_by_sku.items()}
        self.errors: dict[tuple[str, str], str] = {}

    def memory_mb(self, subscription_id: str, region: str, sku: str) -> float | None:
        return self._table.get(str(sku or "").lower())


def build_samples(
    rows: list[dict[str, Any]],
    targets: dict[str, dict[str, Any]],
    resolver: Any,
    *,
    workspace_id: str,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Samples in the store_telemetry_samples shape plus per-VM outcomes.

    Rows for resources outside the inventory are dropped: telemetry is
    keyed by ARM id, and a VM the estate does not know cannot be sized.
    """
    samples: list[dict[str, Any]] = []
    outcomes: dict[str, dict[str, Any]] = {}
    for row in rows:
        resource_id = row["resourceId"]
        target = targets.get(resource_id)
        if target is None:
            continue
        sku = str(target.get("sku") or "")
        sku_memory_mb: float | None = None
        if row.get("usedPct") is None and row.get("availableMb") is not None:
            sku_memory_mb = resolver.memory_mb(
                str(target.get("subscriptionId") or ""),
                str(target.get("region") or ""),
                sku,
            )
        computed = memory_used_percent(row, sku_memory_mb)
        if computed is None:
            continue
        value, formula = computed
        samples.append(
            {
                "resourceId": resource_id,
                "source": SOURCE,
                "sourceResourceId": resource_id,
                "metric": METRIC,
                "unit": UNIT,
                "observedAt": row["bucket"],
                "value": round(value, 3),
                "lineage": {
                    "sourceSystem": "Log Analytics",
                    "workspaceId": workspace_id,
                    "table": "Perf",
                    "formula": formula,
                    "skuMemoryMb": sku_memory_mb,
                    "sku": sku,
                    "bucketMinutes": BUCKET_MINUTES,
                    "rawSamples": row.get("samples", 0),
                    "method": METHOD,
                },
            }
        )
        outcome = outcomes.setdefault(
            resource_id, {"sampleCount": 0, "formulas": Counter()}
        )
        outcome["sampleCount"] += 1
        outcome["formulas"][formula] += 1
    return samples, outcomes


def read_checkpoint(database: Any, workspace_id: str) -> datetime | None:
    with database.connect(read_only=True) as db:
        row = db.execute(
            """
            SELECT collected_through
            FROM telemetry_collection_checkpoints
            WHERE source = ? AND source_resource_id = ? AND stream = ?
            """,
            [SOURCE, workspace_id, STREAM],
        ).fetchone()
    return _utc(row[0]) if row and row[0] else None


def summarize_samples(
    database: Any,
    run_id: str,
    *,
    history_days: int,
    workspace_id: str,
) -> int:
    """Rolling summaries with LogicMonitor's coverage semantics.

    Coverage is distinct observed hour buckets over the governed history
    window, so a VM whose agent reported for two of fourteen days scores
    about 14% and stays out of right-sizing until the window matures.
    """
    from .database import utc_now

    cutoff = utc_now() - timedelta(days=history_days)
    with database.connect(read_only=True) as db:
        rows = db.execute(
            """
            SELECT resource_id, metric, any_value(unit),
                   min(observed_at), max(observed_at), count(*),
                   count(DISTINCT date_trunc('hour', observed_at)),
                   avg(value), quantile_cont(value, 0.95), max(value),
                   arg_max(value, observed_at),
                   arg_max(observed_at, observed_at),
                   string_agg(
                       DISTINCT json_extract_string(lineage_json, '$.formula'),
                       ','
                   ),
                   arg_max(
                       json_extract_string(lineage_json, '$.skuMemoryMb'),
                       observed_at
                   )
            FROM telemetry_metric_samples
            WHERE source = ?
              AND observed_at >= ?
            GROUP BY resource_id, metric
            """,
            [SOURCE, cutoff],
        ).fetchall()
    summaries = []
    for row in rows:
        formulas = sorted(
            item for item in str(row[12] or "").split(",") if item
        )
        summaries.append(
            {
                "resourceId": row[0],
                "source": SOURCE,
                "metric": row[1],
                "unit": row[2],
                "windowStart": row[3],
                "windowEnd": row[4],
                "sampleCount": row[5],
                "coveragePercent": min(
                    100.0, row[6] / max(1, history_days * 24) * 100
                ),
                "average": row[7],
                "p95": row[8],
                "maximum": row[9],
                "lastValue": row[10],
                "lastObservedAt": row[11],
                "aggregationMethod": (
                    f"Rolling {history_days}-day Log Analytics guest memory; "
                    f"{BUCKET_MINUTES}-minute averages, hour-bucket coverage."
                ),
                "lineage": {
                    "sourceSystem": "Log Analytics",
                    "workspaceId": workspace_id,
                    "table": "Perf",
                    "formulas": formulas,
                    "formulaLabels": [
                        FORMULA_LABELS.get(item, item) for item in formulas
                    ],
                    "skuMemoryMb": _float(row[13]),
                    "method": METHOD,
                    "coverageSemantics": (
                        "Distinct observed hourly buckets divided by the "
                        "governed history window."
                    ),
                },
            }
        )
    database.store_telemetry_summaries(run_id, summaries)
    return len(summaries)


def rightsizing_thresholds(settings: Any) -> dict[str, Any]:
    return {
        "minimum_window_days": settings.rightsizing_min_window_days,
        "minimum_coverage_percent": settings.rightsizing_min_coverage_percent,
        "idle_cpu_p95": settings.rightsizing_idle_cpu_p95,
        "idle_cpu_maximum": settings.rightsizing_idle_cpu_maximum,
        "idle_network_p95_bytes": settings.rightsizing_idle_network_p95_bytes,
        "review_cpu_p95": settings.rightsizing_review_cpu_p95,
        "memory_review_percent": settings.rightsizing_memory_review_percent,
        "cpu_disagreement_percent": settings.rightsizing_cpu_disagreement_percent,
    }


def _no_data_message() -> str:
    return (
        "No guest memory counters for this VM in the collected window "
        "(agent not reporting, VM deallocated, or not in the workspace)."
    )


def collect(
    database: Any,
    settings: Any,
    run_id: str,
    *,
    provider: Any,
    resolver: Any,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Collect, store, checkpoint and summarize; raises on a failed query.

    Windows are committed one at a time and the checkpoint advances after
    each, so a 403 or throttle on the third chunk of a backfill keeps the
    first two and resumes there next run.
    """
    from .database import utc_now

    workspace_id = provider.workspace_id
    now = now or utc_now()
    targets = {
        str(item["resourceId"]).lower(): item
        for item in database.telemetry_targets(100_000)
    }
    checkpoint = read_checkpoint(database, workspace_id)
    windows = plan_windows(
        checkpoint,
        now,
        backfill_days=settings.log_analytics_backfill_days,
        maximum_hours=settings.log_analytics_maximum_window_hours,
        chunk_hours=settings.log_analytics_chunk_hours,
    )
    outcomes: dict[str, dict[str, Any]] = {}
    sample_count = 0
    collected_through = checkpoint
    for start, end in windows:
        payload = provider.query(build_query(start, end))
        rows = parse_rows(payload)
        samples, window_outcomes = build_samples(
            rows, targets, resolver, workspace_id=workspace_id
        )
        database.store_telemetry_samples(run_id, samples)
        sample_count += len(samples)
        for resource_id, outcome in window_outcomes.items():
            merged = outcomes.setdefault(
                resource_id, {"sampleCount": 0, "formulas": Counter()}
            )
            merged["sampleCount"] += outcome["sampleCount"]
            merged["formulas"].update(outcome["formulas"])
        collected_through = end
        database.update_telemetry_checkpoint(
            workspace_id,
            end,
            status="succeeded",
            message=(
                f"Collected {len(samples):,} samples for "
                f"{len(window_outcomes):,} VMs through {end.isoformat()}."
            ),
            source=SOURCE,
            stream=STREAM,
        )

    # A run that found nothing new to collect (checkpoint already at the
    # current bucket) leaves the previous attempt rows in place rather than
    # marking every VM no_data for a window that was never queried.
    attempts = []
    for resource_id in (targets if windows else ()):
        outcome = outcomes.get(resource_id)
        if outcome:
            formula, _count = outcome["formulas"].most_common(1)[0]
            attempts.append(
                {
                    "resourceId": resource_id,
                    "source": SOURCE,
                    "status": "covered",
                    "metricCount": 1,
                    "message": (
                        f"{outcome['sampleCount']:,} {BUCKET_MINUTES}-minute guest "
                        f"memory samples; formula {FORMULA_LABELS.get(formula, formula)}."
                    ),
                }
            )
        else:
            attempts.append(
                {
                    "resourceId": resource_id,
                    "source": SOURCE,
                    "status": "no_data",
                    "metricCount": 0,
                    "message": _no_data_message(),
                }
            )
    database.store_telemetry_attempts(run_id, attempts)

    try:
        database.prune_telemetry_samples(settings.telemetry_sample_retention_days)
    except Exception as error:  # noqa: BLE001 - retention must not fail an import
        print(f"Telemetry sample retention deferred: {error}")

    summary_count = summarize_samples(
        database,
        run_id,
        history_days=settings.logicmonitor_metric_history_days,
        workspace_id=workspace_id,
    )
    formulas: Counter = Counter()
    for outcome in outcomes.values():
        formulas.update(outcome["formulas"])
    return {
        "targetCount": len(targets),
        "windowCount": len(windows),
        "sampleCount": sample_count,
        "coveredCount": len(outcomes),
        "summaryCount": summary_count,
        "collectedThrough": collected_through,
        "formulas": dict(formulas),
        "skuCatalogErrors": dict(getattr(resolver, "errors", {}) or {}),
    }


def run_log_analytics_memory_sync(
    database: Any,
    settings: Any,
    credential_factory: Callable[[], Any],
    *,
    provider_factory: Callable[[Any, str], Any] | None = None,
    resolver_factory: Callable[[Any], Any] | None = None,
) -> int:
    """WebJob entry point: one run under the singleton lease."""
    from .operational_store import SingletonLeaseUnavailable
    from filelock import Timeout

    workspace_id = str(settings.log_analytics_workspace_id or "").strip()
    if not workspace_id:
        print(
            "Log Analytics guest memory collection is off "
            "(FLUX_LOG_ANALYTICS_WORKSPACE_ID is empty)."
        )
        return 0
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
                resolver = (
                    resolver_factory(credential)
                    if resolver_factory
                    else VmSkuMemoryResolver(
                        credential, settings.azure_management_endpoint
                    )
                )
                result = collect(
                    database, settings, run_id, provider=provider, resolver=resolver
                )
                # Current telemetry views expose successful runs only;
                # publish the run before reconciling, as the other
                # collectors do, so right-sizing reads this run's summaries.
                database.finish_telemetry_run(
                    run_id, "succeeded", result["targetCount"], "Reconciling telemetry."
                )
                recommendation_count = database.compute_rightsizing_recommendations(
                    run_id, **rightsizing_thresholds(settings)
                )
                formula_text = ", ".join(
                    f"{FORMULA_LABELS.get(name, name)}: {count:,}"
                    for name, count in sorted(result["formulas"].items())
                )
                message = (
                    f"Collected {result['sampleCount']:,} guest memory samples "
                    f"for {result['coveredCount']:,} of {result['targetCount']:,} "
                    f"VMs over {result['windowCount']:,} window(s), published "
                    f"{result['summaryCount']:,} rolling summaries, and evaluated "
                    f"{recommendation_count:,} right-sizing records."
                )
                if formula_text:
                    message += f" Formulas: {formula_text}."
                if result["skuCatalogErrors"]:
                    first = next(iter(result["skuCatalogErrors"].items()))
                    message += (
                        f" {len(result['skuCatalogErrors']):,} SKU catalog lookups "
                        f"failed (committed-bytes fallback used); first: "
                        f"{first[0]}: {first[1][:200]}"
                    )
                database.finish_telemetry_run(
                    run_id, "succeeded", result["targetCount"], message
                )
                print(message)
                return 0
            except Exception as error:  # noqa: BLE001 - recorded on the run
                database.finish_telemetry_run(run_id, "failed", 0, str(error)[:500])
                print(str(error))
                return 1
    except (SingletonLeaseUnavailable, Timeout):
        print("Log Analytics guest memory collection is already running.")
        return 0

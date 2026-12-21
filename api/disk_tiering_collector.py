"""Azure collection for the disk tier-down analysis (docs/DISK-TIERING.md).

Two sources, both read with Flux's managed identity and no agent:

* Azure Resource Graph for the Premium SSD inventory (size, performance tier,
  provisioned IOPS and MB/s, disk state) and the VM storage profiles that map
  each disk to its VM and LUN.
* Azure Monitor platform metrics through the regional ``metrics:getBatch``
  API, as ``api/telemetry.py``'s AzureMonitorProvider does for VMs: up to 50
  resources of one subscription, region and namespace per call.

Metrics are requested at 5-minute grain (PT5M). Azure reports the same value
for "average" and "maximum" on composite disk metrics at every grain, so an
hourly query carries no peak; the busiest 5-minute value in each hour is the
hourly peak. Requests ask for both aggregations, so VM latency and queue depth,
which do report a distinct maximum, keep it for their spike percentiles. Each hour is stored as its mean, its peak and its sample count,
which is enough for the workbook's statistics (mean of 5-minute averages, P95
of hourly peaks, max) at a small fraction of the raw rows.

Everything that talks to Azure takes an injectable ``transport`` so tests run
against fake responses in the documented API shapes.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import quote, urlencode
from urllib.request import Request

from .disk_tiering import ATTACHED, RESERVED, disk_group
from .telemetry import _request_json

Transport = Callable[[Request], dict[str, Any]]

METRICS_API_VERSION = "2023-10-01"
METRICS_SCOPE = "https://metrics.monitor.azure.com/.default"
DISK_NAMESPACE = "microsoft.compute/disks"
VM_NAMESPACE = "microsoft.compute/virtualmachines"
MAX_BATCH_SIZE = 50
INTERVAL = "PT5M"
BYTES_PER_MIB = 1024 * 1024
# A VM can present up to 64 data disk LUNs; the dimension split returns only
# the top N series without an explicit top.
LUN_TOP = 100
OS_DISK_LUN = "os"

# REST metric name -> stored column prefix. Bytes are stored as MiB/s.
DISK_METRICS: dict[str, str] = {
    "Composite Disk Read Operations/sec": "read_iops",
    "Composite Disk Write Operations/sec": "write_iops",
    "Composite Disk Read Bytes/sec": "read_mbps",
    "Composite Disk Write Bytes/sec": "write_mbps",
}
_BYTE_COLUMNS = frozenset({"read_mbps", "write_mbps"})
# Latency and queue depth exist only per LUN on the VM, as one combined
# read+write figure, and only while the VM runs.
DATA_DISK_METRICS: dict[str, str] = {
    "Data Disk Latency": "latency",
    "Data Disk Queue Depth": "queue",
}
OS_DISK_METRICS: dict[str, str] = {
    "OS Disk Latency": "latency",
    "OS Disk Queue Depth": "queue",
}

MINIMUM_RETENTION_DAYS = 35

_CONFIG_ENV = {
    "backfill_days": "FLUX_DISK_TIER_BACKFILL_DAYS",
    "retention_days": "FLUX_DISK_TIER_RETENTION_DAYS",
    "max_window_hours": "FLUX_DISK_TIER_MAX_WINDOW_HOURS",
    "max_calls": "FLUX_DISK_TIER_MAX_CALLS",
    "max_seconds": "FLUX_DISK_TIER_MAX_SECONDS",
    "lag_minutes": "FLUX_DISK_TIER_LAG_MINUTES",
    "overlap_hours": "FLUX_DISK_TIER_OVERLAP_HOURS",
}


@dataclass(frozen=True)
class CollectionConfig:
    backfill_days: int = 30
    retention_days: int = MINIMUM_RETENTION_DAYS
    max_window_hours: int = 24
    max_calls: int = 1500
    max_seconds: int = 2700
    lag_minutes: int = 20
    overlap_hours: int = 1

    def normalized(self) -> "CollectionConfig":
        retention = max(MINIMUM_RETENTION_DAYS, int(self.retention_days))
        return CollectionConfig(
            backfill_days=min(max(1, int(self.backfill_days)), retention),
            retention_days=retention,
            max_window_hours=min(max(1, int(self.max_window_hours)), 72),
            max_calls=max(1, int(self.max_calls)),
            max_seconds=max(60, int(self.max_seconds)),
            lag_minutes=min(max(0, int(self.lag_minutes)), 180),
            overlap_hours=min(max(0, int(self.overlap_hours)), 6),
        )

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "CollectionConfig":
        env = os.environ if environ is None else environ
        values: dict[str, int] = {}
        for name, variable in _CONFIG_ENV.items():
            raw = str(env.get(variable, "") or "").strip()
            if not raw:
                continue
            try:
                values[name] = int(raw)
            except ValueError:
                continue
        return cls(**values).normalized()


# -- time ------------------------------------------------------------------------


def to_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def floor_hour(value: datetime) -> datetime:
    return to_utc(value).replace(minute=0, second=0, microsecond=0)


def parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return to_utc(value)
    text = str(value or "").strip()
    if not text:
        return None
    text = text.replace("Z", "+00:00")
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        return to_utc(datetime.fromisoformat(text))
    except ValueError:
        return None


def iso_z(value: datetime) -> str:
    return to_utc(value).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def collection_end(now: datetime, config: CollectionConfig) -> datetime:
    """Exclusive end of complete hours old enough for metrics to have landed."""
    return floor_hour(to_utc(now) - timedelta(minutes=config.lag_minutes))


# -- rollups ---------------------------------------------------------------------


def rollup_hourly(
    points: Iterable[tuple[Any, ...]],
) -> dict[datetime, tuple[float, float, int]]:
    """5-minute points -> {hour: (mean, peak, sample count)}.

    Each point is (timestamp, average) or (timestamp, average, maximum). The
    mean and count read the 5-minute averages; the peak is the busiest
    5-minute maximum, falling back to the average where none was returned.
    Composite disk metrics report maximum == average; VM latency and queue
    depth carry a distinct maximum, which their spike percentiles need.
    """
    averages: dict[datetime, list[float]] = defaultdict(list)
    peaks: dict[datetime, float] = {}
    for point in points:
        observed = point[0]
        average = _finite(point[1])
        if observed is None or average is None:
            continue
        maximum = _finite(point[2]) if len(point) > 2 else None
        hour = floor_hour(observed)
        averages[hour].append(average)
        peak = average if maximum is None else max(average, maximum)
        peaks[hour] = max(peaks.get(hour, peak), peak)
    return {
        hour: (sum(values) / len(values), peaks[hour], len(values))
        for hour, values in averages.items()
    }


def _finite(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) else number


def _key(value: Any) -> str:
    return str(value or "").strip().lower()


def _metric_name(metric: Mapping[str, Any]) -> str:
    name = metric.get("name")
    if isinstance(name, Mapping):
        return str(name.get("value") or "")
    return str(name or "")


def _points(series: Mapping[str, Any]) -> list[tuple[datetime | None, Any, Any]]:
    """(timestamp, average, maximum) for each point of one time series."""
    return [
        (
            parse_time(point.get("timeStamp") or point.get("timestamp")),
            point.get("average"),
            point.get("maximum"),
        )
        for point in series.get("data") or []
        if isinstance(point, Mapping)
    ]


def _dimensions(series: Mapping[str, Any]) -> dict[str, str]:
    values: dict[str, str] = {}
    for item in series.get("metadatavalues") or series.get("metadataValues") or []:
        if not isinstance(item, Mapping):
            continue
        name = item.get("name")
        if isinstance(name, Mapping):
            name = name.get("value")
        values[_key(name)] = str(item.get("value") if item.get("value") is not None else "")
    return values


def _results_by_resource(payload: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    return {
        _key(result.get("resourceid") or result.get("resourceId")): result
        for result in payload.get("values") or []
        if isinstance(result, Mapping)
    }


def _metric_error(metric: Mapping[str, Any]) -> str:
    code = str(metric.get("errorCode") or "Success")
    if code.lower() == "success":
        return ""
    return str(metric.get("errorMessage") or code)[:300]


@dataclass
class BatchOutcome:
    rows: list[dict[str, Any]] = field(default_factory=list)
    # Targets whose window may be checkpointed (data or a clean "no data").
    succeeded: list[str] = field(default_factory=list)
    empty: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def parse_disk_batch(payload: Mapping[str, Any], disk_ids: Iterable[str]) -> BatchOutcome:
    """Composite disk metrics for one getBatch response -> hourly rows per disk."""
    outcome = BatchOutcome()
    columns_by_metric = {_key(name): column for name, column in DISK_METRICS.items()}
    results = _results_by_resource(payload)
    for disk_id in disk_ids:
        result = results.get(_key(disk_id))
        if result is None:
            outcome.failed[disk_id] = "Azure Monitor returned no result for this disk."
            continue
        metrics = [item for item in result.get("value") or [] if isinstance(item, Mapping)]
        hourly: dict[datetime, dict[str, tuple[float, float, int]]] = defaultdict(dict)
        errors: list[str] = []
        for metric in metrics:
            error = _metric_error(metric)
            if error:
                errors.append(error)
                continue
            column = columns_by_metric.get(_key(_metric_name(metric)))
            if column is None:
                continue
            scale = 1 / BYTES_PER_MIB if column in _BYTE_COLUMNS else 1.0
            points = [
                (
                    observed,
                    None if _finite(average) is None else float(average) * scale,
                    None if _finite(maximum) is None else float(maximum) * scale,
                )
                for series in metric.get("timeseries") or []
                for observed, average, maximum in _points(series)
            ]
            for hour, stats in rollup_hourly(points).items():
                hourly[hour][column] = stats
        if errors and not hourly and len(errors) >= len(metrics):
            outcome.failed[disk_id] = errors[0]
            continue
        if errors:
            outcome.warnings.append(f"{disk_id}: {errors[0]}")
        outcome.succeeded.append(disk_id)
        if not hourly:
            outcome.empty.append(disk_id)
        for hour in sorted(hourly):
            columns = hourly[hour]
            row: dict[str, Any] = {
                "disk_id": _key(disk_id),
                "hour_start": hour,
                "samples": max(stats[2] for stats in columns.values()),
            }
            for column in DISK_METRICS.values():
                stats = columns.get(column)
                row[f"{column}_avg"] = stats[0] if stats else None
                row[f"{column}_peak"] = stats[1] if stats else None
            outcome.rows.append(row)
    return outcome


def parse_lun_batch(
    payload: Mapping[str, Any],
    vm_ids: Iterable[str],
    lun_map: Mapping[str, Mapping[str, str]],
    metric_columns: Mapping[str, str],
    *,
    os_disk: bool,
) -> BatchOutcome:
    """VM latency/queue metrics -> hourly rows for the Premium disk on each LUN."""
    outcome = BatchOutcome()
    columns_by_metric = {_key(name): column for name, column in metric_columns.items()}
    results = _results_by_resource(payload)
    for vm_id in vm_ids:
        vm_key = _key(vm_id)
        result = results.get(vm_key)
        if result is None:
            outcome.failed[vm_id] = "Azure Monitor returned no result for this VM."
            continue
        luns = lun_map.get(vm_key) or {}
        metrics = [item for item in result.get("value") or [] if isinstance(item, Mapping)]
        cells: dict[tuple[str, str], dict[datetime, dict[str, tuple[float, float, int]]]] = defaultdict(
            lambda: defaultdict(dict)
        )
        errors: list[str] = []
        for metric in metrics:
            error = _metric_error(metric)
            if error:
                errors.append(error)
                continue
            column = columns_by_metric.get(_key(_metric_name(metric)))
            if column is None:
                continue
            for series in metric.get("timeseries") or []:
                lun = OS_DISK_LUN if os_disk else _dimensions(series).get("lun", "")
                disk_id = luns.get(lun)
                if not disk_id:
                    continue
                for hour, stats in rollup_hourly(_points(series)).items():
                    cells[(disk_id, lun)][hour][column] = stats
        if errors and not cells and len(errors) >= len(metrics):
            outcome.failed[vm_id] = errors[0]
            continue
        if errors:
            outcome.warnings.append(f"{vm_id}: {errors[0]}")
        outcome.succeeded.append(vm_id)
        if not cells:
            outcome.empty.append(vm_id)
        for (disk_id, lun), hours in sorted(cells.items()):
            for hour in sorted(hours):
                columns = hours[hour]
                latency = columns.get("latency")
                queue = columns.get("queue")
                outcome.rows.append(
                    {
                        "disk_id": _key(disk_id),
                        "vm_id": vm_key,
                        "lun": lun,
                        "hour_start": hour,
                        "samples": max(stats[2] for stats in columns.values()),
                        "latency_avg": latency[0] if latency else None,
                        "latency_peak": latency[1] if latency else None,
                        "queue_avg": queue[0] if queue else None,
                        "queue_peak": queue[1] if queue else None,
                    }
                )
    return outcome


def merge_outcomes(first: BatchOutcome, second: BatchOutcome) -> BatchOutcome:
    """Both halves of a VM's LUN collection must succeed to checkpoint it."""
    failed = {**first.failed, **second.failed}
    succeeded = [item for item in first.succeeded if item in set(second.succeeded) and item not in failed]
    rows = [
        row
        for row in (*first.rows, *second.rows)
        if row["vm_id"] in {_key(item) for item in succeeded}
    ]
    with_rows = {row["vm_id"] for row in rows}
    return BatchOutcome(
        rows=rows,
        succeeded=succeeded,
        empty=[item for item in succeeded if _key(item) not in with_rows],
        failed=failed,
        warnings=[*first.warnings, *second.warnings],
    )


# -- planning --------------------------------------------------------------------


@dataclass(frozen=True)
class MetricBatch:
    subscription_id: str
    region: str
    start: datetime
    end: datetime
    ids: tuple[str, ...]


def target_windows(
    checkpoint: datetime | None, end: datetime, config: CollectionConfig
) -> list[tuple[datetime, datetime]]:
    """Consecutive hour-aligned windows from a target's checkpoint to ``end``.

    A new target backfills ``backfill_days``; a known one re-collects
    ``overlap_hours`` before its checkpoint so late-landing points replace the
    earlier partial hour. Nothing older than the retention window is fetched.
    """
    end = floor_hour(end)
    earliest = end - timedelta(days=config.retention_days)
    if checkpoint is None:
        start = end - timedelta(days=config.backfill_days)
    else:
        start = floor_hour(checkpoint) - timedelta(hours=config.overlap_hours)
    start = max(start, earliest)
    windows: list[tuple[datetime, datetime]] = []
    cursor = start
    while cursor < end:
        window_end = min(cursor + timedelta(hours=config.max_window_hours), end)
        windows.append((cursor, window_end))
        cursor = window_end
    return windows


def plan_rounds(
    targets: Iterable[Mapping[str, str]],
    checkpoints: Mapping[str, datetime],
    end: datetime,
    config: CollectionConfig,
) -> list[list[MetricBatch]]:
    """Round r holds every target's r-th window, batched by subscription and region.

    Rounds run in order, so a target's checkpoint only ever moves forward over
    contiguous data.
    """
    plans: dict[str, tuple[str, str, list[tuple[datetime, datetime]]]] = {}
    for target in targets:
        identifier = _key(target.get("id"))
        if not identifier or identifier in plans:
            continue
        plans[identifier] = (
            _key(target.get("subscriptionId")),
            _key(target.get("region")).replace(" ", ""),
            target_windows(checkpoints.get(identifier), end, config),
        )
    depth = max((len(windows) for _, _, windows in plans.values()), default=0)
    rounds: list[list[MetricBatch]] = []
    for index in range(depth):
        groups: dict[tuple[str, str, datetime, datetime], list[str]] = defaultdict(list)
        for identifier, (subscription, region, windows) in plans.items():
            if index < len(windows):
                start, stop = windows[index]
                groups[(subscription, region, start, stop)].append(identifier)
        batches = [
            MetricBatch(subscription, region, start, stop, tuple(ids[offset : offset + MAX_BATCH_SIZE]))
            for (subscription, region, start, stop), ids in sorted(groups.items())
            for offset in range(0, len(ids), MAX_BATCH_SIZE)
        ]
        rounds.append(batches)
    return rounds


# -- clients ---------------------------------------------------------------------


class TokenCache:
    def __init__(self, credential: Any, scope: str):
        self.credential = credential
        self.scope = scope
        self._token = ""
        self._expires_at = 0.0

    def token(self) -> str:
        now = time.time()
        if not self._token or now >= self._expires_at - 300:
            access = self.credential.get_token(self.scope)
            self._token = str(access.token)
            expires = getattr(access, "expires_on", None)
            try:
                self._expires_at = float(expires) if expires else now + 1800
            except (TypeError, ValueError):
                self._expires_at = now + 1800
        return self._token


DISK_INVENTORY_QUERY = r"""
Resources
| where type =~ 'microsoft.compute/disks'
| extend skuName = tostring(sku.name)
| where skuName in~ ('Premium_LRS', 'Premium_ZRS')
| project
    diskId = tolower(id), name, subscriptionId = tolower(subscriptionId),
    resourceGroup, region = tolower(location), skuName,
    sizeGib = todouble(properties.diskSizeGB),
    tier = tostring(properties.tier),
    provisionedIops = todouble(properties.diskIOPSReadWrite),
    provisionedMbps = todouble(properties.diskMBpsReadWrite),
    diskState = tostring(properties.diskState),
    burstingEnabled = tobool(properties.burstingEnabled),
    managedBy = tolower(tostring(managedBy)),
    tags
| order by subscriptionId asc, name asc
""".strip()

VM_STORAGE_QUERY = r"""
Resources
| where type =~ 'microsoft.compute/virtualmachines'
| project
    vmId = tolower(id), vmName = name, subscriptionId = tolower(subscriptionId),
    region = tolower(location),
    powerState = tostring(properties.extended.instanceView.powerState.code),
    osDiskId = tolower(tostring(properties.storageProfile.osDisk.managedDisk.id)),
    dataDisks = properties.storageProfile.dataDisks
| order by subscriptionId asc, vmName asc
""".strip()


class ResourceGraphClient:
    API_VERSION = "2024-04-01"
    MAX_SUBSCRIPTIONS = 1000

    def __init__(
        self,
        credential: Any,
        management_endpoint: str = "https://management.azure.com",
        *,
        transport: Transport | None = None,
        page_size: int = 1000,
    ):
        self.endpoint = management_endpoint.rstrip("/")
        self.tokens = TokenCache(credential, f"{self.endpoint}/.default")
        self.transport = transport or (lambda request: _request_json(request, timeout=120))
        self.page_size = page_size

    def query(self, subscription_ids: Iterable[str], query: str) -> list[dict[str, Any]]:
        ids = sorted({str(item).strip() for item in subscription_ids if str(item or "").strip()})
        url = (
            f"{self.endpoint}/providers/Microsoft.ResourceGraph/resources"
            f"?api-version={self.API_VERSION}"
        )
        rows: list[dict[str, Any]] = []
        for offset in range(0, len(ids), self.MAX_SUBSCRIPTIONS):
            chunk = ids[offset : offset + self.MAX_SUBSCRIPTIONS]
            skip_token = ""
            seen: set[str] = set()
            while True:
                options: dict[str, Any] = {"resultFormat": "objectArray", "$top": self.page_size}
                if skip_token:
                    options["$skipToken"] = skip_token
                request = Request(
                    url,
                    data=json.dumps(
                        {"subscriptions": chunk, "query": query, "options": options},
                        separators=(",", ":"),
                    ).encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {self.tokens.token()}",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                    method="POST",
                )
                payload = self.transport(request)
                data = payload.get("data") or []
                if isinstance(data, Mapping):
                    columns = [str(column.get("name")) for column in data.get("columns") or []]
                    data = [dict(zip(columns, row)) for row in data.get("rows") or []]
                rows.extend(item for item in data if isinstance(item, dict))
                skip_token = str(payload.get("$skipToken") or "")
                if not skip_token or skip_token in seen:
                    break
                seen.add(skip_token)
        return rows


class MetricsBatchClient:
    def __init__(self, credential: Any, *, transport: Transport | None = None):
        self.tokens = TokenCache(credential, METRICS_SCOPE)
        self.transport = transport or (
            lambda request: _request_json(request, timeout=60, retries=3)
        )
        self.calls = 0

    def _post(
        self,
        batch: MetricBatch,
        namespace: str,
        metric_names: Iterable[str],
        *,
        lun_filter: bool = False,
    ) -> dict[str, Any]:
        params = {
            "api-version": METRICS_API_VERSION,
            "metricnamespace": namespace,
            "metricnames": ",".join(metric_names),
            "starttime": iso_z(batch.start),
            "endtime": iso_z(batch.end),
            "interval": INTERVAL,
            "aggregation": "average,maximum",
        }
        if lun_filter:
            params["filter"] = "LUN eq '*'"
            params["top"] = str(LUN_TOP)
        url = (
            f"https://{batch.region}.metrics.monitor.azure.com/subscriptions/"
            f"{quote(batch.subscription_id, safe='')}/metrics:getBatch?{urlencode(params)}"
        )
        request = Request(
            url,
            data=json.dumps({"resourceids": list(batch.ids)}).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.tokens.token()}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        self.calls += 1
        return self.transport(request)

    def fetch_disk_io(self, batch: MetricBatch) -> BatchOutcome:
        if not batch.subscription_id or not batch.region:
            return BatchOutcome(
                failed={
                    item: "A subscription ID and Azure region are required for batch metrics."
                    for item in batch.ids
                }
            )
        payload = self._post(batch, DISK_NAMESPACE, DISK_METRICS)
        return parse_disk_batch(payload, batch.ids)

    def fetch_luns(
        self, batch: MetricBatch, lun_map: Mapping[str, Mapping[str, str]]
    ) -> BatchOutcome:
        if not batch.subscription_id or not batch.region:
            return BatchOutcome(
                failed={
                    item: "A subscription ID and Azure region are required for batch metrics."
                    for item in batch.ids
                }
            )
        data_disks = self._post(batch, VM_NAMESPACE, DATA_DISK_METRICS, lun_filter=True)
        os_disks = self._post(batch, VM_NAMESPACE, OS_DISK_METRICS)
        return merge_outcomes(
            parse_lun_batch(data_disks, batch.ids, lun_map, DATA_DISK_METRICS, os_disk=False),
            parse_lun_batch(os_disks, batch.ids, lun_map, OS_DISK_METRICS, os_disk=True),
        )


# -- inventory -------------------------------------------------------------------


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip().startswith("{"):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _lun_text(value: Any) -> str | None:
    if value is None or value == "":
        return None
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return str(value)


def normalize_inventory(
    disk_rows: Iterable[Mapping[str, Any]],
    vm_rows: Iterable[Mapping[str, Any]],
    subscription_labels: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Join Premium SSD disks to their VM and LUN from the VM storage profiles."""
    labels = {_key(key): str(value) for key, value in (subscription_labels or {}).items()}
    vms: dict[str, Mapping[str, Any]] = {}
    attachments: dict[str, tuple[str, str | None]] = {}
    for vm in vm_rows:
        vm_id = _key(vm.get("vmId") or vm.get("id"))
        if not vm_id:
            continue
        vms[vm_id] = vm
        os_disk = _key(vm.get("osDiskId"))
        if os_disk:
            attachments[os_disk] = (vm_id, OS_DISK_LUN)
        for data_disk in _as_list(vm.get("dataDisks")):
            if not isinstance(data_disk, Mapping):
                continue
            managed = data_disk.get("managedDisk")
            disk_id = _key(managed.get("id")) if isinstance(managed, Mapping) else ""
            lun = _lun_text(data_disk.get("lun"))
            if disk_id and lun is not None:
                attachments[disk_id] = (vm_id, lun)
    disks: list[dict[str, Any]] = []
    for row in disk_rows:
        disk_id = _key(row.get("diskId") or row.get("id"))
        if not disk_id:
            continue
        managed_by = _key(row.get("managedBy"))
        vm_id, lun = attachments.get(disk_id, (managed_by, None))
        vm = vms.get(vm_id) if vm_id else None
        subscription_id = _key(row.get("subscriptionId"))
        tags = _as_dict(row.get("tags"))
        name = str(row.get("name") or "")
        state = str(row.get("diskState") or "")
        disks.append(
            {
                "diskId": disk_id,
                "name": name,
                "subscriptionId": subscription_id,
                "subscriptionName": labels.get(subscription_id, ""),
                "resourceGroup": str(row.get("resourceGroup") or ""),
                "region": _key(row.get("region") or row.get("location")).replace(" ", ""),
                "skuName": str(row.get("skuName") or ""),
                "sizeGib": row.get("sizeGib"),
                "tier": str(row.get("tier") or ""),
                "provisionedIops": row.get("provisionedIops"),
                "provisionedMbps": row.get("provisionedMbps"),
                "diskState": state,
                "burstingEnabled": bool(row.get("burstingEnabled")),
                "managedBy": managed_by,
                "vmId": vm_id or "",
                "vmName": str((vm or {}).get("vmName") or (vm_id.rsplit("/", 1)[-1] if vm_id else "")),
                "vmPowerState": str((vm or {}).get("powerState") or ""),
                "vmSubscriptionId": _key((vm or {}).get("subscriptionId")) or subscription_id,
                "vmRegion": _key((vm or {}).get("region")).replace(" ", ""),
                "lun": lun,
                "isOsDisk": lun == OS_DISK_LUN,
                "tags": tags,
                "group": disk_group(state, name, tags),
            }
        )
    return disks


def fetch_inventory(
    client: ResourceGraphClient,
    subscription_ids: Iterable[str],
    subscription_labels: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    ids = list(subscription_ids)
    return normalize_inventory(
        client.query(ids, DISK_INVENTORY_QUERY),
        client.query(ids, VM_STORAGE_QUERY),
        subscription_labels,
    )


def disk_targets(disks: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    return [
        {"id": disk["diskId"], "subscriptionId": disk["subscriptionId"], "region": disk["region"]}
        for disk in disks
    ]


def lun_targets(
    disks: Iterable[Mapping[str, Any]],
) -> tuple[list[dict[str, str]], dict[str, dict[str, str]]]:
    """VMs with a Premium disk attached or reserved, and their LUN -> disk map."""
    targets: dict[str, dict[str, str]] = {}
    lun_map: dict[str, dict[str, str]] = defaultdict(dict)
    for disk in disks:
        if disk.get("group") not in (ATTACHED, RESERVED) or not disk.get("vmId") or disk.get("lun") is None:
            continue
        vm_id = _key(disk["vmId"])
        lun_map[vm_id][str(disk["lun"])] = disk["diskId"]
        targets[vm_id] = {
            "id": vm_id,
            "subscriptionId": disk.get("vmSubscriptionId") or disk["subscriptionId"],
            "region": disk.get("vmRegion") or disk["region"],
        }
    return list(targets.values()), {key: dict(value) for key, value in lun_map.items()}

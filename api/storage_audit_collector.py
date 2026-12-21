"""Azure collection for the dormant storage audit (docs/DORMANT-STORAGE.md).

Read-only. Three sources, all with Flux's managed identity:

* **Resource Graph** for the inventory (storage accounts, unattached disks,
  snapshots, vaults, workspaces) and for the references that keep a resource
  alive -- VM boot-diagnostics URIs above all.
* **Azure Monitor** for capacity in each of an account's four services and
  for transaction counts, through the same regional ``metrics:getBatch``
  endpoint ``disk_tiering_collector`` uses.
* Nothing else: container and table *names* would need a data-plane key, so
  provenance is inferred from what the metrics and references already say,
  and the report states when a name-level check is still outstanding.

Every Azure call takes an injectable ``transport`` so tests run against fake
responses in the documented shapes.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping
from urllib.request import Request

from urllib.parse import quote, urlencode
import json

from .disk_tiering_collector import METRICS_API_VERSION, METRICS_SCOPE, ResourceGraphClient, TokenCache, Transport
from .telemetry import _request_json

STORAGE_TYPE = "microsoft.storage/storageaccounts"
DISK_TYPE = "microsoft.compute/disks"
SNAPSHOT_TYPE = "microsoft.compute/snapshots"
RESTORE_POINT_COLLECTION_TYPE = "microsoft.compute/restorepointcollections"
VAULT_TYPE = "microsoft.recoveryservices/vaults"
WORKSPACE_TYPE = "microsoft.operationalinsights/workspaces"

# One query per class, single-line: Resource Graph truncates a multi-line
# string passed through some clients, and the aggregations do not survive.
ACCOUNTS_QUERY = (
    "Resources | where type =~ 'microsoft.storage/storageaccounts' "
    "| project id, name, subscriptionId = tolower(subscriptionId), resourceGroup, location, "
    "sku = tostring(sku.name), kind, created = tostring(properties.creationTime), "
    "accessTier = tostring(properties.accessTier), tags"
)
UNATTACHED_DISKS_QUERY = (
    "Resources | where type =~ 'microsoft.compute/disks' | where isnull(managedBy) or managedBy == '' "
    "| project id, name, subscriptionId = tolower(subscriptionId), resourceGroup, location, "
    "sku = tostring(sku.name), sizeGiB = toint(properties.diskSizeGB), "
    "created = tostring(properties.timeCreated), diskState = tostring(properties.diskState)"
)
VM_NAMES_QUERY = (
    "Resources | where type =~ 'microsoft.compute/virtualmachines' "
    "| project name = tolower(name), id = tolower(id), "
    "bootDiagnostics = tolower(tostring(properties.diagnosticsProfile.bootDiagnostics.storageUri))"
)
VAULTS_QUERY = (
    "Resources | where type =~ 'microsoft.recoveryservices/vaults' "
    "| project id, name, subscriptionId = tolower(subscriptionId), resourceGroup, location, "
    "sku = tostring(sku.name)"
)
SNAPSHOTS_QUERY = (
    "Resources | where type =~ 'microsoft.compute/snapshots' "
    "| project id, name, subscriptionId = tolower(subscriptionId), resourceGroup, location, "
    "sku = tostring(sku.name), sizeGiB = toint(properties.diskSizeGB), "
    "created = tostring(properties.timeCreated), incremental = tobool(properties.incremental), "
    "sourceId = tolower(tostring(properties.creationData.sourceResourceId)), tags"
)
RESTORE_POINT_COLLECTIONS_QUERY = (
    "Resources | where type =~ 'microsoft.compute/restorepointcollections' "
    "| project id, name, subscriptionId = tolower(subscriptionId), resourceGroup, location, "
    "sourceId = tolower(tostring(properties.source.id)), tags"
)
# Every managed disk and snapshot id, so a snapshot can be checked against
# its source (a snapshot can also be taken from another snapshot).
DISK_IDS_QUERY = (
    "Resources | where type in~ ('microsoft.compute/disks', 'microsoft.compute/snapshots') "
    "| project id = tolower(id)"
)
WORKSPACES_QUERY = (
    "Resources | where type =~ 'microsoft.operationalinsights/workspaces' "
    "| project id, name, subscriptionId = tolower(subscriptionId), resourceGroup, location, "
    "sku = tostring(properties.sku.name), retention = toint(properties.retentionInDays)"
)

CAPACITY_NAMESPACES: tuple[tuple[str, str, str], ...] = (
    ("blobServices/default", "microsoft.storage/storageaccounts/blobservices", "BlobCapacity"),
    ("tableServices/default", "microsoft.storage/storageaccounts/tableservices", "TableCapacity"),
    ("queueServices/default", "microsoft.storage/storageaccounts/queueservices", "QueueCapacity"),
    ("fileServices/default", "microsoft.storage/storageaccounts/fileservices", "FileCapacity"),
)
ACCOUNT_NAMESPACE = "microsoft.storage/storageaccounts"
GIB = 1024 ** 3


@dataclass
class Collection:
    """What the collector found, before classification."""

    accounts: list[dict[str, Any]] = field(default_factory=list)
    disks: list[dict[str, Any]] = field(default_factory=list)
    vaults: list[dict[str, Any]] = field(default_factory=list)
    workspaces: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    calls: int = 0

    def record_error(self, context: str, error: Exception) -> None:
        self.errors.append(f"{context}: {type(error).__name__}: {str(error)[:200]}")


def normalize(value: str) -> str:
    """Lower-case alphanumerics only: how disk and VM names are compared.

    Site Recovery writes ``asrseeddisk-<vm8>-<vm8>-<guid>`` with hyphens in
    the VM name replaced by underscores and the name truncated to 8
    characters, so a literal comparison finds nothing (2026-09-20: 587 of
    605 unattached disks looked orphaned and were not).
    """
    return "".join(character for character in str(value or "").lower() if character.isalnum())


def source_vm_token(disk_name: str) -> str:
    """The VM name a replica or seed disk was made from, normalized."""
    name = str(disk_name or "")
    lowered = name.lower()
    if lowered.startswith("asrseeddisk-"):
        parts = name.split("-")
        return normalize(parts[1]) if len(parts) > 1 else ""
    for suffix in ("-asrreplica",):
        if lowered.endswith(suffix):
            name = name[: -len(suffix)]
            break
    for marker in ("-osdisk", "_osdisk", "-datadisk", "_datadisk", "_disk", "-disk"):
        index = name.lower().find(marker)
        if index > 0:
            name = name[:index]
            break
    return normalize(name)


def match_source_vm(token: str, vm_names: Iterable[str]) -> str:
    """The first VM whose normalized name matches the token, or ''."""
    if len(token) < 5:
        return ""
    for name in vm_names:
        normalized = normalize(name)
        if normalized.startswith(token) or token.startswith(normalized):
            return name
    return ""


def collect_inventory(arg: ResourceGraphClient, subscription_ids: Iterable[str], collection: Collection) -> dict[str, Any]:
    """Resource Graph inventory for every class in scope."""
    ids = list(subscription_ids)
    result: dict[str, Any] = {}
    for key, query in (
        ("accounts", ACCOUNTS_QUERY),
        ("disks", UNATTACHED_DISKS_QUERY),
        ("vms", VM_NAMES_QUERY),
        ("vaults", VAULTS_QUERY),
        ("workspaces", WORKSPACES_QUERY),
        ("snapshots", SNAPSHOTS_QUERY),
        ("restorePointCollections", RESTORE_POINT_COLLECTIONS_QUERY),
        ("diskIds", DISK_IDS_QUERY),
    ):
        try:
            result[key] = [dict(row) for row in arg.query(ids, query)]
            collection.calls += 1
        except Exception as error:  # noqa: BLE001 - one class degrades, the rest stand
            collection.record_error(f"Resource Graph {key}", error)
            # None for the source lists: an unread list must never read as
            # "every source is gone", which would call everything dormant.
            result[key] = None if key in ("diskIds", "vms") else []
    return result


# Protected items per Recovery Services vault, in one query across every
# subscription. Resource Graph returns only vaults that have items, so a vault
# absent from a successful result has none. ``stale`` counts items whose last
# backup is missing or older than 14 days.
VAULT_ITEMS_QUERY = (
    "RecoveryServicesResources "
    "| where type =~ 'microsoft.recoveryservices/vaults/backupfabrics/protectioncontainers/protecteditems' "
    "| extend vaultId = tolower(tostring(split(id, '/backupFabrics/')[0])), "
    "lastBackup = todatetime(properties.lastBackupTime) "
    "| summarize items = count(), stale = countif(isnull(lastBackup) or lastBackup < ago(14d)), "
    "stopped = countif(tostring(properties.protectionState) =~ 'ProtectionStopped') by vaultId"
)
# Site Recovery replicated machines per vault. A DR vault holds these, not
# backup items; counting only backup items called every Site Recovery vault
# dormant, including ones replicating dozens of production VMs (2026-09-23).
VAULT_REPLICATION_QUERY = (
    "RecoveryServicesResources "
    "| where type =~ 'microsoft.recoveryservices/vaults/replicationfabrics/replicationprotectioncontainers/replicationprotecteditems' "
    "| extend vaultId = tolower(tostring(split(id, '/replicationFabrics/')[0])), "
    "health = tostring(properties.replicationHealth) "
    "| summarize replicated = count(), unhealthy = countif(health !~ 'Normal') by vaultId"
)


def vault_item_counts(
    arg: ResourceGraphClient, subscription_ids: Iterable[str], collection: Collection
) -> dict[str, dict[str, int]] | None:
    """vault id -> {items, stale}; None when the counts could not be read.

    None is not "no items": the first version passed nothing here, and every
    Recovery Services vault, including the production backup vaults with
    hundreds of protected VMs and databases, was reported dormant (2026-09-23).
    """
    ids = list(subscription_ids)
    try:
        rows = [dict(row) for row in arg.query(ids, VAULT_ITEMS_QUERY)]
        collection.calls += 1
        replication = [dict(row) for row in arg.query(ids, VAULT_REPLICATION_QUERY)]
        collection.calls += 1
    except Exception as error:  # noqa: BLE001 - vaults become "not measured", never dormant
        collection.record_error("Resource Graph vault items", error)
        return None
    counts: dict[str, dict[str, int]] = {}
    for row in rows:
        vault_id = str(row.get("vaultId") or "").lower()
        if vault_id:
            counts.setdefault(vault_id, {"items": 0, "stale": 0, "replicated": 0, "unhealthy": 0}).update(
                items=int(row.get("items") or 0), stale=int(row.get("stale") or 0), stopped=int(row.get("stopped") or 0)
            )
    for row in replication:
        vault_id = str(row.get("vaultId") or "").lower()
        if vault_id:
            counts.setdefault(vault_id, {"items": 0, "stale": 0, "replicated": 0, "unhealthy": 0}).update(
                replicated=int(row.get("replicated") or 0), unhealthy=int(row.get("unhealthy") or 0)
            )
    return counts


def boot_diagnostics_references(vms: Iterable[Mapping[str, Any]]) -> dict[str, list[str]]:
    """Storage account name -> VMs whose boot diagnostics point at it."""
    references: dict[str, list[str]] = defaultdict(list)
    for vm in vms:
        uri = str(vm.get("bootDiagnostics") or "")
        if not uri:
            continue
        host = uri.split("//", 1)[-1].split(".", 1)[0]
        if host:
            references[host].append(str(vm.get("name") or ""))
    return references


class MetricsReader:
    """Regional ``metrics:getBatch`` reads, 50 resources per call.

    The same endpoint and batching ``disk_tiering_collector`` uses; kept
    separate because storage metrics are per-service and daily rather than
    per-disk and five-minutely.
    """

    MAX_BATCH = 50

    def __init__(self, credential: Any, *, transport: Transport | None = None):
        self.tokens = TokenCache(credential, METRICS_SCOPE)
        self.transport = transport or (lambda request: _request_json(request, timeout=60, retries=3))
        self.calls = 0

    def read(
        self,
        *,
        subscription_id: str,
        region: str,
        namespace: str,
        metric: str,
        resource_ids: list[str],
        start: datetime,
        end: datetime,
        interval: str = "PT1H",
        aggregation: str = "average",
    ) -> dict[str, list[dict[str, Any]]]:
        if not subscription_id or not region or not resource_ids:
            return {}
        results: dict[str, list[dict[str, Any]]] = {}
        for offset in range(0, len(resource_ids), self.MAX_BATCH):
            chunk = resource_ids[offset : offset + self.MAX_BATCH]
            params = {
                "api-version": METRICS_API_VERSION,
                "metricnamespace": namespace,
                "metricnames": metric,
                "starttime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "endtime": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "interval": interval,
                "aggregation": aggregation,
            }
            url = (
                f"https://{region}.metrics.monitor.azure.com/subscriptions/"
                f"{quote(subscription_id, safe='')}/metrics:getBatch?{urlencode(params)}"
            )
            request = Request(
                url,
                data=json.dumps({"resourceids": chunk}).encode("utf-8"),
                headers={"Authorization": f"Bearer {self.tokens.token()}", "Content-Type": "application/json"},
                method="POST",
            )
            self.calls += 1
            payload = self.transport(request)
            for entry in payload.get("values") or []:
                resource_id = str(entry.get("resourceid") or entry.get("resourceId") or "").lower()
                points: list[dict[str, Any]] = []
                for metric_entry in entry.get("value") or []:
                    for series in metric_entry.get("timeseries") or []:
                        points.extend(series.get("data") or [])
                results[resource_id] = points
        return results


def account_capacities(
    accounts: Iterable[Mapping[str, Any]],
    reader: "MetricsReader",
    *,
    collection: Collection | None = None,
    now: datetime | None = None,
) -> dict[str, dict[str, float | None]]:
    """Capacity in all four services per account, in bytes.

    Capacity metrics publish daily, so a 48-hour window returns the newest
    point without paying for a long series. A service the account does not
    offer simply returns nothing, which stays ``None`` -- "not measured" is
    not the same as zero, and the classifier treats them differently.
    """
    now = now or datetime.now(timezone.utc)
    start = now - timedelta(hours=48)
    result: dict[str, dict[str, float | None]] = defaultdict(dict)
    by_region: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for account in accounts:
        by_region[(str(account.get("subscriptionId") or ""), str(account.get("location") or ""))].append(account)
    for (subscription, region), group in by_region.items():
        for suffix, namespace, metric in CAPACITY_NAMESPACES:
            service = suffix.split("/")[0]
            ids = [f"{str(item.get('id') or '')}/{suffix}" for item in group]
            try:
                series = reader.read(
                    subscription_id=subscription, region=region, namespace=namespace,
                    metric=metric, resource_ids=ids, start=start, end=now,
                )
            except Exception as error:  # noqa: BLE001 - one service degrades, the others stand
                if collection is not None:
                    collection.record_error(f"{metric} in {region}", error)
                continue
            for resource_id, points in series.items():
                account_id = resource_id.split(f"/{service.lower()}/", 1)[0]
                values = [point.get("average") for point in points if point.get("average") is not None]
                result[account_id][metric] = float(values[-1]) if values else None
    return result


def account_transactions(
    accounts: Iterable[Mapping[str, Any]],
    reader: "MetricsReader",
    *,
    days: int = 14,
    collection: Collection | None = None,
    now: datetime | None = None,
) -> dict[str, float]:
    """Total transactions per account over ``days``.

    Read at account scope, which is meaningful for standard accounts. A
    premium account reports transactions per service and answers nothing
    here; ``storage_audit.classify_account`` knows not to read that silence
    as idleness.
    """
    now = now or datetime.now(timezone.utc)
    start = now - timedelta(days=days)
    totals: dict[str, float] = {}
    by_region: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for account in accounts:
        by_region[(str(account.get("subscriptionId") or ""), str(account.get("location") or ""))].append(account)
    for (subscription, region), group in by_region.items():
        ids = [str(item.get("id") or "") for item in group]
        try:
            series = reader.read(
                subscription_id=subscription, region=region, namespace=ACCOUNT_NAMESPACE,
                metric="Transactions", resource_ids=ids, start=start, end=now,
                interval="P1D", aggregation="total",
            )
        except Exception as error:  # noqa: BLE001
            if collection is not None:
                collection.record_error(f"Transactions in {region}", error)
            continue
        for resource_id, points in series.items():
            values = [point.get("total") for point in points if point.get("total") is not None]
            if values:
                totals[resource_id] = float(sum(values))
    return totals


def build_findings(
    inventory: Mapping[str, Any],
    capacities: Mapping[str, Mapping[str, float | None]],
    *,
    transactions: Mapping[str, float] | None = None,
    transaction_days: int = 14,
    vault_items: Mapping[str, Mapping[str, int]] | None = None,
    costs: Mapping[str, float] | None = None,
    subscription_names: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Join inventory, metrics and cost into the rows the classifier reads."""
    from . import storage_audit as audit

    now = now or datetime.now(timezone.utc)

    costs = {str(key).lower(): value for key, value in (costs or {}).items()}
    names = subscription_names or {}
    transactions = {str(key).lower(): value for key, value in (transactions or {}).items()}
    references = boot_diagnostics_references(inventory.get("vms") or [])
    vm_names = [str(vm.get("name") or "") for vm in inventory.get("vms") or []]
    findings: list[dict[str, Any]] = []

    for account in inventory.get("accounts") or []:
        resource_id = str(account.get("id") or "").lower()
        metrics = capacities.get(resource_id, {})
        row = {
            "sku": account.get("sku") or "",
            "blobBytes": metrics.get("BlobCapacity"),
            "tableBytes": metrics.get("TableCapacity"),
            "queueBytes": metrics.get("QueueCapacity"),
            "fileBytes": metrics.get("FileCapacity"),
            "transactions": transactions.get(resource_id),
            "transactionDays": transaction_days,
            "references": references.get(str(account.get("name") or "").lower(), []),
            "containerNames": [],
            "cost30": costs.get(resource_id),
        }
        verdict = audit.classify_account(row)
        size = sum(value for value in (row["blobBytes"], row["tableBytes"], row["queueBytes"], row["fileBytes"]) if value)
        findings.append({
            "resourceId": resource_id,
            "name": account.get("name") or "",
            "resourceType": STORAGE_TYPE,
            "subscriptionId": account.get("subscriptionId") or "",
            "subscriptionName": names.get(str(account.get("subscriptionId") or ""), ""),
            "resourceGroup": account.get("resourceGroup") or "",
            "region": account.get("location") or "",
            "sku": account.get("sku") or "",
            "createdAt": account.get("created"),
            "sizeBytes": size or None,
            "detail": {key: row[key] for key in ("blobBytes", "tableBytes", "queueBytes", "fileBytes", "transactions", "references")},
            "cost30": costs.get(resource_id),
            **verdict.as_dict(),
        })

    for disk in inventory.get("disks") or []:
        resource_id = str(disk.get("id") or "").lower()
        token = source_vm_token(str(disk.get("name") or ""))
        source_vm = match_source_vm(token, vm_names)
        size_bytes = float(disk.get("sizeGiB") or 0) * GIB
        verdict = audit.classify_disk({
            "name": disk.get("name"),
            "managedBy": "",
            "sizeBytes": size_bytes,
            "sourceVm": source_vm,
        })
        findings.append({
            "resourceId": resource_id,
            "name": disk.get("name") or "",
            "resourceType": DISK_TYPE,
            "subscriptionId": disk.get("subscriptionId") or "",
            "subscriptionName": names.get(str(disk.get("subscriptionId") or ""), ""),
            "resourceGroup": disk.get("resourceGroup") or "",
            "region": disk.get("location") or "",
            "sku": disk.get("sku") or "",
            "createdAt": disk.get("created"),
            "sizeBytes": size_bytes or None,
            "detail": {"sourceVmToken": token, "sourceVm": source_vm, "diskState": disk.get("diskState")},
            "cost30": costs.get(resource_id),
            **verdict.as_dict(),
        })

    for vault in inventory.get("vaults") or []:
        resource_id = str(vault.get("id") or "").lower()
        if vault_items is None:
            counts: dict[str, Any] = {"measured": False}
            verdict = audit.classify_vault({"items": None})
        else:
            counts = {"measured": True, **vault_items.get(resource_id, {"items": 0, "stale": 0, "replicated": 0, "unhealthy": 0})}
            verdict = audit.classify_vault({
                "name": vault.get("name") or "",
                "items": counts.get("items", 0), "staleItems": counts.get("stale", 0), "stoppedItems": counts.get("stopped", 0),
                "replicated": counts.get("replicated", 0), "unhealthyReplicated": counts.get("unhealthy", 0),
            })
        findings.append({
            "resourceId": resource_id,
            "name": vault.get("name") or "",
            "resourceType": VAULT_TYPE,
            "subscriptionId": vault.get("subscriptionId") or "",
            "subscriptionName": names.get(str(vault.get("subscriptionId") or ""), ""),
            "resourceGroup": vault.get("resourceGroup") or "",
            "region": vault.get("location") or "",
            "sku": vault.get("sku") or "",
            "createdAt": None,
            "sizeBytes": None,
            "detail": dict(counts),
            "cost30": costs.get(resource_id),
            **verdict.as_dict(),
        })

    disk_ids = inventory.get("diskIds")
    known_disks = None if disk_ids is None else {str(row.get("id") or "").lower() for row in disk_ids}
    for snapshot in inventory.get("snapshots") or []:
        resource_id = str(snapshot.get("id") or "").lower()
        source_id = str(snapshot.get("sourceId") or "").lower()
        size_bytes = float(snapshot.get("sizeGiB") or 0) * GIB
        age = _age_days(snapshot.get("created"), now)
        verdict = audit.classify_snapshot({
            "name": snapshot.get("name"),
            "resourceGroup": snapshot.get("resourceGroup"),
            "tags": snapshot.get("tags") or {},
            "sizeBytes": size_bytes,
            "ageDays": age,
            "sourceId": source_id,
            "sourceExists": None if known_disks is None or not source_id else source_id in known_disks,
        })
        findings.append({
            "resourceId": resource_id,
            "name": snapshot.get("name") or "",
            "resourceType": SNAPSHOT_TYPE,
            "subscriptionId": snapshot.get("subscriptionId") or "",
            "subscriptionName": names.get(str(snapshot.get("subscriptionId") or ""), ""),
            "resourceGroup": snapshot.get("resourceGroup") or "",
            "region": snapshot.get("location") or "",
            "sku": snapshot.get("sku") or "",
            "createdAt": snapshot.get("created"),
            "sizeBytes": size_bytes or None,
            "detail": {"sourceId": source_id, "incremental": snapshot.get("incremental"), "ageDays": age},
            "cost30": costs.get(resource_id),
            **verdict.as_dict(),
        })

    vms = inventory.get("vms")
    known_vms = None if vms is None else {str(vm.get("id") or "").lower() for vm in vms}
    for item in inventory.get("restorePointCollections") or []:
        resource_id = str(item.get("id") or "").lower()
        source_id = str(item.get("sourceId") or "").lower()
        verdict = audit.classify_restore_point_collection({
            "name": item.get("name"),
            "resourceGroup": item.get("resourceGroup"),
            "tags": item.get("tags") or {},
            "sourceId": source_id,
            "sourceExists": None if known_vms is None or not source_id else source_id in known_vms,
        })
        findings.append({
            "resourceId": resource_id,
            "name": item.get("name") or "",
            "resourceType": RESTORE_POINT_COLLECTION_TYPE,
            "subscriptionId": item.get("subscriptionId") or "",
            "subscriptionName": names.get(str(item.get("subscriptionId") or ""), ""),
            "resourceGroup": item.get("resourceGroup") or "",
            "region": item.get("location") or "",
            "sku": "",
            "createdAt": None,
            "sizeBytes": None,
            "detail": {"sourceId": source_id},
            "cost30": costs.get(resource_id),
            **verdict.as_dict(),
        })

    return findings


def _age_days(created: Any, now: datetime) -> float | None:
    """Days since an ARM timestamp, or None when it is missing or unparsable."""
    text = str(created or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0.0, (now - moment).total_seconds() / 86400)

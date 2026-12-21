"""Azure collection for the SQL posture section (docs/SQL-WORKLOADS.md).

Read-only, with Flux's managed identity (Reader across subscriptions):

* **Resource Graph** for every ``microsoft.sql/servers`` row with the posture
  properties, and for the child types ``.../firewallrules``,
  ``.../administrators`` and ``.../azureadonlyauthentications`` in case Graph
  returns them (it is not documented to; the run records how many it did).
* **ARM** ``GET .../firewallRules``, ``.../administrators`` and
  ``.../azureADOnlyAuthentications`` (api-version 2021-11-01) for every server
  Graph returned no child rows for; bounded to ``max_servers`` servers per run.
* **Azure Monitor activity log** (``eventtypes/management/values``,
  api-version 2015-04-01) per subscription for the ``Microsoft.Sql`` and
  ``Microsoft.SqlVirtualMachine`` resource providers, plus one ``resourceId eq``
  call per SQL VM (bounded), over the last ``activity_days`` days.

Everything that talks to Azure takes an injectable ``transport`` so tests run
against fake responses in the documented shapes. The Resource Graph client and
token cache are the ones ``disk_tiering_collector`` already uses.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlencode
from urllib.request import Request

from . import sql_posture as posture
from .disk_tiering_collector import ResourceGraphClient, TokenCache
from .telemetry import _request_json

Transport = Callable[[Request], dict[str, Any]]

ARM_API_VERSION = "2021-11-01"
ACTIVITY_API_VERSION = "2015-04-01"
ACTIVITY_PROVIDERS: tuple[str, ...] = ("Microsoft.Sql", "Microsoft.SqlVirtualMachine")
ACTIVITY_SELECT = (
    "eventDataId,eventTimestamp,operationName,status,subStatus,caller,"
    "correlationId,resourceId,category,level,subscriptionId"
)

FIREWALL_TYPE = "microsoft.sql/servers/firewallrules"
ADMIN_TYPE = "microsoft.sql/servers/administrators"
AAD_ONLY_TYPE = "microsoft.sql/servers/azureadonlyauthentications"
CHILD_TYPES: tuple[str, ...] = (FIREWALL_TYPE, ADMIN_TYPE, AAD_ONLY_TYPE)

# ARM child collection segments, per child type.
_ARM_SEGMENTS = {
    FIREWALL_TYPE: "firewallRules",
    ADMIN_TYPE: "administrators",
    AAD_ONLY_TYPE: "azureADOnlyAuthentications",
}

SQL_SERVER_POSTURE_QUERY = r"""
Resources
| where type =~ 'microsoft.sql/servers'
| project id, name, subscriptionId = tolower(subscriptionId), resourceGroup, location,
    publicNetworkAccess = tostring(properties.publicNetworkAccess),
    minimalTlsVersion = tostring(properties.minimalTlsVersion),
    restrictOutboundNetworkAccess = tostring(properties.restrictOutboundNetworkAccess),
    privateEndpointConnections = properties.privateEndpointConnections,
    administrators = properties.administrators,
    serverVersion = tostring(properties.version),
    state = tostring(properties.state)
| order by subscriptionId asc, name asc
""".strip()

SQL_SERVER_CHILD_QUERY = r"""
Resources
| where type in~ ('microsoft.sql/servers/firewallrules',
    'microsoft.sql/servers/administrators',
    'microsoft.sql/servers/azureadonlyauthentications')
| project id, name, type = tolower(type), properties
| order by id asc
""".strip()

# License + Arc posture (items 3): registrations carry the billed licence,
# Arc instances the edition/vCore footprint. Both are top-level types, so
# one query each — no per-resource ARM calls.
SQLVM_REGISTRATION_QUERY = r"""
Resources
| where type =~ 'microsoft.sqlvirtualmachine/sqlvirtualmachines'
| project id, name, subscriptionId = tolower(subscriptionId),
    resourceGroup, location,
    licenseType = tostring(properties.licenseType),
    sqlManagement = tostring(properties.sqlManagement),
    sqlVmResourceId = tolower(tostring(properties.virtualMachineResourceId))
| order by subscriptionId asc, name asc
""".strip()

ARC_SQL_QUERY = r"""
Resources
| where type =~ 'microsoft.azurearcdata/sqlserverinstances'
| project id, name, subscriptionId = tolower(subscriptionId),
    resourceGroup, location,
    edition = tostring(properties.edition),
    vCores = tostring(properties.vCores),
    sqlVersion = tostring(properties.version),
    status = tostring(properties.status),
    hostResourceId = tolower(tostring(properties.hostResourceId))
| order by subscriptionId asc, name asc
""".strip()

# Database-level children (items 4/5/6): databases themselves plus the TDE,
# LTR, Defender, VA and failover children Graph sometimes returns. Deeper
# nesting than the server children, so they group by server separately.
SQL_DB_CHILD_QUERY = r"""
Resources
| where type in~ ('microsoft.sql/servers/databases',
    'microsoft.sql/servers/databases/transparentDataEncryption',
    'microsoft.sql/servers/databases/backupLongTermRetentionPolicies',
    'microsoft.sql/servers/securityAlertPolicies',
    'microsoft.sql/servers/vulnerabilityAssessments',
    'microsoft.sql/servers/failoverGroups')
| project id, name, type = tolower(type), properties
| order by id asc
""".strip()

DB_TYPE = "microsoft.sql/servers/databases"
DB_TDE_TYPE = "microsoft.sql/servers/databases/transparentdataencryption"
DB_LTR_TYPE = "microsoft.sql/servers/databases/backuplongtermretentionpolicies"
SERVER_DEFENDER_TYPE = "microsoft.sql/servers/securityalertpolicies"
SERVER_VA_TYPE = "microsoft.sql/servers/vulnerabilityassessments"
SERVER_FAILOVER_TYPE = "microsoft.sql/servers/failovergroups"

COMPUTE_API_VERSION = "2023-07-01"

_CONFIG_ENV = {
    "activity_days": "FLUX_SQL_POSTURE_ACTIVITY_DAYS",
    "retention_days": "FLUX_SQL_POSTURE_RETENTION_DAYS",
    "max_servers": "FLUX_SQL_POSTURE_MAX_SERVERS",
    "max_vm_calls": "FLUX_SQL_POSTURE_MAX_VM_CALLS",
    "max_db_calls": "FLUX_SQL_POSTURE_MAX_DB_CALLS",
    "max_pages": "FLUX_SQL_POSTURE_MAX_PAGES",
    "events_per_resource": "FLUX_SQL_POSTURE_EVENTS_PER_RESOURCE",
}


@dataclass(frozen=True)
class PostureConfig:
    activity_days: int = posture.ACTIVITY_DAYS
    retention_days: int = 35
    max_servers: int = 50
    # Per-VM calls: one activity-log read and one VM-model read per SQL VM.
    # 50 was set for 39 SQL VMs; by 2026-09 the estate had about 61 and 11
    # were skipped every run, so flux-daily exited partial each day.
    max_vm_calls: int = 100
    max_db_calls: int = 200
    max_pages: int = 20
    events_per_resource: int = posture.ACTIVITY_EVENTS_PER_RESOURCE

    def normalized(self) -> "PostureConfig":
        return PostureConfig(
            activity_days=max(1, min(int(self.activity_days), 90)),
            retention_days=max(35, int(self.retention_days)),
            max_servers=max(0, int(self.max_servers)),
            max_vm_calls=max(0, int(self.max_vm_calls)),
            max_db_calls=max(0, int(self.max_db_calls)),
            max_pages=max(1, int(self.max_pages)),
            events_per_resource=max(1, int(self.events_per_resource)),
        )

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "PostureConfig":
        environ = os.environ if environ is None else environ
        values: dict[str, int] = {}
        for name, key in _CONFIG_ENV.items():
            raw = environ.get(key, "")
            if raw:
                try:
                    values[name] = int(raw)
                except ValueError:
                    pass
        return cls(**values).normalized()


class ArmClient:
    """Paged ARM ``GET`` (``value`` + ``nextLink``) with the managed identity token."""

    def __init__(self, credential: Any, management_endpoint: str = "https://management.azure.com", *, transport: Transport | None = None):
        self.endpoint = management_endpoint.rstrip("/")
        self.tokens = TokenCache(credential, f"{self.endpoint}/.default")
        self.transport = transport or (lambda request: _request_json(request, timeout=60, retries=3))
        self.calls = 0

    def get_list(
        self, path: str, *, api_version: str, params: Mapping[str, str] | None = None, max_pages: int = 20
    ) -> tuple[list[dict[str, Any]], bool]:
        """Every ``value`` item across pages; the flag says the page cap cut it short."""
        query = {"api-version": api_version, **(params or {})}
        url = f"{self.endpoint}{path if path.startswith('/') else '/' + path}?{urlencode(query)}"
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for _ in range(max_pages):
            request = Request(
                url,
                headers={"Authorization": f"Bearer {self.tokens.token()}", "Accept": "application/json"},
                method="GET",
            )
            self.calls += 1
            payload = self.transport(request)
            value = payload.get("value")
            if isinstance(value, list):
                items.extend(item for item in value if isinstance(item, dict))
            elif isinstance(payload, dict) and "value" not in payload:
                items.append(payload)
            url = str(payload.get("nextLink") or "")
            if not url or url in seen:
                return items, False
            seen.add(url)
        return items, True


@dataclass
class ServerCollection:
    records: list[dict[str, Any]] = field(default_factory=list)
    origin: dict[str, dict[str, int]] = field(default_factory=dict)
    arg_child_rows: dict[str, int] = field(default_factory=dict)
    skipped_servers: int = 0
    server_errors: int = 0
    calls: int = 0

    def summary(self) -> dict[str, Any]:
        return {
            "servers": len(self.records),
            "origin": self.origin,
            "argChildRows": self.arg_child_rows,
            "skippedServers": self.skipped_servers,
            "serverErrors": self.server_errors,
            "armCalls": self.calls,
        }


def _child_rows_by_server(rows: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, list[dict[str, Any]]]]:
    grouped: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for row in rows:
        row_type = str(row.get("type") or "").lower()
        row_id = str(row.get("id") or "").lower()
        if row_type not in CHILD_TYPES or "/" not in row_id:
            continue
        server_id = row_id.rsplit("/", 2)[0]
        grouped.setdefault(server_id, {}).setdefault(row_type, []).append(dict(row))
    return grouped


def collect_servers(
    arg: ResourceGraphClient,
    arm: ArmClient,
    subscription_ids: Iterable[str],
    *,
    config: PostureConfig,
    subscription_labels: Mapping[str, str] | None = None,
) -> ServerCollection:
    """Every Azure SQL server's posture record. Raises when Graph itself fails;
    a per-server ARM failure is recorded on the record instead."""
    ids = list(subscription_ids)
    servers = arg.query(ids, SQL_SERVER_POSTURE_QUERY)
    children_rows = arg.query(ids, SQL_SERVER_CHILD_QUERY)
    children = _child_rows_by_server(children_rows)
    collection = ServerCollection()
    for child_type in CHILD_TYPES:
        collection.arg_child_rows[child_type] = sum(
            len(per_type.get(child_type, [])) for per_type in children.values()
        )
        collection.origin[child_type] = {"arg": 0, "arm": 0, "unavailable": 0, "not_collected": 0}
    calls_before = arm.calls
    for index, server in enumerate(servers):
        server_id = str(server.get("id") or "")
        key = server_id.lower()
        per_type = children.get(key, {})
        fetched: dict[str, list[dict[str, Any]] | None] = {}
        sources: dict[str, str] = {"server": "arg"}
        errors: list[str] = []
        for child_type in CHILD_TYPES:
            rows = per_type.get(child_type)
            if rows:
                fetched[child_type] = rows
                sources[child_type] = "arg"
            elif index >= config.max_servers:
                fetched[child_type] = None
                sources[child_type] = "not_collected"
            else:
                try:
                    items, _ = arm.get_list(
                        f"{server_id}/{_ARM_SEGMENTS[child_type]}", api_version=ARM_API_VERSION, max_pages=5
                    )
                    fetched[child_type] = items
                    sources[child_type] = "arm"
                except Exception as error:  # noqa: BLE001 - recorded per server
                    fetched[child_type] = None
                    sources[child_type] = "unavailable"
                    errors.append(f"{_ARM_SEGMENTS[child_type]}: {str(error)[:200]}")
            collection.origin[child_type][sources[child_type]] += 1
        if index >= config.max_servers:
            collection.skipped_servers += 1
        if errors:
            collection.server_errors += 1
        admins = fetched.get(ADMIN_TYPE) or []
        aad_rows = fetched.get(AAD_ONLY_TYPE) or []
        collection.records.append(
            posture.server_record(
                server,
                firewall_rules=fetched.get(FIREWALL_TYPE),
                administrator=admins[0] if admins else None,
                aad_only_row=aad_rows[0] if aad_rows else None,
                sources=sources,
                errors=errors,
                subscription_labels=subscription_labels,
            )
        )
    collection.calls = arm.calls - calls_before
    return collection


@dataclass
class ActivityCollection:
    events_by_subscription: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    calls: int = 0
    truncated_calls: int = 0
    skipped_vms: int = 0

    def summary(self) -> dict[str, Any]:
        return {
            "subscriptions": len(self.events_by_subscription) + len(self.errors),
            "succeeded": len(self.events_by_subscription),
            "failed": len(self.errors),
            "events": sum(len(items) for items in self.events_by_subscription.values()),
            "calls": self.calls,
            "truncatedCalls": self.truncated_calls,
            "skippedVms": self.skipped_vms,
        }


def _activity_filter(start: datetime, end: datetime, clause: str) -> str:
    def stamp(value: datetime) -> str:
        return posture.utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")  # type: ignore[union-attr]

    return f"eventTimestamp ge '{stamp(start)}' and eventTimestamp le '{stamp(end)}' and {clause}"


def collect_activity(
    arm: ArmClient,
    subscription_ids: Iterable[str],
    vm_ids: Iterable[str],
    *,
    start: datetime,
    end: datetime,
    config: PostureConfig,
) -> ActivityCollection:
    """Activity-log events per subscription; a subscription whose provider
    calls fail is reported in ``errors`` and keeps its previous events."""
    collection = ActivityCollection()
    vms_by_subscription: dict[str, list[str]] = {}
    for vm_id in sorted({str(item).lower() for item in vm_ids if item}):
        if vm_id.startswith("/subscriptions/"):
            vms_by_subscription.setdefault(vm_id.split("/", 3)[2], []).append(vm_id)
    vm_calls = 0
    for subscription_id in sorted({str(item).lower() for item in subscription_ids if item}):
        path = f"/subscriptions/{subscription_id}/providers/Microsoft.Insights/eventtypes/management/values"
        raw_events: list[dict[str, Any]] = []
        calls_before = arm.calls
        try:
            for provider in ACTIVITY_PROVIDERS:
                items, truncated = arm.get_list(
                    path,
                    api_version=ACTIVITY_API_VERSION,
                    params={
                        "$filter": _activity_filter(start, end, f"resourceProvider eq '{provider}'"),
                        "$select": ACTIVITY_SELECT,
                    },
                    max_pages=config.max_pages,
                )
                raw_events.extend(items)
                collection.truncated_calls += int(truncated)
            for vm_id in vms_by_subscription.get(subscription_id, []):
                if vm_calls >= config.max_vm_calls:
                    collection.skipped_vms += 1
                    continue
                vm_calls += 1
                items, truncated = arm.get_list(
                    path,
                    api_version=ACTIVITY_API_VERSION,
                    params={
                        "$filter": _activity_filter(start, end, f"resourceId eq '{vm_id}'"),
                        "$select": ACTIVITY_SELECT,
                    },
                    max_pages=config.max_pages,
                )
                raw_events.extend(items)
                collection.truncated_calls += int(truncated)
        except Exception as error:  # noqa: BLE001 - per subscription, last-good retained
            collection.errors[subscription_id] = str(error)[:300]
            collection.calls += arm.calls - calls_before
            continue
        collection.calls += arm.calls - calls_before
        events = [item for item in (posture.activity_event(raw) for raw in raw_events) if item]
        for item in events:
            item["subscriptionId"] = item.get("subscriptionId") or subscription_id
        collection.events_by_subscription[subscription_id] = posture.cap_per_resource(
            events, config.events_per_resource
        )
    return collection


def activity_window(now: datetime, config: PostureConfig) -> tuple[datetime, datetime]:
    end = posture.utc(now)
    assert end is not None
    return end - timedelta(days=config.activity_days), end


def _owning_server_id(resource_id: str) -> str:
    """The logical-server id prefix of any microsoft.sql/servers/... id."""
    key = str(resource_id or "").lower()
    marker = "/providers/microsoft.sql/servers/"
    index = key.find(marker)
    if index < 0:
        return ""
    rest = key[index + len(marker):]
    server = rest.split("/", 1)[0]
    return key[: index + len(marker)] + server if server else ""


def _db_key(resource_id: str) -> str:
    """The database id prefix of a database-child id (TDE/LTR rows)."""
    key = str(resource_id or "").lower()
    marker = "/databases/"
    index = key.find(marker)
    if index < 0:
        return ""
    rest = key[index + len(marker):]
    database = rest.split("/", 1)[0]
    return key[: index + len(marker)] + database if database else ""


@dataclass
class ExtendedCollection:
    """License, database-protection, Defender/VA/HA and VM-disk evidence."""

    registrations: list[dict[str, Any]] = field(default_factory=list)
    arc_instances: list[dict[str, Any]] = field(default_factory=list)
    vm_disk_findings: list[dict[str, Any]] = field(default_factory=list)
    databases_by_server: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    defender_by_server: dict[str, dict[str, Any]] = field(default_factory=dict)
    va_by_server: dict[str, dict[str, Any]] = field(default_factory=dict)
    failover_by_server: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    db_calls: int = 0
    skipped_db_calls: int = 0
    skipped_vms: int = 0
    errors: int = 0
    # What the errors were, first few only. Each failed read degrades one
    # section and makes the run partial, so flux-daily exits 2; without the
    # reason an operator cannot tell a missing role from a transient 429.
    error_samples: list[str] = field(default_factory=list)

    ERROR_SAMPLE_LIMIT = 5

    def record_error(self, context: str, error: Exception) -> None:
        self.errors += 1
        if len(self.error_samples) < self.ERROR_SAMPLE_LIMIT:
            self.error_samples.append(f"{context}: {type(error).__name__}: {str(error)[:200]}")

    def summary(self) -> dict[str, Any]:
        return {
            "registrations": len(self.registrations),
            "arcInstances": len(self.arc_instances),
            "serversWithDatabases": len(self.databases_by_server),
            "databases": sum(len(items) for items in self.databases_by_server.values()),
            "vmDiskFindings": len(self.vm_disk_findings),
            "dbCalls": self.db_calls,
            "skippedDbCalls": self.skipped_db_calls,
            "skippedVms": self.skipped_vms,
            "errors": self.errors,
            "errorSamples": list(self.error_samples),
        }


def collect_extended(
    arg: ResourceGraphClient,
    arm: ArmClient,
    subscription_ids: Iterable[str],
    server_ids: Iterable[str],
    vm_ids: Iterable[str],
    *,
    config: PostureConfig,
) -> ExtendedCollection:
    """License rows (RG), database/TDE/LTR/Defender/VA/failover detail
    (RG children, ARM per server/database bounded by ``max_db_calls``) and
    SQL VM disk-caching rows (ARM VM model, bounded by ``max_vm_calls``).

    A per-resource ARM failure is recorded in the row (sources say
    ``unavailable``); only a Graph failure raises.
    """
    ids = list(subscription_ids)
    collection = ExtendedCollection()
    servers = sorted({str(item).lower() for item in server_ids if item})
    try:
        collection.registrations = [
            dict(row) for row in arg.query(ids, SQLVM_REGISTRATION_QUERY)
        ]
    except Exception as error:  # noqa: BLE001 - license section degrades, servers stand
        collection.record_error("SQL VM registrations query", error)
    try:
        collection.arc_instances = [dict(row) for row in arg.query(ids, ARC_SQL_QUERY)]
    except Exception as error:  # noqa: BLE001 - same degradation contract
        collection.record_error("Arc SQL query", error)

    child_rows = arg.query(ids, SQL_DB_CHILD_QUERY)
    databases: dict[str, dict[str, Any]] = {}
    tde_by_db: dict[str, dict[str, Any]] = {}
    ltr_by_db: dict[str, dict[str, Any]] = {}
    for row in child_rows:
        row_type = str(row.get("type") or "").lower()
        row_id = str(row.get("id") or "").lower()
        if row_type == DB_TYPE:
            databases[row_id] = dict(row)
        elif row_type == DB_TDE_TYPE:
            tde_by_db.setdefault(_db_key(row_id), dict(row))
        elif row_type == DB_LTR_TYPE:
            ltr_by_db.setdefault(_db_key(row_id), dict(row))
        elif row_type == SERVER_DEFENDER_TYPE:
            collection.defender_by_server.setdefault(_owning_server_id(row_id), dict(row))
        elif row_type == SERVER_VA_TYPE:
            collection.va_by_server.setdefault(_owning_server_id(row_id), dict(row))
        elif row_type == SERVER_FAILOVER_TYPE:
            collection.failover_by_server.setdefault(_owning_server_id(row_id), []).append(dict(row))

    db_budget = int(config.max_db_calls)

    def take_call() -> bool:
        nonlocal db_budget
        if db_budget <= 0:
            collection.skipped_db_calls += 1
            return False
        db_budget -= 1
        return True

    for server_id in servers:
        if not take_call():
            continue
        try:
            items, _ = arm.get_list(
                f"{server_id}/databases", api_version=ARM_API_VERSION, max_pages=5
            )
            collection.db_calls += 1
            for item in items:
                key = str(item.get("id") or "").lower() or (
                    f"{server_id}/databases/{str(item.get('name') or '').lower()}"
                )
                databases.setdefault(key, dict(item))
        except Exception as error:  # noqa: BLE001 - per server, row keeps RG data
            collection.record_error(f"databases of {server_id}", error)
        for segment, store in (
            ("securityAlertPolicies", collection.defender_by_server),
            ("vulnerabilityAssessments", collection.va_by_server),
            ("failoverGroups", None),
        ):
            if segment == "failoverGroups" and server_id in collection.failover_by_server:
                continue
            if segment != "failoverGroups" and server_id in store:
                continue
            if not take_call():
                continue
            try:
                items, _ = arm.get_list(
                    f"{server_id}/{segment}", api_version=ARM_API_VERSION, max_pages=5
                )
                collection.db_calls += 1
                if segment == "failoverGroups":
                    collection.failover_by_server[server_id] = [dict(item) for item in items]
                elif items:
                    store[server_id] = dict(items[0])
            except Exception as error:  # noqa: BLE001 - per server per segment
                collection.record_error(f"{segment} of {server_id}", error)

    for db_id, row in sorted(databases.items()):
        merged = dict(row)
        if db_id in tde_by_db:
            merged["tde"] = tde_by_db[db_id]
        elif take_call():
            try:
                name = db_id.rsplit("/databases/", 1)[-1].split("/", 1)[0]
                items, _ = arm.get_list(
                    f"{db_id}/transparentDataEncryption",
                    api_version=ARM_API_VERSION,
                    max_pages=2,
                )
                _ = name
                collection.db_calls += 1
                current = next(
                    (dict(item) for item in items if str(item.get("name") or "").lower() == "current"),
                    dict(items[0]) if items else None,
                )
                if current is not None:
                    merged["tde"] = current
            except Exception as error:  # noqa: BLE001 - per database, TDE stays unknown
                collection.record_error(f"TDE of {db_id}", error)
        if db_id in ltr_by_db:
            merged["longTermRetentionPolicy"] = (ltr_by_db[db_id].get("properties") or {})
        collection.databases_by_server.setdefault(_owning_server_id(db_id), []).append(merged)

    # No subscription-level Defender plan read: Microsoft.Security/pricings
    # exists only under a subscription, so the tenant-scope call this made
    # ("/providers/Microsoft.Security/pricings") returned 403 "or the scope is
    # invalid" on every run -- for any caller, not for want of a role. Nothing
    # consumed the result, and the failure alone made the extended source
    # partial, so flux-daily exited 2 daily and published no snapshot. Defender
    # status per server comes from securityAlertPolicies above; if
    # subscription-level plans are wanted, read them per subscription.

    vm_calls = 0
    for vm_id in sorted({str(item).lower() for item in vm_ids if item}):
        if vm_calls >= config.max_vm_calls:
            collection.skipped_vms += 1
            continue
        vm_calls += 1
        try:
            items, _ = arm.get_list(vm_id, api_version=COMPUTE_API_VERSION, max_pages=1)
            profile = ((items[0].get("properties") or {}).get("storageProfile") or {}) if items else {}
            os_disk = profile.get("osDisk") or {}
            findings = posture.evaluate_vm_disks(
                vm_id, os_disk.get("caching"), profile.get("dataDisks") or []
            )
            collection.vm_disk_findings.extend(findings)
        except Exception as error:  # noqa: BLE001 - per VM, findings stay empty
            collection.record_error(f"VM model of {vm_id}", error)
    return collection

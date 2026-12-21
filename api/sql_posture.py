"""SQL posture: pure rules over what the posture collector stores.

Four blocks feed the Posture section of Reports > SQL (docs/SQL-WORKLOADS.md):

1. **Azure SQL server exposure** (``microsoft.sql/servers``): public network
   access, the TLS minimum, outbound restriction, firewall rules and private
   endpoint presence.
2. **Identity**: the Entra administrator and whether Entra-only
   authentication is on (SQL authentication still enabled when it is not).
3. **Advisor beyond cost**: Security, HighAvailability, OperationalExcellence,
   Cost and Performance recommendations on SQL resources, grouped by category.
4. **Activity log**: management operations on SQL resources over the last
   30 days, summarised by operation and caller.

This module never talks to Azure or DuckDB: ``sql_posture_collector`` fetches,
``sql_posture_store`` persists, and ``build_posture_section`` here assembles
the report payload from stored rows. Flags are codes (``FLAG_LABELS`` names
them) so the page, the workbook and tests agree on one vocabulary.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import re
from typing import Any, Iterable, Mapping

METHOD_VERSION = "sql-posture.2026-09.1"
_FRACTION = re.compile(r"\.(\d+)(?=[+-]\d\d:\d\d$|$)")
ACTIVITY_DAYS = 30
ACTIVITY_EVENTS_PER_RESOURCE = 100

# Flag codes on a server posture record.
FLAG_PUBLIC_ACCESS = "public_network_access"
FLAG_NO_TLS_MINIMUM = "no_tls_minimum"
FLAG_ALLOW_AZURE_SERVICES = "allow_azure_services_rule"
FLAG_OPEN_INTERNET = "open_internet_rule"
FLAG_SQL_AUTH = "sql_authentication_enabled"
FLAG_EXTERNAL_ADMIN = "external_admin"
FLAG_NO_ENTRA_ADMIN = "no_entra_admin"
FLAG_OUTBOUND_UNRESTRICTED = "outbound_unrestricted"
# Extended posture (license / data protection / resilience / VM disks).
FLAG_LICENSE_PAYG_REVIEW = "license_payg_review"
FLAG_LICENSE_UNREGISTERED = "license_unregistered_sql_vm"
FLAG_TDE_OFF = "tde_not_enabled"
FLAG_DEFENDER_OFF = "defender_for_sql_off"
FLAG_VA_SCANS_OFF = "vulnerability_scans_off"
FLAG_BACKUP_PITR_SHORT = "backup_pitr_short"
FLAG_BACKUP_NO_LTR = "backup_no_long_term_retention"
FLAG_HA_NO_DR = "ha_no_disaster_recovery"
FLAG_DISK_CACHE_DATA = "disk_cache_data_not_readonly"
FLAG_DISK_CACHE_OS = "disk_cache_os_not_readwrite"

FLAG_LABELS: dict[str, str] = {
    FLAG_PUBLIC_ACCESS: "Public network access enabled",
    FLAG_NO_TLS_MINIMUM: "No TLS minimum set",
    FLAG_ALLOW_AZURE_SERVICES: "Firewall allows all Azure services (0.0.0.0)",
    FLAG_OPEN_INTERNET: "Firewall rule open to the internet (0.0.0.0-255.255.255.255)",
    FLAG_SQL_AUTH: "SQL authentication still enabled",
    FLAG_EXTERNAL_ADMIN: "Entra administrator is an external (ext./guest) account",
    FLAG_NO_ENTRA_ADMIN: "No Entra administrator",
    FLAG_OUTBOUND_UNRESTRICTED: "Outbound network access unrestricted",
    FLAG_LICENSE_PAYG_REVIEW: "PAYG SQL Server licence — review AHUB eligibility",
    FLAG_LICENSE_UNREGISTERED: "SQL VM has no SqlVirtualMachine registration (no AHUB/patching path)",
    FLAG_TDE_OFF: "Transparent Data Encryption not enabled on a user database",
    FLAG_DEFENDER_OFF: "Defender for SQL alert policy off",
    FLAG_VA_SCANS_OFF: "Vulnerability-assessment recurring scans off",
    FLAG_BACKUP_PITR_SHORT: "Point-in-time restore window under 7 days",
    FLAG_BACKUP_NO_LTR: "No long-term retention policy on a database",
    FLAG_HA_NO_DR: "Production SQL with no failover group or zone redundancy",
    FLAG_DISK_CACHE_DATA: "SQL data disk not ReadOnly-cached (SQL best practice)",
    FLAG_DISK_CACHE_OS: "SQL OS disk not ReadWrite-cached (SQL best practice)",
}

# Advisor categories in the order the section lists them; the first four are
# the posture categories, Performance is kept because it is collected anyway.
ADVISOR_CATEGORIES: tuple[str, ...] = (
    "Security", "HighAvailability", "OperationalExcellence", "Cost", "Performance",
)

_ALLOW_AZURE_RANGE = ("0.0.0.0", "0.0.0.0")
_OPEN_INTERNET_RANGE = ("0.0.0.0", "255.255.255.255")
_EXTERNAL_PREFIX = "ext."
_GUEST_MARKER = "#ext#"


def _text(value: Any) -> str:
    return str(value or "").strip()


def utc(value: Any) -> datetime | None:
    """A UTC-aware datetime from a datetime or ISO text; None otherwise."""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = _text(value)
    if not text:
        return None
    # Azure writes seven fractional digits ("...00.1234567Z"); Python 3.10's
    # fromisoformat accepts three or six, so normalise to six.
    text = _FRACTION.sub(lambda match: "." + match.group(1)[:6].ljust(6, "0"), text.replace("Z", "+00:00"))
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return utc(parsed)


def iso(value: Any) -> str | None:
    parsed = utc(value)
    return parsed.isoformat(timespec="seconds") if parsed else None


def is_external_login(login: Any) -> bool:
    """``ext.`` prefixed UPNs and ``#EXT#`` guest UPNs are external accounts."""
    text = _text(login).lower()
    return text.startswith(_EXTERNAL_PREFIX) or _GUEST_MARKER in text


def firewall_rule(raw: Mapping[str, Any]) -> dict[str, str]:
    """Name and IP range from an ARM/ARG firewall rule (``properties`` or flat)."""
    properties = raw.get("properties") if isinstance(raw.get("properties"), Mapping) else raw
    return {
        "name": _text(raw.get("name")),
        "startIpAddress": _text(properties.get("startIpAddress")),
        "endIpAddress": _text(properties.get("endIpAddress")),
    }


def entra_admin(raw: Mapping[str, Any] | None) -> dict[str, str] | None:
    """Display name (login) and type of an Entra administrator; no secrets exist here."""
    if not isinstance(raw, Mapping):
        return None
    properties = raw.get("properties") if isinstance(raw.get("properties"), Mapping) else raw
    login = _text(properties.get("login"))
    if not login and not _text(properties.get("sid")):
        return None
    return {
        "login": login,
        "principalType": _text(properties.get("principalType")),
        "administratorType": _text(properties.get("administratorType")) or "ActiveDirectory",
        "tenantId": _text(properties.get("tenantId")),
    }


def aad_only(raw: Mapping[str, Any] | None) -> bool | None:
    """``azureADOnlyAuthentication`` from an ARM/ARG row or the server's embedded admin."""
    if not isinstance(raw, Mapping):
        return None
    properties = raw.get("properties") if isinstance(raw.get("properties"), Mapping) else raw
    value = properties.get("azureADOnlyAuthentication")
    if isinstance(value, bool):
        return value
    text = _text(value).lower()
    if text in ("true", "false"):
        return text == "true"
    return None


def evaluate_server(record: Mapping[str, Any]) -> list[str]:
    """Flag codes for one server posture record (see ``server_record``)."""
    flags: list[str] = []
    if _text(record.get("publicNetworkAccess")).lower() == "enabled":
        flags.append(FLAG_PUBLIC_ACCESS)
    tls = _text(record.get("minimalTlsVersion"))
    if not tls or tls.lower() == "none":
        flags.append(FLAG_NO_TLS_MINIMUM)
    if _text(record.get("restrictOutboundNetworkAccess")).lower() not in ("enabled",):
        flags.append(FLAG_OUTBOUND_UNRESTRICTED)
    if record.get("allowAzureServicesRule"):
        flags.append(FLAG_ALLOW_AZURE_SERVICES)
    if int(record.get("openInternetRules") or 0) > 0:
        flags.append(FLAG_OPEN_INTERNET)
    admin = record.get("entraAdmin")
    if not admin:
        flags.append(FLAG_NO_ENTRA_ADMIN)
    elif record.get("externalAdmin"):
        flags.append(FLAG_EXTERNAL_ADMIN)
    if record.get("azureADOnlyAuthentication") is False:
        flags.append(FLAG_SQL_AUTH)
    return flags


def server_record(
    server: Mapping[str, Any],
    *,
    firewall_rules: Iterable[Mapping[str, Any]] | None,
    administrator: Mapping[str, Any] | None,
    aad_only_row: Mapping[str, Any] | None,
    sources: Mapping[str, str],
    errors: Iterable[str] = (),
    subscription_labels: Mapping[str, str] | None = None,
    databases: Iterable[Mapping[str, Any]] | None = None,
    defender_row: Mapping[str, Any] | None = None,
    va_row: Mapping[str, Any] | None = None,
    failover_rows: Iterable[Mapping[str, Any]] | None = None,
    defender_collected: bool = False,
    va_collected: bool = False,
    failover_collected: bool = False,
) -> dict[str, Any]:
    """One normalised server posture record from the ARG row and its child data.

    ``server`` is a row of ``SQL_SERVER_POSTURE_QUERY`` (flat keys) or a raw
    Resource Graph resource with ``properties``. ``firewall_rules`` None means
    the rules could not be read (the record says so in ``sources``).
    ``administrator``/``aad_only_row`` None fall back to the administrator
    the server row embeds (``properties.administrators``).
    """
    properties = server.get("properties") if isinstance(server.get("properties"), Mapping) else {}

    def field(flat: str, *path: str) -> Any:
        value = server.get(flat)
        if value in (None, ""):
            node: Any = properties
            for key in path:
                node = node.get(key) if isinstance(node, Mapping) else None
            value = node
        return value

    server_id = _text(server.get("id") or server.get("resourceId")).lower()
    subscription_id = _text(server.get("subscriptionId") or (server_id.split("/", 3)[2] if server_id.startswith("/subscriptions/") else "")).lower()
    embedded_admin = field("administrators", "administrators")
    rules = [firewall_rule(rule) for rule in firewall_rules] if firewall_rules is not None else None
    ranges = [(rule["startIpAddress"], rule["endIpAddress"]) for rule in rules or []]
    admin = entra_admin(administrator) or entra_admin(embedded_admin if isinstance(embedded_admin, Mapping) else None)
    aad = aad_only(aad_only_row)
    if aad is None:
        aad = aad_only(embedded_admin if isinstance(embedded_admin, Mapping) else None)
    endpoints = field("privateEndpointConnections", "privateEndpointConnections")
    labels = subscription_labels or {}
    tags = server.get("tags") if isinstance(server.get("tags"), Mapping) else {}
    tag_text = " ".join([str(key) for key in tags] + [str(value) for value in tags.values()]).lower()
    production_like = any(
        marker in tag_text for marker in ("prod", "critical", "tier0", "tier-0", "p1")
    )
    db_rows = list(databases or [])
    db_detail = [
        {
            **database_protection(item),
            "tdeStatus": tde_status((item.get("tde") if isinstance(item, Mapping) else None) or {}),
        }
        for item in db_rows
    ]
    failover_names = failover_group_names(failover_rows)
    sources = dict(sources)
    sources.update(
        {
            "databases": "collected" if databases is not None else "not_collected",
            "defender": "collected" if defender_collected else "not_collected",
            "vulnerabilityAssessment": "collected" if va_collected else "not_collected",
            "failoverGroups": "collected" if failover_collected else "not_collected",
        }
    )
    record = {
        "resourceId": server_id,
        "name": _text(server.get("name")) or server_id.rsplit("/", 1)[-1],
        "subscriptionId": subscription_id,
        "subscriptionName": labels.get(subscription_id) or _text(server.get("subscriptionName")) or subscription_id,
        "resourceGroup": _text(server.get("resourceGroup")),
        "region": _text(server.get("location") or server.get("region")),
        "version": _text(field("serverVersion", "version")),
        "state": _text(field("state", "state")),
        "publicNetworkAccess": _text(field("publicNetworkAccess", "publicNetworkAccess")),
        "minimalTlsVersion": _text(field("minimalTlsVersion", "minimalTlsVersion")),
        "restrictOutboundNetworkAccess": _text(field("restrictOutboundNetworkAccess", "restrictOutboundNetworkAccess")),
        "privateEndpoints": len(endpoints) if isinstance(endpoints, list) else 0,
        "firewallRules": rules or [],
        "firewallRuleCount": len(rules) if rules is not None else None,
        "allowAzureServicesRule": any(item == _ALLOW_AZURE_RANGE for item in ranges),
        "openInternetRules": sum(1 for item in ranges if item == _OPEN_INTERNET_RANGE),
        "entraAdmin": admin,
        "externalAdmin": bool(admin and is_external_login(admin["login"])),
        "azureADOnlyAuthentication": aad,
        "databases": db_detail,
        "databaseCount": len(db_detail),
        "defenderState": defender_state(defender_row) if defender_collected else None,
        "vaScansEnabled": va_scans_enabled(va_row) if va_collected else None,
        "failoverGroups": failover_names,
        "productionLike": production_like,
        "sources": dict(sources),
        "errors": [str(item) for item in errors if item],
    }
    record["flags"] = evaluate_server(record)
    record["flags"].extend(evaluate_server_extended(record))
    return record


def _props(raw: Any) -> Mapping[str, Any]:
    value = raw.get("properties") if isinstance(raw, Mapping) else None
    return value if isinstance(value, Mapping) else {}


def tde_status(row: Mapping[str, Any] | None) -> str | None:
    """TDE state from a transparentDataEncryption row; None when unread."""
    state = _text(_props(row).get("status") or row.get("status") if isinstance(row, Mapping) else "")
    return state or None


def defender_state(row: Mapping[str, Any] | None) -> str | None:
    """Security-alert-policy state from a server securityAlertPolicies row."""
    state = _text(_props(row).get("state") or (row.get("state") if isinstance(row, Mapping) else ""))
    return state or None


def va_scans_enabled(row: Mapping[str, Any] | None) -> bool | None:
    """Recurring VA scans from a vulnerabilityAssessments row; None unknown."""
    props = _props(row)
    recurring = props.get("recurringScans")
    node = recurring if isinstance(recurring, Mapping) else props
    value = node.get("isEnabled") if isinstance(node, Mapping) else None
    if isinstance(value, bool):
        return value
    text = _text(value).lower()
    if text in ("true", "false"):
        return text == "true"
    return None


def failover_group_names(rows: Iterable[Mapping[str, Any]] | None) -> list[str]:
    """Names of a server's failover groups from list rows."""
    return [_text(item.get("name")) for item in (rows or []) if _text(item.get("name"))]


def database_protection(row: Mapping[str, Any] | None) -> dict[str, Any]:
    """Backup posture of one database row: PITR window, redundancy, LTR."""
    props = _props(row)
    earliest = utc(props.get("earliestRestoreDate") or (row.get("earliestRestoreDate") if isinstance(row, Mapping) else None))
    now = datetime.now(timezone.utc)
    pitr_days = (now - earliest).days if earliest else None
    ltr = props.get("longTermRetentionPolicy") or (row.get("longTermRetentionPolicy") if isinstance(row, Mapping) else None)
    ltr_weekly = _text((ltr or {}).get("weeklyRetention")) if isinstance(ltr, Mapping) else ""
    return {
        "name": _text((row or {}).get("name")),
        "earliestRestoreDate": iso(earliest),
        "pitrDays": pitr_days,
        "backupStorageRedundancy": _text(props.get("requestedBackupStorageRedundancy") or props.get("currentBackupStorageRedundancy")),
        "zoneRedundant": props.get("zoneRedundant"),
        "longTermRetention": ltr_weekly or None,
    }


def evaluate_server_extended(record: Mapping[str, Any]) -> list[str]:
    """Flag codes for the extended blocks (TDE, Defender, VA, backup, HA).

    Every block degrades to "not collected" instead of a flag: absence of
    evidence is never evidence of a violation.
    """
    flags: list[str] = []
    databases = record.get("databases") or []
    user_dbs = [item for item in databases if _text(item.get("name")).lower() not in ("master", "")]
    if databases and any(item.get("tdeStatus") not in (None, "", "Enabled") for item in user_dbs):
        flags.append(FLAG_TDE_OFF)
    if record.get("defenderState") == "Disabled":
        flags.append(FLAG_DEFENDER_OFF)
    if record.get("vaScansEnabled") is False:
        flags.append(FLAG_VA_SCANS_OFF)
    pitr = [item.get("pitrDays") for item in user_dbs if isinstance(item.get("pitrDays"), int)]
    if pitr and min(pitr) < 7:
        flags.append(FLAG_BACKUP_PITR_SHORT)
    if user_dbs and all(not item.get("longTermRetention") for item in user_dbs):
        flags.append(FLAG_BACKUP_NO_LTR)
    if (
        record.get("productionLike")
        and user_dbs
        and not record.get("failoverGroups")
        and not any(item.get("zoneRedundant") is True for item in user_dbs)
    ):
        flags.append(FLAG_HA_NO_DR)
    return flags


def evaluate_license_registration(row: Mapping[str, Any] | None) -> list[str]:
    """Flag codes for one SqlVirtualMachine registration row.

    Reads ``licenseType`` from the ARG projection or the raw ``properties``
    shape so collector rows and raw ARM rows evaluate identically.
    """
    if not isinstance(row, Mapping):
        return []
    properties = row.get("properties")
    license_type = _text(row.get("licenseType"))
    if not license_type and isinstance(properties, Mapping):
        license_type = _text(properties.get("licenseType"))
    if license_type.upper() == "PAYG":
        return [FLAG_LICENSE_PAYG_REVIEW]
    return []


def evaluate_vm_disks(vm_id: str, os_caching: Any, data_disks: Iterable[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    """Per-disk caching findings for one SQL VM against SQL best practice.

    Data/log disks want ReadOnly host caching, the OS disk ReadWrite. Each
    violation is a finding row (never a silent pass): the tiering report
    reads these to discount confidence on misconfigured disks.
    """
    findings: list[dict[str, Any]] = []
    if _text(os_caching) and _text(os_caching).lower() != "readwrite":
        findings.append({
            "vmId": str(vm_id).lower(),
            "disk": "os",
            "setting": _text(os_caching),
            "expected": "ReadWrite",
            "flag": FLAG_DISK_CACHE_OS,
        })
    for disk in data_disks or []:
        caching = _text(disk.get("caching"))
        if caching and caching.lower() != "readonly":
            findings.append({
                "vmId": str(vm_id).lower(),
                "disk": _text(disk.get("name")),
                "lun": _text(disk.get("lun")),
                "setting": caching,
                "expected": "ReadOnly",
                "flag": FLAG_DISK_CACHE_DATA,
            })
    return findings


def activity_event(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    """One activity-log event in the fields the report shows; None without an id."""
    event_id = _text(raw.get("eventDataId") or raw.get("id"))
    timestamp = utc(raw.get("eventTimestamp"))
    if not event_id or timestamp is None:
        return None

    def nested(key: str) -> str:
        value = raw.get(key)
        if isinstance(value, Mapping):
            return _text(value.get("value") or value.get("localizedValue"))
        return _text(value)

    resource_id = _text(raw.get("resourceId")).lower()
    return {
        "eventId": event_id,
        "resourceId": resource_id,
        "subscriptionId": _text(raw.get("subscriptionId") or (resource_id.split("/", 3)[2] if resource_id.startswith("/subscriptions/") else "")).lower(),
        "timestamp": timestamp,
        "operation": nested("operationName"),
        "operationLabel": (
            _text(raw["operationName"].get("localizedValue")) if isinstance(raw.get("operationName"), Mapping) else ""
        ),
        "status": nested("status"),
        "subStatus": nested("subStatus"),
        "caller": _text(raw.get("caller")),
        "correlationId": _text(raw.get("correlationId")),
        "category": nested("category"),
        "level": _text(raw.get("level")),
    }


def cap_per_resource(events: Iterable[Mapping[str, Any]], limit: int = ACTIVITY_EVENTS_PER_RESOURCE) -> list[dict[str, Any]]:
    """Newest ``limit`` events per resource, de-duplicated by event id."""
    unique: dict[str, dict[str, Any]] = {}
    for item in events:
        event_id = _text(item.get("eventId"))
        if event_id and event_id not in unique:
            unique[event_id] = dict(item)
    ordered = sorted(unique.values(), key=lambda item: utc(item["timestamp"]) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    kept: list[dict[str, Any]] = []
    per_resource: Counter[str] = Counter()
    for item in ordered:
        key = item.get("resourceId") or ""
        if per_resource[key] >= limit:
            continue
        per_resource[key] += 1
        kept.append(item)
    return kept


def matches_sql(resource_id: str, sql_ids: Iterable[str]) -> bool:
    """A SQL id, a child of one, or any Microsoft.Sql / SqlVirtualMachine resource."""
    key = _text(resource_id).lower()
    if not key:
        return False
    if "/providers/microsoft.sql/" in key or "/providers/microsoft.sqlvirtualmachine/" in key:
        return True
    for sql_id in sql_ids:
        if key == sql_id or key.startswith(sql_id + "/"):
            return True
    return False


def summarize_activity(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    events = list(events)
    operations: Counter[str] = Counter(item.get("operation") or "" for item in events)
    callers: Counter[str] = Counter(item.get("caller") or "" for item in events)
    statuses: Counter[str] = Counter(item.get("status") or "" for item in events)
    return {
        "events": len(events),
        "resources": len({item.get("resourceId") or "" for item in events}),
        "callers": len([caller for caller in callers if caller]),
        "operations": [
            {"operation": name, "count": count}
            for name, count in sorted(operations.items(), key=lambda item: (-item[1], item[0]))
        ],
        "byCaller": [
            {"caller": name or "(unknown)", "count": count}
            for name, count in sorted(callers.items(), key=lambda item: (-item[1], item[0]))
        ],
        "byStatus": dict(sorted(statuses.items())),
    }


def advisor_for_sql(rows: Iterable[Mapping[str, Any]], sql_ids: Iterable[str]) -> dict[str, Any]:
    """Advisor recommendations on SQL resources grouped by category, with counts."""
    ids = sorted(set(sql_ids))
    items: list[dict[str, Any]] = []
    for row in rows:
        resource_id = _text(row.get("resourceId")).lower()
        if not matches_sql(resource_id, ids):
            continue
        items.append(
            {
                "recommendationId": _text(row.get("recommendationId")),
                "category": _text(row.get("category")) or "Advisor",
                "impact": _text(row.get("impact")),
                "problem": _text(row.get("problem")),
                "solution": _text(row.get("solution")),
                "resourceId": resource_id,
                "resourceName": resource_id.rsplit("/", 1)[-1],
                "resourceType": _text(row.get("resourceType")).lower(),
                "subscriptionName": _text(row.get("subscriptionName")),
                "lastUpdated": iso(row.get("lastUpdated")),
                "learnMoreLink": _text(row.get("learnMoreLink")),
                "recommendationTypeId": _text(row.get("recommendationTypeId")),
            }
        )
    order = {name.lower(): index for index, name in enumerate(ADVISOR_CATEGORIES)}
    impact_order = {"high": 0, "medium": 1, "low": 2}
    items.sort(
        key=lambda item: (
            order.get(item["category"].lower(), len(order)),
            impact_order.get(item["impact"].lower(), 3),
            item["resourceName"],
            item["problem"],
        )
    )
    by_category: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        by_category.setdefault(item["category"], []).append(item)
    counts = {category: len(entries) for category, entries in by_category.items()}
    high = Counter(item["category"].lower() for item in items if item["impact"].lower() == "high")
    return {
        "items": items,
        "byCategory": by_category,
        "summary": {
            "total": len(items),
            "byCategory": counts,
            "securityHigh": high.get("security", 0),
            "highAvailabilityHigh": high.get("highavailability", 0),
        },
    }


def summarize_servers(servers: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    servers = list(servers)

    def count(flag: str) -> int:
        return sum(1 for item in servers if flag in (item.get("flags") or []))

    return {
        "servers": len(servers),
        "publicAccess": count(FLAG_PUBLIC_ACCESS),
        "noTlsMinimum": count(FLAG_NO_TLS_MINIMUM),
        "sqlAuthEnabled": count(FLAG_SQL_AUTH),
        "externalAdmins": count(FLAG_EXTERNAL_ADMIN),
        "noEntraAdmin": count(FLAG_NO_ENTRA_ADMIN),
        "allowAzureServices": count(FLAG_ALLOW_AZURE_SERVICES),
        "openInternet": count(FLAG_OPEN_INTERNET),
        "outboundUnrestricted": count(FLAG_OUTBOUND_UNRESTRICTED),
        "withPrivateEndpoint": sum(1 for item in servers if int(item.get("privateEndpoints") or 0) > 0),
        "flagged": sum(1 for item in servers if item.get("flags")),
    }


NOT_COLLECTED_LIMITATION = (
    "SQL posture (server exposure, identity, activity log) has not been collected yet; "
    "the flux-daily WebJob collects it after the inventory sync (docs/SQL-WORKLOADS.md)."
)


def build_posture_section(
    *,
    servers: list[dict[str, Any]],
    servers_collected_at: Any,
    server_source: Mapping[str, Any] | None,
    advisor_rows: Iterable[Mapping[str, Any]],
    events: Iterable[Mapping[str, Any]],
    activity_collected_at: Any,
    activity_source: Mapping[str, Any] | None,
    sql_ids: Iterable[str],
    inventory_server_ids: Iterable[str],
    window_start: datetime,
    window_end: datetime,
    limitations: list[str],
) -> dict[str, Any]:
    """The report's ``posture`` payload from stored rows (no I/O here)."""
    ids = sorted({_text(item).lower() for item in sql_ids if item})
    advisor = advisor_for_sql(advisor_rows, ids)
    kept = [
        {**item, "timestamp": iso(item.get("timestamp"))}
        for item in sorted(
            (item for item in events if matches_sql(_text(item.get("resourceId")), ids)),
            key=lambda item: utc(item.get("timestamp")) or window_start,
            reverse=True,
        )
    ]
    activity = summarize_activity(kept)
    collected = servers_collected_at is not None
    if not collected and activity_collected_at is None:
        limitations.append(NOT_COLLECTED_LIMITATION)
    else:
        for name, source in (("Server exposure and identity", server_source), ("Activity log", activity_source)):
            if source and source.get("status") in ("failed", "partial") and source.get("message"):
                limitations.append(f"SQL posture: {name} collection {source['status']} on the last run: {source['message']}")
        if not collected:
            limitations.append("SQL posture: server exposure and identity have not been collected successfully yet.")
        if activity_collected_at is None:
            limitations.append("SQL posture: the activity log has not been collected successfully yet.")
    missing = sorted(set(_text(item).lower() for item in inventory_server_ids) - {item["resourceId"] for item in servers})
    if collected and missing:
        limitations.append(
            f"SQL posture: {len(missing)} Azure SQL server(s) in inventory have no posture row from the last collection."
        )
    summary = summarize_servers(servers)
    return {
        "status": "ok" if collected and activity_collected_at is not None else ("partial" if collected or activity_collected_at is not None else "not_collected"),
        "collectedAt": iso(servers_collected_at),
        "activityCollectedAt": iso(activity_collected_at),
        "summary": {
            **summary,
            "advisor": advisor["summary"],
            "activity": {
                "events": activity["events"],
                "callers": activity["callers"],
                "resources": activity["resources"],
                "days": ACTIVITY_DAYS,
                "windowStart": iso(window_start),
                "windowEnd": iso(window_end),
            },
        },
        "servers": [
            {**item, "flagLabels": [FLAG_LABELS.get(flag, flag) for flag in item.get("flags") or []]}
            for item in sorted(servers, key=lambda item: (item.get("subscriptionName") or "", item.get("name") or ""))
        ],
        "advisor": advisor["byCategory"],
        "advisorItems": advisor["items"],
        "activity": {
            **activity,
            "windowStart": iso(window_start),
            "windowEnd": iso(window_end),
            "events": kept,
            "eventCount": activity["events"],
        },
        "flagLabels": dict(FLAG_LABELS),
        "sources": {
            "servers": dict(server_source or {}),
            "activity": dict(activity_source or {}),
        },
        "method": {
            "version": METHOD_VERSION,
            "exposure": (
                "Server properties from Resource Graph (publicNetworkAccess, minimalTlsVersion, "
                "restrictOutboundNetworkAccess, privateEndpointConnections); firewall rules from the "
                "Resource Graph child type when it returns them, else ARM GET firewallRules per server. "
                "Flags: public access enabled, no TLS minimum, 0.0.0.0-0.0.0.0 (allow Azure services), "
                "0.0.0.0-255.255.255.255 (open to the internet)."
            ),
            "identity": (
                "Entra administrator (display name and type) from ARM administrators or the server's "
                "embedded administrator; azureADOnlyAuthentication false flags SQL authentication still "
                "enabled; a login starting with ext. or containing #EXT# is an external account."
            ),
            "advisor": (
                "Advisor recommendations of every category on SQL resources (the classifier's ids, "
                "children included), from the same collection Opportunities uses; Opportunities keeps "
                "its FinOps-only default."
            ),
            "activity": (
                f"Azure Monitor activity log over the last {ACTIVITY_DAYS} days per subscription for the "
                "Microsoft.Sql and Microsoft.SqlVirtualMachine providers, plus per-resource calls for SQL VMs; "
                f"newest {ACTIVITY_EVENTS_PER_RESOURCE} events per resource; caller shown as Azure reports it."
            ),
        },
    }

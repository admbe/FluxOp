"""SQL workload classifier: which inventory resources are SQL Server / Azure SQL.

Pure functions over inventory rows (``resources_current`` shape: type, name,
tags, ``managed_by`` and the Resource Graph ``raw_json``). The classification
feeds three consumers that must agree on what "SQL" means:

- the shipped virtual-tag configuration ``config/virtual-tags/sql-workload.json``
  (rules over resource-type prefixes and the ``*sql*`` name glob, the part the
  rule engine can express);
- the seed endpoint that writes overrides for what the rules cannot reach
  (VMs known to be SQL only through a SqlVirtualMachine registration or a
  MicrosoftSQLServer image, and the disks and NICs attached to a SQL VM);
- the Reports > SQL page, which classifies current inventory directly so it
  works before the tag is applied.

Kinds
-----
``sql_vm``                   a virtual machine with a SqlVirtualMachine
                             registration, a MicrosoftSQLServer image, or a
                             name matching ``*sql*``
``sql_vm_registration``      ``microsoft.sqlvirtualmachine/sqlvirtualmachines``
``azure_sql_server``         ``microsoft.sql/servers``
``azure_sql_database``       ``microsoft.sql/servers/databases`` and managed
                             instance databases
``azure_sql_managed_instance`` ``microsoft.sql/managedinstances``
``arc_sql_instance``         ``microsoft.azurearcdata/sqlserverinstances``
``arc_sql_database``         ``.../sqlserverinstances/databases``
``sql_vm_dependency``        a disk (``managedBy``) or NIC
                             (``properties.virtualMachine.id``) attached to a
                             ``sql_vm``

Raw fields are read in two spellings: the flat keys ARG_QUERY projects
(``imagePublisher``, ``sqlLicenseType``, ``attachedVmId``...) and the full
``properties`` path a Resource Graph row carries when a caller passes one
through unprojected. Rows synced before the projection gained these keys
classify by type and name only; the report says so.
"""
from __future__ import annotations

import fnmatch
import json
import re
from typing import Any, Iterable, Mapping

# The dimension a person (or the seed) marks a SQL workload with. The seed
# writes `imported` overrides with these; a person's own override on a VM is
# a classification signal in its own right (``tag``).
WORKLOAD_TAG_KEY = "workload"
WORKLOAD_TAG_VALUE = "SQL"

VIRTUAL_MACHINE_TYPE = "microsoft.compute/virtualmachines"
DISK_TYPE = "microsoft.compute/disks"
NIC_TYPE = "microsoft.network/networkinterfaces"

SQL_VM_REGISTRATION_TYPE = "microsoft.sqlvirtualmachine/sqlvirtualmachines"
AZURE_SQL_SERVER_TYPE = "microsoft.sql/servers"
AZURE_SQL_DATABASE_TYPE = "microsoft.sql/servers/databases"
AZURE_SQL_MANAGED_INSTANCE_TYPE = "microsoft.sql/managedinstances"
AZURE_SQL_MANAGED_DATABASE_TYPE = "microsoft.sql/managedinstances/databases"
ARC_SQL_INSTANCE_TYPE = "microsoft.azurearcdata/sqlserverinstances"
ARC_SQL_DATABASE_TYPE = "microsoft.azurearcdata/sqlserverinstances/databases"

# Resource types that are SQL by type alone, and the kind each maps to.
SQL_RESOURCE_TYPES: dict[str, str] = {
    SQL_VM_REGISTRATION_TYPE: "sql_vm_registration",
    AZURE_SQL_SERVER_TYPE: "azure_sql_server",
    AZURE_SQL_DATABASE_TYPE: "azure_sql_database",
    AZURE_SQL_MANAGED_INSTANCE_TYPE: "azure_sql_managed_instance",
    AZURE_SQL_MANAGED_DATABASE_TYPE: "azure_sql_database",
    ARC_SQL_INSTANCE_TYPE: "arc_sql_instance",
    ARC_SQL_DATABASE_TYPE: "arc_sql_database",
}
# The prefixes the shipped virtual-tag rule uses (resourceType starts_with).
# Sub-resources of Azure SQL servers (elastic pools, failover groups...) count
# as SQL too; the classifier maps unknown ones to azure_sql_database.
SQL_RESOURCE_TYPE_PREFIXES: tuple[str, ...] = (
    "microsoft.sql/",
    "microsoft.sqlvirtualmachine/",
    "microsoft.azurearcdata/sqlserverinstances",
)
# Case-insensitive glob on the VM name (the rule engine's ``matches``).
SQL_NAME_PATTERN = "*sql*"
SQL_IMAGE_PUBLISHER = "microsoftsqlserver"

KINDS: tuple[str, ...] = (
    "sql_vm",
    "sql_vm_registration",
    "azure_sql_server",
    "azure_sql_database",
    "azure_sql_managed_instance",
    "arc_sql_instance",
    "arc_sql_database",
    "sql_vm_dependency",
)

LICENCE_AHUB = "AHUB"
LICENCE_PAYG = "PAYG"
LICENCE_DR = "DR"
LICENCE_NOT_SET = "NotSet"
EDITION_UNKNOWN = "Unknown"

# FOCUS charge rows that bill a SQL Server licence on a VM: the meter
# category is "Virtual Machines Licenses" and the subcategory names the SQL
# edition ("SQL Server Enterprise", "SQL Server Standard"...). AHUB VMs have
# no such rows; PAYG VMs do. Shared with the report's licence-cost query.
SQL_LICENCE_METER_CATEGORY = "virtual machines licenses"
SQL_LICENCE_METER_PATTERN = "%sql%"

_EDITION_WORDS = ("enterprise", "standard", "express", "developer", "web")
_SQL_VERSION = re.compile(r"sql\s*(20\d\d)", re.IGNORECASE)


def _norm(value: Any) -> str:
    return str(value or "").strip().lower()


def raw_of(row: Mapping[str, Any]) -> dict[str, Any]:
    """The Resource Graph row: ``raw`` (dict) or ``raw_json``/``rawJson`` (text)."""
    raw = row.get("raw")
    if isinstance(raw, dict):
        return raw
    text = row.get("raw_json") if row.get("raw_json") is not None else row.get("rawJson")
    if isinstance(text, dict):
        return text
    if isinstance(text, (str, bytes)) and text:
        try:
            parsed = json.loads(text)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _path(raw: Mapping[str, Any], *keys: str) -> Any:
    node: Any = raw
    for key in keys:
        if not isinstance(node, Mapping):
            return None
        node = node.get(key)
    return node


def _field(raw: Mapping[str, Any], flat: str, *path: str) -> str:
    """A projected flat key first, then the full ``properties`` path."""
    value = raw.get(flat)
    if value in (None, ""):
        value = _path(raw, *path) if path else None
    return str(value or "").strip()


def tags_of(row: Mapping[str, Any]) -> dict[str, str]:
    tags = row.get("tags")
    if isinstance(tags, str):
        try:
            tags = json.loads(tags or "{}")
        except ValueError:
            tags = {}
    if not isinstance(tags, Mapping):
        tags = raw_of(row).get("tags")
    if not isinstance(tags, Mapping):
        return {}
    return {str(key): str(value or "") for key, value in tags.items()}


def resource_type_of(row: Mapping[str, Any]) -> str:
    return _norm(row.get("resourceType") or row.get("resource_type"))


def resource_id_of(row: Mapping[str, Any]) -> str:
    return str(row.get("resourceId") or row.get("resource_id") or "").strip()


def name_matches_sql(name: Any) -> bool:
    return fnmatch.fnmatchcase(_norm(name), SQL_NAME_PATTERN)


def is_sql_resource_type(resource_type: Any) -> bool:
    rtype = _norm(resource_type)
    return rtype in SQL_RESOURCE_TYPES or any(rtype.startswith(prefix) for prefix in SQL_RESOURCE_TYPE_PREFIXES)


_LICENCE_LABELS = {
    # SQL IaaS registration: properties.sqlServerLicenseType
    "ahub": LICENCE_AHUB,
    "ahb": LICENCE_AHUB,
    "azure hybrid benefit": LICENCE_AHUB,
    "payg": LICENCE_PAYG,
    "dr": LICENCE_DR,
    # Arc-enabled SQL: properties.licenseType
    "paid": "Paid",
    "free": "Free",
    "hadr": "HADR",
    "licenseonly": "LicenseOnly",
}


def normalize_licence(value: Any) -> str:
    """``AHUB``/``PAYG``/``DR`` from a registration, the Arc labels as they
    are, ``NotSet`` for anything missing or unknown."""
    return _LICENCE_LABELS.get(_norm(value), LICENCE_NOT_SET)


def normalize_edition(value: Any) -> str:
    """``Enterprise``/``Standard``/``Express``/``Developer``/``Web`` from a
    registration ``sqlImageSku`` or an image SKU such as ``sqldev-gen2``."""
    text = _norm(value)
    if not text:
        return EDITION_UNKNOWN
    if "sqldev" in text or "dev" == text:
        return "Developer"
    for word in _EDITION_WORDS:
        if word in text:
            return word.capitalize()
    return EDITION_UNKNOWN


def sql_version_from(*values: Any) -> str:
    """``SQL 2019`` from an offer such as ``sql2019-ws2019`` or ``SQL2022-WS2022``."""
    for value in values:
        match = _SQL_VERSION.search(str(value or ""))
        if match:
            return f"SQL {match.group(1)}"
    return ""


# --- per-type readers -------------------------------------------------------


def registration_fields(row: Mapping[str, Any]) -> dict[str, str]:
    raw = raw_of(row)
    vm_id = _field(raw, "sqlVmResourceId", "properties", "virtualMachineResourceId")
    image_sku = _field(raw, "sqlImageSku", "properties", "sqlImageSku")
    image_offer = _field(raw, "sqlImageOffer", "properties", "sqlImageOffer")
    return {
        "vmId": vm_id.lower(),
        "licence": normalize_licence(_field(raw, "sqlLicenseType", "properties", "sqlServerLicenseType")),
        "edition": normalize_edition(image_sku),
        "version": sql_version_from(image_offer),
        "image": image_offer,
        "management": _field(raw, "sqlManagementMode", "properties", "sqlManagement"),
    }


def vm_image_fields(row: Mapping[str, Any]) -> dict[str, str]:
    raw = raw_of(row)
    publisher = _field(raw, "imagePublisher", "properties", "storageProfile", "imageReference", "publisher")
    offer = _field(raw, "imageOffer", "properties", "storageProfile", "imageReference", "offer")
    sku = _field(raw, "imageSku", "properties", "storageProfile", "imageReference", "sku")
    return {
        "publisher": publisher,
        "offer": offer,
        "sku": sku,
        "image": "/".join(part for part in (publisher, offer, sku) if part),
        "osLicence": _field(raw, "licenseType", "properties", "licenseType"),
        "osType": _field(raw, "osType", "properties", "storageProfile", "osDisk", "osType"),
        "vmSize": _field(raw, "vmSize", "properties", "hardwareProfile", "vmSize"),
        "powerState": _field(raw, "powerState", "properties", "extended", "instanceView", "powerState", "code"),
    }


def attached_vm_id(row: Mapping[str, Any]) -> str:
    """The VM a disk (``managedBy``) or NIC (``properties.virtualMachine.id``) belongs to."""
    raw = raw_of(row)
    rtype = resource_type_of(row)
    if rtype == DISK_TYPE:
        return _norm(row.get("managedBy") or row.get("managed_by") or raw.get("managedBy"))
    if rtype == NIC_TYPE:
        return _norm(_field(raw, "attachedVmId", "properties", "virtualMachine", "id"))
    return ""


def arc_instance_fields(row: Mapping[str, Any]) -> dict[str, str]:
    raw = raw_of(row)
    return {
        "edition": normalize_edition(_field(raw, "sqlEdition", "properties", "edition")),
        "version": _field(raw, "sqlVersion", "properties", "version"),
        "licence": normalize_licence(_field(raw, "licenseType", "properties", "licenseType")),
        "hostId": _norm(_field(raw, "hostResourceId", "properties", "containerResourceId")),
        "instanceName": _field(raw, "sqlInstanceName", "properties", "instanceName"),
        "status": _field(raw, "sqlStatus", "properties", "status"),
    }


def azure_sql_fields(row: Mapping[str, Any]) -> dict[str, str]:
    raw = raw_of(row)
    return {
        "sku": _field(raw, "skuName", "sku", "name") or str(row.get("sku") or ""),
        "tier": _field(raw, "skuTier", "sku", "tier"),
        "objective": _field(raw, "serviceObjective", "properties", "currentServiceObjectiveName"),
        "status": _field(raw, "sqlStatus", "properties", "status"),
    }


# --- classification -----------------------------------------------------------


class SqlContext:
    """Cross-row facts: registrations by VM id, tagged ids and the SQL VM id set."""

    def __init__(self, tagged_vm_ids: Iterable[str] = ()) -> None:
        self.registrations: dict[str, dict[str, Any]] = {}
        self.sql_vm_ids: set[str] = set()
        # VMs a person tagged ``workload = SQL`` by hand. Azure shows nothing
        # for a SQL Server installed inside the guest with no registration,
        # no SQL image and no "sql" in its name, so the human decision is the
        # only evidence there is; the estate had six such servers on
        # 2026-09-19 (docs/SQL-WORKLOADS.md).
        self.tagged_vm_ids: set[str] = {str(item).lower() for item in tagged_vm_ids if item}

    @classmethod
    def build(cls, rows: Iterable[Mapping[str, Any]], tagged_vm_ids: Iterable[str] = ()) -> "SqlContext":
        context = cls(tagged_vm_ids)
        pending: list[Mapping[str, Any]] = []
        for row in rows:
            rtype = resource_type_of(row)
            if rtype == SQL_VM_REGISTRATION_TYPE:
                fields = registration_fields(row)
                if fields["vmId"]:
                    context.registrations[fields["vmId"]] = {
                        **fields, "registrationId": resource_id_of(row),
                    }
            elif rtype == VIRTUAL_MACHINE_TYPE:
                pending.append(row)
        for row in pending:
            if classify_vm(row, context) is not None:
                context.sql_vm_ids.add(resource_id_of(row).lower())
        return context


def classify_vm(row: Mapping[str, Any], context: SqlContext | None = None) -> dict[str, Any] | None:
    resource_id = resource_id_of(row).lower()
    registration = (context.registrations.get(resource_id) if context else None) or {}
    image = vm_image_fields(row)
    signals: list[str] = []
    if registration:
        signals.append("registration")
    if _norm(image["publisher"]) == SQL_IMAGE_PUBLISHER:
        signals.append("image")
    if name_matches_sql(row.get("name")):
        signals.append("name")
    if context is not None and resource_id in context.tagged_vm_ids:
        signals.append("tag")
    if not signals:
        return None
    edition = registration.get("edition") or EDITION_UNKNOWN
    if edition == EDITION_UNKNOWN:
        edition = normalize_edition(image["sku"])
    version = registration.get("version") or sql_version_from(image["offer"], image["sku"])
    return {
        "kind": "sql_vm",
        "signals": signals,
        "ruleReachable": "name" in signals,
        "edition": edition,
        "licence": registration.get("licence") or LICENCE_NOT_SET,
        "version": version,
        "image": image["image"] or registration.get("image", ""),
        "osLicence": image["osLicence"],
        "osType": image["osType"],
        "vmSize": image["vmSize"] or str(row.get("sku") or ""),
        "powerState": image["powerState"],
        "registrationId": registration.get("registrationId", ""),
        "sqlVmId": resource_id,
    }


def classify_resource(row: Mapping[str, Any], context: SqlContext | None = None) -> dict[str, Any] | None:
    """Classify one inventory row; ``None`` when it is not a SQL resource.

    ``context`` (from ``SqlContext.build``) supplies the registration -> VM
    link and the SQL VM id set that dependencies need. Without it a VM is
    classified by image and name only and dependencies are never found.
    """
    rtype = resource_type_of(row)
    if rtype == VIRTUAL_MACHINE_TYPE:
        return classify_vm(row, context)
    if rtype in (DISK_TYPE, NIC_TYPE):
        owner = attached_vm_id(row)
        if context and owner and owner in context.sql_vm_ids:
            return {
                "kind": "sql_vm_dependency",
                "signals": ["attached"],
                "ruleReachable": False,
                "edition": "",
                "licence": "",
                "version": "",
                "image": "",
                "sqlVmId": owner,
            }
        return None
    if rtype == SQL_VM_REGISTRATION_TYPE:
        fields = registration_fields(row)
        return {
            "kind": "sql_vm_registration",
            "signals": ["type"],
            "ruleReachable": True,
            "edition": fields["edition"],
            "licence": fields["licence"],
            "version": fields["version"],
            "image": fields["image"],
            "management": fields["management"],
            "sqlVmId": fields["vmId"],
        }
    if rtype == ARC_SQL_INSTANCE_TYPE:
        fields = arc_instance_fields(row)
        return {"kind": "arc_sql_instance", "signals": ["type"], "ruleReachable": True, "image": "", **fields}
    if rtype == ARC_SQL_DATABASE_TYPE:
        return {
            "kind": "arc_sql_database", "signals": ["type"], "ruleReachable": True,
            "edition": "", "licence": "", "version": "", "image": "",
            "instanceId": _parent_id(resource_id_of(row)),
        }
    if is_sql_resource_type(rtype):
        kind = SQL_RESOURCE_TYPES.get(rtype)
        if kind is None:
            kind = "azure_sql_database" if rtype.startswith("microsoft.sql/") else "sql_vm_registration"
        fields = azure_sql_fields(row)
        return {
            "kind": kind, "signals": ["type"], "ruleReachable": True,
            "edition": fields["tier"] or "", "licence": "", "version": "", "image": "",
            "sku": fields["sku"], "tier": fields["tier"], "objective": fields["objective"],
            "status": fields["status"],
            "serverId": _parent_id(resource_id_of(row)) if kind == "azure_sql_database" else "",
        }
    return None


def _parent_id(resource_id: str) -> str:
    """The parent resource id of a child resource (``.../databases/x`` -> server)."""
    parts = resource_id.rstrip("/").split("/")
    return "/".join(parts[:-2]).lower() if len(parts) > 2 else ""


def classify_estate(
    rows: Iterable[Mapping[str, Any]], tagged_vm_ids: Iterable[str] = ()
) -> dict[str, dict[str, Any]]:
    """Every SQL resource in ``rows``, keyed by lower-cased resource id.

    ``tagged_vm_ids`` are VMs a person tagged ``workload = SQL`` by hand;
    they classify as SQL VMs with the ``tag`` signal, and their disks and
    NICs follow as dependencies like any other SQL VM's.
    """
    rows = list(rows)
    context = SqlContext.build(rows, tagged_vm_ids)
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        classification = classify_resource(row, context)
        if classification is not None:
            result[resource_id_of(row).lower()] = classification
    return result


def rule_reachable(row: Mapping[str, Any], classification: Mapping[str, Any]) -> bool:
    """Whether the shipped rules (type prefix, ``*sql*`` VM name) tag this resource."""
    if classification.get("kind") == "sql_vm":
        return name_matches_sql(row.get("name"))
    if classification.get("kind") == "sql_vm_dependency":
        return False
    return is_sql_resource_type(resource_type_of(row))

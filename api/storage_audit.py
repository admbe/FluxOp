"""Dormant storage classification (docs/DORMANT-STORAGE.md).

Pure functions over collected evidence: no Azure calls, no database. The
collector gathers facts, this decides what they mean, and both the job and
the report read the same verdicts.

Written after a real case (2026-09-20): two storage accounts in the AVD
estate, ``vdistdiagexample`` and ``vdistdiagexample``, held 20.3 TiB of Windows
Azure Diagnostics **table** data written 2021-2023, cost $919 per 30 days,
and nothing had referenced them for years. Two lessons shape this module:

* **Capacity hides in the wrong service.** Their ``BlobCapacity`` was 0; the
  data was in tables. Every account is judged on all four services.
* **A resource is dormant only with positive evidence.** No traffic *and* no
  reference *and* known-stale provenance. Absence of a tag proves nothing,
  so the third verdict is ``suspect``, not ``dormant``.

The patterns that look orphaned and are not -- Site Recovery seed and replica
disks, restore points under a live policy -- are named here so every consumer
treats them the same way.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

DORMANT = "dormant"
SUSPECT = "suspect"
LIVE = "live"

# Container/table name prefixes that say what wrote the data. Diagnostics and
# migration scratch outlive their workload; the rest are named for context.
PROVENANCE_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"^wad(metrics|performancecounters|diagnostic|windowseventlog)", "Windows Azure Diagnostics (classic guest diagnostics)"),
    (r"^bootdiagnostics-", "VM boot diagnostics"),
    (r"^insights-(logs|metrics)-", "Azure Monitor diagnostic settings export"),
    (r"^azure-webjobs-", "App Service WebJobs runtime"),
    (r"^(migration|migrate|asrseed|vhds?)$", "migration or replication scratch"),
    (r"^\$logs$", "classic storage analytics logs"),
)

# Disks and restore points that look abandoned and are load-bearing.
LIVE_DISK_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"(?i)-asrreplica$", "Site Recovery replica target"),
    (r"(?i)^asrseeddisk-", "Site Recovery seed disk"),
)

# Services an account can hold data in. The first case hid in tables.
CAPACITY_METRICS: tuple[tuple[str, str], ...] = (
    ("blobServices", "BlobCapacity"),
    ("tableServices", "TableCapacity"),
    ("queueServices", "QueueCapacity"),
    ("fileServices", "FileCapacity"),
)

# A premium file or block-blob account reports transactions on the service,
# not the account: an account-scope read of 0 there means "not measured".
PREMIUM_SKUS = ("premium_lrs", "premium_zrs", "premiumv2_lrs", "premiumv2_zrs")

GIB = 1024 ** 3


@dataclass
class Verdict:
    """What a resource is, why, and what to do about it."""

    status: str
    evidence: list[str] = field(default_factory=list)
    action: str = ""
    missing: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "evidence": "; ".join(self.evidence),
            "action": self.action,
            "missingEvidence": "; ".join(self.missing),
        }


def _f(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def provenance(names: Iterable[str]) -> str:
    """What wrote the data, from container/table/share names."""
    labels: list[str] = []
    for name in names:
        lowered = str(name or "").lower()
        for pattern, label in PROVENANCE_PATTERNS:
            if re.search(pattern, lowered) and label not in labels:
                labels.append(label)
    return "; ".join(labels)


def transactions_measurable(sku: str, capacity_service: str | None) -> bool:
    """Whether an account-scope Transactions read means anything.

    Premium accounts report transactions per service, so a zero at account
    scope is silence, not evidence (found 2026-09-20: the busiest FSLogix
    share in the estate read 0 transactions at account scope).
    """
    if str(sku or "").lower() in PREMIUM_SKUS:
        return False
    return capacity_service != "fileServices" or str(sku or "").lower() not in PREMIUM_SKUS


def classify_account(account: Mapping[str, Any]) -> Verdict:
    """Classify one storage account from its capacities, traffic and references.

    ``account`` carries: ``sku``, per-service capacity in bytes
    (``blobBytes``, ``tableBytes``, ``queueBytes``, ``fileBytes``, any of
    which may be ``None`` for "not measured"), ``transactions`` over the
    window with ``transactionDays``, ``references`` (resources pointing at
    it), ``containerNames`` and ``cost30``.
    """
    sku = str(account.get("sku") or "")
    capacities = {
        "blob": _f(account.get("blobBytes")),
        "table": _f(account.get("tableBytes")),
        "queue": _f(account.get("queueBytes")),
        "file": _f(account.get("fileBytes")),
    }
    measured = {key: value for key, value in capacities.items() if value is not None}
    held = {key: value for key, value in measured.items() if value > 0}
    references = [str(item) for item in (account.get("references") or []) if item]
    transactions = _f(account.get("transactions"))
    days = int(account.get("transactionDays") or 0)
    names = list(account.get("containerNames") or [])
    source = provenance(names)
    evidence: list[str] = []
    missing: list[str] = []

    for key, value in sorted(held.items(), key=lambda item: -item[1]):
        evidence.append(f"{value / GIB:,.0f} GiB in {key} storage")
    if not measured:
        missing.append("no capacity metric returned for any service")
    elif len(measured) < 4:
        missing.append("capacity unavailable for: " + ", ".join(sorted(set(capacities) - set(measured))))

    if references:
        return Verdict(
            LIVE,
            evidence + [f"referenced by {len(references)}: " + ", ".join(references[:3])],
            action="Keep - something points at it.",
            missing=missing,
        )

    traffic_meaningful = str(sku).lower() not in PREMIUM_SKUS
    if transactions is None or not days:
        missing.append("no transaction metric")
    elif not traffic_meaningful:
        missing.append(f"transactions not measurable at account scope for {sku}")
    elif transactions > 0:
        return Verdict(
            LIVE,
            evidence + [f"{transactions:,.0f} transactions in {days} days"],
            action="Keep - in active use.",
            missing=missing,
        )
    else:
        evidence.append(f"zero transactions in {days} days")

    if source:
        evidence.append(f"content is {source}")

    quiet = traffic_meaningful and transactions == 0 and days > 0
    if quiet and not references:
        action = "Propose deletion after an owner check"
        if held:
            biggest = max(held.items(), key=lambda item: item[1])
            action += f" - it still holds {biggest[1] / GIB:,.0f} GiB of {biggest[0]} data, so export first if it may be needed."
        return Verdict(DORMANT, evidence, action=action, missing=missing)

    return Verdict(
        SUSPECT,
        evidence or ["no capacity or traffic evidence available"],
        action="Confirm with the evidence below before proposing anything.",
        missing=missing or ["traffic could not be measured"],
    )


def classify_disk(disk: Mapping[str, Any]) -> Verdict:
    """Classify an unattached managed disk.

    Site Recovery seed and replica disks are unattached by design: they are
    the DR target. They count as live while their source VM exists, and as
    dormant only once it does not.
    """
    name = str(disk.get("name") or "")
    attached_to = str(disk.get("managedBy") or "")
    size = _f(disk.get("sizeBytes")) or 0.0
    source_vm = disk.get("sourceVm")
    if attached_to:
        return Verdict(LIVE, [f"attached to {attached_to.rsplit('/', 1)[-1]}"], action="Keep.")
    for pattern, label in LIVE_DISK_PATTERNS:
        if re.search(pattern, name):
            if source_vm:
                return Verdict(LIVE, [f"{label} for {source_vm}"], action="Keep - live replication target.")
            return Verdict(
                DORMANT,
                [f"{label}, {size / GIB:,.0f} GiB, but no VM matching its source name exists"],
                action="Check Site Recovery for a replication item; if none, propose deletion.",
            )
    return Verdict(
        DORMANT,
        [f"unattached, {size / GIB:,.0f} GiB"],
        action="Propose deletion after an owner check.",
    )


# A snapshot or restore point this young is a working copy, not a leftover.
SNAPSHOT_RECENT_DAYS = 30
# One of an existing disk this old has outlived an ordinary change window.
SNAPSHOT_OLD_DAYS = 90


def backup_managed(resource_group: str, name: str, tags: Mapping[str, Any] | None) -> bool:
    """Whether Azure Backup owns the lifecycle (its policy expires these).

    Instant-restore snapshots and enhanced-policy restore point collections
    land in ``AzureBackupRG_<region>_<n>`` and are named ``AzureBackup_...``;
    Backup-vault disk snapshots carry Azure Backup tags in the snapshot
    resource group the policy names.
    """
    if str(resource_group or "").lower().startswith("azurebackuprg"):
        return True
    if str(name or "").lower().startswith("azurebackup_"):
        return True
    for key, value in (tags or {}).items():
        if "azurebackup" in f"{key}={value}".lower().replace(" ", ""):
            return True
    return False


def _age_text(age_days: float | None) -> str:
    return "age unknown" if age_days is None else f"{age_days:,.0f} days old"


def classify_snapshot(snapshot: Mapping[str, Any]) -> Verdict:
    """Classify a managed disk snapshot from its age and whether its source
    disk still exists.

    ``snapshot`` carries ``name``, ``resourceGroup``, ``tags``, ``sizeBytes``,
    ``ageDays`` (None when the creation time is unknown), ``sourceId`` (the
    disk or snapshot it was taken from; empty for an import from a VHD) and
    ``sourceExists`` (True, False, or None when disk inventory was not read).
    Only a snapshot whose source is gone, and which is past the working-copy
    age, is dormant: an old snapshot of a live disk may be a deliberate
    restore point, so it is suspect.
    """
    age = _f(snapshot.get("ageDays"))
    size = _f(snapshot.get("sizeBytes")) or 0.0
    source_id = str(snapshot.get("sourceId") or "")
    source_name = source_id.rsplit("/", 1)[-1] if source_id else ""
    exists = snapshot.get("sourceExists")
    evidence = [f"{size / GIB:,.0f} GiB, {_age_text(age)}"]
    if backup_managed(str(snapshot.get("resourceGroup") or ""), str(snapshot.get("name") or ""), snapshot.get("tags")):
        return Verdict(LIVE, evidence + ["managed by Azure Backup"], action="Keep - the backup policy expires it.")
    if age is not None and age < SNAPSHOT_RECENT_DAYS:
        return Verdict(LIVE, evidence + ["recent"], action="Keep.")
    if not source_id:
        return Verdict(
            SUSPECT,
            evidence + ["not taken from a managed disk (imported from a VHD)"],
            action="Confirm with the owner whether it is still needed.",
            missing=["what the snapshot is for"],
        )
    if exists is None:
        return Verdict(
            SUSPECT,
            evidence + [f"taken from {source_name}"],
            action="Confirm the source disk before proposing anything.",
            missing=["disk inventory (whether the source disk still exists)"],
        )
    if exists:
        if age is not None and age >= SNAPSHOT_OLD_DAYS:
            return Verdict(
                SUSPECT,
                evidence + [f"its source disk {source_name} still exists"],
                action="Confirm it is still a wanted restore point; an old copy of a live disk is often forgotten.",
                missing=["whether a retention requirement covers it"],
            )
        return Verdict(LIVE, evidence + [f"its source disk {source_name} still exists"], action="Keep.")
    if age is None:
        return Verdict(
            SUSPECT,
            evidence + [f"its source {source_name} no longer exists"],
            action="Confirm its age and owner before proposing anything.",
            missing=["creation time"],
        )
    return Verdict(
        DORMANT,
        evidence + [f"its source {source_name} no longer exists"],
        action="Propose deletion after an owner check - copy it out first if the data may be needed.",
    )


def classify_restore_point_collection(collection: Mapping[str, Any]) -> Verdict:
    """Classify a VM restore point collection from whether its VM exists.

    ``collection`` carries ``name``, ``resourceGroup``, ``tags``, ``sourceId``
    (the VM) and ``sourceExists`` (True, False, or None when not read). An
    Azure Backup collection whose VM is gone may be retained data after
    "stop protection, retain data", so it is suspect, never dormant.
    """
    source_id = str(collection.get("sourceId") or "")
    source_name = source_id.rsplit("/", 1)[-1] if source_id else ""
    exists = collection.get("sourceExists")
    managed = backup_managed(str(collection.get("resourceGroup") or ""), str(collection.get("name") or ""), collection.get("tags"))
    if exists is None or not source_id:
        return Verdict(
            SUSPECT,
            ["source VM not known" if not source_id else f"for VM {source_name}"],
            action="Confirm the source VM before proposing anything.",
            missing=["VM inventory (whether the source VM still exists)"] if source_id else ["source VM"],
        )
    if exists:
        if managed:
            return Verdict(LIVE, [f"for VM {source_name}", "managed by Azure Backup"], action="Keep - the backup policy expires it.")
        return Verdict(LIVE, [f"for VM {source_name}, which still exists"], action="Keep.")
    if managed:
        return Verdict(
            SUSPECT,
            [f"its VM {source_name} no longer exists", "created by Azure Backup"],
            action="Check the vault: if protection was stopped with data retained on purpose, keep it; otherwise delete the backup data.",
            missing=["whether the retained recovery points are still required"],
        )
    return Verdict(
        DORMANT,
        [f"its VM {source_name} no longer exists"],
        action="Propose deletion after an owner check.",
    )


def classify_vault(vault: Mapping[str, Any]) -> Verdict:
    """A vault with no protected items still bills for retained recovery points.

    ``items`` None means the count was not read; that is never evidence of an
    empty vault."""
    if vault.get("items") is None:
        return Verdict(
            SUSPECT,
            ["protected items not measured"],
            action="Confirm the vault's protected items before proposing anything.",
            missing=["protected item count"],
        )
    items = int(vault.get("items") or 0)
    stale = int(vault.get("staleItems") or 0)
    replicated = int(vault.get("replicated") or 0)
    if replicated:
        unhealthy = int(vault.get("unhealthyReplicated") or 0)
        evidence = [f"{replicated} machines replicated by Site Recovery"]
        if items:
            evidence.append(f"{items} protected backup items")
        if unhealthy:
            evidence.append(f"{unhealthy} replications not healthy")
        return Verdict(LIVE, evidence, action="Keep - live disaster recovery.")
    if items == 0 and _MIGRATE_VAULT.search(str(vault.get("name") or "")):
        # Azure Migrate replication items are not in Resource Graph, so an
        # empty count is not evidence here; post-migration leftovers are
        # common but need a look in Azure Migrate first.
        return Verdict(
            SUSPECT,
            ["no backup or Site Recovery items; Azure Migrate replication is not visible to this audit"],
            action="Check the Azure Migrate project for replicating servers; if the migration is finished, propose deletion.",
            missing=["Azure Migrate replication items"],
        )
    if items == 0:
        return Verdict(
            DORMANT,
            ["no protected items"],
            action="Check for soft-deleted items and retained recovery points, then propose deletion.",
        )
    stopped = int(vault.get("stoppedItems") or 0)
    if stopped and stopped == items:
        return Verdict(
            SUSPECT,
            [f"all {items} protected items have protection stopped; retained recovery points still bill"],
            action="Confirm the retained backups are still needed; if not, delete the backup data to stop the charge.",
            missing=["whether the retained recovery points are still required"],
        )
    if stale and stale == items:
        return Verdict(
            SUSPECT,
            [f"all {items} protected items last backed up over 14 days ago"],
            action="Confirm the sources still exist; a vault protecting deleted VMs keeps billing.",
            missing=["whether each source resource still exists"],
        )
    return Verdict(LIVE, [f"{items} protected items"], action="Keep.")


_MIGRATE_VAULT = re.compile(r"migratevault|^az-?mig|azmig|azm\d", re.IGNORECASE)


def classify_workspace(workspace: Mapping[str, Any]) -> Verdict:
    """A Log Analytics workspace with no ingestion but paid retention."""
    ingested = _f(workspace.get("ingestedBytes"))
    days = int(workspace.get("windowDays") or 0)
    retention = int(workspace.get("retentionDays") or 0)
    if ingested is None or not days:
        return Verdict(SUSPECT, ["ingestion not measured"], missing=["Usage table query"])
    if ingested > 0:
        return Verdict(LIVE, [f"{ingested / GIB:,.1f} GiB ingested in {days} days"], action="Keep.")
    if retention > 31:
        return Verdict(
            DORMANT,
            [f"no ingestion in {days} days, retention set to {retention} days"],
            action="Propose deletion, or drop retention to 31 days if the history is still wanted.",
        )
    return Verdict(
        DORMANT,
        [f"no ingestion in {days} days"],
        action="Propose deletion after confirming nothing queries it.",
    )


def summarize(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Totals by verdict and by type, for the report header."""
    by_status: dict[str, dict[str, float]] = {}
    by_type: dict[str, dict[str, float]] = {}
    total = 0.0
    dormant_cost = 0.0
    for row in rows:
        status = str(row.get("status") or SUSPECT)
        kind = str(row.get("resourceType") or "")
        cost = _f(row.get("cost30")) or 0.0
        total += cost
        bucket = by_status.setdefault(status, {"count": 0, "cost30": 0.0})
        bucket["count"] += 1
        bucket["cost30"] += cost
        kind_bucket = by_type.setdefault(kind, {"count": 0, "cost30": 0.0})
        kind_bucket["count"] += 1
        kind_bucket["cost30"] += cost
        if status == DORMANT:
            dormant_cost += cost
    for bucket in list(by_status.values()) + list(by_type.values()):
        bucket["cost30"] = round(bucket["cost30"], 2)
    return {
        "cost30": round(total, 2),
        "dormantCost30d": round(dormant_cost, 2),
        "dormantCostAnnualized": round(dormant_cost * 365 / 30, 2),
        "byStatus": by_status,
        "byType": by_type,
    }

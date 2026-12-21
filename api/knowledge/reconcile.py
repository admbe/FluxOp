"""Daily reconciliation: does the projection still match its sources?

Counts source rows against entities, finds edges pointing at nothing,
duplicate aliases, stale observations and unprocessed outbox events, and
records the report. A failing report never changes data; it is a signal for
the operator and for status().
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any

import duckdb

from .models import SINGLE_VALUED_PREDICATES
from .store import KnowledgeStore

_logger = logging.getLogger(__name__)

STALE_AFTER_DAYS = 3

_SOURCE_TYPES = {
    "vm": "microsoft.compute/virtualmachines",
    "disk": "microsoft.compute/disks",
    "nic": "microsoft.network/networkinterfaces",
    "sql_vm_registration": "microsoft.sqlvirtualmachine/sqlvirtualmachines",
}


def _source_counts(database: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    try:
        with database.connect(read_only=True) as db:
            for kind, resource_type in _SOURCE_TYPES.items():
                row = db.execute("SELECT count(*) FROM resources_current WHERE lower(resource_type) = ?", [resource_type]).fetchone()
                counts[kind] = int(row[0]) if row else 0
            row = db.execute(
                "SELECT count(*) FROM resources_current WHERE lower(resource_type) = ? AND managed_by <> ''",
                [_SOURCE_TYPES["disk"]],
            ).fetchone()
            counts["disk_attached"] = int(row[0]) if row else 0
            row = db.execute(
                "SELECT count(*) FROM resources_current WHERE lower(resource_type) = ? AND coalesce(json_extract_string(raw_json, '$.attachedVmId'), '') <> ''",
                [_SOURCE_TYPES["nic"]],
            ).fetchone()
            counts["nic_attached"] = int(row[0]) if row else 0
    except Exception as error:  # noqa: BLE001 - any source failure is reported, never raised
        _logger.warning("knowledge reconcile: source counts unavailable: %s", error)
        counts["_error"] = str(error)[:200]
    return counts


def reconcile(database: Any, store: KnowledgeStore, *, tenant_id: str, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    generation = store.active_generation(tenant_id)
    source = _source_counts(database)
    entities = store.entity_type_counts(tenant_id)
    predicates = store.predicate_counts(tenant_id)
    orphan_total, orphan_sample = store.orphan_assertions(tenant_id, limit=25)
    duplicates = store.duplicate_aliases(tenant_id)
    stale = store.stale_assertions(tenant_id, now - timedelta(days=STALE_AFTER_DAYS))
    pending = store.pending_events(tenant_id, limit=5000)

    problems: list[str] = []
    comparisons: dict[str, dict[str, int]] = {}
    if "_error" in source:
        problems.append(f"source counts unavailable: {source.pop('_error')}")
    for kind in ("disk", "nic", "sql_vm_registration"):
        if kind in source:
            comparisons[kind] = {"source": source[kind], "projected": entities.get(kind, 0)}
            if entities.get(kind, 0) < source[kind]:
                problems.append(f"{kind}: {source[kind]} in resources_current, {entities.get(kind, 0)} projected")
    if "vm" in source:
        # The AVD register can name a VM the inventory lacks, so projected >= source is fine.
        comparisons["vm"] = {"source": source["vm"], "projected": entities.get("vm", 0)}
        if entities.get("vm", 0) < source["vm"]:
            problems.append(f"vm: {source['vm']} in resources_current, {entities.get('vm', 0)} projected")
    expected_attached = source.get("disk_attached", 0) + source.get("nic_attached", 0)
    if source and predicates.get("ATTACHED_TO", 0) != expected_attached:
        problems.append(f"ATTACHED_TO: {predicates.get('ATTACHED_TO', 0)} projected, {expected_attached} attachment fields in source")
    if orphan_total:
        problems.append(f"{orphan_total} active edge(s) point at an entity not in the store")
    if duplicates:
        problems.append(f"{duplicates} alias(es) resolve to more than one entity")
    if stale:
        problems.append(f"{stale} active assertion(s) not observed for {STALE_AFTER_DAYS}+ days")
    violations = {name: store.single_valued_violations(tenant_id, name) for name in sorted(SINGLE_VALUED_PREDICATES)}
    for name, count in violations.items():
        if count:
            problems.append(f"{count} subject(s) have more than one active {name}; the predicate is single-valued")
    if generation is None:
        problems.append("no active generation")

    report = {
        "checkedAt": now.isoformat(),
        "generation": generation.generation_id if generation else None,
        "publication": generation.publication_id if generation else None,
        "comparisons": comparisons,
        "attachmentFieldsInSource": expected_attached,
        "predicates": predicates,
        "orphanEdges": {"total": orphan_total, "sample": orphan_sample},
        "duplicateAliases": duplicates,
        "singleValuedViolations": violations,
        "staleAssertions": stale,
        "pendingOutboxEvents": len(pending),
        "problems": problems,
    }
    healthy = not problems
    run_id = store.record_reconciliation(tenant_id, report, healthy=healthy, generation_id=generation.generation_id if generation else "")
    report["runId"] = run_id
    report["healthy"] = healthy
    return report

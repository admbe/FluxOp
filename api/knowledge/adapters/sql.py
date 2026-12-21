"""SQL workload adapter: attachments, registrations and SQL classification.

Reads the same inventory rows the SQL report reads and runs the same
classifier (api/sql_workloads.py), so the graph can never disagree with the
report about why a VM is SQL. Attachment edges come from ARM fields
(``managedBy`` on disks, ``properties.virtualMachine.id`` on NICs), never
from names.
"""
from __future__ import annotations

import logging
from typing import Any

from ... import sql_workloads as sqlw
from ...sql_workload_report import load_inventory_rows
from ..models import (
    CONFIDENCE_EXACT,
    CONFIDENCE_RULE,
    KIND_INFERRED,
    AdapterResult,
)
from .common import ExtractContext

_logger = logging.getLogger(__name__)

ADAPTER = "sql"
ADAPTER_VERSION = "1"
SOURCE = "resources_current"
CLASSIFIER_METHOD = "sql_workloads.classify_vm@v1"
ATTACHMENT_METHOD = "sql_workloads.attached_vm_id@v1"


def _tagged_vm_ids(database: Any) -> tuple[set[str], str]:
    """(hand-tagged ids, error text). A failed lookup is not an empty set."""
    lookup = getattr(database, "hand_tagged_resource_ids", None)
    if lookup is None:
        return set(), ""
    try:
        return set(lookup(sqlw.WORKLOAD_TAG_KEY, sqlw.WORKLOAD_TAG_VALUE)), ""
    except Exception as error:  # noqa: BLE001 - optional signal, classifier stands without it
        _logger.warning("knowledge sql adapter: hand-tagged SQL resources unavailable: %s", error)
        return set(), str(error)[:120] or type(error).__name__


def extract(database: Any, context: ExtractContext, *, rows: list[dict[str, Any]] | None = None) -> AdapterResult:
    result = AdapterResult(adapter=ADAPTER, adapter_version=ADAPTER_VERSION, source_version=context.source_version, source_systems=frozenset({SOURCE}))
    rows = list(rows) if rows is not None else load_inventory_rows(database)
    tagged, tag_error = _tagged_vm_ids(database) if rows else (set(), "")
    if tag_error:
        # Without the hand tags a tag-only SQL VM looks unclassified; closing
        # its CLASSIFIED_AS edge would record a change that never happened.
        result.complete = False
        result.warnings.append(f"hand-tagged SQL resources unavailable: {tag_error}; nothing was closed")
    classifications = sqlw.classify_estate(rows, tagged)

    for row in rows:
        resource_id = sqlw.resource_id_of(row)
        rtype = sqlw.resource_type_of(row)
        entity = context.resource_entity(
            resource_id,
            name=str(row.get("name") or ""),
            resource_type=rtype,
            region=str(row.get("region") or ""),
            subscription_name=str(row.get("subscriptionName") or ""),
            properties={"sku": str(row.get("sku") or "")},
        )
        if entity is None:
            result.warnings.append(f"skipped non-ARM id {resource_id!r}")
            continue
        evidence = context.evidence(
            SOURCE, f"resource_id={entity.normalized_id}",
            summary={"resourceType": rtype, "name": entity.display_name},
        )
        result.assertions.extend(context.contains(entity, source_system=SOURCE, evidence_ids=[evidence]))

        if rtype in (sqlw.DISK_TYPE, sqlw.NIC_TYPE):
            owner = sqlw.attached_vm_id(row)
            if owner:
                field_name = "managedBy" if rtype == sqlw.DISK_TYPE else "properties.virtualMachine.id"
                result.assertions.append(
                    context.assert_edge(
                        entity.entity_id, "ATTACHED_TO", context.entity_ref(owner),
                        source_system=SOURCE, source_record=f"{entity.canonical_id}#{field_name}",
                        method_version=ATTACHMENT_METHOD, confidence_level=CONFIDENCE_EXACT,
                        confidence_reasons=[f"{field_name} names the VM"], evidence_ids=[evidence],
                    )
                )
        elif rtype == sqlw.SQL_VM_REGISTRATION_TYPE:
            fields = sqlw.registration_fields(row)
            if fields["vmId"]:
                result.assertions.append(
                    context.assert_edge(
                        entity.entity_id, "REGISTERS", context.entity_ref(fields["vmId"]),
                        source_system=SOURCE, source_record=f"{entity.canonical_id}#properties.virtualMachineResourceId",
                        method_version="sql_workloads.registration_fields@v1", confidence_level=CONFIDENCE_EXACT,
                        confidence_reasons=["registration names the VM"], evidence_ids=[evidence],
                    )
                )

        classification = classifications.get(resource_id.lower())
        if classification and classification.get("kind") == "sql_vm":
            signals = list(classification.get("signals") or [])
            exact = "registration" in signals
            reasons = [f"signal:{signal}" for signal in signals]
            if classification.get("registrationId"):
                reasons.append(f"registration:{classification['registrationId']}")
            if classification.get("image"):
                reasons.append(f"image:{classification['image']}")
            result.assertions.append(
                context.assert_edge(
                    entity.entity_id, "CLASSIFIED_AS", "",
                    value=f"{sqlw.WORKLOAD_TAG_KEY}={sqlw.WORKLOAD_TAG_VALUE}",
                    source_system=SOURCE, source_record=entity.canonical_id,
                    method_version=CLASSIFIER_METHOD,
                    confidence_level=CONFIDENCE_EXACT if exact else CONFIDENCE_RULE,
                    confidence_reasons=reasons, evidence_ids=[evidence], assertion_kind=KIND_INFERRED,
                )
            )

    result.entities = context.entities()
    result.evidence = context.evidence_refs()
    if not rows:
        result.complete = False
        result.warnings.append("no inventory rows were available; nothing was closed")
    return result

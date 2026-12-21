"""Recommendation adapter: what Flux proposes, what it targets, what was decided.

Sources, all existing governed reads:

- ``database.opportunities(include_governance=True)``: every open valued
  opportunity with its acknowledgement (none / planned / accepted risk /
  snoozed) and plan placement. Recommendation identity is the opportunity
  id (``advisor:<id>`` or ``rule:<...>``), which the existing code already
  keeps stable across corroboration.
- ``database.rightsizing_plan_board()``: per-VM board assignments with a
  decision text (Pending, or a bucket / Keep on demand / Exclude).
- ``database.remediation_status()``: ServiceNow task export state per
  signal and resource, an execution axis, never a decision.

Recommendation and Decision entities are Flux-owned (not ARM ids). The
decision is a separate entity from the recommendation so "planned" can
never be mistaken for "done" (assessment/ux-redesign-spec.md UX12).
"""
from __future__ import annotations

import logging
from typing import Any

from ..models import CONFIDENCE_EXACT, CONFIDENCE_REVIEWED, KIND_DECLARED, AdapterResult
from .common import ExtractContext

_logger = logging.getLogger(__name__)

ADAPTER = "recommendations"
ADAPTER_VERSION = "1"
SOURCE_OPPORTUNITIES = "opportunities"
SOURCE_ACKNOWLEDGEMENTS = "opportunity_acknowledgements"
SOURCE_BOARD = "rightsizing_plan_assignments"
SOURCE_REMEDIATION = "remediation_tasks"
OPPORTUNITY_PAGE = 2000
OPPORTUNITY_MAX = 50000


class _MissingRead(Exception):
    """The database does not offer a read this adapter depends on."""


def _call(database: Any, name: str, *args: Any, **kwargs: Any) -> Any:
    # A missing read is a failure, not an empty source: treating it as empty
    # would let a complete run close every earlier claim of that source.
    method = getattr(database, name, None)
    if method is None:
        raise _MissingRead(f"database has no {name}()")
    return method(*args, **kwargs)


def _not_authoritative(result: AdapterResult, *systems: str) -> None:
    """Drop sources that could not be read, so none of their claims close."""
    result.source_systems = frozenset((result.source_systems or frozenset()) - set(systems))


def extract(database: Any, context: ExtractContext) -> AdapterResult:
    result = AdapterResult(
        adapter=ADAPTER, adapter_version=ADAPTER_VERSION, source_version=context.source_version,
        source_systems=frozenset({SOURCE_OPPORTUNITIES, SOURCE_ACKNOWLEDGEMENTS, SOURCE_BOARD, SOURCE_REMEDIATION}),
    )

    # --- remediation execution state, keyed by resource for decoration -----------
    execution: dict[str, dict[str, Any]] = {}
    try:
        for task in _call(database, "remediation_status") or []:
            execution[str(task.get("resourceId") or "").lower()] = {
                "status": task.get("status"), "taskNumber": task.get("taskNumber"), "signalKind": task.get("signalKind"),
                "updatedAt": str(task.get("updatedAt") or ""),
            }
    except Exception as error:  # noqa: BLE001 - optional source
        # Decoration only (no assertions carry this source today), but it
        # stays out of the authoritative set so a failed read can never close
        # anything recorded under it.
        _not_authoritative(result, SOURCE_REMEDIATION)
        result.warnings.append(f"remediation status unavailable: {str(error)[:120]}")

    # --- opportunities and acknowledgements ------------------------------------
    try:
        items: list[dict[str, Any]] = []
        offset = 0
        total = None
        while offset < OPPORTUNITY_MAX:
            listing = _call(database, "opportunities", include_governance=True, limit=OPPORTUNITY_PAGE, offset=offset, acknowledgement="all") or {}
            page = list(listing.get("items") or [])
            items.extend(page)
            total = int(listing.get("total") or len(items))
            offset += OPPORTUNITY_PAGE
            if not page or len(items) >= total:
                break
        if total is not None and total > len(items):
            result.complete = False
            result.warnings.append(f"opportunity listing truncated at {len(items)} of {total}; nothing closed")
    except Exception as error:  # noqa: BLE001 - one source's failure must not delete another's edges
        result.complete = False
        _not_authoritative(result, SOURCE_OPPORTUNITIES, SOURCE_ACKNOWLEDGEMENTS)
        result.warnings.append(f"opportunities unavailable: {str(error)[:120]}; nothing closed")
        items = []

    for item in items:
        opportunity_id = str(item.get("id") or "").strip()
        resource_id = str(item.get("resourceId") or "").strip()
        if not opportunity_id or not resource_id:
            continue
        target = context.resource_entity(resource_id, name=str(item.get("resourceName") or ""), resource_type=str(item.get("resourceType") or ""))
        if target is None:
            continue
        title = str(item.get("title") or "").strip()
        resource_name = str(item.get("resourceName") or "").strip()
        kind = str(item.get("kind") or "").replace("_", " ").strip()
        # Titles often repeat the resource name; say what the action is.
        label = title if title and title.lower() != resource_name.lower() else f"{kind.capitalize() or 'Recommendation'}: {resource_name or opportunity_id}"
        recommendation = context.custom_entity(
            "recommendation", f"opportunity:{opportunity_id}", label,
            subscription_id=target.subscription_id, resource_group=target.resource_group, region=target.region,
            properties={
                "source": item.get("source"), "kind": item.get("kind"), "category": item.get("category"), "family": item.get("family"),
                "impact": item.get("impact"), "confidence": item.get("confidence"), "lifecycleStatus": item.get("lifecycleStatus"),
                "estimatedMonthlySavings": item.get("estimatedMonthlySavings"), "savingsCurrency": item.get("savingsCurrency"),
                # Advisor commitment alternatives overlap other savings and are
                # left out of totals; consumers de-duplicate on this flag.
                "savingsCounted": item.get("savingsCounted") is not False,
                "savingsOverlapNote": str(item.get("savingsOverlapNote") or ""),
                "reason": str(item.get("reason") or "")[:500], "planPlacement": item.get("planPlacement"),
                "execution": execution.get(target.normalized_id),
            },
        )
        evidence = context.evidence(SOURCE_OPPORTUNITIES, f"opportunity_id={opportunity_id}", summary={"source": item.get("source"), "kind": item.get("kind")})
        result.assertions.append(
            context.assert_edge(
                recommendation.entity_id, "TARGETS", target.entity_id,
                source_system=SOURCE_OPPORTUNITIES, source_record=opportunity_id, method_version="database.opportunities@v1",
                confidence_level=CONFIDENCE_EXACT, confidence_reasons=["opportunity names the resource"], evidence_ids=[evidence],
            )
        )
        acknowledgement = item.get("acknowledgement") or {}
        status = str(acknowledgement.get("status") or "none") if isinstance(acknowledgement, dict) else "none"
        if status and status != "none":
            recorded = str(acknowledgement.get("recordedOpportunityId") or opportunity_id)
            decision = context.custom_entity(
                "decision", f"decision:acknowledgement:{recorded}", f"{status} · {acknowledgement.get('updatedBy') or acknowledgement.get('acknowledgedBy') or 'unknown'}",
                subscription_id=target.subscription_id, resource_group=target.resource_group,
                properties={
                    "status": status, "note": str(acknowledgement.get("note") or "")[:500],
                    "actor": acknowledgement.get("updatedBy") or acknowledgement.get("acknowledgedBy"),
                    "at": str(acknowledgement.get("updatedAt") or acknowledgement.get("acknowledgedAt") or ""),
                    "snoozeUntil": str(acknowledgement.get("snoozeUntil") or "") or None,
                    "planBoardId": acknowledgement.get("planBoardId"), "planBoardName": acknowledgement.get("planBoardName"),
                },
            )
            ack_evidence = context.evidence(SOURCE_ACKNOWLEDGEMENTS, f"opportunity_id={recorded}", summary={"status": status})
            result.assertions.append(
                context.assert_edge(
                    decision.entity_id, "DECIDES", recommendation.entity_id,
                    source_system=SOURCE_ACKNOWLEDGEMENTS, source_record=recorded, method_version="opportunity_acknowledgements@v1",
                    confidence_level=CONFIDENCE_REVIEWED, confidence_reasons=[f"acknowledgement status {status}"],
                    evidence_ids=[ack_evidence], assertion_kind=KIND_DECLARED,
                )
            )

    # --- right-sizing board decisions --------------------------------------------
    try:
        board = _call(database, "rightsizing_plan_board") or {}
    except Exception as error:  # noqa: BLE001 - its edges stay open, the other sources still close
        _not_authoritative(result, SOURCE_BOARD)
        result.warnings.append(f"rightsizing board unavailable: {str(error)[:120]}; board claims were not closed")
        board = {}
    board_id = str(board.get("boardId") or board.get("id") or "primary")
    vms = {str(vm.get("vmKey") or "").lower(): vm for vm in board.get("vms") or []}
    for vm_key, assignment in (board.get("assignments") or {}).items():
        key = str(vm_key).lower()
        seed = vms.get(key) or {}
        target = context.resource_entity(key, name=str(seed.get("name") or assignment.get("vmName") or ""), resource_type="microsoft.compute/virtualmachines")
        if target is None:
            continue
        recommendation = context.custom_entity(
            "recommendation", f"rightsizing:{key}", f"Right-size {target.display_name}",
            subscription_id=target.subscription_id, resource_group=target.resource_group, region=target.region,
            properties={
                "source": "rightsizing_board", "kind": "rightsizing", "boardId": board_id, "sku": seed.get("sku"),
                "estimatedMonthlyCost": seed.get("estimatedMonthlyCost"), "refMonthlySavings": assignment.get("refMonthlySavings"),
                "economicsStatus": assignment.get("economicsStatus"), "execution": execution.get(key),
            },
        )
        evidence = context.evidence(SOURCE_BOARD, f"board_id={board_id}&vm_key={key}", summary={"decision": assignment.get("decision")})
        result.assertions.append(
            context.assert_edge(
                recommendation.entity_id, "TARGETS", target.entity_id,
                source_system=SOURCE_BOARD, source_record=f"{board_id}:{key}", method_version="rightsizing_plan_board@v1",
                confidence_level=CONFIDENCE_EXACT, confidence_reasons=["board seed names the VM"], evidence_ids=[evidence],
            )
        )
        decision_text = str(assignment.get("decision") or "Pending")
        if decision_text and decision_text.lower() != "pending":
            decision = context.custom_entity(
                "decision", f"decision:board:{board_id}:{key}", f"{decision_text} · {assignment.get('updatedBy') or 'unknown'}",
                subscription_id=target.subscription_id, resource_group=target.resource_group,
                properties={"status": decision_text, "bucketKey": assignment.get("bucketKey"), "note": str(assignment.get("note") or "")[:500],
                            "actor": assignment.get("updatedBy"), "at": str(assignment.get("updatedAt") or ""), "boardId": board_id},
            )
            result.assertions.append(
                context.assert_edge(
                    decision.entity_id, "DECIDES", recommendation.entity_id,
                    source_system=SOURCE_BOARD, source_record=f"{board_id}:{key}", method_version="rightsizing_plan_board@v1",
                    confidence_level=CONFIDENCE_REVIEWED, confidence_reasons=[f"board decision {decision_text}"],
                    evidence_ids=[evidence], assertion_kind=KIND_DECLARED,
                )
            )

    result.entities = context.entities()
    result.evidence = context.evidence_refs()
    return result

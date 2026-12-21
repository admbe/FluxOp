"""Knowledge model: entities, assertions, evidence, and the predicate registry.

Plain dataclasses; serialization is explicit (``as_dict``) so the API shape
is stable regardless of storage. Amounts are never held here.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

SCHEMA_VERSION = "flux-knowledge-v1"

# --- evidence classes (spec §4 "Confidence") ---------------------------------
CONFIDENCE_EXACT = "exact"            # exact source reference (ARM field)
CONFIDENCE_REVIEWED = "reviewed"      # human-confirmed assertion
CONFIDENCE_RULE = "deterministic_rule"
CONFIDENCE_HEURISTIC = "heuristic"    # candidate from names or co-location
CONFIDENCE_UNKNOWN = "unknown"

# --- assertion kinds ----------------------------------------------------------
KIND_OBSERVED = "observed"      # projected from a source record
KIND_INFERRED = "inferred"      # produced by a rule or heuristic in Flux
KIND_DECLARED = "declared"      # entered or confirmed by a person

REVIEW_UNREVIEWED = "unreviewed"
REVIEW_CONFIRMED = "confirmed"
REVIEW_REJECTED = "rejected"


@dataclass(frozen=True)
class PredicateSpec:
    name: str
    label: str            # readable, subject -> object
    reverse_label: str    # readable, object <- subject
    subject_types: frozenset[str]
    object_types: frozenset[str]
    scalar: bool = False  # object is a typed value, not an entity
    # At most one active object per subject (a VM is in one host pool;
    # confirmed 2026-09-21). Competing claims are reported, never averaged.
    single_valued: bool = False


_ANY = frozenset({"*"})

PREDICATES: dict[str, PredicateSpec] = {
    spec.name: spec
    for spec in (
        PredicateSpec("CONTAINS", "contains", "is contained in", frozenset({"scope"}), _ANY),
        PredicateSpec("ATTACHED_TO", "is attached to", "has attached", frozenset({"disk", "nic"}), frozenset({"vm"})),
        PredicateSpec("REGISTERS", "registers", "is registered by", frozenset({"sql_vm_registration"}), frozenset({"vm"})),
        PredicateSpec("MEMBER_OF", "is a member of", "has member", frozenset({"vm"}), frozenset({"host_pool", "workload"}), single_valued=True),
        PredicateSpec("USES", "uses", "is used by", frozenset({"host_pool", "workload"}), _ANY),
        PredicateSpec("CLASSIFIED_AS", "is classified as", "classifies", _ANY, frozenset(), scalar=True),
        # FinOps intelligence (Workstream 4).
        PredicateSpec("TARGETS", "targets", "is targeted by", frozenset({"recommendation"}), _ANY),
        PredicateSpec("DECIDES", "decides", "is decided by", frozenset({"decision"}), frozenset({"recommendation"})),
        # Reviewed sequencing between recommendations; the active graph must stay acyclic.
        PredicateSpec("REQUIRES", "requires first", "is required by", frozenset({"recommendation"}), frozenset({"recommendation"})),
        # Network traffic seen in VNet flow logs (docs/ESTATE-MAP.md §1).
        PredicateSpec("TALKS_TO", "sends traffic to", "receives traffic from", frozenset({"vm"}), frozenset({"vm", "external"})),
    )
}


SINGLE_VALUED_PREDICATES: frozenset[str] = frozenset(spec.name for spec in PREDICATES.values() if spec.single_valued)


def predicate_allows(name: str, subject_type: str, object_type: str) -> bool:
    spec = PREDICATES.get(name)
    if spec is None:
        return False
    if "*" not in spec.subject_types and subject_type not in spec.subject_types:
        return False
    if spec.scalar:
        return True
    return "*" in spec.object_types or object_type in spec.object_types


@dataclass
class Entity:
    tenant_id: str
    entity_id: str
    entity_type: str          # scope | vm | disk | nic | host_pool | storage_account | ...
    display_name: str
    canonical_id: str         # display form of the external id
    normalized_id: str        # comparison form
    provider: str = "azure"
    subscription_id: str = ""
    resource_group: str = ""
    region: str = ""
    status: str = "active"
    properties: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "entityId": self.entity_id,
            "entityType": self.entity_type,
            "displayName": self.display_name,
            "canonicalId": self.canonical_id,
            "provider": self.provider,
            "subscriptionId": self.subscription_id,
            "resourceGroup": self.resource_group,
            "region": self.region,
            "status": self.status,
            "properties": dict(self.properties),
        }


@dataclass
class EvidenceRef:
    tenant_id: str
    evidence_id: str
    source_system: str        # e.g. resources_current, avd_inventory
    locator: str              # how to find the record again
    source_version: str       # publication / run id
    captured_at: datetime | None = None
    checksum: str = ""
    status: str = "retained"
    summary: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "evidenceId": self.evidence_id,
            "sourceSystem": self.source_system,
            "locator": self.locator,
            "sourceVersion": self.source_version,
            "capturedAt": self.captured_at.isoformat() if self.captured_at else None,
            "checksum": self.checksum,
            "status": self.status,
            "summary": dict(self.summary),
        }


@dataclass
class Assertion:
    """One claim: subject --predicate--> object (or scalar value)."""

    tenant_id: str
    assertion_id: str
    subject_id: str
    predicate: str
    object_id: str = ""
    value: str = ""
    source_system: str = ""
    source_record: str = ""
    source_version: str = ""
    source_timestamp: datetime | None = None
    assertion_kind: str = KIND_OBSERVED
    method_version: str = ""
    confidence_level: str = CONFIDENCE_UNKNOWN
    confidence_reasons: list[str] = field(default_factory=list)
    evidence_refs: list[str] = field(default_factory=list)
    asserted_by: str = "flux"
    review_status: str = REVIEW_UNREVIEWED
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    # Populated when read back from the store.
    version: int = 0
    recorded_from: datetime | None = None
    recorded_to: datetime | None = None
    first_observed_at: datetime | None = None
    last_observed_at: datetime | None = None
    supersedes_id: str = ""

    def content_hash_input(self) -> str:
        return "|".join(
            [
                self.subject_id, self.predicate, self.object_id, self.value,
                self.source_system, self.source_record, self.assertion_kind,
                self.method_version, self.confidence_level,
                ",".join(sorted(self.confidence_reasons)),
                ",".join(sorted(self.evidence_refs)), self.review_status,
            ]
        )

    def as_dict(self) -> dict[str, Any]:
        spec = PREDICATES.get(self.predicate)
        return {
            "assertionId": self.assertion_id,
            "version": self.version,
            "subjectId": self.subject_id,
            "predicate": self.predicate,
            "label": spec.label if spec else self.predicate,
            "objectId": self.object_id or None,
            "value": self.value or None,
            "sourceSystem": self.source_system,
            "sourceRecord": self.source_record,
            "sourceVersion": self.source_version,
            "sourceTimestamp": self.source_timestamp.isoformat() if self.source_timestamp else None,
            "assertionKind": self.assertion_kind,
            "methodVersion": self.method_version,
            "confidenceLevel": self.confidence_level,
            "confidenceReasons": list(self.confidence_reasons),
            "evidenceRefs": list(self.evidence_refs),
            "assertedBy": self.asserted_by,
            "reviewStatus": self.review_status,
            "validFrom": self.valid_from.isoformat() if self.valid_from else None,
            "validTo": self.valid_to.isoformat() if self.valid_to else None,
            "recordedFrom": self.recorded_from.isoformat() if self.recorded_from else None,
            "recordedTo": self.recorded_to.isoformat() if self.recorded_to else None,
            "firstObservedAt": self.first_observed_at.isoformat() if self.first_observed_at else None,
            "lastObservedAt": self.last_observed_at.isoformat() if self.last_observed_at else None,
        }


@dataclass
class AdapterResult:
    """What one adapter extracted from one pinned source version."""

    adapter: str
    adapter_version: str
    source_version: str
    entities: list[Entity] = field(default_factory=list)
    assertions: list[Assertion] = field(default_factory=list)
    evidence: list[EvidenceRef] = field(default_factory=list)
    # True only when the adapter saw the whole scope it is responsible for;
    # deletions are permitted only then (spec §7).
    complete: bool = True
    # When set, the run was complete only for these subscriptions: closure of
    # unseen assertions is limited to subjects inside them. None means the
    # whole tenant (subject to ``complete``).
    covered_subscriptions: frozenset[str] | None = None
    # Source systems this adapter is authoritative for. Defaults to the ones
    # named by its assertions; set explicitly so an empty complete run can
    # still close the systems' earlier claims.
    source_systems: frozenset[str] | None = None
    warnings: list[str] = field(default_factory=list)

    def authoritative_systems(self) -> set[str]:
        declared = set(self.source_systems or ())
        return declared | {assertion.source_system for assertion in self.assertions}

    def summary(self) -> dict[str, Any]:
        return {
            "adapter": self.adapter,
            "adapterVersion": self.adapter_version,
            "sourceVersion": self.source_version,
            "entities": len(self.entities),
            "assertions": len(self.assertions),
            "evidence": len(self.evidence),
            "complete": self.complete,
            "coveredSubscriptions": sorted(self.covered_subscriptions) if self.covered_subscriptions is not None else None,
            "warnings": list(self.warnings),
        }


@dataclass
class Generation:
    tenant_id: str
    generation_id: str
    created_at: datetime
    state: str                 # building | active | superseded | failed
    publication_id: str
    manifest: dict[str, Any] = field(default_factory=dict)
    entity_count: int = 0
    assertion_count: int = 0
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["created_at"] = self.created_at.isoformat()
        return {
            "generationId": self.generation_id,
            "createdAt": data["created_at"],
            "state": self.state,
            "publicationId": self.publication_id,
            "manifest": dict(self.manifest),
            "entityCount": self.entity_count,
            "assertionCount": self.assertion_count,
            "error": self.error,
        }


REVIEW_DECISIONS = ("confirmed", "rejected")


@dataclass
class Review:
    """A human decision about a proposed classification or relationship.

    The review is the audit record. A confirmation of a classification also
    writes a dated manual override through the existing virtual-tag service,
    and the outcome is recorded here so the two stay linked.
    """

    tenant_id: str
    review_id: str
    subject_id: str
    assertion_id: str
    dimension: str            # e.g. virtual tag key "workload"
    proposed_value: str
    decision: str             # confirmed | rejected
    rationale: str
    actor: str
    created_at: datetime
    expected_version: int     # assertion version the reviewer looked at
    applied: str = ""         # "" | override_written | override_failed:<reason> | not_applicable
    expires_at: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "reviewId": self.review_id,
            "subjectId": self.subject_id,
            "assertionId": self.assertion_id,
            "dimension": self.dimension,
            "proposedValue": self.proposed_value,
            "decision": self.decision,
            "rationale": self.rationale,
            "actor": self.actor,
            "createdAt": self.created_at.isoformat(),
            "expectedVersion": self.expected_version,
            "applied": self.applied,
            "expiresAt": self.expires_at.isoformat() if self.expires_at else None,
        }

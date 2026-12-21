"""Shared adapter helpers: entity construction, scopes, evidence and assertions."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
import uuid

from ..identity import ArmId, PROVIDER_AZURE, assertion_id, entity_id, entity_type_for, parse_arm_id
from ..models import (
    CONFIDENCE_EXACT,
    KIND_OBSERVED,
    Assertion,
    Entity,
    EvidenceRef,
)

_EVIDENCE_NAMESPACE = uuid.UUID("2c9f0f5a-7d84-4a1b-9c1e-5b0f7e6a3d21")


@dataclass
class ExtractContext:
    """What every adapter needs: who the tenant is and which source version is pinned."""

    tenant_id: str
    source_version: str
    observed_at: datetime | None = None
    # Entities and scopes already emitted in this run, so adapters share them.
    _entities: dict[str, Entity] = field(default_factory=dict)
    _evidence: dict[str, EvidenceRef] = field(default_factory=dict)
    _scope_edges: set[str] = field(default_factory=set)

    # --- entities -------------------------------------------------------------

    def scope_entity(self, arm: ArmId, *, subscription_name: str = "") -> tuple[Entity | None, Entity | None]:
        """(subscription, resource group) scope entities for a parsed ARM id."""
        subscription = None
        group = None
        if arm.subscription_id:
            subscription = self._remember(
                Entity(
                    tenant_id=self.tenant_id,
                    entity_id=entity_id(self.tenant_id, PROVIDER_AZURE, arm.subscription_scope),
                    entity_type="scope",
                    display_name=subscription_name or arm.subscription_id,
                    canonical_id=arm.subscription_scope,
                    normalized_id=arm.subscription_scope,
                    subscription_id=arm.subscription_id,
                    properties={"scopeType": "subscription"},
                )
            )
        if arm.resource_group_scope:
            group = self._remember(
                Entity(
                    tenant_id=self.tenant_id,
                    entity_id=entity_id(self.tenant_id, PROVIDER_AZURE, arm.resource_group_scope),
                    entity_type="scope",
                    display_name=arm.resource_group,
                    canonical_id=arm.resource_group_scope,
                    normalized_id=arm.resource_group_scope,
                    subscription_id=arm.subscription_id,
                    resource_group=arm.resource_group,
                    properties={"scopeType": "resourceGroup"},
                )
            )
        return subscription, group

    def resource_entity(
        self,
        resource_id: str,
        *,
        name: str = "",
        resource_type: str = "",
        region: str = "",
        properties: dict[str, Any] | None = None,
        subscription_name: str = "",
    ) -> Entity | None:
        """A Resource entity plus its containing scopes; ``None`` for a non-ARM id."""
        arm = parse_arm_id(resource_id)
        if arm is None:
            return None
        rtype = (resource_type or arm.resource_type).lower()
        entity = Entity(
            tenant_id=self.tenant_id,
            entity_id=entity_id(self.tenant_id, PROVIDER_AZURE, arm.normalized),
            entity_type=entity_type_for(rtype),
            display_name=name or arm.name,
            canonical_id=str(resource_id).strip(),
            normalized_id=arm.normalized,
            subscription_id=arm.subscription_id,
            resource_group=arm.resource_group,
            region=str(region or "").lower(),
            properties={"resourceType": rtype, **(properties or {})},
        )
        self.scope_entity(arm, subscription_name=subscription_name)
        return self._remember(entity)

    def custom_entity(
        self,
        entity_type: str,
        external_id: str,
        display_name: str,
        *,
        subscription_id: str = "",
        resource_group: str = "",
        region: str = "",
        properties: dict[str, Any] | None = None,
        provider: str = "flux",
    ) -> Entity:
        """A Flux-owned entity (recommendation, decision) keyed by its own id,
        never normalized with ARM rules (spec §4 identity rules)."""
        normalized = str(external_id).strip()
        entity = Entity(
            tenant_id=self.tenant_id,
            entity_id=entity_id(self.tenant_id, provider, normalized),
            entity_type=entity_type,
            display_name=display_name or normalized,
            canonical_id=normalized,
            normalized_id=normalized,
            provider=provider,
            subscription_id=str(subscription_id or "").lower(),
            resource_group=str(resource_group or "").lower(),
            region=str(region or "").lower(),
            properties=dict(properties or {}),
        )
        return self._remember(entity)

    def _remember(self, entity: Entity) -> Entity:
        existing = self._entities.get(entity.entity_id)
        if existing is None:
            self._entities[entity.entity_id] = entity
            return entity
        # Keep the richer record: a later adapter may know the name or region.
        if not existing.display_name or existing.display_name == existing.normalized_id.rsplit("/", 1)[-1]:
            existing.display_name = entity.display_name or existing.display_name
        existing.region = existing.region or entity.region
        for key, value in entity.properties.items():
            if entity.provider == "flux":
                existing.properties[key] = value  # Flux-owned records carry current state
            else:
                existing.properties.setdefault(key, value)
        return existing

    def entity_ref(self, resource_id: str) -> str:
        """Entity id for an ARM id without emitting an entity (targets we may not have loaded)."""
        arm = parse_arm_id(resource_id)
        return entity_id(self.tenant_id, PROVIDER_AZURE, arm.normalized) if arm else ""

    def entities(self) -> list[Entity]:
        return list(self._entities.values())

    # --- evidence -------------------------------------------------------------

    def evidence(self, source_system: str, locator: str, *, summary: dict[str, Any] | None = None, captured_at: datetime | None = None) -> str:
        # Keyed by locator only: the same record seen in a later publication is
        # the same evidence, refreshed (source_version moves with it). Keying
        # by version would make every identical rerun look like a change.
        key = f"{self.tenant_id}|{source_system}|{locator}"
        evidence_id = str(uuid.uuid5(_EVIDENCE_NAMESPACE, key))
        if evidence_id not in self._evidence:
            self._evidence[evidence_id] = EvidenceRef(
                tenant_id=self.tenant_id,
                evidence_id=evidence_id,
                source_system=source_system,
                locator=locator,
                source_version=self.source_version,
                captured_at=captured_at or self.observed_at,
                summary=dict(summary or {}),
            )
        return evidence_id

    def evidence_refs(self) -> list[EvidenceRef]:
        return list(self._evidence.values())

    # --- assertions -----------------------------------------------------------

    def assert_edge(
        self,
        subject_id: str,
        predicate: str,
        object_id: str,
        *,
        source_system: str,
        source_record: str,
        method_version: str,
        confidence_level: str = CONFIDENCE_EXACT,
        confidence_reasons: list[str] | None = None,
        evidence_ids: list[str] | None = None,
        assertion_kind: str = KIND_OBSERVED,
        value: str = "",
    ) -> Assertion:
        return Assertion(
            tenant_id=self.tenant_id,
            assertion_id=assertion_id(self.tenant_id, subject_id, predicate, object_id, value, source_system),
            subject_id=subject_id,
            predicate=predicate,
            object_id=object_id,
            value=value,
            source_system=source_system,
            source_record=source_record,
            source_version=self.source_version,
            source_timestamp=self.observed_at,
            assertion_kind=assertion_kind,
            method_version=method_version,
            confidence_level=confidence_level,
            confidence_reasons=list(confidence_reasons or []),
            evidence_refs=list(evidence_ids or []),
        )

    def contains(self, entity: Entity, *, source_system: str, evidence_ids: list[str]) -> list[Assertion]:
        """CONTAINS edges from the entity's scopes down to it, from the parsed id alone."""
        arm = parse_arm_id(entity.canonical_id)
        if arm is None:
            return []
        out: list[Assertion] = []
        subscription, group = self.scope_entity(arm)
        parent = group or subscription
        if parent is not None and parent.entity_id != entity.entity_id:
            out.append(
                self.assert_edge(
                    parent.entity_id, "CONTAINS", entity.entity_id,
                    source_system=source_system, source_record=entity.canonical_id,
                    method_version="identity.parse_arm_id@v1", confidence_reasons=["parsed from the resource id"],
                    evidence_ids=evidence_ids,
                )
            )
        if group is not None and subscription is not None:
            edge = self.assert_edge(
                subscription.entity_id, "CONTAINS", group.entity_id,
                source_system=source_system, source_record=group.canonical_id,
                method_version="identity.parse_arm_id@v1", confidence_reasons=["parsed from the resource id"],
                evidence_ids=evidence_ids,
            )
            # Every resource in the group implies this edge; emit it once.
            if edge.assertion_id not in self._scope_edges:
                self._scope_edges.add(edge.assertion_id)
                out.append(edge)
        return out

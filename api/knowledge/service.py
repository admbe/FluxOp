"""KnowledgeService: bounded, evidenced answers about entities and their relationships.

Every method takes a Scope and applies it to roots, neighbours and cost
aggregates. Money comes from existing governed services keyed by the ids the
graph selects; the service never sums charges along paths.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import threading
import time
from typing import Any, Callable, Iterable
import uuid

import duckdb

from .. import avd_cost
from .. import avd_estate
from ..avd_report import AvdFilters
from .authorization import Scope
from .identity import PROVIDER_AZURE, normalize_arm_id, parse_arm_id
from .models import (
    CONFIDENCE_REVIEWED, KIND_DECLARED, PREDICATES, REVIEW_DECISIONS, SCHEMA_VERSION, AdapterResult, Assertion, Entity, Review,
)
from .identity import assertion_id as make_assertion_id
from .store import KnowledgeStore

_logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 100
MAX_LIMIT = 300
ACTUAL = "ActualCost"
AMORTIZED = "AmortizedCost"
_ESTATE_MAP_LOCK = threading.Lock()


class NotFound(LookupError):
    pass


class Forbidden(PermissionError):
    pass


class Conflict(RuntimeError):
    """The reviewer looked at a version that is no longer current."""


class _ScopedCache:
    """Small TTL cache keyed by tenant, permission scope, generation and
    temporal context, so a result computed for one scope is never served to
    another (spec §12: the name/arguments-only tool cache must not be copied)."""

    def __init__(self, ttl_seconds: float = 30.0, capacity: int = 512) -> None:
        self.ttl = ttl_seconds
        self.capacity = capacity
        self._items: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def key(*parts: Any) -> str:
        return json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)

    def get(self, key: str) -> Any | None:
        now = time.monotonic()
        with self._lock:
            item = self._items.get(key)
            if item and now - item[0] <= self.ttl:
                return item[1]
            if item:
                self._items.pop(key, None)
        return None

    def put(self, key: str, value: Any) -> None:
        with self._lock:
            self._items[key] = (time.monotonic(), value)
            if len(self._items) > self.capacity:
                oldest = min(self._items, key=lambda item: self._items[item][0])
                self._items.pop(oldest, None)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


def parse_instant(value: str | None) -> datetime | None:
    """ISO-8601 to aware UTC datetime; None for empty; ValueError otherwise."""
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class KnowledgeService:
    def __init__(self, store: KnowledgeStore, database: Any, *, tenant_id: str, cache_ttl_seconds: float = 30.0) -> None:
        self.store = store
        self.database = database
        self.tenant_id = tenant_id
        self.cache = _ScopedCache(ttl_seconds=cache_ttl_seconds)

    # --- context ----------------------------------------------------------------

    def context(self) -> dict[str, Any]:
        generation = self.store.active_generation(self.tenant_id)
        known_at = self.store.known_at_for_active(self.tenant_id) if generation else None
        return {
            "schemaVersion": SCHEMA_VERSION,
            "generation": generation.generation_id if generation else None,
            "generationCreatedAt": generation.created_at.isoformat() if generation else None,
            "publication": generation.publication_id if generation else None,
            # Set when the active generation is not the newest (a rollback):
            # every read is pinned to what Flux knew at this instant.
            "pinnedKnownAt": known_at.isoformat() if known_at else None,
        }

    def _known_at(self, requested: datetime | None) -> datetime | None:
        """A caller's knownAt wins; otherwise the rollback pin, if any."""
        if requested is not None:
            return requested
        return self.store.known_at_for_active(self.tenant_id)

    def _cached(self, scope: Scope, name: str, args: dict[str, Any], compute: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        context = self.context()
        key = self.cache.key(self.tenant_id, scope.hash, name, args, context.get("generation"), context.get("pinnedKnownAt"))
        hit = self.cache.get(key)
        if hit is not None:
            return {**hit, "cached": True}
        value = compute()
        self.cache.put(key, value)
        return value

    def status(self) -> dict[str, Any]:
        generation = self.store.active_generation(self.tenant_id)
        reconciliation = self.store.latest_reconciliation(self.tenant_id)
        return {
            **self.context(),
            "backend": self.store.backend,
            "hardening": dict(getattr(self.store, "hardening", {}) or {}),
            "counts": self.store.counts(self.tenant_id),
            "pendingOutboxEvents": len(self.store.pending_events(self.tenant_id, limit=5000)),
            "manifest": generation.manifest if generation else {},
            "generations": [item.as_dict() for item in self.store.generations(self.tenant_id, limit=10)],
            "reconciliation": reconciliation,
            "predicates": [
                {"name": spec.name, "label": spec.label, "reverseLabel": spec.reverse_label, "scalar": spec.scalar}
                for spec in PREDICATES.values()
            ],
        }

    # --- generations ------------------------------------------------------------

    def rollback(self, generation_id: str, scope: Scope) -> dict[str, Any]:
        try:
            generation = self.store.rollback(self.tenant_id, generation_id, actor=scope.actor)
        except LookupError as error:
            raise NotFound(str(error)) from error
        self.cache.clear()
        return {**self.context(), "generation": generation.as_dict()}

    # --- entities ---------------------------------------------------------------

    def resolve(self, reference: str, scope: Scope) -> Entity:
        """An entity by knowledge id or by ARM id; NotFound / Forbidden otherwise."""
        reference = str(reference or "").strip()
        if not reference:
            raise NotFound("empty entity reference")
        entity = self.store.get_entity(self.tenant_id, reference)
        if entity is None:
            if parse_arm_id(reference) is not None:
                entity_id = self.store.resolve_alias(self.tenant_id, PROVIDER_AZURE, normalize_arm_id(reference))
            else:
                # Flux-owned ids (recommendation, decision) are aliased verbatim.
                entity_id = self.store.resolve_alias(self.tenant_id, "flux", reference)
            entity = self.store.get_entity(self.tenant_id, entity_id) if entity_id else None
        if entity is None:
            raise NotFound(reference)
        if not scope.allows(entity):
            # Same answer as absent: existence is not disclosed outside scope.
            raise NotFound(reference)
        return entity

    def get_entity(self, reference: str, scope: Scope, *, known_at: datetime | None = None, as_of: datetime | None = None) -> dict[str, Any]:
        entity = self.resolve(reference, scope)
        known_at = self._known_at(known_at)
        outgoing, out_total = self.store.neighbors(self.tenant_id, entity.entity_id, direction="out", limit=MAX_LIMIT, known_at=known_at, as_of=as_of)
        incoming, in_total = self.store.neighbors(self.tenant_id, entity.entity_id, direction="in", limit=MAX_LIMIT, known_at=known_at, as_of=as_of)
        classifications = [item for item in outgoing if item.predicate == "CLASSIFIED_AS"]
        reviews = self.store.reviews_for(self.tenant_id, entity.entity_id, limit=20)
        views = []
        for item in classifications:
            view = self._assertion_view(item, {})
            dimension = item.value.split("=", 1)[0] if "=" in item.value else ""
            latest = next((review for review in reviews if review.dimension == dimension), None)
            view["review"] = latest.as_dict() if latest else None
            views.append(view)
        return {
            **self.context(),
            "entity": entity.as_dict(),
            "classifications": views,
            "reviews": [review.as_dict() for review in reviews],
            "relationshipCounts": {
                "outgoing": out_total - len(classifications),
                "incoming": in_total,
            },
            "time": {"knownAt": known_at.isoformat() if known_at else None, "asOf": as_of.isoformat() if as_of else None},
        }

    def search_entities(self, text: str, scope: Scope, *, entity_type: str = "", limit: int = 25) -> dict[str, Any]:
        found = self.store.search_entities(self.tenant_id, text, entity_type=entity_type, limit=min(limit, 100))
        allowed = scope.filter(found)
        return {**self.context(), "items": [entity.as_dict() for entity in allowed], "truncated": len(found) >= min(limit, 100)}

    # --- relationships ----------------------------------------------------------

    def get_neighbors(
        self,
        reference: str,
        scope: Scope,
        *,
        predicates: Iterable[str] = (),
        direction: str = "both",
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        known_at: datetime | None = None,
        as_of: datetime | None = None,
    ) -> dict[str, Any]:
        entity = self.resolve(reference, scope)
        limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
        wanted = [item for item in predicates if item in PREDICATES]
        known_at = self._known_at(known_at)
        args = {"id": entity.entity_id, "predicates": wanted, "direction": direction, "limit": limit, "offset": max(0, offset),
                "knownAt": known_at, "asOf": as_of}
        return self._cached(scope, "neighbors", args, lambda: self._neighbors(entity, scope, wanted, direction, limit, max(0, offset), known_at, as_of))

    def _neighbors(self, entity: Entity, scope: Scope, wanted: list[str], direction: str, limit: int, offset: int,
                   known_at: datetime | None, as_of: datetime | None) -> dict[str, Any]:
        page, total = self.store.neighbors(
            self.tenant_id, entity.entity_id, predicates=wanted, direction=direction, limit=limit, offset=offset,
            known_at=known_at, as_of=as_of,
        )
        other_ids = {item.object_id for item in page} | {item.subject_id for item in page}
        other_ids.discard(entity.entity_id)
        entities = self.store.get_entities(self.tenant_id, other_ids)
        edges = []
        hidden = 0
        for item in page:
            other_id = item.object_id if item.subject_id == entity.entity_id else item.subject_id
            other = entities.get(other_id)
            if other is not None and not scope.allows(other):
                hidden += 1
                continue
            edges.append(self._edge_view(item, entity, other, other_id))
        return {
            **self.context(),
            "root": entity.as_dict(),
            "edges": edges,
            "total": total,
            "returned": len(edges),
            "offset": max(0, offset),
            "limit": limit,
            "truncated": offset + len(page) < total,
            "hiddenByScope": hidden,
            "coverage": self._coverage(entity),
            "time": {"knownAt": known_at.isoformat() if known_at else None, "asOf": as_of.isoformat() if as_of else None},
        }

    # --- recommendations --------------------------------------------------------

    def get_recommendation_context(self, reference: str, scope: Scope) -> dict[str, Any]:
        """A recommendation with its targets, decisions, prerequisites and execution state.

        Decisions and execution are separate axes: an acknowledgement or board
        decision never implies the change happened, and a ServiceNow task
        never implies anyone approved it (UX spec §6).
        """
        entity = self.resolve(reference, scope)
        if entity.entity_type != "recommendation":
            # A resource: list the recommendations that target it.
            incoming, _ = self.store.neighbors(self.tenant_id, entity.entity_id, predicates=["TARGETS"], direction="in", limit=MAX_LIMIT, known_at=self._known_at(None))
            recs = self.store.get_entities(self.tenant_id, {a.subject_id for a in incoming})
            return {
                **self.context(), "entity": entity.as_dict(),
                "recommendations": [
                    {**recs[a.subject_id].as_dict(), "assertionId": a.assertion_id}
                    for a in incoming if a.subject_id in recs and scope.allows(recs[a.subject_id])
                ],
            }
        known_at = self._known_at(None)
        targets, _ = self.store.neighbors(self.tenant_id, entity.entity_id, predicates=["TARGETS"], direction="out", limit=MAX_LIMIT, known_at=known_at)
        decisions, _ = self.store.neighbors(self.tenant_id, entity.entity_id, predicates=["DECIDES"], direction="in", limit=MAX_LIMIT, known_at=known_at)
        requires, _ = self.store.neighbors(self.tenant_id, entity.entity_id, predicates=["REQUIRES"], direction="out", limit=MAX_LIMIT, known_at=known_at)
        required_by, _ = self.store.neighbors(self.tenant_id, entity.entity_id, predicates=["REQUIRES"], direction="in", limit=MAX_LIMIT, known_at=known_at)
        ids = {a.object_id for a in targets} | {a.subject_id for a in decisions} | {a.object_id for a in requires} | {a.subject_id for a in required_by}
        entities = self.store.get_entities(self.tenant_id, ids)

        def rows(assertions: list[Assertion], side: str) -> list[dict[str, Any]]:
            out = []
            for a in assertions:
                other_id = a.object_id if side == "object" else a.subject_id
                other = entities.get(other_id)
                if other is None or not scope.allows(other):
                    continue
                out.append({"entity": other.as_dict(), "assertionId": a.assertion_id, "confidenceLevel": a.confidence_level, "reasons": a.confidence_reasons})
            return out

        execution = entity.properties.get("execution")
        return {
            **self.context(),
            "recommendation": entity.as_dict(),
            "targets": rows(targets, "object"),
            "decisions": sorted(rows(decisions, "subject"), key=lambda r: str(r["entity"]["properties"].get("at") or ""), reverse=True),
            "requires": rows(requires, "object"),
            "requiredBy": rows(required_by, "subject"),
            "execution": execution or {"status": "not_scheduled"},
            "axes": {
                "decision": (rows(decisions, "subject")[0]["entity"]["properties"].get("status") if decisions and rows(decisions, "subject") else "none"),
                "execution": (execution or {}).get("status") or "not_scheduled",
            },
        }

    def add_prerequisite(self, scope: Scope, *, recommendation: str, requires: str, rationale: str) -> dict[str, Any]:
        """Declare that ``recommendation`` must wait for ``requires``.

        Reviewed, admin-only, and rejected when it would close a cycle in the
        active REQUIRES graph (spec §4 relationship dictionary).
        """
        rationale = str(rationale or "").strip()
        if not rationale:
            raise ValueError("a rationale is required")
        subject = self.resolve(recommendation, scope)
        obj = self.resolve(requires, scope)
        if subject.entity_type != "recommendation" or obj.entity_type != "recommendation":
            raise ValueError("prerequisites link two recommendations")
        if subject.entity_id == obj.entity_id:
            raise Conflict("a recommendation cannot require itself")
        if self.store.known_at_for_active(self.tenant_id) is not None:
            # A rollback is pinned. store.apply would publish a new active
            # generation on top of the newest one and silently undo it.
            raise Conflict(
                "the active knowledge generation is a rollback; declare prerequisites after the next "
                "materialization (or roll forward) so the rollback is not silently undone"
            )
        # Would obj (transitively) require subject? Then subject -> obj closes a cycle.
        seen: set[str] = set()
        frontier = [obj.entity_id]
        while frontier:
            current = frontier.pop()
            if current == subject.entity_id:
                raise Conflict("this prerequisite would create a cycle in the sequence")
            if current in seen:
                continue
            seen.add(current)
            if len(seen) > 5000:
                raise Conflict("prerequisite graph too large to verify acyclicity")
            frontier.extend(self._all_requires_targets(current))
        now = datetime.now(timezone.utc)
        assertion = Assertion(
            tenant_id=self.tenant_id,
            assertion_id=make_assertion_id(self.tenant_id, subject.entity_id, "REQUIRES", obj.entity_id, "", "review"),
            subject_id=subject.entity_id, predicate="REQUIRES", object_id=obj.entity_id,
            source_system="review", source_record=f"prerequisite by {scope.actor or 'unknown'}", source_version="review",
            source_timestamp=now, assertion_kind=KIND_DECLARED, method_version="service.add_prerequisite@v1",
            confidence_level=CONFIDENCE_REVIEWED, confidence_reasons=[rationale[:500]], asserted_by=scope.actor or "unknown",
            review_status="confirmed", valid_from=now,
        )
        # A declared claim goes through the same versioned apply, as a
        # partial run so nothing else is closed.
        result = AdapterResult(adapter="review", adapter_version="1", source_version="review", complete=False, assertions=[assertion])
        generation = self.store.apply(self.tenant_id, [result], publication_id=self.context().get("publication") or "review")
        self.cache.clear()
        return {**self.context(), "assertion": assertion.as_dict(), "generation": generation.generation_id}

    def _all_requires_targets(self, entity_id: str) -> list[str]:
        """Every current REQUIRES out-edge target, paged (a page is capped at MAX_LIMIT)."""
        targets: list[str] = []
        offset = 0
        while True:
            page, total = self.store.neighbors(
                self.tenant_id, entity_id, predicates=["REQUIRES"], direction="out", limit=MAX_LIMIT, offset=offset,
            )
            targets.extend(a.object_id for a in page)
            offset += len(page)
            if not page or offset >= total:
                return targets

    # --- AVD unattributed spend -------------------------------------------------

    def get_avd_unattributed(self, scope: Scope, *, days: int = 30) -> dict[str, Any]:
        """Estate spend the AVD cost service could not attribute to a pool, with
        a reason per resource drawn from the graph.

        The estate service computes the shared bucket (it is the calculator);
        the graph explains why each resource is outside every pool and what
        would attribute it. No amounts are recomputed here.
        """
        days = max(1, min(int(days or 30), 395))
        estate = avd_estate.build_estate(self.database, AvdFilters.parse(days=days))
        if estate.get("status") not in (None, "ok"):
            # Same keys as the full answer, so a client never meets an undefined summary.
            return {
                **self.context(), "window": None, "currency": None,
                "summary": {"shared": None, "pools": None, "total": None, "monthly": {"shared": None, "pools": None, "total": None},
                            "sharedResources": 0, "listed": 0, "hiddenByScope": 0, "hostsUnregistered": None,
                            "scopeFiltered": scope.subscriptions is not None},
                "byBucket": [], "items": [],
                "coverage": {"financial": str(estate.get("status") or "not_collected")},
                "warnings": [estate.get("message") or "AVD cost has not been collected."],
            }
        summary = estate.get("summary") or {}
        restricted = scope.subscriptions is not None
        items: list[dict[str, Any]] = []
        hidden = 0
        for row in estate.get("shared") or []:
            resource_id = str(row.get("resourceId") or "")
            try:
                entity = self.resolve(resource_id, Scope(self.tenant_id, None))
            except NotFound:
                entity = None
            if entity is not None:
                visible = scope.allows(entity)
            elif restricted:
                # Not in the knowledge store: scope by the subscription in the
                # ARM id; an id that does not parse is outside every scope.
                parsed = parse_arm_id(resource_id)
                visible = bool(parsed and parsed.subscription_id and parsed.subscription_id.lower() in scope.subscriptions)
            else:
                visible = True
            if not visible:
                hidden += 1
                continue
            reason, remedy = self._unattributed_reason(entity, str(row.get("bucket") or ""), str(row.get("resourceType") or ""))
            items.append({
                "resourceId": resource_id, "name": row.get("name"), "resourceType": row.get("resourceType"),
                "resourceGroup": row.get("resourceGroup"), "bucket": row.get("bucket"),
                "cost": row.get("cost"), "monthlyCost": row.get("monthlyCost"),
                "entityId": entity.entity_id if entity else None, "inKnowledgeStore": entity is not None,
                "reason": reason, "remedy": remedy,
            })
        warnings = list(estate.get("limitations") or [])
        if restricted:
            # Estate-wide figures would disclose spend outside the caller's
            # scope: the shared total is recomputed from the visible rows and
            # the pool/estate totals are withheld.
            shared_window = round(sum(float(item.get("cost") or 0.0) for item in items), 2)
            shared_monthly = round(sum(float(item.get("monthlyCost") or 0.0) for item in items), 2)
            totals = {"shared": shared_window, "pools": None, "total": None,
                      "monthly": {"shared": shared_monthly, "pools": None, "total": None},
                      "sharedResources": len(items), "hostsUnregistered": None}
            warnings.append(
                "Your access is limited to some subscriptions: the unattributed total is the sum of the listed resources "
                "you can see; pool and estate totals are withheld."
            )
        else:
            totals = {"shared": _window(summary.get("shared")), "pools": _window(summary.get("pools")), "total": _window(summary.get("total")),
                      "monthly": {"shared": _monthly(summary.get("shared")), "pools": _monthly(summary.get("pools")), "total": _monthly(summary.get("total"))},
                      "sharedResources": estate.get("sharedTotal"), "hostsUnregistered": summary.get("hostsUnregistered")}
        return {
            **self.context(),
            "window": estate.get("window"),
            "currency": estate.get("currency"),
            "summary": {**totals, "listed": len(items), "hiddenByScope": hidden, "scopeFiltered": restricted},
            "byBucket": _by_bucket(items),
            "items": items,
            "coverage": {"financial": "estate service", "membership": "register_only", "profileStorage": "none" if not (estate.get("profileStorage") or []) else "collected"},
            "warnings": warnings,
        }

    def _unattributed_reason(self, entity: Entity | None, bucket: str, resource_type: str) -> tuple[str, str]:
        rtype = (resource_type or "").lower()
        if entity is None:
            return ("Billed but not in the current inventory or knowledge store; the resource may have been deleted since the bill.",
                    "Retirement is confirmed by inventory absence over consecutive runs, not by this line alone.")
        if entity.entity_type in ("disk", "nic"):
            attached, _ = self.store.neighbors(self.tenant_id, entity.entity_id, predicates=["ATTACHED_TO"], direction="out", limit=5)
            if not attached:
                return (f"{entity.entity_type.upper()} is not attached to any VM (no managedBy / VM reference), so no host owns it.",
                        "Attach it to a registered session host, or treat it as an orphan candidate for cleanup.")
            return (f"{entity.entity_type.upper()} is attached to a VM that is not a registered session host in any pool.",
                    "If the VM is a host, register it in its pool; otherwise it is not AVD cost.")
        if entity.entity_type == "storage_account":
            uses, _ = self.store.neighbors(self.tenant_id, entity.entity_id, predicates=["USES"], direction="in", limit=5)
            profile = bool(entity.properties.get("profileStorage"))
            if not profile:
                return ("Storage account is not recognised as profile storage (no profile share was collected for it).",
                        "If it holds FSLogix profiles, the profile-shares collector must succeed for it; then tag it with avd-pool.")
            if not uses:
                return ("Profile storage with no pool attribution: no avd-pool tag, no shared resource group with a pool's hosts, no name match.",
                        "Set the avd-pool virtual tag to the pool(s) it serves.")
            return ("Profile storage is attributed to a pool in the graph but the cost service did not price it inside the pool for this window.",
                    "Check the window and cost coverage for the account's subscription.")
        if entity.entity_type == "vm":
            member, _ = self.store.neighbors(self.tenant_id, entity.entity_id, predicates=["MEMBER_OF"], direction="out", limit=5)
            if not member:
                return ("VM in an AVD resource group that is not in the session host register and did not match a pool by heartbeat or name stem.",
                        "Register it in its pool, or move it out of the AVD resource group if it is not a host.")
            return ("VM is a registered member in the graph but was not priced inside the pool for this window.",
                    "Check cost coverage for its subscription in this window.")
        if bucket in ("network", "monitoring", "backup"):
            return (f"Shared {bucket} resource in an AVD resource group; the cost service attributes only hosts, their disks/NICs and profile storage.",
                    "Shared infrastructure needs an approved allocation policy to be charged to pools; until then it is disclosed as shared.")
        return (f"Resource of type {rtype or entity.entity_type} in an AVD resource group with no attribution rule.",
                "Define an allocation policy or exclude the resource group from the AVD estate.")

    # --- estate map ---------------------------------------------------------------

    def get_estate_map(self, scope: Scope) -> dict[str, Any]:
        """The estate-wide map (docs/ESTATE-MAP.md §2), filtered to ``scope``.

        Built once per (tenant, active generation, analytics publication) and
        cached in-process; scope is applied per call on the cached build."""
        estate_map = getattr(self, "_estate_map", None)
        if estate_map is None:
            from .estate_map import EstateMap

            with _ESTATE_MAP_LOCK:
                estate_map = getattr(self, "_estate_map", None)
                if estate_map is None:
                    estate_map = self._estate_map = EstateMap(self.store, self.database, tenant_id=self.tenant_id)
        return estate_map.get(scope)

    # --- graph views ------------------------------------------------------------

    def build_view(self, payload: dict[str, Any], scope: Scope) -> dict[str, Any]:
        """Validate a GraphViewSpec and build the bounded view (spec §10)."""
        from .graph import GraphViewSpec, build_graph_view

        spec = GraphViewSpec.parse(payload)
        args = {"spec": spec.effective()}
        return self._cached(scope, "view", args, lambda: build_graph_view(self, spec, scope))

    def save_view(self, scope: Scope, *, name: str, spec: dict[str, Any], notes: str = "", shared: bool = False, view_id: str = "", expected_version: int | None = None) -> dict[str, Any]:
        from .graph import GraphViewSpec

        parsed = GraphViewSpec.parse(spec)  # a saved view is always a valid view
        for reference in parsed.roots:
            self.resolve(reference, scope)  # roots must be visible to the saver
        name = str(name or "").strip()
        if not name:
            raise ValueError("a name is required")
        try:
            return self.store.save_view(
                self.tenant_id, owner=scope.actor or "unknown", name=name, spec=parsed.effective(), notes=notes, shared=shared,
                view_id=view_id, expected_version=expected_version,
            )
        except LookupError as error:
            raise NotFound(str(error)) from error
        except PermissionError as error:
            raise Forbidden(str(error)) from error
        except RuntimeError as error:
            raise Conflict(str(error)) from error

    def saved_views(self, scope: Scope) -> dict[str, Any]:
        return {**self.context(), "items": self.store.saved_views(self.tenant_id, scope.actor or "unknown")}

    def get_view(self, view_id: str, scope: Scope) -> dict[str, Any]:
        view = self.store.get_view(self.tenant_id, view_id, scope.actor or "unknown")
        if view is None:
            raise NotFound(view_id)
        return {**self.context(), "view": view}

    def delete_view(self, view_id: str, scope: Scope) -> dict[str, Any]:
        try:
            deleted = self.store.delete_view(self.tenant_id, view_id, scope.actor or "unknown")
        except PermissionError as error:
            raise Forbidden(str(error)) from error
        if not deleted:
            raise NotFound(view_id)
        return {"deleted": view_id}

    # --- reviews ----------------------------------------------------------------

    def record_review(
        self,
        scope: Scope,
        *,
        assertion_id: str,
        decision: str,
        rationale: str,
        expected_version: int,
        expires_in_days: int | None = None,
    ) -> dict[str, Any]:
        """A human decision on a classification assertion.

        Optimistic: ``expected_version`` must be the assertion's current
        version or the request is refused (Conflict). A confirmation writes
        a dated manual override through the existing virtual-tag service so
        the effective-tag winner changes by the established path, never by
        the graph. A rejection records the decision only; the inferred
        assertion stays visible, labelled rejected.
        """
        if decision not in REVIEW_DECISIONS:
            raise ValueError(f"decision must be one of {REVIEW_DECISIONS}")
        rationale = str(rationale or "").strip()
        if not rationale:
            raise ValueError("a rationale is required")
        versions = self.store.assertion_versions(self.tenant_id, assertion_id)
        if not versions:
            raise NotFound(assertion_id)
        current = versions[0]
        # Scope first: an out-of-scope assertion answers exactly like an
        # absent one, so neither its currency nor its version is disclosed.
        subject = self.store.get_entity(self.tenant_id, current.subject_id)
        if subject is None or not scope.allows(subject):
            raise NotFound(assertion_id)
        if current.recorded_to is not None:
            raise Conflict("this assertion is no longer current; reload and review the current version")
        if int(expected_version) != current.version:
            raise Conflict(f"assertion is at version {current.version}, you reviewed version {expected_version}")
        if current.predicate != "CLASSIFIED_AS" or "=" not in current.value:
            raise ValueError("only classification assertions can be reviewed in this version")
        dimension, proposed = current.value.split("=", 1)
        # The decision this one supersedes (read before the new one is recorded).
        earlier = next((item for item in self.store.reviews_for(self.tenant_id, subject.entity_id, limit=50) if item.dimension == dimension), None)
        now = datetime.now(timezone.utc)
        review = Review(
            tenant_id=self.tenant_id, review_id=str(uuid.uuid4()), subject_id=subject.entity_id, assertion_id=assertion_id,
            dimension=dimension, proposed_value=proposed, decision=decision, rationale=rationale[:2000], actor=scope.actor or "unknown",
            created_at=now, expected_version=current.version,
            expires_at=(now + timedelta(days=int(expires_in_days))) if expires_in_days else None,
        )
        self.store.add_review(review)
        applied = "not_applicable"
        override_info: dict[str, Any] | None = None
        if decision == "confirmed":
            applied = self._write_override(subject, dimension, proposed, review, rationale)
            # The virtual-tag override store has no expiry: the override stays
            # until someone changes it. expiresAt lives on the review only.
            override_info = {
                "expires": False,
                "note": "Virtual-tag overrides do not expire. The review's expiresAt is recorded on the review only; "
                        "nothing removes the manual override when it passes." if expires_in_days else
                        "Virtual-tag overrides do not expire.",
            }
        elif (
            earlier is not None and earlier.decision == "confirmed" and earlier.applied == "override_written"
            and earlier.proposed_value == proposed
        ):
            applied = self._revert_override(subject, dimension, proposed, earlier, review)
        self.store.set_review_outcome(self.tenant_id, review.review_id, applied)
        review.applied = applied
        self.cache.clear()
        result = {**self.context(), "review": review.as_dict(), "assertion": current.as_dict()}
        if override_info is not None:
            result["override"] = override_info
        return result

    _PREVIOUS_MARKER = " | previous="

    def _current_override(self, resource_id: str, dimension: str) -> dict[str, Any] | None | bool:
        """The override currently in force for (resource, key); None when there is none, False when unreadable."""
        reader = getattr(self.database, "virtual_tag_overrides_for", None)
        if reader is None:
            return False
        rows = (reader([resource_id]) or {}).get(resource_id.lower(), [])
        matching = [row for row in rows if row.get("tagKey") == dimension]
        # Oldest first; manual beats imported (import_virtual_tag_overrides' own ordering).
        matching.sort(key=lambda row: (row.get("source") == "manual", str(row.get("updatedAt") or "")))
        return matching[-1] if matching else None

    def _write_override(self, subject: Entity, dimension: str, proposed: str, review: Review, rationale: str) -> str:
        writer = getattr(self.database, "import_virtual_tag_overrides", None)
        if writer is None:
            return "override_failed:tag service unavailable"
        note = f"knowledge review {review.review_id}: {rationale[:200]}"
        try:
            before = self._current_override(subject.normalized_id, dimension)
        except Exception as error:  # noqa: BLE001 - the prior state is a convenience for a later rejection
            _logger.warning("knowledge: reading the prior override failed: %s", error)
            before = False
        if before is not False:
            # Recorded in our own note so a later rejection can restore it
            # (the override table keeps one row per resource and key).
            prior = None if before is None else {"value": before.get("tagValue"), "source": before.get("source")}
            note += self._PREVIOUS_MARKER + json.dumps(prior, separators=(",", ":"))
        try:
            outcome = writer(
                [{"resourceId": subject.normalized_id, "tagKey": dimension, "tagValue": proposed, "source": "manual", "note": note}],
                review.actor,
            )
            return "override_written" if outcome.get("applied") else "override_failed:nothing applied"
        except Exception as error:  # noqa: BLE001 - the review stands; the outcome is recorded
            return f"override_failed:{str(error)[:200]}"

    def _revert_override(self, subject: Entity, dimension: str, proposed: str, confirmation: Review, review: Review) -> str:
        """A rejection after a confirmation: put the tag back as it was before the confirmation.

        Only the override the confirmation wrote is touched; one a person has
        changed since is left alone and the outcome says so.
        """
        restorer = getattr(self.database, "rollback_virtual_tag_overrides", None)
        try:
            current = self._current_override(subject.normalized_id, dimension)
        except Exception as error:  # noqa: BLE001
            return f"override_kept:could not read the override ({str(error)[:150]})"
        if restorer is None or current is False:
            return "override_kept:tag service unavailable; remove the manual override in Virtual Tags"
        if current is None:
            return "override_already_removed"
        note = str(current.get("note") or "")
        if (current.get("source") != "manual" or str(current.get("tagValue")) != proposed
                or not note.startswith(f"knowledge review {confirmation.review_id}:")):
            return "override_kept:changed since the confirmation"
        if self._PREVIOUS_MARKER not in note:
            # Written before the prior state was recorded: restoring blindly
            # could delete an imported value, so the override is left in place.
            return "override_kept:prior state unknown; remove the manual override in Virtual Tags"
        try:
            prior = json.loads(note.rsplit(self._PREVIOUS_MARKER, 1)[1])
        except ValueError:
            return "override_kept:prior state unreadable; remove the manual override in Virtual Tags"
        item = {
            "resourceId": subject.normalized_id, "tagKey": dimension, "expectedValue": proposed,
            "previousValue": prior.get("value") if isinstance(prior, dict) else None,
            "previousSource": prior.get("source") if isinstance(prior, dict) else None,
        }
        try:
            outcome = restorer([item], review.actor)
        except Exception as error:  # noqa: BLE001 - the review stands; the outcome is recorded
            return f"override_revert_failed:{str(error)[:200]}"
        if outcome.get("conflicts"):
            return "override_kept:changed since the confirmation"
        if not outcome.get("restored"):
            return "override_revert_failed:nothing restored"
        try:
            from . import hooks

            hooks.notify("virtual_tag_override", [{
                "resourceId": subject.normalized_id, "tagKey": dimension, "tagValue": item["previousValue"] or "",
                "source": item["previousSource"] or "", "note": f"reverted by knowledge review {review.review_id}",
            }])
        except Exception:  # noqa: BLE001 - the outbox is additive
            pass
        return "override_reverted"

    def reviews(self, reference: str, scope: Scope) -> dict[str, Any]:
        entity = self.resolve(reference, scope)
        return {**self.context(), "entity": entity.as_dict(), "reviews": [item.as_dict() for item in self.store.reviews_for(self.tenant_id, entity.entity_id)]}

    def explain_relationship(self, assertion_id: str, scope: Scope, *, known_at: datetime | None = None) -> dict[str, Any]:
        versions = self.store.assertion_versions(self.tenant_id, assertion_id)
        if not versions:
            raise NotFound(assertion_id)
        known_at = self._known_at(known_at)
        if known_at is not None:
            recorded = [v for v in versions if v.recorded_from and v.recorded_from <= known_at and (v.recorded_to is None or v.recorded_to > known_at)]
            if not recorded:
                raise NotFound(f"{assertion_id} was not known at {known_at.isoformat()}")
            current = recorded[0]
        else:
            current = versions[0]
        entities = self.store.get_entities(self.tenant_id, [current.subject_id, current.object_id])
        subject = entities.get(current.subject_id)
        obj = entities.get(current.object_id)
        if (subject is not None and not scope.allows(subject)) or (obj is not None and not scope.allows(obj)):
            raise NotFound(assertion_id)
        evidence_ids = {ref for version in versions for ref in version.evidence_refs}
        evidence = self.store.get_evidence(self.tenant_id, evidence_ids)
        return {
            **self.context(),
            "assertion": self._assertion_view(current, evidence),
            "subject": subject.as_dict() if subject else {"entityId": current.subject_id, "unresolved": True},
            "object": obj.as_dict() if obj else ({"entityId": current.object_id, "unresolved": True} if current.object_id else None),
            "readable": self._readable(current, subject, obj),
            "history": [self._assertion_view(version, evidence) for version in versions],
            "evidence": [evidence[key].as_dict() for key in sorted(evidence)],
        }

    # --- cost -------------------------------------------------------------------

    def get_cost_context(self, reference: str, scope: Scope, *, days: int = 30) -> dict[str, Any]:
        """Cost of an entity plus the assets the graph says belong with it.

        Host pools: the existing AVD cost service is the calculator; the graph
        contributes the membership explanation. VMs: costs_current summed once
        per canonical id over the VM and its ATTACHED_TO assets, per cost type
        and currency, never mixed.
        """
        entity = self.resolve(reference, scope)
        days = max(1, min(int(days or 30), 395))
        if entity.entity_type == "host_pool":
            return self._pool_cost(entity, scope, days)
        if entity.entity_type == "vm":
            return self._vm_cost(entity, scope)
        return {
            **self.context(),
            "entity": entity.as_dict(),
            "cost": None,
            "coverage": {"financial": "unsupported"},
            "warnings": [f"Cost context is not defined for entity type {entity.entity_type!r} yet."],
        }

    def _pool_cost(self, entity: Entity, scope: Scope, days: int) -> dict[str, Any]:
        filters = AvdFilters.parse(days=days, host_pools=[entity.normalized_id])
        payload, detail = avd_cost.build_cost_detail(self.database, filters)
        if payload.get("status") == "not_collected":
            return {
                **self.context(), "entity": entity.as_dict(), "cost": None,
                "coverage": {"financial": "not_collected"}, "warnings": [payload.get("message", "")],
            }
        row = next((item for item in payload.get("hostPools", []) if item.get("id") == entity.normalized_id), None)
        members, _ = self.store.neighbors(self.tenant_id, entity.entity_id, predicates=["MEMBER_OF"], direction="in", limit=MAX_LIMIT)
        uses, _ = self.store.neighbors(self.tenant_id, entity.entity_id, predicates=["USES"], direction="out", limit=MAX_LIMIT)
        member_ids = {item.subject_id for item in members}
        member_entities = self.store.get_entities(self.tenant_id, member_ids)
        # Compared against every registered host so a hidden one is not
        # misreported as unregistered; only visible ones are listed.
        registered = {e.normalized_id for e in member_entities.values()}
        costed = {vm for vm, pool in (detail.get("vmPool") or {}).items() if pool == entity.normalized_id}
        warnings = list(payload.get("limitations") or [])
        if costed - registered:
            warnings.append(
                f"{len(costed - registered)} host(s) were priced from heartbeats or name stems but are not in the session host register; "
                "the graph shows registered members only."
            )
        used = self.store.get_entities(self.tenant_id, {item.object_id for item in uses})
        # Out-of-scope hosts and storage are neither listed nor described; their absence is counted.
        hidden = sum(1 for item in members if item.subject_id in member_entities and not scope.allows(member_entities[item.subject_id]))
        hidden += sum(1 for item in uses if item.object_id in used and not scope.allows(used[item.object_id]))
        members = [item for item in members if item.subject_id not in member_entities or scope.allows(member_entities[item.subject_id])]
        uses = [item for item in uses if item.object_id not in used or scope.allows(used[item.object_id])]
        visible_registered = {member_entities[item.subject_id].normalized_id for item in members if item.subject_id in member_entities}
        scope_note = (
            "The pool's cost is the AVD cost service's figure for the whole pool; it is not filtered by your access, "
            "and includes hosts and storage outside your scope."
        )
        if hidden:
            warnings.append(f"{hidden} member host(s) or storage account(s) are outside your scope and not listed. {scope_note}")

        def stub(entity_id: str) -> dict[str, Any]:
            return {"entityId": entity_id, "displayName": entity_id, "unresolved": True}
        return {
            **self.context(),
            "entity": entity.as_dict(),
            "window": {"start": str(detail.get("startDay")), "endInclusive": str(detail.get("endDay")), "days": days},
            "cost": None if row is None else {
                "currency": payload.get("currency"),
                "amortized": row.get("amortizedCost"),
                "actual": row.get("actualCost"),
                "storage": row.get("storageCost"),
                "monthlyEstimate": row.get("monthlyCost"),
                "basisNote": "Amounts are the AVD cost service's figures for this window; monthlyEstimate scales the window to 365/12 days.",
                "scopeFiltered": False,
                "scopeNote": scope_note,
            },
            "members": {
                "registered": len(visible_registered),
                "priced": len(costed),
                "items": [
                    {"entity": member_entities[item.subject_id].as_dict() if item.subject_id in member_entities else stub(item.subject_id),
                     "assertionId": item.assertion_id, "confidenceLevel": item.confidence_level}
                    for item in members
                ],
            },
            "profileStorage": [
                {"entity": used[item.object_id].as_dict() if item.object_id in used else stub(item.object_id),
                 "assertionId": item.assertion_id, "confidenceLevel": item.confidence_level, "reasons": item.confidence_reasons}
                for item in uses
            ],
            "hiddenByScope": hidden,
            "coverage": {
                "financial": "complete" if row is not None and row.get("amortizedCost") is not None else "partial",
                "membership": "register_only",
            },
            "warnings": warnings,
        }

    def _vm_cost(self, entity: Entity, scope: Scope) -> dict[str, Any]:
        attached, _ = self.store.neighbors(self.tenant_id, entity.entity_id, predicates=["ATTACHED_TO"], direction="in", limit=MAX_LIMIT)
        attached_entities = self.store.get_entities(self.tenant_id, {item.subject_id for item in attached})
        # Out-of-scope assets are neither listed nor summed; their absence is disclosed as hidden.
        hidden = sum(1 for item in attached if item.subject_id in attached_entities and not scope.allows(attached_entities[item.subject_id]))
        attached = [item for item in attached if item.subject_id not in attached_entities or scope.allows(attached_entities[item.subject_id])]
        attached_entities = {key: value for key, value in attached_entities.items() if scope.allows(value)}
        ids = sorted({entity.normalized_id} | {e.normalized_id for e in attached_entities.values()})
        rows: list[tuple[Any, ...]] = []
        try:
            with self.database.connect(read_only=True) as db:
                placeholders = ", ".join("?" for _ in ids)
                rows = db.execute(
                    f"""
                    SELECT lower(resource_id), cost_type, currency, sum(amount), min(period_start), max(period_end)
                    FROM costs_current
                    WHERE lower(resource_id) IN ({placeholders}) AND cost_type IN (?, ?)
                    GROUP BY 1, 2, 3
                    """,
                    [*ids, ACTUAL, AMORTIZED],
                ).fetchall()
        except duckdb.Error as error:
            _logger.warning("knowledge vm cost query failed: %s", error)
            rows = []
        totals: dict[tuple[str, str], float] = {}
        per_resource: dict[str, dict[str, float]] = {}
        period: dict[str, Any] = {"start": None, "end": None}
        for resource_id, cost_type, currency, amount, start, end in rows:
            key = (cost_type, currency or "")
            totals[key] = totals.get(key, 0.0) + float(amount or 0.0)
            per_resource.setdefault(resource_id, {})[cost_type] = round(float(amount or 0.0), 2)
            period["start"] = min(filter(None, [period["start"], start]), default=None)
            period["end"] = max(filter(None, [period["end"], end]), default=None)
        currencies = sorted({currency for _, currency in totals})
        priced = set(per_resource)
        return {
            **self.context(),
            "entity": entity.as_dict(),
            "window": {"start": str(period["start"]) if period["start"] else None, "endInclusive": str(period["end"]) if period["end"] else None, "basis": "costs_current month-to-date"},
            "cost": {
                "byType": [
                    {"costType": cost_type, "currency": currency, "amount": round(amount, 2)}
                    for (cost_type, currency), amount in sorted(totals.items())
                ],
                "mixedCurrency": len(currencies) > 1,
            },
            "included": [
                {
                    "entity": (attached_entities.get(item.subject_id).as_dict() if item.subject_id in attached_entities else {"entityId": item.subject_id}),
                    "assertionId": item.assertion_id,
                    "confidenceLevel": item.confidence_level,
                    "amounts": per_resource.get(attached_entities[item.subject_id].normalized_id, {}) if item.subject_id in attached_entities else {},
                }
                for item in attached
            ],
            "self": {"amounts": per_resource.get(entity.normalized_id, {})},
            "coverage": {
                "financial": "complete" if priced >= set(ids) else ("partial" if priced else "none"),
                "unpriced": sorted(set(ids) - priced),
            },
            "hiddenByScope": hidden,
            "warnings": [] if len(currencies) <= 1 else ["More than one currency; amounts are listed per currency and never summed."],
        }

    # --- views ------------------------------------------------------------------

    @staticmethod
    def _assertion_view(assertion: Assertion, evidence: dict[str, Any]) -> dict[str, Any]:
        view = assertion.as_dict()
        view["evidence"] = [evidence[ref].as_dict() for ref in assertion.evidence_refs if ref in evidence]
        return view

    def _edge_view(self, assertion: Assertion, root: Entity, other: Entity | None, other_id: str) -> dict[str, Any]:
        outgoing = assertion.subject_id == root.entity_id
        spec = PREDICATES.get(assertion.predicate)
        view = assertion.as_dict()
        view.update(
            {
                "direction": "out" if outgoing else "in",
                "label": (spec.label if outgoing else spec.reverse_label) if spec else assertion.predicate,
                "other": other.as_dict() if other else ({"entityId": other_id, "unresolved": True} if other_id else None),
                "readable": self._readable(assertion, root if outgoing else other, other if outgoing else root),
            }
        )
        return view

    @staticmethod
    def _readable(assertion: Assertion, subject: Entity | None, obj: Entity | None) -> str:
        spec = PREDICATES.get(assertion.predicate)
        subject_name = subject.display_name if subject else assertion.subject_id
        if spec and spec.scalar:
            return f"{subject_name} {spec.label} {assertion.value}"
        object_name = obj.display_name if obj else (assertion.object_id or "?")
        return f"{subject_name} {spec.label if spec else assertion.predicate} {object_name}"

    def _coverage(self, entity: Entity) -> dict[str, str]:
        return {
            "attachments": "exact ARM fields (disk managedBy, NIC virtualMachine.id)",
            "membership": "AVD session host register only" if entity.entity_type in ("host_pool", "vm") else "n/a",
            "dependencies": "no runtime dependency collector is configured",
            "ownership": "no ownership source is configured",
        }


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _window(value: Any) -> float | None:
    """The window amount of an estate figure ({window, monthly, annual}) as a plain number."""
    if isinstance(value, dict):
        value = value.get("window")
    return None if value is None else float(value)


def _monthly(value: Any) -> float | None:
    if isinstance(value, dict):
        amount = value.get("monthly")
        return None if amount is None else float(amount)
    return None


def _by_bucket(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    totals: dict[str, dict[str, Any]] = {}
    for item in items:
        bucket = str(item.get("bucket") or "other")
        entry = totals.setdefault(bucket, {"bucket": bucket, "count": 0, "cost": 0.0})
        entry["count"] += 1
        entry["cost"] = round(entry["cost"] + float(item.get("cost") or 0.0), 2)
    return sorted(totals.values(), key=lambda e: -e["cost"])


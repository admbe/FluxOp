"""GraphViewSpec and bounded graph views (spec §10).

A view is a server-validated request: roots, predicates, direction, depth,
temporal context, limits. The server does the traversal, authorization and
truncation; the client only lays out what it is handed. Bounds are hard:
depth <= 4, 100 nodes, 300 edges, 5,000 visited, 2 s. The response says
what was applied and what was cut, and never describes itself as complete
when it is not.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import time
from typing import Any

from .authorization import Scope
from .models import PREDICATES, SCHEMA_VERSION, Entity

VIEW_SCHEMA = "flux-graph-view-v1"
MAX_DEPTH = 4
MAX_NODES = 100
MAX_EDGES = 300
MAX_VISITED = 5_000
DEADLINE_SECONDS = 2.0
MODES = ("neighborhood", "dependencies", "ownership", "cost")
DIRECTIONS = ("in", "out", "both")

# Purpose presets (UX spec §7): each selects predicates and a direction.
PURPOSES: dict[str, dict[str, Any]] = {
    "neighborhood": {"predicates": ["ATTACHED_TO", "REGISTERS", "MEMBER_OF", "USES"], "direction": "both"},
    "dependencies": {"predicates": ["ATTACHED_TO", "MEMBER_OF", "USES"], "direction": "in"},
    "ownership": {"predicates": ["CONTAINS", "MEMBER_OF"], "direction": "both"},
    "cost": {"predicates": ["ATTACHED_TO", "MEMBER_OF", "USES"], "direction": "in"},
}


class InvalidView(ValueError):
    pass


@dataclass
class GraphViewSpec:
    roots: list[str]
    mode: str = "neighborhood"
    predicates: list[str] = field(default_factory=list)
    direction: str = "both"
    depth: int = 2
    limit_nodes: int = MAX_NODES
    limit_edges: int = MAX_EDGES
    known_at: datetime | None = None
    as_of: datetime | None = None
    entity_types: list[str] = field(default_factory=list)
    explanation: str = ""

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> "GraphViewSpec":
        if not isinstance(payload, dict):
            raise InvalidView("view must be an object")
        roots = payload.get("roots")
        if not isinstance(roots, list) or not roots or len(roots) > 10:
            raise InvalidView("roots must be a list of 1 to 10 entity references")
        roots = [str(item).strip() for item in roots if str(item).strip()]
        if not roots or any(len(item) > 1024 for item in roots):
            raise InvalidView("roots must be non-empty references under 1024 characters")
        mode = str(payload.get("mode") or "neighborhood")
        if mode not in MODES:
            raise InvalidView(f"mode must be one of {MODES}")
        preset = PURPOSES[mode]
        predicates = payload.get("predicates")
        if predicates is None or predicates == []:
            predicates = list(preset["predicates"])
        if not isinstance(predicates, list):
            raise InvalidView("predicates must be a list")
        predicates = [str(item).upper() for item in predicates]
        unknown = [item for item in predicates if item not in PREDICATES]
        if unknown:
            raise InvalidView(f"unknown predicates: {', '.join(unknown[:5])}")
        direction = str(payload.get("direction") or preset["direction"])
        if direction not in DIRECTIONS:
            raise InvalidView(f"direction must be one of {DIRECTIONS}")
        try:
            depth = int(payload.get("depth", 2))
        except (TypeError, ValueError) as error:
            raise InvalidView("depth must be an integer") from error
        if depth < 1 or depth > MAX_DEPTH:
            raise InvalidView(f"depth must be between 1 and {MAX_DEPTH}")
        limit = payload.get("limit") or {}
        if not isinstance(limit, dict):
            raise InvalidView("limit must be an object")
        try:
            limit_nodes = int(limit.get("nodes", MAX_NODES))
            limit_edges = int(limit.get("edges", MAX_EDGES))
        except (TypeError, ValueError) as error:
            raise InvalidView("limits must be integers") from error
        if limit_nodes < 1 or limit_nodes > MAX_NODES or limit_edges < 1 or limit_edges > MAX_EDGES:
            raise InvalidView(f"limits are at most {MAX_NODES} nodes and {MAX_EDGES} edges")
        filters = payload.get("filters") or {}
        if not isinstance(filters, dict):
            raise InvalidView("filters must be an object")
        entity_types = filters.get("entityTypes") or []
        if not isinstance(entity_types, list) or any(not isinstance(item, str) or len(item) > 40 for item in entity_types):
            raise InvalidView("filters.entityTypes must be a list of short strings")
        time_block = payload.get("time") or {}
        if not isinstance(time_block, dict):
            raise InvalidView("time must be an object")
        from .service import parse_instant  # local import: service imports this module

        try:
            known_at = parse_instant(time_block.get("knownAt"))
            as_of = parse_instant(time_block.get("asOf"))
        except ValueError as error:
            raise InvalidView("time.knownAt and time.asOf must be ISO-8601 instants") from error
        explanation = str(payload.get("explanation") or "")[:500]
        return cls(
            roots=roots, mode=mode, predicates=predicates, direction=direction, depth=depth,
            limit_nodes=limit_nodes, limit_edges=limit_edges, known_at=known_at, as_of=as_of,
            entity_types=[item.lower() for item in entity_types], explanation=explanation,
        )

    def effective(self) -> dict[str, Any]:
        return {
            "schemaVersion": VIEW_SCHEMA,
            "roots": list(self.roots),
            "mode": self.mode,
            "predicates": list(self.predicates),
            "direction": self.direction,
            "depth": self.depth,
            "limit": {"nodes": self.limit_nodes, "edges": self.limit_edges},
            "filters": {"entityTypes": list(self.entity_types)},
            "time": {"knownAt": self.known_at.isoformat() if self.known_at else None, "asOf": self.as_of.isoformat() if self.as_of else None},
            "explanation": self.explanation,
        }

    def hash(self, scope_hash: str, generation: str | None) -> str:
        payload = json.dumps([self.effective(), scope_hash, generation], sort_keys=True, default=str)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def build_graph_view(service: Any, spec: GraphViewSpec, scope: Scope) -> dict[str, Any]:
    """Bounded breadth-first expansion from the roots.

    Every intermediate node is authorized before it is expanded or shown;
    an unauthorized node is neither traversed through nor counted. Nodes
    beyond the node limit are folded into per-type groups with counts so
    the client never draws what it was not handed.
    """
    started = time.monotonic()
    context = service.context()
    known_at = service._known_at(spec.known_at)
    roots: list[Entity] = []
    for reference in spec.roots:
        roots.append(service.resolve(reference, scope))  # NotFound propagates: a bad root is a bad view
    nodes: dict[str, Entity] = {root.entity_id: root for root in roots}
    node_depth: dict[str, int] = {root.entity_id: 0 for root in roots}
    edges: dict[str, dict[str, Any]] = {}
    groups: dict[str, dict[str, Any]] = {}
    hidden = 0
    visited = 0
    truncated_reasons: list[str] = []
    queue: deque[str] = deque(root.entity_id for root in roots)
    expanded: set[str] = set()
    deadline_hit = False

    while queue:
        if time.monotonic() - started > DEADLINE_SECONDS:
            deadline_hit = True
            truncated_reasons.append("deadline")
            break
        if visited >= MAX_VISITED:
            if "visited" not in truncated_reasons:
                truncated_reasons.append("visited")
            break
        current = queue.popleft()
        if current in expanded:
            continue
        depth = node_depth[current]
        if depth >= spec.depth:
            continue
        expanded.add(current)
        # Never read past the visited budget: the last page is cut to fit.
        page_limit = min(MAX_EDGES, MAX_VISITED - visited)
        page, total = service.store.neighbors(
            service.tenant_id, current, predicates=spec.predicates, direction=spec.direction,
            limit=page_limit, offset=0, known_at=known_at, as_of=spec.as_of,
        )
        page = page[:page_limit]
        visited += len(page)
        if total > len(page):
            if len(page) < MAX_EDGES and visited >= MAX_VISITED:
                if "visited" not in truncated_reasons:
                    truncated_reasons.append("visited")
            else:
                truncated_reasons.append(f"hub:{current}")
        other_ids = {a.object_id if a.subject_id == current else a.subject_id for a in page} - {""}
        others = service.store.get_entities(service.tenant_id, other_ids - set(nodes))
        for assertion in page:
            other_id = assertion.object_id if assertion.subject_id == current else assertion.subject_id
            if not other_id:
                # Scalar assertion (classification): attach to the node, not an edge.
                continue
            other = nodes.get(other_id) or others.get(other_id)
            if other is None:
                continue  # unresolved target: disclosed by reconciliation, not drawn
            if not scope.allows(other):
                hidden += 1
                continue
            if spec.entity_types and other.entity_type not in spec.entity_types and other.entity_id not in nodes:
                continue
            if other_id not in nodes:
                if len(nodes) >= spec.limit_nodes:
                    group = groups.setdefault(other.entity_type, {"entityType": other.entity_type, "count": 0, "sample": []})
                    group["count"] += 1
                    if len(group["sample"]) < 5:
                        group["sample"].append(other.entity_id)
                    if "nodes" not in truncated_reasons:
                        truncated_reasons.append("nodes")
                    continue
                nodes[other_id] = other
                node_depth[other_id] = depth + 1
                queue.append(other_id)
            if assertion.assertion_id not in edges:
                if len(edges) >= spec.limit_edges:
                    if "edges" not in truncated_reasons:
                        truncated_reasons.append("edges")
                    continue
                view = assertion.as_dict()
                view["source"] = assertion.subject_id
                view["target"] = assertion.object_id
                edges[assertion.assertion_id] = view

    # Classifications for the shown nodes, as node decorations.
    classifications: dict[str, list[dict[str, Any]]] = {}
    for node_id in list(nodes)[:spec.limit_nodes]:
        if time.monotonic() - started > DEADLINE_SECONDS:
            # Nodes past this point are shown undecorated; say so.
            deadline_hit = True
            if "deadline" not in truncated_reasons:
                truncated_reasons.append("deadline")
            if "classifications" not in truncated_reasons:
                truncated_reasons.append("classifications")
            break
        page, _ = service.store.neighbors(service.tenant_id, node_id, predicates=["CLASSIFIED_AS"], direction="out", limit=20, known_at=known_at, as_of=spec.as_of)
        if page:
            classifications[node_id] = [{"assertionId": a.assertion_id, "value": a.value, "confidenceLevel": a.confidence_level, "reviewStatus": a.review_status} for a in page]

    ordered = sorted(nodes.values(), key=lambda e: (node_depth[e.entity_id], e.entity_type, e.display_name, e.entity_id))
    return {
        **context,
        "schemaVersion": SCHEMA_VERSION,
        "spec": spec.effective(),
        "viewHash": spec.hash(scope.hash, context.get("generation")),
        "roots": [root.entity_id for root in roots],
        "nodes": [
            {**entity.as_dict(), "depth": node_depth[entity.entity_id], "classifications": classifications.get(entity.entity_id, [])}
            for entity in ordered
        ],
        "edges": sorted(edges.values(), key=lambda e: (e["predicate"], e["source"], e["target"])),
        "groups": sorted(groups.values(), key=lambda g: -g["count"]),
        "counts": {"nodes": len(nodes), "edges": len(edges), "visited": visited, "hiddenByScope": hidden, "grouped": sum(g["count"] for g in groups.values())},
        "truncated": bool(truncated_reasons),
        "truncatedBy": truncated_reasons,
        "complete": not truncated_reasons and not deadline_hit,
        "elapsedMs": round((time.monotonic() - started) * 1000, 1),
        "coverage": service._coverage(roots[0]),
        "time": {"knownAt": known_at.isoformat() if known_at else None, "asOf": spec.as_of.isoformat() if spec.as_of else None},
        "legend": {
            "nodeColor": "entityType",
            "edgeStyle": "dashed when assertionKind is inferred",
            "confidence": "evidence class on each edge, never a probability",
        },
    }

"""Ask Flux over the estate map: filter, summarise, and link.

The estate map payload (``estate_map.py``, docs/ESTATE-MAP.md §2) is already
scope-filtered for the caller. This module answers questions over it without
another query: counts and cost for a slice of the estate, the top nodes by
cost or traffic, the peers of one entity, and a server-built link that opens
the map with the same filters (§3 URL parameters), so the model never writes
a route.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping
from urllib.parse import quote

HIGHLIGHTS = ("recommendations", "dormant", "noTraffic", "unattributed", "protectionStopped", "powerOff")
MAX_LIMIT = 50


def _values(raw: Any) -> list[str]:
    if raw is None or raw == "":
        return []
    items: Iterable[Any] = raw if isinstance(raw, (list, tuple)) else str(raw).split(",")
    return [str(item).strip() for item in items if str(item).strip()]


def _matches(node: Mapping[str, Any], filters: Mapping[str, Any], subscriptions: set[str]) -> bool:
    if subscriptions and str(node.get("subscriptionId") or "").lower() not in subscriptions:
        return False
    for key, field in (("resourceGroup", "resourceGroup"), ("region", "region"), ("env", "env"), ("kind", "kind"), ("workload", "workload")):
        wanted = {value.lower() for value in _values(filters.get(key))}
        if wanted and str(node.get(field) or "").lower() not in wanted:
            return False
    highlight = str(filters.get("highlight") or "")
    if highlight == "recommendations":
        return int((node.get("recommendations") or {}).get("open") or 0) > 0
    if highlight == "dormant":
        return node.get("status") in ("dormant", "suspect")
    if highlight in HIGHLIGHTS:
        return highlight in (node.get("flags") or [])
    return True


def _subscription_ids(payload: Mapping[str, Any], raw: Any) -> set[str]:
    """Accept subscription ids or names; names resolve through the facets."""
    wanted = [value.lower() for value in _values(raw)]
    if not wanted:
        return set()
    by_name = {
        str(item.get("name") or "").lower(): str(item.get("id") or "").lower()
        for item in (payload.get("facets") or {}).get("subscriptions") or []
    }
    return {by_name.get(value, value) for value in wanted}


def _resolve(payload: Mapping[str, Any], reference: str) -> dict[str, Any] | None:
    text = reference.strip().lower()
    if not text:
        return None
    nodes = payload.get("nodes") or []
    for key in ("id", "canonicalId", "label"):
        for node in nodes:
            if str(node.get(key) or "").lower() == text:
                return node
    return None


def _brief(node: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": node.get("id"),
        "label": node.get("label"),
        "kind": node.get("kind"),
        "subscriptionName": node.get("subscriptionName") or node.get("subscriptionId"),
        "resourceGroup": node.get("resourceGroup"),
        "region": node.get("region"),
        "env": node.get("env"),
        "workload": node.get("workload"),
        "monthlyCost": node.get("monthlyCost"),
        "recommendations": node.get("recommendations"),
        "status": node.get("status"),
        "flags": node.get("flags") or [],
        "traffic": node.get("traffic"),
    }


def map_href(filters: Mapping[str, Any], *, focus: str = "") -> str:
    """#/estate-map link with the same filters (docs/ESTATE-MAP.md §3)."""
    params: list[tuple[str, str]] = []
    for key, param in (
        ("subscription", "sub"), ("resourceGroup", "rg"), ("region", "region"), ("env", "env"),
        ("kind", "kind"), ("workload", "workload"),
    ):
        values = _values(filters.get(key))
        if values:
            params.append((param, ",".join(values)))
    highlight = str(filters.get("highlight") or "")
    if highlight in HIGHLIGHTS:
        params.append(("hl", highlight))
    min_flows = int(filters.get("minFlows") or 0)
    if min_flows > 0:
        params.append(("minFlows", str(min_flows)))
    if focus:
        params.append(("focus", focus))
    query = "&".join(f"{key}={quote(value, safe=',')}" for key, value in params)
    return "#/estate-map" + (f"?{query}" if query else "")


def query_estate_map(payload: Mapping[str, Any], filters: Mapping[str, Any]) -> dict[str, Any]:
    """Counts, cost and top nodes for a slice; peers when ``entity`` is set."""
    subscriptions = _subscription_ids(payload, filters.get("subscription"))
    link_filters = dict(filters)
    if subscriptions:
        link_filters["subscription"] = sorted(subscriptions)
    limit = max(1, min(int(filters.get("limit") or 15), MAX_LIMIT))
    sort = "flows" if str(filters.get("sort") or "") == "flows" else "cost"
    min_flows = int(filters.get("minFlows") or 0)
    nodes = [node for node in payload.get("nodes") or [] if _matches(node, filters, subscriptions)]
    ids = {node.get("id") for node in nodes}
    edges = [
        edge for edge in payload.get("edges") or []
        if edge.get("source") in ids and edge.get("target") in ids
        and (edge.get("kind") != "talks_to" or int(edge.get("flows") or 0) >= min_flows)
    ]
    by_kind: dict[str, int] = {}
    for node in nodes:
        by_kind[str(node.get("kind") or "")] = by_kind.get(str(node.get("kind") or ""), 0) + 1
    costs = [float(node["monthlyCost"]) for node in nodes if node.get("monthlyCost") is not None]
    savings = sum(float((node.get("recommendations") or {}).get("monthlySavings") or 0) for node in nodes)

    def rank(node: Mapping[str, Any]) -> float:
        if sort == "flows":
            return float((node.get("traffic") or {}).get("flows") or 0)
        return float(node.get("monthlyCost") or 0)

    result: dict[str, Any] = {
        "filters": {key: value for key, value in filters.items() if value not in (None, "", [])},
        "counts": {"nodes": len(nodes), "edges": len(edges), "byKind": by_kind},
        "cost": {
            "monthly": round(sum(costs), 2),
            "nodesWithoutCost": len(nodes) - len(costs),
            "recommendationMonthlySavings": round(savings, 2),
        },
        "top": [_brief(node) for node in sorted(nodes, key=rank, reverse=True)[:limit]],
        "sortedBy": sort,
        "window": payload.get("window"),
        "generationId": payload.get("generationId"),
        "truncated": payload.get("truncated"),
        "warnings": list(payload.get("warnings") or [])[:5],
        "href": map_href(link_filters),
        "note": "Monthly cost is amortized over the latest billed days scaled to a month; recommendation savings count commitment alternatives once.",
    }
    reference = str(filters.get("entity") or "")
    if reference:
        node = _resolve(payload, reference)
        if node is None:
            result["entity"] = {"error": f"{reference} is not on the estate map within your accessible scope."}
        else:
            index = {item.get("id"): item for item in payload.get("nodes") or []}
            peers = []
            for edge in payload.get("edges") or []:
                if edge.get("kind") != "talks_to" or node.get("id") not in (edge.get("source"), edge.get("target")):
                    continue
                other = index.get(edge["target"] if edge.get("source") == node.get("id") else edge.get("source")) or {}
                peers.append({
                    "peer": other.get("label") or edge.get("target"),
                    "peerKind": other.get("kind"),
                    "direction": "out" if edge.get("source") == node.get("id") else "in",
                    "flows": edge.get("flows"),
                    "bytes": edge.get("bytes"),
                    "ports": edge.get("ports") or [],
                    "lastSeen": edge.get("lastSeen"),
                })
            peers.sort(key=lambda item: -int(item.get("flows") or 0))
            result["entity"] = {
                **_brief(node),
                "peerCount": len(peers),
                "peers": peers[:limit],
                "href": map_href(link_filters, focus=str(node.get("id") or "")),
            }
    return result

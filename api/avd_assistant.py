"""Ask Flux: the ``get_virtual_desktop`` tool (docs/AVD-MONITORING.md, docs/FLUX-INTELLIGENCE.md).

Answers Azure Virtual Desktop questions from the same builders the Virtual
Desktop page uses, so a number in an answer is the number on the page.
Host pools are addressed by name or ARM id; an unknown name is refused with
the names that exist rather than silently widened to the whole estate.

Payloads are bounded for the model: lists are cut to ``LIST_LIMIT`` rows
(series to ``SERIES_LIMIT`` points) and every cut is recorded under
``truncated`` so an answer never presents a partial list as complete.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping
from urllib.parse import urlencode

from . import avd
from . import avd_cost
from . import avd_estate
from . import avd_report as report
from . import avd_store as store

LIST_LIMIT = 25
SERIES_LIMIT = 62
SERIES_KEYS = {"trend", "series", "daily", "concurrency", "timeline", "buckets", "occupancy"}

VIEWS: dict[str, Callable[..., dict[str, Any]]] = {
    "overview": report.build_overview,
    "reliability": report.build_reliability,
    "errors": report.build_errors,
    "performance": report.build_performance,
    "session_hosts": report.build_session_hosts,
    "utilization": report.build_utilization,
    "clients": report.build_clients,
    "coverage": report.build_coverage,
    "cost": avd_cost.build_cost,
    "estate": avd_estate.build_estate,
    "users": report.build_users,
}
VIEW_NAMES = [*VIEWS, "user"]
PAGE_TABS = {
    "overview": "overview",
    "reliability": "reliability",
    "errors": "errors",
    "performance": "performance",
    "session_hosts": "hosts",
    "utilization": "utilization",
    "clients": "clients",
    "coverage": "coverage",
    "cost": "cost",
    "estate": "estate",
    "users": "users",
    "user": "users",
}

TOOL_DEFINITION: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_virtual_desktop",
        "description": (
            "Retrieve governed Azure Virtual Desktop (AVD) monitoring from Log Analytics diagnostics and Flux cost: "
            "view=overview (connections, success rate, users, sessions, host health, top errors per host pool), "
            "reliability (failures by pool, client, gateway region, transport), errors (error codes with plain-English "
            "meaning, owner and first check, grouped into network / sign-in / FSLogix profile / session host / service), "
            "performance (time to connect, sign-in, Group Policy, profile load, round-trip time, bandwidth, UDP share), "
            "session_hosts (health, agent and OS versions, failed health checks, CPU/memory/input delay), utilization "
            "(concurrency, peak hours, idle pool-hours, scaling plan evaluations), clients (client types and versions), "
            "coverage (pools without diagnostics, unreadable workspaces, collection freshness), cost (AVD cost per host "
            "pool, per user and per session-hour, excess host-hours and their cost, user showback), estate (the whole "
            "estate's cost per pool and shared, monthly and annual, profile storage provisioned against used, the "
            "reductions already measured and an optimised run rate), users (busiest "
            "users), user (one user's connections and errors; pass user=UPN). Filter with days (1-395, default 7) and "
            "hostPools (names or ARM ids). Returns status not_collected when AVD data has not been collected yet."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "view": {"type": "string", "enum": VIEW_NAMES},
                "days": {"type": "integer", "minimum": 1, "maximum": report.MAX_DAYS},
                "hostPools": {"type": "array", "items": {"type": "string", "maxLength": 400}, "maxItems": 20},
                "user": {"type": "string", "maxLength": 320},
                "search": {"type": "string", "maxLength": 200},
            },
            "required": ["view"],
            "additionalProperties": False,
        },
    },
}


PAGE_DAY_OPTIONS = {1, 2, 7, 14, 30, 90, 180, 365}


def page_link(view: str, days: int, host_pools: list[str], user: str = "") -> str:
    """The Virtual Desktop page showing the same view (days the page offers only)."""
    params = {"tab": PAGE_TABS.get(view, "overview")}
    if days in PAGE_DAY_OPTIONS:
        params["days"] = str(days)
    if host_pools:
        params["hostPools"] = ",".join(host_pools)
    if view == "user" and user:
        params["user"] = user
    return "#/avd?" + urlencode(params, safe=",/")


def _resolve_pools(database: Any, requested: list[str]) -> tuple[list[str], list[str], list[str]]:
    """(ids, unknown names, known names) for host pools given by name or id."""
    pools = store.load_inventory(database, [avd.KIND_HOST_POOL]).get(avd.KIND_HOST_POOL, [])
    by_id = {str(item.get("resourceId") or ""): item for item in pools}
    by_name: dict[str, list[str]] = {}
    for item in pools:
        for label in {str(item.get("name") or ""), str(item.get("friendlyName") or "")}:
            if label:
                by_name.setdefault(label.lower(), []).append(str(item["resourceId"]))
    ids: list[str] = []
    unknown: list[str] = []
    for value in requested:
        text = str(value or "").strip()
        if not text:
            continue
        key = avd.lower_id(text)
        if key in by_id:
            ids.append(key)
        elif text.lower() in by_name:
            ids.extend(by_name[text.lower()])
        else:
            unknown.append(text)
    names = sorted({str(item.get("name") or "") for item in pools if item.get("name")}, key=str.lower)
    return sorted(set(ids)), unknown, names


def _bound(value: Any, path: str, truncated: list[dict[str, Any]], depth: int = 0) -> Any:
    if isinstance(value, Mapping):
        return {key: _bound(item, f"{path}.{key}" if path else str(key), truncated, depth + 1) for key, item in value.items()}
    if isinstance(value, list):
        leaf = path.rsplit(".", 1)[-1]
        limit = SERIES_LIMIT if leaf in SERIES_KEYS else LIST_LIMIT
        if len(value) > limit:
            truncated.append({"field": path, "returned": limit, "total": len(value)})
            value = value[-limit:] if leaf in SERIES_KEYS else value[:limit]
        return [_bound(item, path, truncated, depth + 1) for item in value]
    return value


def get_virtual_desktop(database: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """The tool handler: one view of the Virtual Desktop page, bounded."""
    view = str(arguments.get("view") or "overview")
    if view not in VIEW_NAMES:
        raise ValueError(f"Unknown view {view!r}; use one of {', '.join(VIEW_NAMES)}.")
    requested = arguments.get("hostPools") or []
    if isinstance(requested, str):
        requested = [part for part in requested.split(",") if part.strip()]
    ids, unknown, names = _resolve_pools(database, list(requested))
    if unknown:
        return {
            "status": "unknown_host_pool",
            "message": f"No host pool named {', '.join(unknown)}.",
            "hostPools": names[:100],
        }
    filters = report.AvdFilters.parse(days=arguments.get("days") or report.DEFAULT_DAYS, host_pools=ids)
    if view == "user":
        user = str(arguments.get("user") or "").strip()
        if not user:
            raise ValueError("view=user needs user (the user's UPN).")
        payload = report.build_user_detail(database, filters, user)
    elif view == "users":
        payload = report.build_users(database, filters, search=str(arguments.get("search") or ""))
    else:
        payload = VIEWS[view](database, filters)
    truncated: list[dict[str, Any]] = []
    bounded = _bound(payload, "", truncated)
    bounded["view"] = view
    bounded["page"] = page_link(view, filters.days, ids, str(arguments.get("user") or ""))
    if truncated:
        bounded["truncated"] = truncated
    return bounded

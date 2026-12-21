"""Azure Virtual Desktop cost and efficiency (docs/AVD-MONITORING.md, "Cost & efficiency").

What the AVD estate costs and how much of it carried no work, per host pool:

* **Cost** is the governed ``daily_cost_history`` for each session host VM plus
  the managed disks (``resources_current.managed_by``) and NICs
  (``raw_json.attachedVmId``) attached to it, over the last ``days`` complete
  billed days. Amortized cost (reservations spread over their term) is the
  headline; billed (actual) cost is reported beside it.
* **Coverage** follows ``cost_fields.LastMonthCosts``: a subscription and cost
  type count only when history holds a row for every day of the window. A pool
  whose hosts sit in an uncovered subscription has no cost (``None``), never 0.
* **Usage** (connections, users, session hours) is taken over the same days.
* **Excess host-hours** per pool-hour are the hosts that were on (agent
  heartbeat with at least one available sample) beyond the hosts the sessions
  needed: ``ceil((active + disconnected sessions) / max sessions per host)``
  for pooled pools, hosts with any session for personal ones. Summing each
  host's hourly maximum over-counts simultaneous sessions, so the need is
  over-stated and the excess under-stated: never the other way round.
* **Excess compute cost** = excess host-hours x the pool's compute cost per
  host-hour on. Only compute is counted: disks bill whether a host runs or not.
  **Excess billed compute** prices the same hours at the billed (ActualCost)
  rate, which is what deallocating would take off the bill: usage covered by
  a reservation or savings plan bills at zero there.
  Where a reservation covers the hosts, deallocating them saves nothing unless
  the reservation is used elsewhere; that is stated as a limitation, not netted.
  A pool with no heartbeat row in the window is unmeasured: its excess is
  ``None``, and the totals leave it out and name it. Cost per host-hour
  divides the compute cost of the days the heartbeats cover by the host-hours
  on, and annualizing uses those days, so a pool whose diagnostics started
  mid-window is not over-stated.
* **User showback** splits each pool's cost by the user's share of its session
  hours.

Currencies are never mixed: more than one currency makes every total ``None``.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable, Mapping

import duckdb

from . import avd
from . import avd_store as store
from .avd_report import AvdFilters, _pool_label, _pool_scope, _rate, _round
from .cost_fields import ACTUAL, AMORTIZED

METHOD_VERSION = "avd_cost_v2"
USER_LIMIT = 100
DISK_TYPE = "microsoft.compute/disks"
NIC_TYPE = "microsoft.network/networkinterfaces"
VM_TYPE = "microsoft.compute/virtualmachines"


def _query(database: Any, sql: str, params: Iterable[Any] = ()) -> list[tuple[Any, ...]]:
    with database.connect(read_only=True) as db:
        return db.execute(sql, list(params)).fetchall()


def _as_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


# How far behind the newest day a subscription may be and still set the shared
# window's end. Sources differ in freshness -- a FOCUS-export subscription
# trails the Query API by about a day -- and the window must cover every
# subscription for all of them to be priced (_covered). Ending on the newest
# day the fastest subscription has left a slower one uncovered in every
# window, so its pools showed no cost at all (2026-09-19: CorpAVD-Pool1, one
# day behind). Beyond this tolerance the laggard is the anomaly: keep the
# recent window and report it uncovered instead of trimming the page.
LAG_TOLERANCE_DAYS = 7


def latest_billed_day(database: Any, subscriptions: Iterable[str]) -> date | None:
    """The newest day every one of these subscriptions has amortized history
    for (within ``LAG_TOLERANCE_DAYS`` of the newest any of them has), capped
    at the latest finalized billed day ``costs_current`` reports (so a day
    still being billed is never treated as complete)."""
    subs = sorted({item for item in subscriptions if item})
    if not subs:
        return None
    try:
        rows = _query(
            database,
            """
            SELECT lower(subscription_id), max(usage_date) FROM daily_cost_history
            WHERE cost_type = ? AND list_contains(?, lower(subscription_id))
            GROUP BY 1
            """,
            [AMORTIZED, subs],
        )
    except duckdb.Error:
        return None
    per_subscription = [day for day in (_as_date(row[1]) for row in rows) if day is not None]
    if not per_subscription:
        return None
    newest = max(per_subscription)
    # Subscriptions inside the tolerance all have to be covered; one further
    # behind than that does not drag the whole page back with it.
    in_tolerance = [day for day in per_subscription if (newest - day).days <= LAG_TOLERANCE_DAYS]
    history_day = min(in_tolerance) if in_tolerance else newest
    try:
        finalized = _as_date(_query(database, "SELECT max(period_end) FROM costs_current WHERE cost_type = ?", [ACTUAL])[0][0])
    except duckdb.Error:
        finalized = None
    end_day = min(history_day, finalized) if finalized else history_day
    return _complete_day(database, subs, end_day)


# A newest day whose total is far below comparable recent days is a day still
# landing, not a complete billed day: 20 Sep 2026 came in well under the other
# Sundays because the export ran before the last feed arrived. "Comparable"
# means the same weekday/weekend class: a complete Saturday is routinely under
# 60% of a weekday once pools scale in, so comparing it with a weekday-heavy
# week would throw away a good day.
PARTIAL_DAY_RATIO = 0.6
PARTIAL_DAY_LOOKBACK_DAYS = 28
PARTIAL_DAY_MIN_SAMPLES = 3


def _is_weekend(day: date) -> bool:
    return day.weekday() >= 5


def _complete_day(database: Any, subs: list[str], end_day: date | None) -> date | None:
    if end_day is None:
        return None
    try:
        rows = _query(
            database,
            """
            SELECT usage_date, sum(amount) FROM daily_cost_history
            WHERE cost_type = ? AND list_contains(?, lower(subscription_id)) AND usage_date > ? AND usage_date <= ?
            GROUP BY 1 ORDER BY 1
            """,
            [AMORTIZED, subs, end_day - timedelta(days=PARTIAL_DAY_LOOKBACK_DAYS + 1), end_day],
        )
    except duckdb.Error:
        return end_day
    by_day = {_as_date(row[0]): float(row[1] or 0.0) for row in rows}
    newest = by_day.get(end_day)
    earlier = {day: value for day, value in by_day.items() if day and day != end_day}
    if newest is None:
        return end_day
    same_class = sorted(value for day, value in earlier.items() if _is_weekend(day) == _is_weekend(end_day))
    if len(same_class) >= PARTIAL_DAY_MIN_SAMPLES:
        baseline = same_class[len(same_class) // 2]
    else:
        # Too little same-class history: the lowest recent day (usually a
        # weekend) is the only baseline a complete day of either class clears.
        recent = sorted(value for day, value in earlier.items() if (end_day - day).days <= 7)
        if len(recent) < 5:
            return end_day
        baseline = recent[0]
    if baseline > 0 and newest < PARTIAL_DAY_RATIO * baseline:
        return end_day - timedelta(days=1)
    return end_day


def registered_without_vm(database: Any, vm_ids: list[str]) -> set[str]:
    """Registered session-host VM ids absent from the current inventory."""
    if not vm_ids:
        return set()
    try:
        rows = _query(
            database,
            "SELECT lower(resource_id) FROM resources_current WHERE lower(resource_type) = ? AND list_contains(?, lower(resource_id))",
            [VM_TYPE, [vm.lower() for vm in vm_ids]],
        )
    except duckdb.Error:
        return set()
    present = {str(row[0]) for row in rows}
    return {vm for vm in vm_ids if vm.lower() not in present}


def _attachments(database: Any, vm_ids: list[str]) -> dict[str, tuple[str, str]]:
    """resource id -> (vm id, kind) for the VMs themselves and their disks and NICs."""
    result = {vm: (vm, "compute") for vm in vm_ids}
    if not vm_ids:
        return result
    try:
        rows = _query(
            database,
            """
            SELECT lower(resource_id), lower(resource_type), lower(managed_by),
                   lower(coalesce(json_extract_string(raw_json, '$.attachedVmId'), ''))
            FROM resources_current
            WHERE (lower(resource_type) = ? AND list_contains(?, lower(managed_by)))
               OR (lower(resource_type) = ?
                   AND list_contains(?, lower(coalesce(json_extract_string(raw_json, '$.attachedVmId'), ''))))
            """,
            [DISK_TYPE, vm_ids, NIC_TYPE, vm_ids],
        )
    except duckdb.Error:
        return result
    for resource_id, resource_type, managed_by, attached in rows:
        if resource_type == DISK_TYPE and managed_by:
            result[resource_id] = (managed_by, "storage")
        elif resource_type == NIC_TYPE and attached:
            result[resource_id] = (attached, "network")
    return result


# Autoscale that creates and deletes hosts numbers them upward: prod-erpfd-30
# follows prod-erpfd-29. The stem is the name without that trailing number.
_HOST_NUMBER = re.compile(r"[-_]?\d+$")


def host_stem(name: str) -> str:
    return _HOST_NUMBER.sub("", str(name or "").split(".", 1)[0].lower())


def _group_of(resource_id: str) -> tuple[str, str]:
    """(subscription, resource group) of an ARM id, lower-cased."""
    parts = str(resource_id or "").lower().split("/")
    try:
        return parts[parts.index("subscriptions") + 1], parts[parts.index("resourcegroups") + 1]
    except (ValueError, IndexError):
        return "", ""


def _heartbeat_hosts(database: Any, start: datetime, end: datetime, pools: tuple[str, ...] | None) -> list[tuple[str, str, str]]:
    """(pool, session host name, VM id or '') for every host that sent a
    heartbeat in the window. Hosts that autoscale has since deleted are
    still here, which is the point: they were on the bill."""
    clauses = ["hour >= ?", "hour < ?"]
    params: list[Any] = [start, end]
    if pools is not None:
        if not pools:
            return []
        clauses.append(f"host_pool_id IN ({', '.join('?' for _ in pools)})")
        params.extend(pools)
    try:
        rows = _query(
            database,
            f"""
            SELECT host_pool_id, session_host_name, coalesce(max(vm_resource_id), '')
            FROM avd_host_health_hourly WHERE {' AND '.join(clauses)} GROUP BY 1, 2
            """,
            params,
        )
    except duckdb.CatalogException:
        return []
    return [(str(row[0] or "").lower(), str(row[1] or ""), str(row[2] or "").lower()) for row in rows if row[0] and row[1]]


def _rows_under_groups(database: Any, start: date, end: date, groups: Iterable[tuple[str, str]], types: tuple[str, ...]) -> list[str]:
    """Resource ids of the given types that billed in the window under these
    resource groups. Cost history is the only record of a resource autoscale
    has already deleted, so this reads it rather than resources_current."""
    prefixes = sorted({f"/subscriptions/{sub}/resourcegroups/{group}/providers/" for sub, group in groups if sub and group})
    if not prefixes or not types:
        return []
    patterns = [f"{prefix}{kind}/%" for prefix in prefixes for kind in types]
    clause = " OR ".join("lower(resource_id) LIKE ?" for _ in patterns)
    try:
        rows = _query(
            database,
            f"""
            SELECT DISTINCT lower(resource_id) FROM daily_cost_history
            WHERE usage_date BETWEEN ? AND ? AND cost_type = ? AND ({clause})
            """,
            [start, end, AMORTIZED, *patterns],
        )
    except duckdb.Error:
        return []
    return [str(row[0]) for row in rows]


def _owner_by_name(resource_id: str, vm_names: dict[tuple[str, str], dict[str, str]]) -> str:
    """The VM whose name the disk or NIC carries, in the same resource group:
    ``prod-erpfd-45_osdisk_1_…`` and ``prod-erpfd-45-nic`` belong to
    ``prod-erpfd-45``. The longest matching VM name wins, so ``…-4`` never
    claims ``…-45``'s disk; a bare digit suffix of at most three characters
    (the portal's NIC naming) is accepted, anything else needs a separator."""
    group = _group_of(resource_id)
    name = resource_id.rsplit("/", 1)[-1].lower()
    best = ""
    for vm_name, vm_id in vm_names.get(group, {}).items():
        if not name.startswith(vm_name) or len(vm_name) <= len(best):
            continue
        rest = name[len(vm_name):]
        if rest == "" or rest[0] in "-_." or (rest.isdigit() and len(rest) <= 3):
            best = vm_name
    return vm_names[group][best] if best else ""


def _covered(database: Any, start: date, end: date, subscriptions: list[str]) -> set[tuple[str, str]]:
    days = (end - start).days + 1
    try:
        rows = _query(
            database,
            """
            SELECT lower(subscription_id), cost_type FROM daily_cost_history
            WHERE usage_date BETWEEN ? AND ? AND list_contains(?, lower(subscription_id))
              AND cost_type IN (?, ?)
            GROUP BY 1, 2 HAVING count(DISTINCT usage_date) = ?
            """,
            [start, end, subscriptions, ACTUAL, AMORTIZED, days],
        )
    except duckdb.Error:
        return set()
    return {(row[0], row[1]) for row in rows}


def _names(items: list[str], limit: int = 5) -> str:
    shown = ", ".join(items[:limit])
    return shown + (f" and {len(items) - limit} more" if len(items) > limit else "")


def _excess_cost(excess: int | None, rate: float | None, compute: float | None) -> float | None:
    """Excess host-hours priced at the pool's compute cost per host-hour on."""
    if excess is None or compute is None:
        return None
    if not excess:
        return 0.0
    return _round(excess * rate, 2) if rate is not None else None


def _hourly_capacity(database: Any, start: datetime, end: datetime, pools: tuple[str, ...] | None) -> list[tuple[Any, ...]]:
    clauses = ["hour >= ?", "hour < ?"]
    params: list[Any] = [start, end]
    if pools is not None:
        if not pools:
            return []
        clauses.append(f"host_pool_id IN ({', '.join('?' for _ in pools)})")
        params.extend(pools)
    try:
        return _query(
            database,
            f"""
            SELECT host_pool_id, hour,
                   count(DISTINCT session_host_name) FILTER (WHERE available_samples > 0),
                   sum(max_active_sessions) + sum(max_inactive_sessions),
                   count(DISTINCT session_host_name) FILTER (
                       WHERE available_samples > 0 AND max_active_sessions + max_inactive_sessions > 0),
                   count(DISTINCT session_host_name) FILTER (
                       WHERE available_samples > 0 AND max_active_sessions + max_inactive_sessions = 0)
            FROM avd_host_health_hourly WHERE {' AND '.join(clauses)}
            GROUP BY 1, 2
            """,
            params,
        )
    except duckdb.CatalogException:
        return []


def _connection_coverage(database: Any, start: datetime, end: datetime, pools: tuple[str, ...] | None) -> dict[str, bool]:
    """Per host pool: whether connection history covers the whole window.

    A pool's connections come from the workspaces its heartbeats come from.
    Each of those needs succeeded connection runs spanning [start, end); a
    workspace whose connection stream failed, lags, or started inside the
    window has not shown the pool had no users. A pool absent from the
    result has no heartbeat workspace to judge by and is not covered."""
    if pools is not None and not pools:
        return {}
    try:
        runs = _query(
            database,
            """
            SELECT scope_id, min(window_start), max(window_end) FROM avd_source_runs
            WHERE source = ? AND status = 'succeeded' AND window_start IS NOT NULL AND window_end IS NOT NULL
            GROUP BY 1
            """,
            [avd.STREAM_CONNECTIONS],
        )
        clauses = ["hour >= ?", "hour < ?"]
        params: list[Any] = [start, end]
        if pools is not None:
            clauses.append(f"host_pool_id IN ({', '.join('?' for _ in pools)})")
            params.extend(pools)
        feeds = _query(
            database,
            f"SELECT DISTINCT host_pool_id, workspace_id FROM avd_host_health_hourly WHERE {' AND '.join(clauses)}",
            params,
        )
    except duckdb.Error:
        return {}
    covered_workspaces = {
        str(workspace)
        for workspace, first, last in runs
        if first is not None and last is not None and avd.utc(first) <= start and avd.utc(last) >= end
    }
    workspaces_by_pool: dict[str, set[str]] = defaultdict(set)
    for pool, workspace in feeds:
        workspaces_by_pool[pool].add(str(workspace))
    return {pool: bool(workspaces) and workspaces <= covered_workspaces for pool, workspaces in workspaces_by_pool.items()}


def build_cost(database: Any, filters: AvdFilters) -> dict[str, Any]:
    """Cost, unit cost, excess capacity and user showback per host pool."""
    return build_cost_detail(database, filters)[0]


def build_cost_detail(database: Any, filters: AvdFilters) -> tuple[dict[str, Any], dict[str, Any]]:
    """``build_cost`` plus what it attributed: the resource ids each pool was
    charged for and the resource groups its hosts live in, for the estate
    view to take everything else in those groups as shared cost."""
    inventory = store.load_inventory(database, [avd.KIND_HOST_POOL, avd.KIND_SESSION_HOST, avd.KIND_SCALING_PLAN])
    if not inventory.get(avd.KIND_SESSION_HOST):
        return {"status": "not_collected", "filters": filters.as_dict(), "message": "No Azure Virtual Desktop inventory has been collected yet."}, {}
    pools = _pool_scope(database, filters)
    pool_info = {item["resourceId"]: item for item in inventory.get(avd.KIND_HOST_POOL, [])}
    hosts = [item for item in inventory[avd.KIND_SESSION_HOST] if pools is None or item.get("hostPoolId") in pools]
    registered = {item["vmResourceId"]: item["hostPoolId"] for item in hosts if item.get("vmResourceId")}
    # The register and the inventory are captured at different moments: a
    # host whose VM is gone from resources_current is still "registered" in
    # the register but is not a host anyone can use. Count it apart.
    missing_vm = registered_without_vm(database, list(registered))
    vm_pool = dict(registered)
    subscriptions = sorted({vm.split("/")[2] for vm in vm_pool if vm.count("/") > 2})
    scaled = {
        reference.get("hostPoolId"): plan.get("name", "")
        for plan in inventory.get(avd.KIND_SCALING_PLAN, [])
        for reference in plan.get("hostPools", [])
        if reference.get("enabled")
    }

    limitations: list[str] = []
    end_day = latest_billed_day(database, subscriptions)
    if end_day is None:
        return {
            "status": "not_collected",
            "filters": filters.as_dict(),
            "message": "No daily cost history covers the session hosts' subscriptions yet.",
        }, {}
    start_day = end_day - timedelta(days=filters.days - 1)
    window_start = datetime.combine(start_day, time.min, tzinfo=timezone.utc)
    window_end = datetime.combine(end_day + timedelta(days=1), time.min, tzinfo=timezone.utc)
    covered = _covered(database, start_day, end_day, subscriptions)

    # Where each pool's hosts live, and the stem their names share. Autoscale
    # that creates and deletes hosts leaves the register showing only what
    # exists at collection time (a weekend snapshot shows the always-on
    # base, not the thirty hosts that ran all week); the heartbeats and the
    # bill remember the rest.
    pool_groups: dict[str, Counter] = defaultdict(Counter)
    pool_stems: dict[str, Counter] = defaultdict(Counter)
    for vm, pool in registered.items():
        pool_groups[pool][_group_of(vm)] += 1
        pool_stems[pool][host_stem(vm.rsplit("/", 1)[-1])] += 1
    for pool, host_name, vm in _heartbeat_hosts(database, window_start, window_end, pools):
        if pool not in pool_groups and pool not in pool_info:
            continue
        if not vm:
            group = pool_groups[pool].most_common(1)
            if not group:
                continue
            sub, rg = group[0][0]
            vm = f"/subscriptions/{sub}/resourcegroups/{rg}/providers/microsoft.compute/virtualmachines/{avd.short_host_name(host_name).lower()}"
        if pools is not None and pool not in pools:
            continue
        vm_pool.setdefault(vm, pool)
        pool_groups[pool][_group_of(vm)] += 1
        pool_stems[pool][host_stem(host_name)] += 1
    # VMs in a pool's resource groups named like its hosts but never seen by
    # the register or a heartbeat: hosts still being built, or built and torn
    # down between heartbeats. A stem that two pools share attributes nothing.
    stem_pool: dict[tuple[str, str, str], str] = {}
    for pool, stems in pool_stems.items():
        for group in pool_groups[pool]:
            for stem in stems:
                key = (*group, stem)
                stem_pool[key] = "" if key in stem_pool and stem_pool[key] != pool else pool
    all_groups = {group for counter in pool_groups.values() for group in counter}
    for vm in _rows_under_groups(database, start_day, end_day, all_groups, (VM_TYPE,)):
        if vm in vm_pool:
            continue
        key = (*_group_of(vm), host_stem(vm.rsplit("/", 1)[-1]))
        if stem_pool.get(key):
            vm_pool[vm] = stem_pool[key]
    vm_ids = sorted(vm_pool)

    resources = _attachments(database, vm_ids)
    # Disks and NICs of hosts that no longer exist are gone from
    # resources_current too; the bill still names them after their VM.
    vm_names: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
    for vm in vm_ids:
        vm_names[_group_of(vm)][vm.rsplit("/", 1)[-1]] = vm
    for resource_id in _rows_under_groups(database, start_day, end_day, all_groups, (DISK_TYPE, NIC_TYPE)):
        if resource_id in resources:
            continue
        owner = _owner_by_name(resource_id, vm_names)
        if owner:
            resources[resource_id] = (owner, "network" if f"/{NIC_TYPE}/" in resource_id else "storage")
    ids = sorted(resources)
    month_factor = 365.0 / 12.0 / filters.days
    year_factor = 365.0 / filters.days
    try:
        cost_rows = _query(
            database,
            """
            SELECT lower(resource_id), lower(subscription_id), cost_type, usage_date, currency, sum(amount)
            FROM daily_cost_history
            WHERE usage_date BETWEEN ? AND ? AND cost_type IN (?, ?) AND list_contains(?, lower(resource_id))
            GROUP BY 1, 2, 3, 4, 5
            """,
            [start_day, end_day, ACTUAL, AMORTIZED, ids],
        )
    except duckdb.Error:
        cost_rows = []
    currencies = sorted({row[4] for row in cost_rows if row[4]})
    mixed = len(currencies) > 1
    if mixed:
        limitations.append(f"Costs are in more than one currency ({', '.join(currencies)}); totals are not shown.")

    # Per pool: amounts by cost type and kind; per pool per day amortized.
    amounts: dict[str, dict[tuple[str, str], float]] = defaultdict(lambda: defaultdict(float))
    daily: dict[tuple[str, date], float] = defaultdict(float)
    vm_compute: dict[str, float] = defaultdict(float)
    # Amortized cost of hosts the register does not currently list, per pool.
    unregistered_cost: dict[str, float] = defaultdict(float)
    costed_vms: dict[str, set[str]] = defaultdict(set)
    # Compute by pool, cost type and day: priced per host-hour over the days
    # the pool's heartbeats cover, not the whole window.
    compute_by_day: dict[tuple[str, str], dict[date | None, float]] = defaultdict(lambda: defaultdict(float))
    for resource_id, _sub, cost_type, usage_date, _currency, amount in cost_rows:
        vm, kind = resources.get(resource_id, ("", ""))
        pool = vm_pool.get(vm)
        if not pool:
            continue
        amounts[pool][(cost_type, kind)] += float(amount or 0.0)
        if kind == "compute":
            compute_by_day[(pool, cost_type)][_as_date(usage_date)] += float(amount or 0.0)
        if cost_type == AMORTIZED:
            daily[(pool, _as_date(usage_date))] += float(amount or 0.0)
            costed_vms[pool].add(vm)
            if vm not in registered:
                unregistered_cost[pool] += float(amount or 0.0)
            if kind == "compute":
                vm_compute[vm] += float(amount or 0.0)

    pool_subscriptions: dict[str, set[str]] = defaultdict(set)
    for vm, pool in vm_pool.items():
        if vm.count("/") > 2:
            pool_subscriptions[pool].add(vm.split("/")[2])
    uncovered = sorted({sub for sub in subscriptions if (sub, AMORTIZED) not in covered})
    if uncovered:
        limitations.append(
            f"{len(uncovered)} subscription(s) have gaps in daily cost history for {start_day} to {end_day}; "
            "host pools in them have no cost figure: " + ", ".join(uncovered)
        )

    def pool_cost(pool: str, cost_type: str, kinds: tuple[str, ...] = ("compute", "storage", "network")) -> float | None:
        if mixed or any((sub, cost_type) not in covered for sub in pool_subscriptions.get(pool, set())):
            return None
        if not pool_subscriptions.get(pool):
            # No session host at all, registered or billed: the pool bills
            # nothing for hosts. Unknown blanked every estate total when
            # prod-infsys was emptied (2026-09-25).
            return 0.0
        return round(sum(amounts[pool].get((cost_type, kind), 0.0) for kind in kinds), 2)

    # Usage over the same days.
    usage_where = ["started_at >= ?", "started_at < ?"]
    usage_params: list[Any] = [window_start, window_end]
    if pools is not None:
        usage_where.append(f"host_pool_id IN ({', '.join('?' for _ in pools)})" if pools else "FALSE")
        usage_params.extend(pools or [])
    try:
        usage_rows = _query(
            database,
            f"""
            SELECT host_pool_id, count(*), count(DISTINCT user_name) FILTER (WHERE user_name <> ''),
                   coalesce(sum(session_seconds), 0) / 3600.0
            FROM avd_connections WHERE {' AND '.join(usage_where)} GROUP BY 1
            """,
            usage_params,
        )
        user_rows = _query(
            database,
            f"""
            SELECT host_pool_id, user_name, coalesce(sum(session_seconds), 0) / 3600.0, count(*)
            FROM avd_connections WHERE {' AND '.join(usage_where)} AND user_name <> ''
            GROUP BY 1, 2
            """,
            usage_params,
        )
        daily_hours = _query(
            database,
            f"""
            SELECT CAST(timezone('UTC', started_at) AS DATE), coalesce(sum(session_seconds), 0) / 3600.0,
                   count(DISTINCT user_name) FILTER (WHERE user_name <> '')
            FROM avd_connections WHERE {' AND '.join(usage_where)} GROUP BY 1 ORDER BY 1
            """,
            usage_params,
        )
        # Per pool, day and user, so unit costs can count users and hours on
        # exactly the days their cost numerator covers.
        pool_day_user_rows = _query(
            database,
            f"""
            SELECT host_pool_id, CAST(timezone('UTC', started_at) AS DATE), user_name,
                   coalesce(sum(session_seconds), 0) / 3600.0
            FROM avd_connections WHERE {' AND '.join(usage_where)} GROUP BY 1, 2, 3
            """,
            usage_params,
        )
    except duckdb.CatalogException:
        usage_rows, user_rows, daily_hours, pool_day_user_rows = [], [], [], []
    usage = {row[0]: row for row in usage_rows}
    # Unit costs divide cost by usage over the same days: when connection
    # history starts inside the window, only the cost from that day on counts.
    try:
        usage_start = _as_date(_query(database, "SELECT min(CAST(timezone('UTC', started_at) AS DATE)) FROM avd_connections")[0][0])
    except duckdb.Error:
        usage_start = None
    usage_from = usage_start if usage_start and usage_start > start_day else None

    capacity = _hourly_capacity(database, window_start, window_end, pools)
    connections_covered = _connection_coverage(database, window_start, window_end, pools)
    host_hours: dict[str, int] = defaultdict(int)
    excess_hours: dict[str, int] = defaultdict(int)
    idle_host_hours: dict[str, int] = defaultdict(int)
    peak: dict[str, tuple[int, int, int]] = {}
    # A pool with no heartbeat row at all is unmeasured, not idle-free.
    measured = {row[0] for row in capacity}
    measured_days: dict[str, set[date | None]] = defaultdict(set)
    for row in capacity:
        # DuckDB hands TIMESTAMPTZ back in the session's zone; billing days are UTC.
        hour = row[1]
        measured_days[row[0]].add(hour.astimezone(timezone.utc).date() if isinstance(hour, datetime) and hour.tzinfo else _as_date(hour))

    def in_basis(pool: str, day: date | None) -> bool:
        """Whether a day counts toward the pool's unit costs: a day its
        heartbeats cover (when it has any) and, if connection history starts
        inside the window, on or after that day. Cost and usage both use it."""
        covered_days = measured_days.get(pool)
        if not covered_days and usage_from is None:
            return True
        return bool(day) and (not covered_days or day in covered_days) and (usage_from is None or day >= usage_from)

    def unit_basis(pool: str, amortized: float | None) -> float | None:
        """Amortized cost over the pool's basis days. Cost outside them has no
        session hours to be spread over, so spreading it produced per-user
        figures many times the real rate."""
        if amortized is None:
            return None
        if not measured_days.get(pool) and usage_from is None:
            return amortized
        return round(sum(amount for (item, day), amount in daily.items() if item == pool and in_basis(pool, day)), 2)

    # Users and session hours on the same basis days as the cost numerator:
    # counting them over the whole window while the cost covers only the
    # heartbeat days understated cost per user and per session hour.
    unit_users: dict[str, set[str]] = defaultdict(set)
    unit_hours: dict[str, float] = defaultdict(float)
    unit_user_hours: dict[tuple[str, str], float] = defaultdict(float)
    for pool_id, usage_day, user_name, user_hours in pool_day_user_rows:
        if not in_basis(pool_id, _as_date(usage_day)):
            continue
        unit_hours[pool_id] += float(user_hours or 0)
        if user_name:
            unit_users[pool_id].add(user_name)
            unit_user_hours[(pool_id, user_name)] += float(user_hours or 0)

    def measured_compute(pool: str, cost_type: str, total: float | None) -> float | None:
        """Compute cost on the days the pool's heartbeats cover."""
        if total is None or not measured_days.get(pool):
            return None
        days = measured_days[pool]
        return sum(amount for day, amount in compute_by_day[(pool, cost_type)].items() if day in days)
    for pool, _hour, hosts_on, sessions, _busy, idle in capacity:
        info = pool_info.get(pool, {})
        hosts_on, sessions, idle = int(hosts_on or 0), int(sessions or 0), int(idle or 0)
        limit = info.get("maxSessionLimit") or 0
        if (info.get("hostPoolType") or "").lower() == "personal" or not limit or limit >= 999999:
            needed = hosts_on - idle
        else:
            needed = math.ceil(sessions / limit) if sessions else 0
        host_hours[pool] += hosts_on
        excess_hours[pool] += max(0, hosts_on - needed)
        idle_host_hours[pool] += idle
        if sessions >= peak.get(pool, (-1, 0, 0))[0]:
            peak[pool] = (sessions, hosts_on, needed)

    pool_rows = []
    all_pools = sorted(
        {pool for pool in vm_pool.values()} | set(usage),
        key=lambda value: _pool_label(pool_info, value).lower(),
    )
    for pool in all_pools:
        amortized = pool_cost(pool, AMORTIZED)
        actual = pool_cost(pool, ACTUAL)
        compute = pool_cost(pool, AMORTIZED, ("compute",))
        billed_compute = pool_cost(pool, ACTUAL, ("compute",))
        storage = pool_cost(pool, AMORTIZED, ("storage",))
        network = pool_cost(pool, AMORTIZED, ("network",))
        use = usage.get(pool)
        users = int(use[2]) if use else 0
        hours = float(use[3]) if use else 0.0
        is_measured = pool in measured
        basis = unit_basis(pool, amortized)
        basis_users = len(unit_users.get(pool, ()))
        basis_hours = unit_hours.get(pool, 0.0)
        on_hours = host_hours.get(pool, 0)
        capacity_days = len(measured_days.get(pool, ()))
        rate_basis = measured_compute(pool, AMORTIZED, compute)
        billed_basis = measured_compute(pool, ACTUAL, billed_compute)
        rate = rate_basis / on_hours if rate_basis is not None and on_hours else None
        billed_rate = billed_basis / on_hours if billed_basis is not None and on_hours else None
        excess = excess_hours.get(pool, 0) if is_measured else None
        excess_cost = _excess_cost(excess, rate, compute)
        excess_billed = _excess_cost(excess, billed_rate, billed_compute)
        sessions_at_peak, hosts_at_peak, needed_at_peak = peak.get(pool, (0, 0, 0))
        seen = {vm for vm, pool_id in vm_pool.items() if pool_id == pool}
        registered_here = {vm for vm, pool_id in registered.items() if pool_id == pool}
        pool_rows.append(
            {
                "id": pool,
                "name": _pool_label(pool_info, pool),
                "hostPoolType": pool_info.get(pool, {}).get("hostPoolType", ""),
                "sessionHosts": len(registered_here - missing_vm),
                "hostsMissingVm": len(registered_here & missing_vm),
                "hostsSeen": len(seen),
                "hostsUnregistered": len(seen - registered_here),
                "unregisteredCost": round(unregistered_cost.get(pool, 0.0), 2) if amortized is not None else None,
                "resourceGroups": sorted(f"{sub}/{group}" for sub, group in pool_groups.get(pool, {})),
                "scalingPlan": scaled.get(pool, ""),
                "amortizedCost": amortized,
                "monthlyCost": _round(amortized * month_factor, 2) if amortized is not None else None,
                "annualCost": _round(amortized * year_factor, 0) if amortized is not None else None,
                "actualCost": actual,
                "computeCost": compute,
                "storageCost": storage,
                "networkCost": network,
                "connections": int(use[1]) if use else 0,
                "users": users,
                "sessionHours": _round(hours, 1),
                "costPerUser": _round(basis / basis_users, 2) if basis is not None and basis_users else None,
                "costPerSessionHour": _round(basis / basis_hours, 2) if basis is not None and basis_hours else None,
                "unitCostBasis": basis,
                "unitUsers": basis_users,
                "unitSessionHours": _round(basis_hours, 1),
                "capacityMeasured": is_measured,
                # Connection history spans the whole window for every
                # workspace the pool reports to, so zero users is a finding.
                "connectionsMeasured": connections_covered.get(pool, False),
                "hostHoursOn": on_hours if is_measured else None,
                "computeCostPerHostHour": _round(rate, 3),
                "idleHostHours": idle_host_hours.get(pool, 0) if is_measured else None,
                "excessHostHours": excess,
                "excessShare": _rate(excess, on_hours) if excess is not None else None,
                "capacityDays": capacity_days,
                "excessComputeCost": excess_cost,
                "excessComputeCostAnnualized": _round(excess_cost * 365 / capacity_days, 0) if excess_cost is not None and capacity_days else None,
                "billedComputeCost": billed_compute,
                "excessBilledComputeCost": excess_billed,
                "excessBilledComputeCostAnnualized": _round(excess_billed * 365 / capacity_days, 0) if excess_billed is not None and capacity_days else None,
                "peakSessions": sessions_at_peak,
                "hostsOnAtPeak": hosts_at_peak,
                "hostsNeededAtPeak": needed_at_peak,
            }
        )

    def total(key: str, rows: list[dict[str, Any]] | None = None) -> float | None:
        values = [row[key] for row in (pool_rows if rows is None else rows)]
        if not values or any(value is None for value in values):
            return None
        return round(sum(values), 2)

    total_users = len({row[1] for row in user_rows})
    total_hours = sum(float(row[2] or 0) for row in user_rows)
    unit_total_users = len({user for users_seen in unit_users.values() for user in users_seen})
    unit_total_hours = sum(unit_hours.values())
    amortized_total = total("amortizedCost")
    unit_total = total("unitCostBasis")
    # Unmeasured pools are left out of the excess totals (and named below);
    # a measured pool without cost coverage still blanks the total.
    measured_rows = [row for row in pool_rows if row["capacityMeasured"]]
    excess_cost_total = total("excessComputeCost", measured_rows)
    excess_billed_total = total("excessBilledComputeCost", measured_rows)

    # Showback: each pool's amortized cost split by session-hour share.
    showback: dict[str, dict[str, Any]] = {}
    for pool, user, user_hours, connections in user_rows:
        cost = next((row["unitCostBasis"] for row in pool_rows if row["id"] == pool), None)
        # The basis cost is shared by session hours on the same basis days.
        share = unit_user_hours.get((pool, user), 0.0) / unit_hours[pool] if unit_hours.get(pool) else 0.0
        entry = showback.setdefault(user, {"user": user, "cost": 0.0, "sessionHours": 0.0, "connections": 0, "hostPools": set(), "unknown": False})
        if cost is None:
            entry["unknown"] = True
        else:
            entry["cost"] += cost * share
        entry["sessionHours"] += float(user_hours or 0)
        entry["connections"] += int(connections or 0)
        entry["hostPools"].add(_pool_label(pool_info, pool))
    users_out = sorted(
        (
            {
                "user": item["user"],
                "allocatedCost": None if item["unknown"] else round(item["cost"], 2),
                "sessionHours": round(item["sessionHours"], 1),
                "connections": item["connections"],
                "hostPools": sorted(item["hostPools"]),
            }
            for item in showback.values()
        ),
        key=lambda item: (-(item["allocatedCost"] or 0), -item["sessionHours"]),
    )[:USER_LIMIT]

    day_costs: dict[date, float] = defaultdict(float)
    top_pools = [row["id"] for row in sorted(pool_rows, key=lambda row: -(row["amortizedCost"] or 0))[:6]]
    series: dict[date, dict[str, Any]] = {}
    for (pool, day), amount in daily.items():
        if day is None:
            continue
        entry = series.setdefault(day, {"date": day.isoformat()})
        label = _pool_label(pool_info, pool) if pool in top_pools else "Other"
        entry[label] = round(entry.get(label, 0.0) + amount, 2)
        day_costs[day] += amount
    hours_by_day = {_as_date(row[0]): (float(row[1] or 0), int(row[2] or 0)) for row in daily_hours}
    for day in (start_day + timedelta(days=offset) for offset in range(filters.days)):
        entry = series.setdefault(day, {"date": day.isoformat()})
        hours, users = hours_by_day.get(day, (0.0, 0))
        entry["sessionHours"] = round(hours, 1)
        entry["users"] = users
        entry["total"] = None if mixed else round(day_costs.get(day, 0.0), 2)

    unregistered_pools = [row for row in pool_rows if row["hostsUnregistered"]]
    if unregistered_pools:
        limitations.append(
            f"{sum(row['hostsUnregistered'] for row in unregistered_pools)} host(s) in {len(unregistered_pools)} pool(s) "
            "billed in the window without being in the current session host register (autoscale, a register rebuilt "
            "inside the window, or hosts still being built); they are counted from their heartbeats and their names: "
            + _names([f"{row['name']} ({row['hostsUnregistered']})" for row in unregistered_pools])
            + "."
        )
    missing_pools = [row for row in pool_rows if row["hostsMissingVm"]]
    if missing_pools:
        limitations.append(
            f"{sum(row['hostsMissingVm'] for row in missing_pools)} registered host(s) in {len(missing_pools)} pool(s) "
            "have no VM in the current inventory (register and inventory are captured at different moments); they are "
            "excluded from the registered count: "
            + _names([f"{row['name']} ({row['hostsMissingVm']})" for row in missing_pools])
            + "."
        )
    partial = [row for row in pool_rows if row["capacityMeasured"] and row["capacityDays"] and row["capacityDays"] < filters.days and row["users"]]
    if partial:
        limitations.append(
            f"Heartbeats for {len(partial)} pool(s) cover fewer than the {filters.days} days ({_names([row['name'] for row in partial])}); "
            "cost per user and per session-hour for them use only the covered days' cost."
        )
    if any(row["excessComputeCost"] for row in pool_rows):
        limitations.append(
            "Excess compute cost assumes a deallocated host stops billing. Hosts covered by a reservation keep "
            "costing the reservation unless it is used elsewhere, so the saving is only real if the reservation moves."
        )
    if usage_from is not None:
        limitations.append(
            f"Connection history starts on {usage_from.isoformat()}; cost per user and per session-hour use the cost "
            "from that day on."
        )
    if not capacity:
        limitations.append("No session host heartbeat in the window, so excess capacity cannot be measured.")
    else:
        unmeasured = [row["name"] for row in pool_rows if not row["capacityMeasured"] and (row["sessionHosts"] or row["hostsMissingVm"])]
        partial = [row["name"] for row in pool_rows if row["capacityMeasured"] and row["capacityDays"] < filters.days]
        if partial:
            limitations.append(
                f"Heartbeats for {len(partial)} host pool(s) cover fewer than the {filters.days} days "
                f"({_names(partial)}); their cost per host-hour, excess cost and annualized figures use only "
                "the days with heartbeats."
            )
        if unmeasured:
            limitations.append(
                f"Excess capacity is not measured for {len(unmeasured)} host pool(s) with no session host heartbeat in "
                f"the window ({_names(unmeasured)}); the excess figures leave them out."
            )

    payload = {
        "status": "ok",
        "filters": filters.as_dict(),
        "window": {"start": start_day.isoformat(), "end": end_day.isoformat(), "days": filters.days},
        "currency": currencies[0] if len(currencies) == 1 else ("Mixed" if mixed else None),
        "method": METHOD_VERSION,
        "summary": {
            "amortizedCost": amortized_total,
            "monthlyCost": _round(amortized_total * month_factor, 2) if amortized_total is not None else None,
            "annualCost": _round(amortized_total * year_factor, 0) if amortized_total is not None else None,
            "hostsSeen": len(vm_pool),
            "hostsUnregistered": sum(row["hostsUnregistered"] for row in pool_rows),
            "hostsMissingVm": sum(row["hostsMissingVm"] for row in pool_rows),
            "unregisteredCost": total("unregisteredCost"),
            "actualCost": total("actualCost"),
            "computeCost": total("computeCost"),
            "storageCost": total("storageCost"),
            "networkCost": total("networkCost"),
            "users": total_users,
            "sessionHours": _round(total_hours, 1),
            "costPerUser": _round(unit_total / unit_total_users, 2) if unit_total is not None and unit_total_users else None,
            "costPerSessionHour": _round(unit_total / unit_total_hours, 2) if unit_total is not None and unit_total_hours else None,
            "unitCostFrom": usage_from.isoformat() if usage_from else start_day.isoformat(),
            "hostHoursOn": sum(host_hours.values()),
            "excessHostHours": sum(excess_hours.values()),
            "excessShare": _rate(sum(excess_hours.values()), sum(host_hours.values())),
            "excessComputeCost": excess_cost_total,
            # Each pool annualized over the days its heartbeats cover, then summed.
            "excessComputeCostAnnualized": total("excessComputeCostAnnualized", measured_rows) if excess_cost_total is not None else None,
            "billedComputeCost": total("billedComputeCost"),
            "excessBilledComputeCost": excess_billed_total,
            "excessBilledComputeCostAnnualized": total("excessBilledComputeCostAnnualized", measured_rows) if excess_billed_total is not None else None,
            "poolsWithoutScalingPlan": sum(
                1 for row in pool_rows if (row["hostPoolType"] or "").lower() == "pooled" and not row["scalingPlan"]
            ),
            "resourcesCosted": len(ids),
        },
        "hostPools": sorted(pool_rows, key=lambda row: -(row["amortizedCost"] or 0)),
        "daily": [series[key] for key in sorted(series)],
        "seriesKeys": [_pool_label(pool_info, pool) for pool in top_pools] + (["Other"] if len(pool_rows) > len(top_pools) else []),
        "users": users_out,
        "limitations": limitations,
    }
    detail = {
        "startDay": start_day,
        "endDay": end_day,
        "attributed": set(ids),
        "vmPool": vm_pool,
        "poolGroups": {pool: set(counter) for pool, counter in pool_groups.items()},
        "poolInfo": pool_info,
        "covered": covered,
        "mixed": mixed,
        "monthFactor": month_factor,
        "yearFactor": year_factor,
    }
    return payload, detail

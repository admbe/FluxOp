"""What the whole Virtual Desktop estate costs (docs/AVD-MONITORING.md, "Estate cost").

The per-pool view (``avd_cost``) prices session hosts and what is attached to
them. On 2026-09-20 that was a third of the bill: FSLogix profile storage,
diagnostics accounts, images, vaults and the hosts autoscale had created and
deleted between register snapshots were all outside it. This module puts the
rest on the page, per pool where it can be attributed and as shared cost where
it cannot, and states the monthly and annual run rate the window implies.

Scope, in order:

* **Pools**: ``avd_cost.build_cost_detail`` -- registered hosts, hosts seen in
  heartbeats or named like the pool's hosts, and their disks and NICs.
* **The AVD resource groups**: every group a pool's hosts live in. Everything
  billed there that no pool claimed is shared cost, bucketed by type.
* **Profile storage anywhere**: storage accounts whose file shares are
  profile shares (``avd_profile``), attributed to pools by tag, resource group
  or name, split by the pools' users.
* **Log Analytics workspaces** the pools' diagnostics settings send to, when
  they sit outside the groups; they may carry other data and the page says so.

Not counted, and said: backup vaults outside the groups (they hold other
estates' items too), and a subscription without complete cost history for the
window (its resources are skipped and it is named).

Reductions are the ones already measured -- excess host-hours at the billed
rate, premium shares right-sized, pools with no users -- and the optimised run
rate carries a headroom percentage the caller chooses (default 10%).
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Iterable

import duckdb

from . import avd, avd_cost, avd_profile
from . import avd_store as store
from .avd_report import AvdFilters, _pool_label, _rate, _round
from .cost_fields import AMORTIZED

METHOD_VERSION = "avd_estate_v1"
DEFAULT_HEADROOM_PERCENT = 10.0
SHARED_LIMIT = 120
# Days of heartbeat coverage a pool needs before "no users" means idle.
IDLE_MIN_COVERAGE_DAYS = 7

BUCKETS: tuple[tuple[str, str], ...] = (
    ("hosts", "Session hosts registered to a pool: VMs, their disks and NICs"),
    ("hostsUnregistered", "Session hosts billed but not in the current register (autoscale-created, or being built)"),
    ("profileStorage", "FSLogix profile storage"),
    ("otherStorage", "Diagnostics and other storage accounts in the AVD groups"),
    ("disks", "Disks and snapshots not attached to a host"),
    ("images", "Images and galleries"),
    ("network", "Network: NAT gateways, private endpoints, public IPs, DNS"),
    ("backup", "Backup vaults in the AVD groups"),
    ("monitoring", "Log Analytics workspaces receiving AVD diagnostics"),
    ("control", "AVD control plane"),
    ("otherCompute", "Other VMs in the AVD groups: image builds, tooling"),
    ("other", "Everything else in the AVD groups"),
)
_TYPE = re.compile(r"/providers/([^/]+/[^/]+)")


def _query(database: Any, sql: str, params: Iterable[Any] = ()) -> list[tuple[Any, ...]]:
    with database.connect(read_only=True) as db:
        return db.execute(sql, list(params)).fetchall()


def resource_type(resource_id: str) -> str:
    match = _TYPE.search(str(resource_id or "").lower())
    return match.group(1) if match else ""


def _money(value: float) -> str:
    return f"${value:,.2f}"


def _names(values: list[str], limit: int = 6) -> str:
    return ", ".join(values[:limit]) + ("…" if len(values) > limit else "")


def bucket_for(resource_id: str, *, profile_accounts: set[str]) -> str:
    rid = str(resource_id or "").lower()
    kind = resource_type(rid)
    if kind == "microsoft.compute/virtualmachines":
        return "otherCompute"
    if kind in ("microsoft.compute/disks", "microsoft.compute/snapshots"):
        return "disks"
    if kind in ("microsoft.compute/galleries", "microsoft.compute/images"):
        return "images"
    if kind == "microsoft.storage/storageaccounts":
        return "profileStorage" if rid in profile_accounts else "otherStorage"
    if kind.startswith("microsoft.network/"):
        return "network"
    if kind in ("microsoft.recoveryservices/vaults", "microsoft.dataprotection/backupvaults"):
        return "backup"
    if kind == "microsoft.operationalinsights/workspaces" or kind.startswith("microsoft.insights/"):
        return "monitoring"
    if kind.startswith("microsoft.desktopvirtualization/"):
        return "control"
    return "other"


def _under_groups(resource_id: str, prefixes: Iterable[str]) -> bool:
    return any(resource_id.startswith(prefix) for prefix in prefixes)


def _cost_rows(database: Any, start: Any, end: Any, *, prefixes: list[str] = (), ids: list[str] = ()) -> list[tuple[str, str, str, float]]:
    """(resource id, subscription, currency, amortized amount) over the window,
    for resources under the prefixes or in the id list."""
    clauses = []
    params: list[Any] = [start, end, AMORTIZED]
    if prefixes:
        clauses.append("(" + " OR ".join("lower(resource_id) LIKE ?" for _ in prefixes) + ")")
        params.extend(f"{prefix}%" for prefix in prefixes)
    if ids:
        clauses.append("list_contains(?, lower(resource_id))")
        params.append(list(ids))
    if not clauses:
        return []
    try:
        rows = _query(
            database,
            f"""
            SELECT lower(resource_id), lower(subscription_id), coalesce(currency, ''), sum(amount)
            FROM daily_cost_history
            WHERE usage_date BETWEEN ? AND ? AND cost_type = ? AND ({' OR '.join(clauses)})
            GROUP BY 1, 2, 3
            """,
            params,
        )
    except duckdb.Error:
        return []
    return [(str(row[0]), str(row[1]), str(row[2]), float(row[3] or 0.0)) for row in rows]


def _tag_values(database: Any, ids: list[str]) -> dict[str, str]:
    """Effective ``avd-pool`` virtual tag per resource, where the operational store answers."""
    lookup = getattr(database, "effective_virtual_tags_for", None)
    if not ids or lookup is None:
        return {}
    try:
        tags = lookup(list(ids))
    except Exception:  # noqa: BLE001 - tags are an override, never a dependency
        return {}
    values: dict[str, str] = {}
    for resource_id, effective in (tags or {}).items():
        entry = (effective or {}).get(avd_profile.TAG_KEY)
        value = entry.get("value") if isinstance(entry, dict) else entry
        if value:
            values[str(resource_id).lower()] = str(value)
    return values


def build_estate(
    database: Any,
    filters: AvdFilters,
    headroom_percent: float = DEFAULT_HEADROOM_PERCENT,
    *,
    cost_detail: tuple[dict[str, Any], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The whole estate's cost: per pool, shared, monthly and annual, with the
    reductions already measured. ``cost_detail`` lets a caller that has already
    run ``avd_cost.build_cost_detail`` (the workbook) pass it in."""
    cost, detail = cost_detail if cost_detail is not None else avd_cost.build_cost_detail(database, filters)
    if cost.get("status") != "ok":
        return cost
    days = filters.days
    start_day, end_day = detail["startDay"], detail["endDay"]
    month_factor, year_factor = detail["monthFactor"], detail["yearFactor"]
    pool_info = detail["poolInfo"]
    pool_groups: dict[str, set[tuple[str, str]]] = detail["poolGroups"]
    covered = {sub for sub, cost_type in detail["covered"] if cost_type == AMORTIZED}
    attributed: set[str] = detail["attributed"]
    limitations: list[str] = list(cost["limitations"])
    currency = cost["currency"]
    mixed = detail["mixed"]

    pool_rows = {row["id"]: row for row in cost["hostPools"]}
    users_of = {row["id"]: row["users"] for row in cost["hostPools"]}
    groups = {group for groups_ in pool_groups.values() for group in groups_}
    prefixes = sorted(f"/subscriptions/{sub}/resourcegroups/{group}/" for sub, group in groups if sub and group)

    # Profile storage: which accounts, and whose they are.
    shares, share_run = store.load_profile_shares(database)
    inventory_run = store.latest_inventory_run(database)
    accounts = avd_profile.account_rows(shares)
    profile_accounts = [item for item in accounts if item["profile"]]
    profile_ids = {item["id"] for item in profile_accounts}
    tag_values = _tag_values(database, [item["id"] for item in profile_accounts])
    pool_dims = [
        {
            "id": pool,
            "name": _pool_label(pool_info, pool),
            "location": str(pool_info.get(pool, {}).get("location") or "").lower(),
            "resourceGroups": pool_groups.get(pool, set()),
        }
        for pool in pool_rows
    ]
    attribution: dict[str, tuple[list[str], str]] = {
        item["id"]: avd_profile.attribute_account(item, pool_dims, tag_value=tag_values.get(item["id"], ""))
        for item in profile_accounts
    }

    # Everything billed in the AVD groups, plus profile accounts and AVD
    # workspaces outside them.
    workspaces = [
        avd.lower_id(item.get("resourceId"))
        for item in store.load_inventory(database, [avd.KIND_LOG_WORKSPACE]).get(avd.KIND_LOG_WORKSPACE, [])
        if item.get("resourceId")
    ]
    outside_ids = sorted(
        {item["id"] for item in profile_accounts if not _under_groups(item["id"], prefixes)}
        | {workspace for workspace in workspaces if not _under_groups(workspace, prefixes)}
    )
    rows = _cost_rows(database, start_day, end_day, prefixes=prefixes) + _cost_rows(database, start_day, end_day, ids=outside_ids)
    seen_rows: set[str] = set()
    skipped_subscriptions: set[str] = set()
    skipped_amount = 0.0
    currencies = {currency} if currency and currency != "Mixed" else set()
    buckets: dict[str, float] = defaultdict(float)
    bucket_resources: dict[str, set[str]] = defaultdict(set)
    account_cost: dict[str, float] = defaultdict(float)
    shared: list[dict[str, Any]] = []
    outside_workspaces = 0
    for resource_id, subscription, row_currency, amount in rows:
        if resource_id in seen_rows:
            continue
        seen_rows.add(resource_id)
        if subscription not in covered:
            skipped_subscriptions.add(subscription)
            skipped_amount += float(amount or 0.0)
            continue
        if row_currency:
            currencies.add(row_currency)
        if resource_id in attributed:
            continue
        if resource_id in profile_ids:
            account_cost[resource_id] += amount
        bucket = bucket_for(resource_id, profile_accounts=profile_ids)
        if bucket == "monitoring" and not _under_groups(resource_id, prefixes):
            outside_workspaces += 1
        buckets[bucket] += amount
        bucket_resources[bucket].add(resource_id)
        if bucket != "profileStorage":
            shared.append(
                {
                    "resourceId": resource_id,
                    "name": resource_id.rsplit("/", 1)[-1],
                    "resourceType": resource_type(resource_id),
                    "resourceGroup": "/".join(avd_cost._group_of(resource_id)),
                    "bucket": bucket,
                    "cost": round(amount, 2),
                    "monthlyCost": round(amount * month_factor, 2),
                    "annualCost": round(amount * year_factor, 0),
                }
            )
    if len(currencies) > 1:
        mixed = True
        limitations.append(f"Shared resources bill in more than one currency ({', '.join(sorted(currencies))}); totals are not shown.")

    # Pools: direct cost from the pool view, profile storage attributed on top.
    profile_by_pool: dict[str, float] = defaultdict(float)
    profile_rows: list[dict[str, Any]] = []
    rightsize_total = 0.0
    for item in profile_accounts:
        pools, method = attribution[item["id"]]
        account_amount = account_cost.get(item["id"]) if item["id"] in seen_rows and _group_of_sub(item["id"]) in covered else None
        weights = {pool: float(users_of.get(pool) or 0) for pool in pools}
        if pools and not any(weights.values()):
            weights = {pool: 1.0 for pool in pools}
        total_weight = sum(weights.values())
        if account_amount is not None and total_weight:
            for pool, weight in weights.items():
                profile_by_pool[pool] += account_amount * weight / total_weight
        saving = avd_profile.rightsize_saving(
            item["provisionedGib"], item["usedGib"] if item["measured"] else None, account_amount, days, sku=item["sku"],
        )
        if saving:
            rightsize_total += saving
        profile_rows.append(
            {
                "id": item["id"],
                "name": item["name"],
                "subscriptionId": item["subscriptionId"],
                "resourceGroup": item["resourceGroup"],
                "location": item["location"],
                "sku": item["sku"],
                "kind": item["kind"],
                "shares": item["shareNames"],
                "provisionedGib": _round(item["provisionedGib"], 1),
                "usedGib": _round(item["usedGib"], 1) if item["measured"] else None,
                "usedPercent": _rate(item["usedGib"], item["provisionedGib"]) if item["measured"] else None,
                "premium": avd_profile.is_premium(item["sku"]),
                "cost": _round(account_amount, 2),
                "monthlyCost": _round(account_amount * month_factor, 2) if account_amount is not None else None,
                "annualCost": _round(account_amount * year_factor, 0) if account_amount is not None else None,
                "hostPools": [_pool_label(pool_info, pool) for pool in pools],
                "hostPoolIds": pools,
                "attribution": method,
                "inAvdGroups": _under_groups(item["id"], prefixes),
                "rightsizeSaving": _round(saving, 2) if saving is not None else None,
                "rightsizeSavingAnnual": _round(saving * year_factor, 0) if saving is not None else None,
            }
        )
    profile_rows.sort(key=lambda row: -(row["cost"] or 0))

    pools_out: list[dict[str, Any]] = []
    for pool, row in pool_rows.items():
        direct = row["amortizedCost"]
        profile_cost = round(profile_by_pool.get(pool, 0.0), 2)
        total = round(direct + profile_cost, 2) if direct is not None else None
        users = row["users"]
        # #81: a pool with no recorded users is idle only when that absence
        # was measured: heartbeats covered the window, connection history
        # covered it for every workspace the pool reports to, and no
        # heartbeat saw a session. A coverage gap or a failed connection
        # stream is not emptiness and must never become a retirement line.
        no_users = users == 0 and (total or 0) > 0
        heartbeats_cover = bool(row["capacityMeasured"] and (row["capacityDays"] or 0) >= min(IDLE_MIN_COVERAGE_DAYS, days))
        idle = bool(no_users and heartbeats_cover and row.get("connectionsMeasured") and not (row.get("peakSessions") or 0))
        pools_out.append(
            {
                "id": pool,
                "name": row["name"],
                "hostPoolType": row["hostPoolType"],
                "scalingPlan": row["scalingPlan"],
                "sessionHosts": row["sessionHosts"],
                "hostsSeen": row["hostsSeen"],
                "hostsUnregistered": row["hostsUnregistered"],
                "directCost": direct,
                "unregisteredCost": row["unregisteredCost"],
                "profileCost": profile_cost,
                "profileAccounts": sorted(item["name"] for item in profile_rows if pool in item["hostPoolIds"]),
                "totalCost": total,
                "monthlyCost": _round(total * month_factor, 2) if total is not None else None,
                "annualCost": _round(total * year_factor, 0) if total is not None else None,
                "users": users,
                "sessionHours": row["sessionHours"],
                "costPerUserMonth": _round(total * month_factor / users, 2) if total is not None and users else None,
                "excessHostHours": row["excessHostHours"],
                "excessShare": row["excessShare"],
                "excessBilledComputeCost": row["excessBilledComputeCost"],
                "idle": idle,
                "idleUnmeasured": bool(no_users and not idle),
                "connectionsMeasured": bool(row.get("connectionsMeasured")),
                "peakSessions": row.get("peakSessions"),
                "capacityDays": row["capacityDays"],
            }
        )
    pools_out.sort(key=lambda item: -(item["totalCost"] or 0))

    # The stack. Pool lines come from the pool view (hosts and unregistered
    # hosts); the rest from the group scan.
    pool_total = cost["summary"]["amortizedCost"]
    unregistered_total = cost["summary"]["unregisteredCost"]
    stack_values: dict[str, float | None] = {key: round(value, 2) for key, value in buckets.items()}
    stack_values["profileStorage"] = round(sum(account_cost.values()), 2)
    stack_values["hostsUnregistered"] = unregistered_total
    stack_values["hosts"] = round(pool_total - (unregistered_total or 0.0), 2) if pool_total is not None else None
    counts = {key: len(resources) for key, resources in bucket_resources.items()}
    counts["profileStorage"] = sum(1 for item in profile_rows if item["cost"] is not None)
    counts["hosts"] = cost["summary"]["hostsSeen"] - cost["summary"]["hostsUnregistered"]
    counts["hostsUnregistered"] = cost["summary"]["hostsUnregistered"]
    stack = []
    for key, label in BUCKETS:
        value = stack_values.get(key)
        if value is None and key not in ("hosts", "hostsUnregistered"):
            value = 0.0
        note = ""
        if key == "monitoring" and outside_workspaces:
            note = f"{outside_workspaces} workspace(s) sit outside the AVD groups and may carry other data."
        if key == "profileStorage":
            unattributed = [item["name"] for item in profile_rows if item["attribution"] == "unattributed"]
            if unattributed:
                note = "Not attributed to any pool (set the avd-pool virtual tag): " + ", ".join(unattributed[:6]) + ("…" if len(unattributed) > 6 else "")
        stack.append(
            {
                "key": key,
                "label": label,
                "resources": counts.get(key, 0),
                "cost": None if mixed else value,
                "monthlyCost": _round(value * month_factor, 2) if value is not None and not mixed else None,
                "annualCost": _round(value * year_factor, 0) if value is not None and not mixed else None,
                "note": note,
            }
        )
    total = None if mixed or pool_total is None else round(sum(item["cost"] or 0.0 for item in stack), 2)

    # Reductions already measured.
    summary = cost["summary"]
    idle_pools = [item for item in pools_out if item["idle"]]
    unmeasured_idle = [item for item in pools_out if item["idleUnmeasured"]]
    # #80: a pool retired in full must not also contribute its excess hours
    # to the switch-off line, or the two reductions overlap.
    idle_excess = round(sum(item["excessBilledComputeCost"] or 0.0 for item in idle_pools), 2)
    excess_cost = summary["excessBilledComputeCost"]
    excess_net = round(excess_cost - idle_excess, 2) if excess_cost is not None else None
    reductions = [
        {
            "key": "excess",
            "label": "Switch off hosts running beyond measured peak demand",
            "cost": excess_net,
            "basis": (
                f"{summary['excessHostHours']:,} excess host-hours = {summary['excessShare'] or 0}% of all host-hours; "
                f"{summary['poolsWithoutScalingPlan']} pooled host pool(s) have no scaling plan."
                + (f" Excludes {_money(idle_excess)} of excess in pools retired below." if idle_excess else "")
            ),
        },
        {
            "key": "rightsize",
            "label": "Right-size over-provisioned premium profile shares",
            "cost": round(rightsize_total, 2),
            "basis": "Premium file shares bill on provisioned capacity. Target = used × 1.3, floor 100 GiB, rate capped at the premium list rate.",
        },
        {
            "key": "idlePools",
            "label": "Retire pools with no users in the window",
            "cost": round(sum(item["totalCost"] or 0.0 for item in idle_pools), 2),
            "basis": ", ".join(item["name"] for item in idle_pools) if idle_pools else "No pool was idle in the window.",
        },
    ]
    for item in reductions:
        value = item["cost"]
        item["monthlyCost"] = _round(value * month_factor, 2) if value is not None else None
        item["annualCost"] = _round(value * year_factor, 0) if value is not None else None
    # An unmeasured reduction (no heartbeat in the window, say) is blank on
    # its row and counts nothing here: the optimised figure must not vanish
    # because one saving could not be measured.
    reduction_total = None if total is None else round(sum(item["cost"] or 0.0 for item in reductions), 2)
    optimised = round(total - reduction_total, 2) if total is not None and reduction_total is not None else None
    headroom = max(0.0, min(100.0, float(headroom_percent)))
    planning = round(optimised * (1 + headroom / 100.0), 2) if optimised is not None else None

    if skipped_subscriptions:
        limitations.append(
            f"{len(skipped_subscriptions)} subscription(s) lack complete cost history for {start_day} to {end_day}; "
            f"their shared resources are left out ({_money(round(skipped_amount, 2))} of partial-history cost in the window omitted): "
            + ", ".join(sorted(skipped_subscriptions))
        )
    if unmeasured_idle:
        limitations.append(
            f"{len(unmeasured_idle)} pool(s) recorded no users but that absence is not measured "
            f"({_names([item['name'] for item in unmeasured_idle])}): heartbeats or connection history do not cover the window, "
            "or heartbeats saw sessions; they are not proposed for retirement until coverage confirms it."
        )
    if share_run is None:
        limitations.append("No file share inventory has been collected yet; profile storage is counted from the AVD groups only and cannot be right-sized.")
    unmeasured = [item["name"] for item in profile_rows if item["premium"] and item["usedGib"] is None]
    if unmeasured:
        limitations.append("Usage could not be read for " + ", ".join(unmeasured[:5]) + ("…" if len(unmeasured) > 5 else "") + "; those shares are not right-sized.")
    limitations.append("Backup vaults outside the AVD resource groups protect other estates too and are not counted.")

    def scaled(value: float | None) -> dict[str, float | None]:
        return {
            "window": value,
            "monthly": _round(value * month_factor, 2) if value is not None else None,
            "annual": _round(value * year_factor, 0) if value is not None else None,
        }

    return {
        "status": "ok",
        "filters": filters.as_dict(),
        "window": cost["window"],
        "currency": currency if not mixed else "Mixed",
        "method": METHOD_VERSION,
        "factors": {"monthly": round(month_factor, 6), "annual": round(year_factor, 6)},
        "summary": {
            "total": scaled(total),
            "pools": scaled(pool_total),
            "shared": scaled(round(total - pool_total, 2) if total is not None and pool_total is not None else None),
            "reductions": scaled(reduction_total),
            "optimised": scaled(optimised),
            "planning": scaled(planning),
            "headroomPercent": headroom,
            "users": summary["users"],
            "costPerUserMonth": _round(total * month_factor / summary["users"], 2) if total is not None and summary["users"] else None,
            "hostsSeen": summary["hostsSeen"],
            "hostsUnregistered": summary["hostsUnregistered"],
            "resourceGroups": len(groups),
            "profileAccounts": len(profile_rows),
            "profileProvisionedGib": _round(sum(item["provisionedGib"] or 0 for item in profile_rows), 0),
            "profileUsedGib": _round(sum(item["usedGib"] or 0 for item in profile_rows), 0),
            "sharesCollectedAt": share_run["collectedAt"] if share_run else None,
            "registerCollectedAt": (inventory_run or {}).get("collectedAt"),
            "hostsMissingVm": summary.get("hostsMissingVm", 0),
        },
        "stack": stack,
        "hostPools": pools_out,
        "profileStorage": profile_rows,
        "reductions": reductions,
        "shared": sorted(shared, key=lambda item: -item["cost"])[:SHARED_LIMIT],
        "sharedTotal": len(shared),
        "limitations": limitations,
    }


def _group_of_sub(resource_id: str) -> str:
    return avd_cost._group_of(resource_id)[0]

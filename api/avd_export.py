"""Virtual Desktop exports: GET /api/avd/export (docs/AVD-MONITORING.md).

One dataset per table the page shows, as CSV or XLSX through api.main's
``_tabular_export`` -- the same governed export the Inventory, cost and
rightsizing pages use, so an AVD workbook carries the same Metadata sheet
(generation time, snapshot version, applied filters).

Every dataset comes from the builder the page itself calls with the page's
filters, so an export and the screen it was taken from cannot disagree.
"""
from __future__ import annotations

from typing import Any, Callable, NamedTuple

from . import avd_cost
from . import avd_estate
from . import avd_report as report


class Dataset(NamedTuple):
    """One exportable table: where its rows come from and what they contain."""

    label: str
    builder: Callable[..., dict[str, Any]]
    key: str
    fields: tuple[str, ...]


DATASETS: dict[str, Dataset] = {
    "cost": Dataset(
        "Cost and efficiency by host pool",
        avd_cost.build_cost,
        "hostPools",
        (
            "name", "hostPoolType", "sessionHosts", "scalingPlan",
            "amortizedCost", "actualCost", "computeCost", "storageCost", "networkCost",
            "users", "connections", "sessionHours", "costPerUser", "costPerSessionHour",
            "hostHoursOn", "computeCostPerHostHour", "idleHostHours", "excessHostHours",
            "excessShare", "excessComputeCost", "excessComputeCostAnnualized",
            "billedComputeCost", "excessBilledComputeCost", "capacityMeasured",
            "capacityDays", "id",
        ),
    ),
    "cost-users": Dataset(
        "Cost per user (showback)",
        avd_cost.build_cost,
        "users",
        ("user", "allocatedCost", "sessionHours", "connections", "hostPools"),
    ),
    "estate": Dataset(
        "Estate cost by component",
        avd_estate.build_estate,
        "stack",
        ("label", "resources", "cost", "monthlyCost", "annualCost", "note", "key"),
    ),
    "estate-pools": Dataset(
        "Estate cost by host pool",
        avd_estate.build_estate,
        "hostPools",
        (
            "name", "hostPoolType", "scalingPlan", "sessionHosts", "hostsSeen", "hostsUnregistered",
            "directCost", "unregisteredCost", "profileCost", "profileAccounts", "totalCost", "monthlyCost",
            "annualCost", "users", "sessionHours", "costPerUserMonth", "excessHostHours", "excessShare",
            "excessBilledComputeCost", "idle", "id",
        ),
    ),
    "profile-storage": Dataset(
        "Profile storage: provisioned against used",
        avd_estate.build_estate,
        "profileStorage",
        (
            "name", "resourceGroup", "location", "sku", "kind", "shares", "provisionedGib", "usedGib",
            "usedPercent", "cost", "monthlyCost", "annualCost", "hostPools", "attribution", "inAvdGroups",
            "rightsizeSaving", "rightsizeSavingAnnual", "id",
        ),
    ),
    "estate-shared": Dataset(
        "Shared resources in the AVD groups",
        avd_estate.build_estate,
        "shared",
        ("name", "resourceType", "resourceGroup", "bucket", "cost", "monthlyCost", "annualCost", "resourceId"),
    ),
    "host-pools": Dataset(
        "Host pools overview",
        report.build_overview,
        "hostPools",
        (
            "name", "hostPoolType", "loadBalancerType", "maxSessionLimit", "location",
            "connections", "succeeded", "failed", "successRate", "users", "usersWithFailures",
            "timeToConnectP50Ms", "timeToConnectP95Ms", "logonP50Ms", "profileLoadP50Ms",
            "shellReadyP50Ms", "rttP50Ms", "id",
        ),
    ),
    "session-hosts": Dataset(
        "Session hosts",
        report.build_session_hosts,
        "hosts",
        (
            "name", "hostPool", "status", "allowNewSession", "sessions", "maxSessionLimit",
            "assignedUser", "agentVersion", "osVersion", "updateState", "lastHeartBeat",
            "failedHealthChecks", "vmSize", "powerState", "hoursReporting", "vmResourceId",
        ),
    ),
    "users": Dataset(
        "Users",
        report.build_users,
        "users",
        (
            "user", "connections", "succeeded", "failed", "successRate", "sessionHours",
            "hostPools", "sessionHosts", "clients", "timeToConnectP50Ms", "logonP50Ms",
            "rttP50Ms", "errors", "lastConnection", "lastFailure",
        ),
    ),
    "utilization": Dataset(
        "Utilization by host pool",
        report.build_utilization,
        "hostPools",
        (
            "name", "hostPoolType", "maxSessionLimit", "peakSessions", "averageSessions",
            "hostsAtPeak", "averageHostsAvailable", "maxHostsAvailable",
            "peakOccupancyPercent", "idleHostHours", "hostHours", "idleHourShare", "id",
        ),
    ),
    "coverage": Dataset(
        "Health and coverage by host pool",
        report.build_coverage,
        "hostPools",
        (
            "name", "hostPoolType", "sessionHosts", "hasDiagnostics", "diagnosticsRead",
            "missingCategories", "workspaces", "scalingPlan", "needsScalingPlan",
            "hostsWithPerfCounters", "id",
        ),
    ),
}


def _cell(value: Any) -> Any:
    """Flatten what a spreadsheet cell cannot hold; keep numbers as numbers."""
    if isinstance(value, (list, tuple, set)):
        return "; ".join(str(item) for item in value)
    if isinstance(value, dict):
        return "; ".join(f"{key}={item}" for key, item in value.items())
    if value is None:
        # An empty cell, never 0: a pool with no cost figure must not read as free.
        return ""
    return value


def rows_for(database: Any, dataset: Dataset, filters: report.AvdFilters) -> list[dict[str, Any]]:
    payload = dataset.builder(database, filters)
    rows = payload.get(dataset.key) or []
    return [{field: _cell(row.get(field)) for field in dataset.fields} for row in rows]

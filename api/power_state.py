"""Azure VM power state: one normalizer for display, filters and rollups.

Resource Graph reports ``properties.extended.instanceView.powerState.code``
(for example ``PowerState/deallocated``) on virtual machines and nothing on
other resource types. ARG_QUERY projects it as ``powerState`` (and the plan
publisher as ``planPublisher``), so both land in each snapshot row's raw_json
and are read with json_extract_string, like osType and licenseType: no new
columns on the ART-indexed resource_snapshots table. Everything user-facing
or aggregated goes through normalize_power_state.
"""
from __future__ import annotations

from typing import Any, Iterable

VIRTUAL_MACHINE_TYPE = "microsoft.compute/virtualmachines"
POWER_STATES = (
    "running",
    "stopped",
    "deallocated",
    "starting",
    "stopping",
    "deallocating",
)
UNKNOWN_POWER_STATE = "unknown"
POWER_STATE_ORDER = (*POWER_STATES, UNKNOWN_POWER_STATE)


def normalize_power_state(code: Any) -> str:
    """Map a raw code such as ``PowerState/running`` to its short state.

    Returns one of POWER_STATES, or ``unknown`` for a missing, empty or
    unrecognised code (Resource Graph also emits ``PowerState/unknown``).
    """
    value = str(code or "").strip().lower()
    if value.startswith("powerstate/"):
        value = value[len("powerstate/"):]
    return value if value in POWER_STATES else UNKNOWN_POWER_STATE


def power_state_fields(
    resource_type: Any,
    code: Any,
    plan_publisher: Any,
) -> dict[str, Any]:
    """Inventory item fields: the normalized state is set for VMs only."""
    is_virtual_machine = str(resource_type or "").lower() == VIRTUAL_MACHINE_TYPE
    return {
        "powerState": normalize_power_state(code) if is_virtual_machine else None,
        "powerStateCode": str(code or ""),
        "planPublisher": str(plan_publisher or ""),
    }


def power_state_condition(state: str) -> tuple[str, list[str]]:
    """SQL predicate over ``resource`` matching one normalized power state.

    Mirrors normalize_power_state on the code in raw_json: only virtual
    machines match, and ``unknown`` is a VM whose code is missing (rows
    written before the projection have no $.powerState) or unrecognised.
    """
    target = normalize_power_state(state)
    code = (
        "lower(trim(coalesce("
        "json_extract_string(resource.raw_json, '$.powerState'), '')))"
    )
    if target == UNKNOWN_POWER_STATE:
        known = [
            value
            for name in POWER_STATES
            for value in (f"powerstate/{name}", name)
        ]
        placeholders = ", ".join("?" for _ in known)
        return (
            f"(resource.resource_type = ? AND {code} NOT IN ({placeholders}))",
            [VIRTUAL_MACHINE_TYPE, *known],
        )
    return (
        f"(resource.resource_type = ? AND {code} IN (?, ?))",
        [VIRTUAL_MACHINE_TYPE, f"powerstate/{target}", target],
    )


def aggregate_vm_power_state(
    resources: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Count virtual machines by subscription, location, OS, size and state.

    Takes the freshly synced rows (normalize_arg_resources output) and reads
    each row's ``raw`` Resource Graph fields, the object store_snapshot
    persists as raw_json. Other resource types are ignored.
    """
    counts: dict[tuple[str, str, str, str, str], int] = {}
    names: dict[str, str] = {}
    for resource in resources:
        if str(resource.get("resourceType") or "").lower() != VIRTUAL_MACHINE_TYPE:
            continue
        raw = resource.get("raw") if isinstance(resource.get("raw"), dict) else {}
        subscription_id = str(resource.get("subscriptionId") or "").lower()
        key = (
            subscription_id,
            str(resource.get("region") or "").lower(),
            str(raw.get("osType") or ""),
            str(raw.get("vmSize") or resource.get("sku") or ""),
            normalize_power_state(raw.get("powerState")),
        )
        counts[key] = counts.get(key, 0) + 1
        names.setdefault(
            subscription_id,
            str(resource.get("subscriptionName") or subscription_id),
        )
    return [
        {
            "subscriptionId": subscription_id,
            "subscriptionName": names[subscription_id],
            "location": location,
            "osType": os_type,
            "vmSize": vm_size,
            "powerState": power_state,
            "vmCount": count,
        }
        for (subscription_id, location, os_type, vm_size, power_state), count
        in sorted(counts.items())
    ]

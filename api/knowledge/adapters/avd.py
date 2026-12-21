"""AVD adapter: host pool membership and profile storage use.

Membership comes from the session-host register (api/avd_store inventory),
which is exact. Profile storage attribution reuses avd_profile.attribute_account
and keeps its method (tag, resource-group, name) as the confidence reason, so a
name match is visibly a heuristic and a tag is visibly a rule.

Not covered here yet: hosts known only from heartbeats or name stems (which
avd_cost also counts), diagnostics destinations, and scaling plans.
"""
from __future__ import annotations

from collections import defaultdict
import logging
from typing import Any

from ... import avd
from ... import avd_estate
from ... import avd_profile
from ... import avd_store as store
from ..models import CONFIDENCE_HEURISTIC, CONFIDENCE_RULE, KIND_INFERRED, AdapterResult
from .common import ExtractContext

_logger = logging.getLogger(__name__)

ADAPTER = "avd"
ADAPTER_VERSION = "1"
SOURCE_INVENTORY = "avd_inventory"
SOURCE_PROFILE = "avd_profile_shares"
MEMBERSHIP_METHOD = "avd_store.load_inventory(session_host)@v1"
PROFILE_METHOD = "avd_profile.attribute_account@v1"

_CONFIDENCE_BY_METHOD = {
    "tag": (CONFIDENCE_RULE, "effective avd-pool virtual tag names the pool"),
    "resource-group": (CONFIDENCE_HEURISTIC, "storage account shares a resource group with the pool's hosts"),
    "name": (CONFIDENCE_HEURISTIC, "share or account name resembles the pool name"),
}


def _group_of(resource_id: str) -> tuple[str, str]:
    parts = resource_id.lower().split("/")
    try:
        return parts[2], parts[4]
    except IndexError:
        return "", ""


def extract(database: Any, context: ExtractContext) -> AdapterResult:
    result = AdapterResult(adapter=ADAPTER, adapter_version=ADAPTER_VERSION, source_version=context.source_version, source_systems=frozenset({SOURCE_INVENTORY, SOURCE_PROFILE}))
    run = store.latest_inventory_run(database)
    if run is None:
        result.complete = False
        result.warnings.append("no AVD inventory run has succeeded; nothing was extracted or closed")
        return result
    inventory = store.load_inventory(database, [avd.KIND_HOST_POOL, avd.KIND_SESSION_HOST])
    run_id = str(run.get("runId") or "")
    run_evidence = context.evidence(
        SOURCE_INVENTORY, f"run_id={run_id}",
        summary={"status": run.get("status"), "itemCount": run.get("itemCount"), "collectedAt": str(run.get("collectedAt") or "")},
    )
    if run.get("status") == "partial":
        result.complete = False
        result.warnings.append(f"AVD inventory run {run_id} was partial; nothing was closed")

    pools = inventory.get(avd.KIND_HOST_POOL, [])
    hosts = inventory.get(avd.KIND_SESSION_HOST, [])
    pool_entities: dict[str, Any] = {}
    for pool in pools:
        pool_id = avd.lower_id(pool.get("resourceId"))
        if not pool_id:
            continue
        entity = context.resource_entity(
            pool_id,
            name=str(pool.get("name") or ""),
            resource_type="microsoft.desktopvirtualization/hostpools",
            region=str(pool.get("location") or ""),
            properties={"hostPoolType": pool.get("hostPoolType"), "loadBalancerType": pool.get("loadBalancerType")},
        )
        if entity is None:
            continue
        pool_entities[pool_id] = entity
        evidence = context.evidence(SOURCE_INVENTORY, f"run_id={run_id}&kind=host_pool&resource_id={pool_id}", summary={"name": entity.display_name})
        result.assertions.extend(context.contains(entity, source_system=SOURCE_INVENTORY, evidence_ids=[evidence, run_evidence]))

    pool_groups: dict[str, set[tuple[str, str]]] = defaultdict(set)
    # A VM belongs to one host pool (confirmed 2026-09-21). If the register
    # names it under two, neither membership is asserted: competing claims
    # are disclosed, never picked or averaged.
    pools_by_vm: dict[str, set[str]] = defaultdict(set)
    for host in hosts:
        vm_id = avd.lower_id(host.get("vmResourceId"))
        pool_id = avd.lower_id(host.get("hostPoolId"))
        if vm_id and pool_id:
            pools_by_vm[vm_id].add(pool_id)
    conflicted = {vm_id for vm_id, pool_ids in pools_by_vm.items() if len(pool_ids) > 1}
    for vm_id in sorted(conflicted):
        result.warnings.append(f"VM {vm_id} is registered in {len(pools_by_vm[vm_id])} host pools ({', '.join(sorted(pools_by_vm[vm_id]))}); no membership asserted")
    for host in hosts:
        vm_id = avd.lower_id(host.get("vmResourceId"))
        pool_id = avd.lower_id(host.get("hostPoolId"))
        host_id = avd.lower_id(host.get("resourceId"))
        if not vm_id or not pool_id:
            result.warnings.append(f"session host {host_id or host.get('name')} has no VM or pool id")
            continue
        if vm_id in conflicted:
            context.resource_entity(vm_id, name=avd.short_host_name(host.get("name")), resource_type="microsoft.compute/virtualmachines")
            continue
        vm = context.resource_entity(vm_id, name=avd.short_host_name(host.get("name")), resource_type="microsoft.compute/virtualmachines")
        pool = pool_entities.get(pool_id)
        if vm is None:
            continue
        pool_groups[pool_id].add(_group_of(vm_id))
        evidence = context.evidence(
            SOURCE_INVENTORY, f"run_id={run_id}&kind=session_host&resource_id={host_id}",
            summary={"status": host.get("status"), "allowNewSessions": host.get("allowNewSessions")},
        )
        result.assertions.append(
            context.assert_edge(
                vm.entity_id, "MEMBER_OF", pool.entity_id if pool else context.entity_ref(pool_id),
                source_system=SOURCE_INVENTORY, source_record=f"{host_id}#properties.resourceId",
                method_version=MEMBERSHIP_METHOD, confidence_reasons=["session host register names the VM and the pool"],
                evidence_ids=[evidence, run_evidence],
            )
        )

    # Profile storage: which accounts, and whose they are.
    # A profile-share read that failed, or no good run yet, says nothing about
    # which accounts exist: the source stops being authoritative for this run
    # so none of its earlier claims are closed. A partial run still asserts
    # what it saw, so it keeps the source but marks the run incomplete.
    try:
        shares, share_run = store.load_profile_shares(database)
    except Exception as error:  # noqa: BLE001 - optional source
        _logger.warning("knowledge avd adapter: profile shares unavailable: %s", error)
        shares, share_run = [], None
        result.warnings.append(f"profile shares unavailable: {str(error)[:120]}; profile storage claims were not closed")
    if share_run is None:
        shares = []
        result.source_systems = frozenset((result.source_systems or frozenset()) - {SOURCE_PROFILE})
        if not any("profile shares unavailable" in warning for warning in result.warnings):
            result.warnings.append("no profile-shares run has succeeded; profile storage claims were not closed")
    elif str(share_run.get("status") or "") != "succeeded":
        result.complete = False
        result.warnings.append(f"profile-shares run {share_run.get('runId')} was {share_run.get('status')}; nothing was closed")
    accounts = [item for item in avd_profile.account_rows(shares) if item.get("profile")]
    if accounts:
        share_run_id = str((share_run or {}).get("runId") or "")
        tag_values = avd_estate._tag_values(database, [item["id"] for item in accounts])
        pool_dims = [
            {
                "id": pool_id,
                "name": entity.display_name,
                "location": entity.region,
                "resourceGroups": pool_groups.get(pool_id, set()),
            }
            for pool_id, entity in pool_entities.items()
        ]
        for account in accounts:
            account_entity = context.resource_entity(
                account["id"],
                name=str(account.get("name") or ""),
                resource_type="microsoft.storage/storageaccounts",
                region=str(account.get("location") or ""),
                properties={
                    "profileStorage": True,
                    "shareNames": list(account.get("shareNames") or []),
                    "provisionedGib": account.get("provisionedGib"),
                    "usedGib": account.get("usedGib"),
                },
            )
            if account_entity is None:
                continue
            evidence = context.evidence(
                SOURCE_PROFILE, f"run_id={share_run_id}&account_id={account_entity.normalized_id}",
                summary={"shareNames": list(account.get("shareNames") or [])},
            )
            result.assertions.extend(context.contains(account_entity, source_system=SOURCE_PROFILE, evidence_ids=[evidence]))
            pool_ids, method = avd_profile.attribute_account(account, pool_dims, tag_value=tag_values.get(account["id"], ""))
            if not pool_ids:
                continue
            confidence, reason = _CONFIDENCE_BY_METHOD.get(method, (CONFIDENCE_HEURISTIC, method))
            for pool_id in pool_ids:
                pool = pool_entities.get(pool_id)
                if pool is None:
                    continue
                result.assertions.append(
                    context.assert_edge(
                        pool.entity_id, "USES", account_entity.entity_id,
                        source_system=SOURCE_PROFILE, source_record=account_entity.canonical_id,
                        method_version=PROFILE_METHOD, confidence_level=confidence,
                        confidence_reasons=[f"method:{method}", reason], evidence_ids=[evidence],
                        assertion_kind=KIND_INFERRED,
                    )
                )

    result.entities = context.entities()
    result.evidence = context.evidence_refs()
    return result

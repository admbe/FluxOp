"""Azure Virtual Desktop collection (docs/AVD-MONITORING.md).

WebJob ``flux-avd`` (every 2 hours at :30) or by hand: ``python -m api.jobs avd``.

One run, each part independent so one failure never hides another:

1. **Inventory** (Resource Graph): host pools, session hosts, application
   groups, workspaces and scaling plans; one ARM ``GET`` of the diagnostic
   settings per host pool, scaling plan, workspace and application group
   (bounded), which yields the Log Analytics workspaces to read and the
   diagnostics gaps. A failed inventory keeps the last good one and
   collection continues from it.
2. **Log Analytics**, per discovered workspace and per stream: checkpointed,
   hour-aligned windows (``avd.plan_windows``), aggregated in KQL, stored with
   a windowed replace that advances the checkpoint in the same transaction.
   A workspace the identity cannot read is recorded as ``forbidden`` with the
   exact grant needed; a table that does not exist (the diagnostic category
   was never enabled) is ``not_collected``; neither fails the other streams.

Snapshot publication is left to the regular publishers (the sync worker and
flux-disk-tiering, at least every 6 hours) rather than copying the analytical
database every 2 hours for this source alone.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import quote
from urllib.request import Request
from uuid import uuid4

from . import avd
from . import avd_store as store
from .disk_tiering_collector import ResourceGraphClient, TokenCache
from .sql_posture_collector import ArmClient, Transport
from .telemetry import TelemetryError, _request_json

LOG_ANALYTICS_ENDPOINT = "https://api.loganalytics.io"


class LogAnalyticsClient:
    """KQL against one workspace (by customer id) with the managed identity."""

    def __init__(self, credential: Any, customer_id: str, *, endpoint: str = LOG_ANALYTICS_ENDPOINT, transport: Transport | None = None):
        self.customer_id = customer_id.strip()
        self.endpoint = endpoint.rstrip("/")
        self.tokens = TokenCache(credential, f"{self.endpoint}/.default")
        # 429/5xx retry with Retry-After lives in _request_json; a 403 or a
        # 400 (unknown table) surfaces as TelemetryError for classification.
        self.transport = transport or (lambda request: _request_json(request, timeout=180))
        self.calls = 0

    def query(self, kql: str) -> dict[str, Any]:
        request = Request(
            f"{self.endpoint}/v1/workspaces/{quote(self.customer_id, safe='')}/query",
            data=json.dumps({"query": kql}).encode("utf-8"),
            headers={"Authorization": f"Bearer {self.tokens.token()}", "Content-Type": "application/json"},
            method="POST",
        )
        self.calls += 1
        return self.transport(request)


@dataclass
class Inventory:
    host_pools: list[dict[str, Any]] = field(default_factory=list)
    session_hosts: list[dict[str, Any]] = field(default_factory=list)
    app_groups: list[dict[str, Any]] = field(default_factory=list)
    workspaces: list[dict[str, Any]] = field(default_factory=list)
    scaling_plans: list[dict[str, Any]] = field(default_factory=list)
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    log_workspaces: list[dict[str, Any]] = field(default_factory=list)
    diagnostic_errors: dict[str, str] = field(default_factory=dict)
    skipped_diagnostics: int = 0
    calls: int = 0

    def by_kind(self) -> dict[str, list[dict[str, Any]]]:
        return {
            avd.KIND_HOST_POOL: self.host_pools,
            avd.KIND_SESSION_HOST: self.session_hosts,
            avd.KIND_APP_GROUP: self.app_groups,
            avd.KIND_WORKSPACE: self.workspaces,
            avd.KIND_SCALING_PLAN: self.scaling_plans,
            avd.KIND_DIAGNOSTICS: self.diagnostics,
            avd.KIND_LOG_WORKSPACE: self.log_workspaces,
        }

    @classmethod
    def from_store(cls, stored: Mapping[str, list[dict[str, Any]]]) -> "Inventory":
        return cls(
            host_pools=list(stored.get(avd.KIND_HOST_POOL, [])),
            session_hosts=list(stored.get(avd.KIND_SESSION_HOST, [])),
            app_groups=list(stored.get(avd.KIND_APP_GROUP, [])),
            workspaces=list(stored.get(avd.KIND_WORKSPACE, [])),
            scaling_plans=list(stored.get(avd.KIND_SCALING_PLAN, [])),
            diagnostics=list(stored.get(avd.KIND_DIAGNOSTICS, [])),
            log_workspaces=list(stored.get(avd.KIND_LOG_WORKSPACE, [])),
        )

    def summary(self) -> dict[str, Any]:
        pools_without = [
            item["resourceId"]
            for item in self.diagnostics
            if item.get("resourceKind") == avd.KIND_HOST_POOL and not item.get("hasDiagnostics")
        ]
        return {
            "hostPools": len(self.host_pools),
            "sessionHosts": len(self.session_hosts),
            "appGroups": len(self.app_groups),
            "workspaces": len(self.workspaces),
            "scalingPlans": len(self.scaling_plans),
            "logWorkspaces": len(self.log_workspaces),
            "hostPoolsWithoutDiagnostics": len(pools_without),
            "diagnosticErrors": len(self.diagnostic_errors),
            "skippedDiagnostics": self.skipped_diagnostics,
            "calls": self.calls,
        }


def collect_inventory(
    arg: ResourceGraphClient,
    arm: ArmClient,
    subscription_ids: list[str],
    *,
    config: avd.AvdConfig,
    extra_workspace_ids: Iterable[str] = (),
    perf_workspace_ids: Iterable[str] = (),
) -> Inventory:
    """The AVD estate, its diagnostic settings and the Log Analytics workspaces
    they write to. Raises only when a Resource Graph query fails."""
    inventory = Inventory(
        host_pools=[avd.normalize_host_pool(row) for row in arg.query(subscription_ids, avd.HOST_POOLS_QUERY)],
        session_hosts=[avd.normalize_session_host(row) for row in arg.query(subscription_ids, avd.SESSION_HOSTS_QUERY)],
        app_groups=[avd.normalize_app_group(row) for row in arg.query(subscription_ids, avd.APP_GROUPS_QUERY)],
        workspaces=[avd.normalize_workspace(row) for row in arg.query(subscription_ids, avd.WORKSPACES_QUERY)],
        scaling_plans=[avd.normalize_scaling_plan(row) for row in arg.query(subscription_ids, avd.SCALING_PLANS_QUERY)],
    )
    inventory.calls += 5
    targets = (
        [(item["resourceId"], avd.KIND_HOST_POOL) for item in inventory.host_pools]
        + [(item["resourceId"], avd.KIND_WORKSPACE) for item in inventory.workspaces]
        + [(item["resourceId"], avd.KIND_SCALING_PLAN) for item in inventory.scaling_plans]
        + [(item["resourceId"], avd.KIND_APP_GROUP) for item in inventory.app_groups]
    )
    inventory.skipped_diagnostics = max(0, len(targets) - config.max_diagnostic_calls)
    for resource_id, kind in targets[: config.max_diagnostic_calls]:
        try:
            items, _truncated = arm.get_list(
                f"{resource_id}/providers/Microsoft.Insights/diagnosticSettings",
                api_version=avd.DIAGNOSTIC_SETTINGS_API_VERSION,
                max_pages=2,
            )
        except Exception as error:  # noqa: BLE001 - recorded, the resource stays unknown
            inventory.diagnostic_errors[resource_id] = str(error)[:300]
            continue
        inventory.diagnostics.append(avd.parse_diagnostic_settings(resource_id, kind, items))
    inventory.calls += arm.calls
    # Autoscale evaluations matter only where a scaling plan is attached.
    scaled = {
        reference.get("hostPoolId")
        for plan in inventory.scaling_plans
        for reference in plan.get("hostPools", [])
        if reference.get("enabled")
    }
    for item in inventory.diagnostics:
        if item.get("resourceKind") == avd.KIND_HOST_POOL and item["resourceId"] not in scaled:
            item["missingCategories"] = [
                name for name in item.get("missingCategories", []) if name != avd.AUTOSCALE_CATEGORY
            ]
    workspace_ids = {
        workspace for item in inventory.diagnostics for workspace in item.get("workspaceIds", [])
    } | {avd.lower_id(item) for item in extra_workspace_ids if avd.lower_id(item)}
    if workspace_ids:
        # Workspaces can live in subscriptions outside the integration scope;
        # query the subscriptions named in their ids as well.
        scopes = sorted(set(subscription_ids) | {item.split("/")[2] for item in workspace_ids if item.count("/") > 2})
        inventory.log_workspaces = [
            avd.normalize_log_workspace(row) for row in arg.query(scopes, avd.log_workspaces_query(workspace_ids))
        ]
        inventory.calls += 1
        found = {item["resourceId"] for item in inventory.log_workspaces}
        for missing in sorted(workspace_ids - found):
            # Not readable through Resource Graph (no Reader on its
            # subscription, or deleted): keep a stub so it is reported.
            inventory.log_workspaces.append(
                {"resourceId": missing, "name": avd.resource_name(missing), "customerId": "", "unresolved": True}
            )
    _add_perf_workspaces(arg, inventory, subscription_ids, perf_workspace_ids)
    return inventory


def _add_perf_workspaces(
    arg: ResourceGraphClient, inventory: Inventory, subscription_ids: Iterable[str], customer_ids: Iterable[str]
) -> None:
    """Workspaces read for session host performance counters only.

    Given by customer id (``FLUX_AVD_PERF_WORKSPACE_IDS``, default the AMA
    workspace ``FLUX_LOG_ANALYTICS_WORKSPACE_ID``). A workspace that is
    already an AVD diagnostics destination is not added twice. The name comes
    from Resource Graph when it can be read; the customer id alone is enough
    to query it, so an unresolved one is still collected.
    """
    known = {item.get("customerId") for item in inventory.log_workspaces if item.get("customerId")}
    wanted = sorted({str(item or "").strip().lower() for item in customer_ids if str(item or "").strip()} - known)
    if not wanted:
        return
    found: dict[str, dict[str, Any]] = {}
    try:
        for row in arg.query(sorted(set(subscription_ids)), avd.perf_workspaces_query(wanted)):
            item = avd.normalize_log_workspace(row)
            found[item["customerId"]] = item
        inventory.calls += 1
    except Exception as error:  # noqa: BLE001 - the name is cosmetic; the customer id is enough
        print(f"AVD performance workspace lookup failed: {str(error)[:200]}", flush=True)
    for customer_id in wanted:
        item = found.get(customer_id) or {
            "resourceId": f"log-analytics-customer/{customer_id}",
            "name": f"Log Analytics {customer_id[:8]}",
            "customerId": customer_id,
        }
        inventory.log_workspaces.append({**item, "perfOnly": True})


def _host_pools_by_workspace(inventory: Inventory) -> dict[str, list[str]]:
    mapping: dict[str, list[str]] = {}
    for item in inventory.diagnostics:
        if item.get("resourceKind") != avd.KIND_HOST_POOL:
            continue
        for workspace in item.get("workspaceIds", []):
            mapping.setdefault(workspace, []).append(item["resourceId"])
    return mapping


def collect_workspace(
    database: Any,
    client: LogAnalyticsClient,
    workspace: Mapping[str, Any],
    *,
    run_id: str,
    now: datetime,
    config: avd.AvdConfig,
    vm_ids: list[str],
    streams: tuple[str, ...] = avd.LOG_STREAMS,
) -> dict[str, Any]:
    """The streams for one workspace (all of them unless it is a
    performance-counter-only source). Returns per-stream outcomes."""
    workspace_id = workspace["resourceId"]
    label = workspace.get("name") or avd.resource_name(workspace_id)
    outcomes: dict[str, dict[str, Any]] = {}
    for stream in streams:
        if stream == avd.STREAM_HOST_PERF and not vm_ids:
            outcomes[stream] = {"status": "not_collected", "rows": 0, "message": "No session hosts in the inventory."}
            continue
        checkpoint = store.read_checkpoint(database, workspace_id, stream)
        windows = avd.plan_windows(
            checkpoint,
            now,
            backfill_days=config.backfill_days,
            overlap_hours=config.overlap_for(stream),
            chunk_hours=config.chunk_hours,
        )
        rows = 0
        status = "succeeded"
        message = f"Up to date through {avd.iso(checkpoint)}." if not windows and checkpoint else ""
        for start, end in windows:
            kql = avd.build_stream_query(
                stream, start, end, lookahead_hours=config.connection_lookahead_hours, vm_ids=vm_ids
            )
            try:
                payload = client.query(kql)
                records = avd.parse_stream(stream, payload, workspace_id=workspace_id, collected_at=now)
            except (TelemetryError, ValueError) as error:
                kind = avd.classify_query_error(str(error))
                if kind == "forbidden":
                    status = "forbidden"
                    message = (
                        f"The Flux managed identity cannot read Log Analytics workspace {label}: "
                        "grant it the Log Analytics Reader role on the workspace."
                    )
                elif kind == "missing_table":
                    status = "not_collected"
                    message = (
                        f"The {stream} table is not in workspace {label}; enable the matching "
                        "diagnostic category (or deploy the AVD Insights data collection rule for host_perf)."
                    )
                else:
                    status = "failed"
                    message = f"{stream} query failed for {start.isoformat()}: {str(error)[:300]}"
                store.record_source(
                    database, run_id=run_id, collected_at=now, source=stream, scope_id=workspace_id,
                    status=status, item_count=rows, message=message,
                )
                break
            rows += store.replace_stream_window(
                database, stream=stream, workspace_id=workspace_id, window_start=start, window_end=end,
                records=records, run_id=run_id, collected_at=now,
            )
            print(f"AVD {label} {stream}: {len(records):,} rows for {start:%Y-%m-%d %H:%M}Z.", flush=True)
        if status == "succeeded" and not message:
            message = f"{rows:,} rows over {len(windows)} window(s)."
        outcomes[stream] = {"status": status, "rows": rows, "windows": len(windows), "message": message}
        if status == "forbidden":
            # Every other stream in this workspace would fail the same way.
            for other in streams:
                outcomes.setdefault(other, {"status": "forbidden", "rows": 0, "message": message})
            break
    return outcomes


def profile_run_summary(profile: Any) -> tuple[str, str, dict[str, Any]]:
    """(status, message, detail) for a profile-shares collection.

    Partial only when shares may be missing (an account not read, a listing
    cut short, accounts past the bound). A share whose usage could not be read
    is still listed; it is reported apart and does not make the run partial."""
    status = "partial" if profile.errors or profile.truncated else "succeeded"
    message = (
        f"{len(profile.shares)} file share(s) in {profile.read} of {profile.accounts} storage account(s)."
        + (f" {len(profile.errors)} account read(s) failed or were incomplete; first: {profile.errors[0][:150]}" if profile.errors else "")
        + (
            f" Usage could not be read for {len(profile.share_errors)} share(s); first: {profile.share_errors[0][:150]}"
            if profile.share_errors else ""
        )
    )
    detail = {
        "accounts": profile.accounts, "read": profile.read, "calls": profile.calls, "truncated": profile.truncated,
        "errors": profile.errors[:20], "shareErrors": profile.share_errors[:20],
    }
    return status, message, detail


def run_avd(
    database: Any,
    *,
    credential: Any,
    subscription_ids: Iterable[str],
    management_endpoint: str = "https://management.azure.com",
    transport: Transport | None = None,
    log_transport: Transport | None = None,
    now: datetime | None = None,
    config: avd.AvdConfig | None = None,
    extra_workspace_ids: Iterable[str] = (),
    perf_workspace_ids: Iterable[str] = (),
) -> dict[str, Any]:
    """Collect inventory and every workspace's streams; returns the outcome."""
    config = config or avd.AvdConfig()
    now = now or datetime.now(timezone.utc)
    run_id = str(uuid4())
    ids = sorted({str(item).strip().lower() for item in subscription_ids if str(item or "").strip()})
    arg = ResourceGraphClient(credential, management_endpoint, transport=transport)
    arm = ArmClient(credential, management_endpoint, transport=transport)
    outcome: dict[str, Any] = {"runId": run_id, "collectedAt": avd.iso(now), "inventory": {}, "workspaces": {}}

    try:
        inventory = collect_inventory(
            arg, arm, ids, config=config, extra_workspace_ids=extra_workspace_ids, perf_workspace_ids=perf_workspace_ids,
        )
    except Exception as error:  # noqa: BLE001 - recorded, last good inventory used
        message = f"Resource Graph AVD inventory failed: {str(error)[:300]}"
        store.record_source(
            database, run_id=run_id, collected_at=now, source=store.SOURCE_INVENTORY,
            status="failed", message=message,
        )
        outcome["inventory"] = {"status": "failed", "message": message}
        inventory = Inventory.from_store(store.load_inventory(database))
    else:
        summary = inventory.summary()
        status = "partial" if inventory.diagnostic_errors or inventory.skipped_diagnostics else "succeeded"
        message = (
            f"{summary['hostPools']} host pools, {summary['sessionHosts']} session hosts, "
            f"{summary['appGroups']} application groups, {summary['scalingPlans']} scaling plans; "
            f"logs in {summary['logWorkspaces']} Log Analytics workspace(s)."
        )
        if summary["hostPoolsWithoutDiagnostics"]:
            message += f" {summary['hostPoolsWithoutDiagnostics']} host pool(s) send no diagnostics."
        if inventory.diagnostic_errors:
            first = next(iter(inventory.diagnostic_errors.items()))
            message += f" {len(inventory.diagnostic_errors)} diagnostic-settings read(s) failed; first: {first[0]}: {first[1][:150]}"
        if inventory.skipped_diagnostics:
            message += f" {inventory.skipped_diagnostics} resource(s) beyond the diagnostic-settings bound were not read."
        store.store_inventory(
            database, run_id=run_id, collected_at=now, records=inventory.by_kind(),
            status=status, message=message, detail=summary,
        )
        outcome["inventory"] = {"status": status, "message": message, **summary}

    # Profile storage: every file share's quota and usage, for the estate view.
    # Secondary to the estate itself: a failure is recorded, never fatal.
    try:
        from .avd_profile import collect_profile_shares

        profile = collect_profile_shares(arg, arm, ids)
        profile_status, profile_message, profile_detail = profile_run_summary(profile)
        store.store_profile_shares(
            database, run_id=run_id, collected_at=now, records=profile.shares, status=profile_status,
            message=profile_message, detail=profile_detail,
        )
        outcome["profileShares"] = {"status": profile_status, "message": profile_message, "shares": len(profile.shares)}
    except Exception as error:  # noqa: BLE001 - recorded, last good run stays current
        # Keep enough of a Resource Graph error to see which part of the
        # query it rejected; 300 characters cut off the InvalidQuery detail.
        message = f"Profile share read failed: {str(error)[:1500]}"
        store.record_source(
            database, run_id=run_id, collected_at=now, source=store.SOURCE_PROFILE_SHARES, status="failed", message=message,
        )
        outcome["profileShares"] = {"status": "failed", "message": message}
        print(f"AVD {message}", flush=True)

    vm_ids = sorted({item.get("vmResourceId", "") for item in inventory.session_hosts if item.get("vmResourceId")})
    pools_by_workspace = _host_pools_by_workspace(inventory)
    for workspace in inventory.log_workspaces:
        workspace_id = workspace["resourceId"]
        label = workspace.get("name") or avd.resource_name(workspace_id)
        if not workspace.get("customerId"):
            message = (
                f"Log Analytics workspace {label} could not be resolved through Resource Graph "
                "(no Reader on its subscription, or it was deleted)."
            )
            store.record_source(
                database, run_id=run_id, collected_at=now, source="workspace", scope_id=workspace_id,
                status="failed", message=message,
            )
            outcome["workspaces"][workspace_id] = {"name": label, "status": "failed", "message": message, "streams": {}}
            continue
        client = LogAnalyticsClient(credential, workspace["customerId"], transport=log_transport)
        streams = collect_workspace(
            database, client, workspace, run_id=run_id, now=now, config=config, vm_ids=vm_ids,
            streams=(avd.STREAM_HOST_PERF,) if workspace.get("perfOnly") else avd.LOG_STREAMS,
        )
        statuses = {item["status"] for item in streams.values()}
        workspace_status = (
            "forbidden" if statuses == {"forbidden"}
            else "failed" if "failed" in statuses
            else "succeeded"
        )
        outcome["workspaces"][workspace_id] = {
            "name": label,
            "status": workspace_status,
            "hostPools": len(pools_by_workspace.get(workspace_id, [])),
            "streams": streams,
            "calls": client.calls,
        }

    try:
        outcome["pruned"] = store.prune(database, retention_days=config.retention_days, now=now)
    except Exception as error:  # noqa: BLE001 - retention must not fail a collection
        print(f"AVD retention deferred: {error}", flush=True)

    try:
        from .avd_assessment import assess_if_due

        outcome["assessment"] = assess_if_due(database, now=now)
    except Exception as error:  # noqa: BLE001 - findings must not fail a collection
        outcome["assessment"] = {"status": "failed", "message": str(error)[:300]}
        print(f"AVD assessment deferred: {error}", flush=True)

    outcome["status"], outcome["message"] = _summarize(outcome)
    return outcome


def _summarize(outcome: Mapping[str, Any]) -> tuple[str, str]:
    inventory = outcome.get("inventory") or {}
    workspaces = outcome.get("workspaces") or {}
    totals: dict[str, int] = {}
    for workspace in workspaces.values():
        for stream, item in (workspace.get("streams") or {}).items():
            totals[stream] = totals.get(stream, 0) + int(item.get("rows") or 0)
    forbidden = sorted(item["name"] for item in workspaces.values() if item.get("status") == "forbidden")
    failed = sorted(item["name"] for item in workspaces.values() if item.get("status") == "failed")
    parts = [f"Inventory: {inventory.get('message', 'not collected')}"]
    if workspaces:
        parts.append(
            "Collected "
            + ", ".join(f"{count:,} {stream.replace('_', ' ')}" for stream, count in sorted(totals.items()))
            + f" from {len(workspaces)} workspace(s)."
        )
    if forbidden:
        parts.append(
            "No Log Analytics Reader on: " + ", ".join(forbidden)
            + " -- grant the Flux managed identity that role to collect them."
        )
    if failed:
        parts.append("Failed: " + ", ".join(failed) + ".")
    if inventory.get("status") == "failed" and not workspaces:
        return "failed", " ".join(parts)
    if forbidden or failed or inventory.get("status") in {"failed", "partial"}:
        return "partial", " ".join(parts)
    return "succeeded", " ".join(parts)


def avd_sync(
    *,
    credential_factory: Callable[[dict[str, Any]], Any] | None = None,
    transport: Transport | None = None,
    log_transport: Transport | None = None,
) -> int:
    """Entry point for the flux-avd WebJob and ``python -m api.jobs avd``."""
    from filelock import Timeout

    from .config import settings
    from .jobs import (
        EXIT_PARTIAL,
        EXIT_RETRY_NEXT_RUN,
        WRITER_LEASE_BUSY,
        _credential,
        database,
        deployment_guarded,
        writer_lease_busy_message,
    )
    from .operational_store import SingletonLeaseUnavailable

    @deployment_guarded
    def sync() -> int:
        if not settings.avd_enabled:
            print("Azure Virtual Desktop collection is off (FLUX_AVD_ENABLED=false).")
            return 0
        database.init()
        integration = database.integration()
        if not integration["enabled"]:
            print("Azure integration is disabled; AVD collection skipped.")
            return 0
        subscription_ids = [
            str(item["subscriptionId"]) for item in integration.get("subscriptions", []) if item.get("subscriptionId")
        ]
        if not subscription_ids:
            print("No Azure subscriptions are configured; AVD collection skipped.")
            return 0
        try:
            with database.singleton_lease(avd.LEASE):
                telemetry_run = database.start_telemetry_run(avd.SOURCE)
                try:
                    result = run_avd(
                        database,
                        credential=(credential_factory or _credential)(integration),
                        subscription_ids=subscription_ids,
                        management_endpoint=settings.azure_management_endpoint,
                        transport=transport,
                        log_transport=log_transport,
                        config=avd.AvdConfig.from_settings(settings),
                        extra_workspace_ids=settings.avd_log_workspace_ids,
                        perf_workspace_ids=settings.avd_perf_workspace_ids
                        or tuple(item for item in (settings.log_analytics_workspace_id,) if item),
                    )
                except WRITER_LEASE_BUSY as error:
                    message = writer_lease_busy_message("AVD collection", error)
                    database.finish_telemetry_run(telemetry_run, "failed", 0, message[:500])
                    print(message)
                    return EXIT_RETRY_NEXT_RUN
                except Exception as error:  # noqa: BLE001 - recorded, then the job fails
                    database.finish_telemetry_run(telemetry_run, "failed", 0, str(error)[:500])
                    print(f"AVD collection failed: {error}")
                    return 1
                processed = int((result.get("inventory") or {}).get("sessionHosts") or 0)
                database.finish_telemetry_run(
                    telemetry_run,
                    "failed" if result["status"] == "failed" else "succeeded",
                    processed,
                    result["message"][:500],
                )
                print(result["message"])
                if result["status"] == "failed":
                    return 1
                return EXIT_PARTIAL if result["status"] == "partial" else 0
        except (SingletonLeaseUnavailable, Timeout):
            print("AVD collection is already running.")
            return 0

    return sync()

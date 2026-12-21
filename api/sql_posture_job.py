"""SQL posture collection (docs/SQL-WORKLOADS.md), run by flux-daily after it
queues the inventory sync, or by hand: ``python -m api.jobs sql-posture``.

One run, each source independent so one failure never hides the other:

1. **Servers**: Resource Graph for every Azure SQL server and its child
   types, ARM ``GET`` per server for what Graph did not return (bounded), then
   ``sql_server_posture`` rows for this run.
2. **Activity log**: per subscription, the ``Microsoft.Sql`` and
   ``Microsoft.SqlVirtualMachine`` providers over the last 30 days plus one
   call per SQL VM (bounded); ``sql_activity_events`` replaced per
   subscription and window, pruned past the retention.

A source that fails records a ``failed`` source row and leaves the previous
good rows in place; the report shows the last good data with a limitation
line. Advisor recommendations are not collected here: the Advisor sync
already stores every category since this change (``ADVISOR_QUERY``).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping
from uuid import uuid4

from . import sql_posture_store as store
from . import sql_posture as posture
from . import sql_workloads as sqlw
from .disk_tiering_collector import ResourceGraphClient
from .sql_posture_collector import (
    ActivityCollection,
    ArmClient,
    ExtendedCollection,
    PostureConfig,
    ServerCollection,
    Transport,
    activity_window,
    collect_activity,
    collect_extended,
    collect_servers,
)

SINGLETON_LEASE = "sql-posture"


def sql_vm_ids(database: Any) -> list[str]:
    """Ids of the classifier's SQL VMs (the VMs behind SQL IaaS registrations
    and the image/name matches) for the per-resource activity-log calls."""
    from .sql_workload_report import load_inventory_rows

    try:
        rows = load_inventory_rows(database)
    except Exception:  # noqa: BLE001 - no inventory yet
        return []
    return sorted(
        key for key, classification in sqlw.classify_estate(rows).items() if classification["kind"] == "sql_vm"
    )


def _attach_extended(
    database: Any,
    *,
    run_id: str,
    now: datetime,
    servers: ServerCollection,
    vm_ids: list[str],
    arg: Any,
    arm: ArmClient,
    ids: list[str],
    config: PostureConfig,
    outcome: dict[str, Any],
) -> None:
    """License/database/Defender/VA/HA/VM-disk evidence merged into the
    server records (so ``store_servers`` persists them) plus license, Arc
    and VM-disk rows in ``sql_extended_signals``. Any failure records a
    failed extended source and leaves the base records untouched."""
    try:
        server_ids = [str(record.get("resourceId") or "") for record in servers.records]
        extended = collect_extended(arg, arm, ids, server_ids, vm_ids, config=config)
    except Exception as error:  # noqa: BLE001 - recorded, last-good retained
        message = f"Extended SQL collection failed: {str(error)[:300]}"
        store.record_source(
            database, run_id=run_id, collected_at=now, source=store.SOURCE_EXTENDED,
            status="failed", item_count=0, calls=0, message=message,
        )
        outcome["sources"][store.SOURCE_EXTENDED] = {"status": "failed", "message": message}
        return
    for record in servers.records:
        key = str(record.get("resourceId") or "").lower()
        dbs = extended.databases_by_server.get(key, [])
        record["databases"] = [
            {
                **posture.database_protection(item),
                "tdeStatus": posture.tde_status(item.get("tde") if isinstance(item, dict) else None),
            }
            for item in dbs
        ]
        record["databaseCount"] = len(record["databases"])
        record["defenderState"] = posture.defender_state(extended.defender_by_server.get(key))
        record["vaScansEnabled"] = posture.va_scans_enabled(extended.va_by_server.get(key))
        record["failoverGroups"] = posture.failover_group_names(
            extended.failover_by_server.get(key)
        )
        record["sources"] = {
            **record.get("sources", {}),
            "databases": "collected" if key in extended.databases_by_server else "not_collected",
            "defender": "collected" if key in extended.defender_by_server else "not_collected",
            "vulnerabilityAssessment": "collected" if key in extended.va_by_server else "not_collected",
            "failoverGroups": "collected" if key in extended.failover_by_server else "not_collected",
        }
        for flag in posture.evaluate_server_extended(record):
            if flag not in record.get("flags", []):
                record.setdefault("flags", []).append(flag)
    rows: list[dict[str, Any]] = []
    for item in extended.registrations:
        rows.append({
            "kind": store.KIND_LICENSE,
            "resourceId": str(item.get("id") or ""),
            "record": {**item, "flags": posture.evaluate_license_registration(item)},
        })
    for item in extended.arc_instances:
        rows.append({"kind": store.KIND_LICENSE, "resourceId": str(item.get("id") or ""), "record": dict(item)})
    for finding in extended.vm_disk_findings:
        rows.append({"kind": store.KIND_VM_DISK, "resourceId": finding.get("vmId") or "", "record": finding})
    summary = extended.summary()
    status = "partial" if extended.errors or extended.skipped_db_calls or extended.skipped_vms else "succeeded"
    message = (
        f"{summary['registrations']} registrations, {summary['arcInstances']} Arc instances, "
        f"{summary['databases']} databases on {summary['serversWithDatabases']} servers, "
        f"{summary['vmDiskFindings']} disk-caching findings in {summary['dbCalls']} calls."
    )
    if extended.skipped_db_calls:
        message += f" {extended.skipped_db_calls} DB call(s) beyond the bound skipped."
    if extended.skipped_vms:
        message += f" {extended.skipped_vms} VM(s) beyond the bound skipped."
    if extended.errors:
        # Each of these makes the source partial, so flux-daily exits 2 and
        # publishes no snapshot. Naming them is the difference between a
        # missing role (act) and a transient 429 (ignore).
        message += f" {extended.errors} read(s) failed: " + "; ".join(extended.error_samples)
    store.store_extended_signals(
        database, run_id=run_id, collected_at=now, rows=rows, status=status,
        calls=summary["dbCalls"], message=message, detail=summary,
    )
    outcome["sources"][store.SOURCE_EXTENDED] = {"status": status, "message": message, **summary}


def run_sql_posture(
    database: Any,
    *,
    credential: Any,
    subscription_ids: Iterable[str],
    subscription_labels: Mapping[str, str] | None = None,
    management_endpoint: str = "https://management.azure.com",
    transport: Transport | None = None,
    now: datetime | None = None,
    config: PostureConfig | None = None,
    vm_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Collect and store both sources; returns per-source outcomes."""
    config = (config or PostureConfig.from_env()).normalized()
    now = now or datetime.now(timezone.utc)
    run_id = str(uuid4())
    ids = sorted({str(item).strip() for item in subscription_ids if str(item or "").strip()})
    arg = ResourceGraphClient(credential, management_endpoint, transport=transport)
    arm = ArmClient(credential, management_endpoint, transport=transport)
    outcome: dict[str, Any] = {"runId": run_id, "collectedAt": now.isoformat(timespec="seconds"), "sources": {}}

    servers: ServerCollection | None = None
    try:
        servers = collect_servers(arg, arm, ids, config=config, subscription_labels=subscription_labels)
    except Exception as error:  # noqa: BLE001 - recorded, last-good retained
        message = f"Resource Graph server query failed: {str(error)[:300]}"
        store.record_source(
            database, run_id=run_id, collected_at=now, source=store.SOURCE_SERVERS, status="failed",
            item_count=0, calls=arm.calls, message=message,
        )
        outcome["sources"][store.SOURCE_SERVERS] = {"status": "failed", "message": message}
    if servers is not None:
        status = "partial" if servers.server_errors or servers.skipped_servers else "succeeded"
        _attach_extended(
            database, run_id=run_id, now=now, servers=servers,
            vm_ids=list(vm_ids) if vm_ids is not None else sql_vm_ids(database),
            arg=arg, arm=arm, ids=ids, config=config, outcome=outcome,
        )
        message = (
            f"{len(servers.records)} Azure SQL servers; firewall rules from "
            f"{servers.origin.get('microsoft.sql/servers/firewallrules', {})}; {servers.calls} ARM calls."
        )
        if servers.server_errors:
            message += f" {servers.server_errors} server(s) had an ARM child read fail."
        if servers.skipped_servers:
            message += f" {servers.skipped_servers} server(s) beyond the {config.max_servers}-server bound were not read."
        store.store_servers(
            database, run_id=run_id, collected_at=now, records=servers.records, status=status,
            calls=servers.calls, message=message, detail=servers.summary(),
        )
        outcome["sources"][store.SOURCE_SERVERS] = {"status": status, "message": message, **servers.summary()}

    start, end = activity_window(now, config)
    activity: ActivityCollection = collect_activity(
        arm, ids, list(vm_ids) if vm_ids is not None else sql_vm_ids(database), start=start, end=end, config=config
    )
    summary = activity.summary()
    if activity.events_by_subscription:
        status = "partial" if activity.errors or activity.skipped_vms or activity.truncated_calls else "succeeded"
    else:
        status = "failed" if activity.errors else "succeeded"
    message = (
        f"{summary['events']} activity events over {config.activity_days} days from "
        f"{summary['succeeded']} of {summary['subscriptions']} subscriptions in {summary['calls']} calls."
    )
    if activity.errors:
        first = next(iter(activity.errors.items()))
        message += f" Failed: {first[0]}: {first[1]}"
    if activity.skipped_vms:
        message += f" {activity.skipped_vms} SQL VM(s) beyond the {config.max_vm_calls}-call bound were not read."
    if activity.truncated_calls:
        message += f" {activity.truncated_calls} call(s) hit the {config.max_pages}-page cap."
    if status == "failed":
        store.record_source(
            database, run_id=run_id, collected_at=now, source=store.SOURCE_ACTIVITY, status="failed",
            item_count=0, calls=summary["calls"], message=message, detail=summary,
        )
    else:
        store.store_activity(
            database, run_id=run_id, collected_at=now, window_start=start, window_end=end,
            events_by_subscription=activity.events_by_subscription, retention_days=config.retention_days,
            status=status, calls=summary["calls"], message=message, detail=summary,
        )
    outcome["sources"][store.SOURCE_ACTIVITY] = {"status": status, "message": message, **summary}
    statuses = {item["status"] for item in outcome["sources"].values()}
    outcome["status"] = (
        "failed" if statuses == {"failed"} else ("partial" if statuses - {"succeeded"} else "succeeded")
    )
    outcome["message"] = " | ".join(
        f"{name}: {item['message']}" for name, item in outcome["sources"].items()
    )
    return outcome


def sql_posture_sync() -> int:
    """Entry point for flux-daily (after the sync is queued) and ``api.jobs sql-posture``."""
    from filelock import Timeout

    from .config import settings
    from .disk_tiering_job import _subscription_labels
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
        database.init()
        integration = database.integration()
        if not integration["enabled"]:
            print("Azure integration is disabled; SQL posture skipped.")
            return 0
        subscription_ids = [
            str(item["subscriptionId"]) for item in integration.get("subscriptions", []) if item.get("subscriptionId")
        ]
        if not subscription_ids:
            print("No Azure subscriptions are configured; SQL posture skipped.")
            return 0
        try:
            with database.singleton_lease(SINGLETON_LEASE):
                telemetry_run = database.start_telemetry_run("sql_posture")
                try:
                    result = run_sql_posture(
                        database,
                        credential=_credential(integration),
                        subscription_ids=subscription_ids,
                        subscription_labels=_subscription_labels(database),
                        management_endpoint=settings.azure_management_endpoint,
                    )
                except WRITER_LEASE_BUSY as error:
                    message = writer_lease_busy_message("SQL posture", error)
                    database.finish_telemetry_run(telemetry_run, "failed", 0, message[:500])
                    print(message)
                    return EXIT_RETRY_NEXT_RUN
                except Exception as error:  # noqa: BLE001 - recorded, then the job fails
                    database.finish_telemetry_run(telemetry_run, "failed", 0, str(error)[:500])
                    print(f"SQL posture failed: {error}")
                    return 1
                processed = sum(int(item.get("servers") or item.get("events") or 0) for item in result["sources"].values())
                database.finish_telemetry_run(
                    telemetry_run, "failed" if result["status"] == "failed" else "succeeded", processed, result["message"][:500]
                )
                print(result["message"])
                if result["status"] == "failed":
                    return 1
                return EXIT_PARTIAL if result["status"] == "partial" else 0
        except (SingletonLeaseUnavailable, Timeout):
            print("SQL posture collection is already running.")
            return 0

    return sync()

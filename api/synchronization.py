from __future__ import annotations

from pathlib import Path
import logging
import time
from threading import Event
from typing import Any

from azure.identity import AzurePowerShellCredential, ManagedIdentityCredential
from filelock import Timeout

from . import extensions
from .azure import LocalPowerShellArgProvider, ManagedIdentityArgProvider
from .backup import backup_database
from .config import Settings
from .cost import CostManagementProvider, SharedRequestGate
from .database import DatabaseBusyError, FluxDatabase
from .deployment import DeploymentQuiesced, deployment_lease
from .operational_store import SingletonLeaseUnavailable, WriterLeaseTimeout


SOURCE_ORDER = ("inventory", "advisor", "intelligence", "policy", "cost")
# A sync that meets a busy analytical writer goes back to the queue and is not
# claimed again for this long, so a long write (a snapshot copy holds the
# writer lease for minutes) is waited out instead of failing the sync.
SYNC_RETRY_AFTER_SECONDS = 120.0
# After an unexpected error the worker waits this long, doubling up to the cap,
# and keeps polling: nothing restarts the embedded worker thread if it ends.
WORKER_ERROR_BACKOFF_SECONDS = 15.0
WORKER_ERROR_BACKOFF_MAX_SECONDS = 300.0


class SyncDeferred(RuntimeError):
    """The claimed sync went back to the queue with a retry-after time."""


SOURCE_NAMES = {
    "inventory": "AzureResourceGraph",
    "advisor": "AzureAdvisor",
    "intelligence": "FluxIntelligence",
    "policy": "AzurePolicy",
}
CONFIGURED_SCOPE = "configured-subscriptions"


def _clients(config: Settings, integration: dict[str, Any]):
    if integration["authMode"] == "managed_identity":
        credential = ManagedIdentityCredential(
            client_id=config.managed_identity_client_id or None
        )
        provider = ManagedIdentityArgProvider(
            management_endpoint=config.azure_management_endpoint,
            timeout_seconds=config.azure_timeout_seconds,
            intelligence_snapshot_age_days=config.intelligence_snapshot_age_days,
            intelligence_required_tags=config.intelligence_required_tags,
            intelligence_tag_excluded_types=config.intelligence_tag_excluded_types,
            finops_toolkit_ahb_enabled=config.finops_toolkit_ahb_enabled,
            credential=credential,
        )
    else:
        provider = LocalPowerShellArgProvider(
            executable=config.azure_powershell,
            timeout_seconds=config.azure_timeout_seconds,
            intelligence_snapshot_age_days=config.intelligence_snapshot_age_days,
            intelligence_required_tags=config.intelligence_required_tags,
            intelligence_tag_excluded_types=config.intelligence_tag_excluded_types,
            finops_toolkit_ahb_enabled=config.finops_toolkit_ahb_enabled,
        )
        credential = AzurePowerShellCredential(
            tenant_id=integration.get("tenantId") or "",
        )
    return provider, credential


def execute_azure_sync(
    database: FluxDatabase,
    config: Settings,
    sync_id: str,
    integration: dict[str, Any],
    requested_sources: list[str] | None = None,
) -> None:
    requested = [
        source
        for source in SOURCE_ORDER
        if source in set(requested_sources or SOURCE_ORDER)
    ]
    warnings: list[str] = []
    succeeded_scopes = 0
    completed_rows: dict[str, int] = {}
    inventory_collected = False
    # True whenever this sync's inventory snapshot exists, including a sync
    # recovered after a worker restart that stored it before the restart.
    # Drift keys off this, not inventory_collected: a recovered sync used to
    # skip drift, and because each run only diffs a snapshot against the one
    # before it, every create and delete in that interval was lost for good.
    inventory_snapshot_stored = False
    try:
        provider, credential = _clients(config, integration)

        if "inventory" in requested:
            source = SOURCE_NAMES["inventory"]
            if database.sync_source_completed(sync_id, source, CONFIGURED_SCOPE):
                succeeded_scopes += 1
                inventory_snapshot_stored = True
            else:
                database.update_sync_stage(
                    sync_id, "inventory", "Collecting Azure inventory."
                )
                database.begin_sync_source(sync_id, source, CONFIGURED_SCOPE)
                try:
                    resources = provider.fetch(integration)
                    database.store_snapshot(
                        sync_id,
                        resources,
                        inventory_collected=True,
                    )
                    database.finish_sync_source(
                        sync_id,
                        source,
                        CONFIGURED_SCOPE,
                        "succeeded",
                        len(resources),
                        f"Collected {len(resources):,} resources.",
                    )
                    inventory_collected = True
                    inventory_snapshot_stored = True
                    succeeded_scopes += 1
                    completed_rows[source] = len(resources)
                except Exception as error:
                    message = f"Azure inventory unavailable: {error}"
                    database.finish_sync_source(
                        sync_id,
                        source,
                        CONFIGURED_SCOPE,
                        "failed",
                        0,
                        message,
                        retained_last_good=True,
                    )
                    warnings.append(message)
                if inventory_collected:
                    # Permanent daily VM power-state counts (PostgreSQL).
                    # Outside the source try: the snapshot is already stored,
                    # so a rollup failure must not mark inventory failed.
                    try:
                        database.record_vm_power_state_daily(resources)
                    except Exception as error:
                        logging.getLogger(__name__).error(
                            "VM power-state daily rollup failed for sync %s: %s",
                            sync_id,
                            error,
                        )
                    # Optional features' inventory hooks (api/extensions),
                    # isolated the same way and from each other.
                    for feature, error in extensions.after_inventory(database, resources):
                        logging.getLogger(__name__).error(
                            "%s inventory hook failed for sync %s: %s",
                            feature,
                            sync_id,
                            error,
                        )

        if "advisor" in requested:
            source = SOURCE_NAMES["advisor"]
            if database.sync_source_completed(sync_id, source, CONFIGURED_SCOPE):
                succeeded_scopes += 1
            else:
                database.update_sync_stage(
                    sync_id, "advisor", "Collecting Azure Advisor recommendations."
                )
                database.begin_sync_source(sync_id, source, CONFIGURED_SCOPE)
                try:
                    advisor = provider.fetch_advisor(integration)
                    database.store_snapshot(
                        sync_id,
                        [],
                        inventory_collected=False,
                        advisor=advisor,
                        advisor_collected=True,
                    )
                    database.finish_sync_source(
                        sync_id,
                        source,
                        CONFIGURED_SCOPE,
                        "succeeded",
                        len(advisor),
                        f"Collected {len(advisor):,} recommendations.",
                    )
                    succeeded_scopes += 1
                    completed_rows[source] = len(advisor)
                except Exception as error:
                    message = f"Azure Advisor unavailable: {error}"
                    database.finish_sync_source(
                        sync_id,
                        source,
                        CONFIGURED_SCOPE,
                        "failed",
                        0,
                        message,
                        retained_last_good=True,
                    )
                    warnings.append(message)

        if "intelligence" in requested:
            source = SOURCE_NAMES["intelligence"]
            if database.sync_source_completed(sync_id, source, CONFIGURED_SCOPE):
                succeeded_scopes += 1
            else:
                database.update_sync_stage(
                    sync_id,
                    "intelligence",
                    "Evaluating Flux Intelligence rules.",
                )
                database.begin_sync_source(sync_id, source, CONFIGURED_SCOPE)
                try:
                    intelligence = provider.fetch_intelligence(integration)
                    database.store_snapshot(
                        sync_id,
                        [],
                        inventory_collected=False,
                        intelligence=intelligence,
                        intelligence_collected=True,
                    )
                    database.finish_sync_source(
                        sync_id,
                        source,
                        CONFIGURED_SCOPE,
                        "succeeded",
                        len(intelligence),
                        f"Evaluated {len(intelligence):,} findings.",
                    )
                    succeeded_scopes += 1
                    completed_rows[source] = len(intelligence)
                except Exception as error:
                    message = f"Flux Intelligence unavailable: {error}"
                    database.finish_sync_source(
                        sync_id,
                        source,
                        CONFIGURED_SCOPE,
                        "failed",
                        0,
                        message,
                        retained_last_good=True,
                    )
                    warnings.append(message)

        if "policy" in requested:
            source = SOURCE_NAMES["policy"]
            if database.sync_source_completed(sync_id, source, CONFIGURED_SCOPE):
                succeeded_scopes += 1
            else:
                database.update_sync_stage(
                    sync_id,
                    "policy",
                    "Collecting Azure Policy compliance posture.",
                )
                database.begin_sync_source(sync_id, source, CONFIGURED_SCOPE)
                try:
                    policy = provider.fetch_policy(integration)
                    policy_resources = provider.fetch_policy_resources(integration)
                    database.store_policy_posture(
                        sync_id,
                        policy,
                        policy_resources,
                    )
                    database.finish_sync_source(
                        sync_id,
                        source,
                        CONFIGURED_SCOPE,
                        "succeeded",
                        len(policy),
                        f"Collected {len(policy):,} policy assignments and "
                        f"{len(policy_resources):,} non-compliant or exempt "
                        "resource states.",
                    )
                    succeeded_scopes += 1
                    completed_rows[source] = len(policy)
                except Exception as error:
                    message = f"Azure Policy unavailable: {error}"
                    database.finish_sync_source(
                        sync_id,
                        source,
                        CONFIGURED_SCOPE,
                        "failed",
                        0,
                        message,
                        retained_last_good=True,
                    )
                    warnings.append(message)

        if "cost" in requested and config.cost_management_enabled:
            database.update_sync_stage(
                sync_id, "cost", "Collecting actual and amortized cost."
            )
            cost_provider = CostManagementProvider(
                credential=credential,
                management_endpoint=config.azure_management_endpoint,
                api_version=config.cost_management_api_version,
                timeout_seconds=config.cost_management_timeout_seconds,
                max_retries=config.cost_management_max_retries,
                request_delay_seconds=(
                    config.cost_management_request_delay_seconds
                ),
                request_gate=SharedRequestGate(
                    database,
                    tenant_key=integration.get("tenantId") or "default",
                    qpu_windows=[
                        (10, config.cost_management_qpu_budget_10_seconds),
                        (60, config.cost_management_qpu_budget_60_seconds),
                        (3600, config.cost_management_qpu_budget_3600_seconds),
                    ],
                ),
                client_type=getattr(
                    config,
                    "cost_management_client_type",
                    "FluxFinOps",
                ),
            )
            try:
                access_token = cost_provider.access_token()
            except Exception as error:
                access_token = ""
                warnings.append(f"Cost Management unavailable: {error}")
            scopes = [
                (
                    str(subscription["subscriptionId"]).lower(),
                    subscription.get("label") or subscription["subscriptionId"],
                    scope_type,
                )
                for scope_type in (
                    "ActualCost",
                    "AmortizedCost",
                    "CommitmentCoverage",
                )
                for subscription in integration.get("subscriptions", [])
                if subscription.get("subscriptionId")
            ]
            scopes = database.cost_sync_scope_order(scopes)
            for index, (subscription_id, label, scope_type) in enumerate(scopes):
                if database.sync_source_completed(
                    sync_id, scope_type, subscription_id
                ):
                    succeeded_scopes += 1
                    continue
                database.begin_sync_source(sync_id, scope_type, subscription_id)
                if not access_token:
                    message = f"{label} {scope_type}: token acquisition failed."
                    database.finish_sync_source(
                        sync_id,
                        scope_type,
                        subscription_id,
                        "failed",
                        0,
                        message,
                        retained_last_good=True,
                    )
                    continue
                try:
                    if scope_type == "CommitmentCoverage":
                        records = cost_provider.fetch_commitment_scope(
                            subscription_id,
                            access_token=access_token,
                            attempt_callback=lambda event, scope_subscription=subscription_id, scope_type_name=scope_type: database.record_sync_source_attempt(
                                sync_id,
                                scope_type_name,
                                scope_subscription,
                                event,
                            ),
                        )
                        database.store_snapshot(
                            sync_id,
                            [],
                            inventory_collected=False,
                            commitment_costs=records,
                            commitment_scopes=[subscription_id],
                        )
                    else:
                        records = cost_provider.fetch_scope(
                            subscription_id,
                            scope_type,
                            access_token=access_token,
                            attempt_callback=lambda event, scope_subscription=subscription_id, scope_type_name=scope_type: database.record_sync_source_attempt(
                                sync_id,
                                scope_type_name,
                                scope_subscription,
                                event,
                            ),
                        )
                        database.store_snapshot(
                            sync_id,
                            [],
                            inventory_collected=False,
                            costs=records,
                            cost_scopes=[(subscription_id, scope_type)],
                        )
                    database.finish_sync_source(
                        sync_id,
                        scope_type,
                        subscription_id,
                        "succeeded",
                        len(records),
                        f"Collected {len(records):,} rows for {label}.",
                    )
                    succeeded_scopes += 1
                    completed_rows[scope_type] = (
                        completed_rows.get(scope_type, 0) + len(records)
                    )
                except Exception as error:
                    message = f"{label} {scope_type}: {error}"
                    database.finish_sync_source(
                        sync_id,
                        scope_type,
                        subscription_id,
                        "failed",
                        0,
                        message,
                        retained_last_good=True,
                    )
                    warnings.append(message)
                    if getattr(error, "status_code", None) == 429:
                        time.sleep(
                            max(
                                0,
                                config.cost_management_throttle_cooldown_seconds,
                            )
                        )
                if index < len(scopes) - 1:
                    time.sleep(max(0, config.cost_management_request_delay_seconds))

        if succeeded_scopes:
            if {"advisor", "intelligence"} & set(requested):
                database.update_sync_stage(
                    sync_id,
                    "confidence",
                    "Scoring opportunity persistence and evidence.",
                )
                database.compute_opportunity_confidence(sync_id)
            if {"advisor", "intelligence", "cost"} & set(requested):
                database.update_sync_stage(
                    sync_id,
                    "valuation",
                    "Valuing opportunities from governed Azure cost evidence.",
                )
                database.compute_opportunity_valuation(sync_id)
            if inventory_snapshot_stored:
                database.update_sync_stage(
                    sync_id,
                    "drift",
                    "Comparing inventory snapshots and evaluating change baselines.",
                )
                try:
                    # Also backfills earlier snapshots whose own sync never
                    # computed a drift run (FluxDatabase.compute_inventory_drift).
                    database.compute_inventory_drift(
                        sync_id,
                        minimum_points=config.drift_min_baseline_points,
                        threshold_k=config.drift_mad_threshold,
                    )
                except Exception as error:
                    # The snapshot is stored and already serving; drift is
                    # derived from it and the next inventory sync backfills
                    # this run, so a drift failure must not fail the sync.
                    logging.getLogger(__name__).error(
                        "Inventory drift failed for sync %s: %s", sync_id, error
                    )
                    warnings.append(f"Inventory drift deferred: {error}")

        inventory_count = database.inventory(limit=1)["total"]
        details = ", ".join(
            f"{name} {count:,}" for name, count in completed_rows.items()
        )
        message = (
            f"Completed {succeeded_scopes:,} source scopes"
            + (f" ({details})" if details else "")
            + "."
        )
        if warnings:
            message += (
                f" Retained last-good data for {len(warnings):,} failed scopes; "
                f"first error: {warnings[0]}"
            )
        status = "succeeded" if succeeded_scopes else "failed"
        database.finish_sync(sync_id, status, message, inventory_count)
        if warnings:
            # The sync record keeps each failed scope; this puts the outcome
            # in the container log and Application Insights too, next to the
            # HTTP exception the platform agent records (sprint 1.4: a scope
            # lost to Cost Management's HTTP 500 left no trace but that).
            logging.getLogger(__name__).warning(
                "Sync %s (%s) %s with %d failed scopes; last-good data retained. %s",
                sync_id,
                ", ".join(requested),
                status,
                len(warnings),
                "; ".join(warnings)[:1000],
            )
        if (
            succeeded_scopes
            and config.backup_storage_account_url
            and not config.analytics_snapshot_publish
        ):
            # Approved snapshot publications are validated, checksummed,
            # versioned copies with daily retention — they replace the legacy
            # per-sync full-database backup when publishing is enabled.
            backup_database(database, config)
    except (DatabaseBusyError, WriterLeaseTimeout) as error:
        # Busy behind another writer, such as a job copying the database for a
        # snapshot. Completed sources are skipped on retry, so hand the sync
        # back instead of failing it: on 2026-09-14 the 00:45 and 06:45 advisor
        # syncs failed this way when they met the :45 disk tiering run.
        message = f"Waiting for the analytical writer: {error}"
        if database.requeue_sync(sync_id, message, SYNC_RETRY_AFTER_SECONDS):
            raise SyncDeferred(message) from error
    except Exception as error:
        try:
            database.finish_sync(sync_id, "failed", str(error), 0)
        except Exception as finish_error:
            logging.getLogger(__name__).exception(
                "finish_sync failed for sync %s after error %s: %s",
                sync_id, error, finish_error,
            )
            raise finish_error from error


def process_sync_queue_once(database: FluxDatabase, config: Settings) -> bool:
    """Process one persisted sync request if the singleton lease is available."""
    try:
        with deployment_lease(config.database_path):
            with database.singleton_lease("sync-worker"):
                work = database.claim_next_sync()
                if not work:
                    return False
                execute_azure_sync(
                    database,
                    config,
                    work["id"],
                    database.integration(),
                    work.get("sources"),
                )
                return True
    except (
        DatabaseBusyError,
        DeploymentQuiesced,
        SingletonLeaseUnavailable,
        SyncDeferred,
        Timeout,
    ):
        # DatabaseBusyError only occurs for the embedded development worker,
        # which shares the web process's bounded connect timeout; the request
        # stays queued and the next poll retries it. A held singleton lease
        # means another worker is already processing. A deferred sync is back
        # in the queue with a retry-after time, so nothing was processed.
        return False


def run_sync_worker(
    database: FluxDatabase,
    config: Settings,
    stop_event: Event | None = None,
) -> None:
    """Continuously consume persisted sync requests."""
    stop = stop_event or Event()
    # This worker is the write plane, even when it runs as a thread inside
    # the web process: it probes inventory() before writing, and refusing
    # that read during snapshot adoption made a successful sync record
    # itself as failed. Scoped to this thread only. It also waits for the
    # writer lease as the jobs do, not the web's fail-fast 15s.
    with database.mutable_read_plane(
        lease_wait_seconds=config.writer_lease_wait_seconds
    ):
        _run_sync_worker(database, config, stop)


SQL_WORKLOAD_SEED_ACTOR = "system: FLUX_SQL_WORKLOAD_SEED"


def maybe_seed_sql_workload_tag(database: Any, config: Any, logger: logging.Logger) -> dict[str, Any] | None:
    """Apply the shipped SQL workload tag after a synchronization when enabled.

    Operators who cannot reach the admin seed action set
    FLUX_SQL_WORKLOAD_SEED=true; the import is idempotent, so a repeat finds
    nothing to change. Never fails the synchronization.
    """
    if not getattr(config, "sql_workload_seed_enabled", False):
        return None
    try:
        from .sql_workload_seed import seed_sql_workload_tag

        result = seed_sql_workload_tag(database, actor=SQL_WORKLOAD_SEED_ACTOR, apply=True)
    except Exception as error:  # noqa: BLE001 - the sync must not fail over a tag
        logger.warning("SQL workload tag seed failed: %s", error)
        return None
    dry = result.get("dryRun") or {}
    # warning, not info: production suppresses INFO and the operator needs
    # the outcome in the container log.
    logger.warning(
        "SQL workload tag seed: classified=%s changes=%s changeSet=%s",
        result.get("classified"), dry.get("hasChanges"), result.get("changeSetId"),
    )
    return result


def _run_sync_worker(
    database: FluxDatabase,
    config: Settings,
    stop: Event,
) -> None:
    # Nothing restarts this thread, so no error may end it. On 2026-09-14 a
    # PostgreSQL restart (07:49 UTC) raised a lost connection out of this loop;
    # the thread ended and scheduled syncs sat queued for seven hours while the
    # jobs that queued them reported success. Log, back off and keep polling.
    logger = logging.getLogger(__name__)
    backoff = WORKER_ERROR_BACKOFF_SECONDS
    while not stop.is_set():
        try:
            with deployment_lease(config.database_path):
                database.init()
            break
        except DeploymentQuiesced:
            stop.wait(max(1, config.sync_worker_poll_seconds))
        except Exception as error:
            logger.error(
                "Sync worker could not initialise (%s); retrying in %.0fs.",
                error, backoff, exc_info=True,
            )
            stop.wait(backoff)
            backoff = min(backoff * 2, WORKER_ERROR_BACKOFF_MAX_SECONDS)
    backoff = WORKER_ERROR_BACKOFF_SECONDS
    publisher = None
    if config.analytics_snapshot_publish:
        from .analytics_snapshot import SnapshotPublisher, storage_from_settings

        publisher = SnapshotPublisher(
            database,
            storage_from_settings(config),
            retention=config.analytics_snapshot_retention,
            min_interval_seconds=config.analytics_snapshot_min_interval_seconds,
            daily_retention_days=config.analytics_snapshot_daily_retention_days,
        )
    while not stop.is_set():
        try:
            processed = process_sync_queue_once(database, config)
        except Exception as error:
            logger.error(
                "Sync worker poll failed (%s); retrying in %.0fs.",
                error, backoff, exc_info=True,
            )
            stop.wait(backoff)
            backoff = min(backoff * 2, WORKER_ERROR_BACKOFF_MAX_SECONDS)
            continue
        backoff = WORKER_ERROR_BACKOFF_SECONDS
        if processed:
            # Before publication, so the snapshot's virtual tag tables carry
            # the assignments the seed just wrote.
            maybe_seed_sql_workload_tag(database, config, logger)
        if processed and publisher:
            # Publish once per completed synchronization. Failure keeps the
            # previous approved snapshot current and never fails the sync,
            # but publish() returning None means the candidate was REJECTED
            # by validate_candidate / _reject_catastrophic_regression -- the
            # corruption detector firing. That must be logged at error level
            # so it reaches the operational log and the snapshot_age_hours
            # SLO has a corroborating signal, rather than passing as a no-op.
            try:
                if publisher.publish() is None:
                    logging.getLogger(__name__).error(
                        "Snapshot candidate rejected; the analytical plane "
                        "is serving stale data until this is resolved."
                    )
            except Exception as error:
                logging.getLogger(__name__).warning("Snapshot publication failed: %s", error)
        if not processed:
            stop.wait(max(1, config.sync_worker_poll_seconds))

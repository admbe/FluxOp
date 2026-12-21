"""SQL PaaS utilization collection, run by hand or schedule:
``python -m api.jobs sql-paas``.

One run under the ``telemetry-sql-paas`` singleton lease: SQL databases,
elastic pools and managed instances from inventory flow through
``SqlPaaSMetricsProvider`` into the shared telemetry summaries (source
``azure_sql``) with per-resource attempts. Utilization verdicts, pool
consolidation and storage runway are pure functions the SQL report calls
at read time, so no new tables and no report change on collection
failure — thin evidence classifies ``unknown``, never idle.
"""

from __future__ import annotations

from typing import Any

from .sql_paas_metrics import SOURCE, SqlPaaSMetricsProvider, sql_paas_targets

SINGLETON_LEASE = "telemetry-sql-paas"


def run_sql_paas(
    database: Any,
    *,
    credential: Any,
    management_endpoint: str,
    batch_size: int,
    days: int,
) -> dict[str, Any]:
    targets = sql_paas_targets(database, batch_size)
    run_id = database.start_telemetry_run(SOURCE)
    try:
        summaries, attempts = SqlPaaSMetricsProvider(
            credential, management_endpoint, days
        ).fetch(targets)
        database.store_telemetry_attempts(run_id, attempts)
        database.store_telemetry_summaries(run_id, summaries)
        covered = sum(1 for item in attempts if item["status"] == "covered")
        message = (
            f"Collected SQL PaaS metrics for {covered:,} of "
            f"{len(targets):,} resources ({len(summaries):,} metric summaries)."
        )
        database.finish_telemetry_run(run_id, "succeeded", len(targets), message)
        return {"runId": run_id, "targets": len(targets), "covered": covered, "message": message}
    except Exception as error:  # noqa: BLE001 - recorded on the run
        database.finish_telemetry_run(run_id, "failed", 0, str(error)[:500])
        raise


def sql_paas_sync() -> int:
    from .jobs import _credential, database
    from .config import settings

    database.init()
    try:
        with database.singleton_lease(SINGLETON_LEASE):
            try:
                result = run_sql_paas(
                    database,
                    credential=_credential(database.integration()),
                    management_endpoint=settings.azure_management_endpoint,
                    batch_size=settings.azure_monitor_batch_size,
                    days=settings.azure_monitor_days,
                )
                print(result["message"])
                return 0
            except Exception as error:  # noqa: BLE001 - recorded on the run
                print(f"SQL PaaS metrics failed: {error}")
                return 1
    except Exception as error:  # noqa: BLE001 - lease contention is routine
        print(f"SQL PaaS collection skipped: {error}")
        return 0

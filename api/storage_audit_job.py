"""The dormant storage audit job (docs/DORMANT-STORAGE.md).

``python -m api.jobs storage-audit``, and the ``flux-storage-audit`` WebJob.
Read-only against Azure: it classifies and records, and never deletes.

Cost comes from Flux's own ``daily_cost_history`` rather than Cost
Management, which throttles hard while the cost-history job holds the quota
and returns nothing for the CSP subscriptions.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable
from uuid import uuid4

from . import storage_audit as audit
from . import storage_audit_collector as collector
from . import storage_audit_store as store

_logger = logging.getLogger(__name__)

WINDOW_DAYS = 30
TRANSACTION_DAYS = 14


def _costs(database: Any, start: date, end: date) -> dict[str, float]:
    """Amortized cost per resource id over the window, from Flux's history."""
    try:
        with database.connect(read_only=True) as db:
            rows = db.execute(
                """
                SELECT lower(resource_id), sum(amount)
                FROM daily_cost_history
                WHERE cost_type = 'AmortizedCost' AND usage_date BETWEEN ? AND ?
                GROUP BY 1
                """,
                [start, end],
            ).fetchall()
    except Exception as error:  # noqa: BLE001 - the audit still stands without cost
        _logger.warning("storage audit: cost history unavailable: %s", error)
        return {}
    return {str(row[0]): float(row[1] or 0.0) for row in rows}


def _subscription_names(database: Any) -> dict[str, str]:
    try:
        return {str(key).lower(): value for key, value in (database.subscription_labels() or {}).items()}
    except Exception:  # noqa: BLE001
        return {}


def _latest_billed_day(database: Any, today: date) -> date:
    try:
        with database.connect(read_only=True) as db:
            row = db.execute(
                "SELECT max(usage_date) FROM daily_cost_history WHERE cost_type = 'AmortizedCost'"
            ).fetchone()
        value = row[0] if row else None
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
    except Exception:  # noqa: BLE001
        pass
    return today - timedelta(days=1)


def run_audit(
    database: Any,
    *,
    credential: Any,
    subscription_ids: list[str],
    management_endpoint: str = "https://management.azure.com",
    transport: Callable[..., Any] | None = None,
    vault_items: dict[str, dict[str, int]] | None = None,
    now: datetime | None = None,
    collect_vault_items: bool = True,
) -> dict[str, Any]:
    """Collect, classify and store one audit run. Returns its summary."""
    now = now or datetime.now(timezone.utc)
    run_id = str(uuid4())
    end_day = _latest_billed_day(database, now.date())
    start_day = end_day - timedelta(days=WINDOW_DAYS - 1)
    store.start_run(database, run_id=run_id, started_at=now, subscriptions=len(subscription_ids))

    collection = collector.Collection()
    arg = collector.ResourceGraphClient(credential, management_endpoint, transport=transport)
    inventory = collector.collect_inventory(arg, subscription_ids, collection)
    if vault_items is None and collect_vault_items:
        vault_items = collector.vault_item_counts(arg, subscription_ids, collection)
    reader = collector.MetricsReader(credential, transport=transport)
    capacities = collector.account_capacities(inventory.get("accounts") or [], reader, collection=collection, now=now)
    transactions = collector.account_transactions(
        inventory.get("accounts") or [], reader, days=TRANSACTION_DAYS, collection=collection, now=now
    )

    findings = collector.build_findings(
        inventory,
        capacities,
        transactions=transactions,
        transaction_days=TRANSACTION_DAYS,
        vault_items=vault_items,
        costs=_costs(database, start_day, end_day),
        subscription_names=_subscription_names(database),
        now=now,
    )
    store.store_findings(database, run_id=run_id, collected_at=now, findings=findings)

    summary = audit.summarize(findings)
    dormant = int(summary["byStatus"].get(audit.DORMANT, {}).get("count", 0))
    suspect = int(summary["byStatus"].get(audit.SUSPECT, {}).get("count", 0))
    message = (
        f"{len(findings)} resources classified over {start_day}..{end_day}: {dormant} dormant "
        f"(${summary['dormantCost30d']:,.0f} per 30 days, ${summary['dormantCostAnnualized']:,.0f} a year), "
        f"{suspect} suspect, {collection.calls} Azure calls."
    )
    if collection.errors:
        message += " Degraded reads: " + "; ".join(collection.errors[:3])
    store.finish_run(
        database,
        run_id=run_id,
        completed_at=datetime.now(timezone.utc),
        status="partial" if collection.errors else "succeeded",
        message=message,
        resources=len(findings),
        dormant=dormant,
        suspect=suspect,
        dormant_cost=summary["dormantCost30d"],
    )
    print(message)
    return {"runId": run_id, "message": message, **summary}


def storage_audit_sync(
    *,
    credential_factory: Callable[[dict[str, Any]], Any] | None = None,
    transport: Callable[..., Any] | None = None,
) -> int:
    """Entry point for the WebJob and ``python -m api.jobs storage-audit``."""
    from .config import settings
    from .jobs import EXIT_PARTIAL, _credential, database, deployment_guarded

    @deployment_guarded
    def sync() -> int:
        database.init()
        integration = database.integration()
        if not integration["enabled"]:
            print("Azure integration is disabled; storage audit skipped.")
            return 0
        subscription_ids = [
            str(item["subscriptionId"]) for item in integration.get("subscriptions", []) if item.get("subscriptionId")
        ]
        if not subscription_ids:
            print("No Azure subscriptions are configured; storage audit skipped.")
            return 0
        result = run_audit(
            database,
            credential=(credential_factory or _credential)(integration),
            subscription_ids=subscription_ids,
            management_endpoint=settings.azure_management_endpoint,
            transport=transport,
        )
        return EXIT_PARTIAL if "Degraded reads" in str(result.get("message") or "") else 0

    return sync()

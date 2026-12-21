"""Azure Virtual Desktop excess-capacity findings on Opportunities (docs/AVD-MONITORING.md).

Once a day, after collection, each host pool is assessed over the last
``WINDOW_DAYS`` complete billed days with the Cost & efficiency builder
(``api/avd_cost.py``). A pool becomes an opportunity (kind
``avd_excess_capacity``) when its hosts were measured, its cost is covered and
the **billed** compute cost of its excess host-hours is at least
``MIN_MONTHLY_SAVINGS`` a month.

Billed (ActualCost) rather than amortized compute prices the saving, because
it is what stops when a host is deallocated: reservation- and savings-plan-
covered usage bills at zero, so a reserved pool shows no saving instead of a
false one. The excess itself is under-stated by design (see avd_cost), and no
scaling plan can remove all of it (ramp-up buffers, minimum hosts), which is
why the valuation carries no confidence score and the confidence label is
Medium only where the pool has no scaling plan at all.

Storage mirrors disk tiering: ``avd_assessment_runs`` / ``avd_pool_assessments``
with ``avd_pool_assessments_current`` as the newest run, an opportunity branch
spliced into the opportunities query, and valuation rows in
``opportunity_valuation_snapshots_v2`` replaced wholesale on every run, so a
pool that stops qualifying leaves the governed totals.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence
from uuid import uuid4

import duckdb

from . import avd
from . import avd_store as store
from .avd_cost import build_cost
from .avd_report import AvdFilters

_logger = logging.getLogger(__name__)

OPPORTUNITY_FAMILY = "avd_excess_capacity"
METHOD_VERSION = "avd_assessment_v1"
VALUATION_SNAPSHOT_PREFIX = "avd-assessment:"
WINDOW_DAYS = 14
MIN_MONTHLY_SAVINGS = 25.0
DAYS_PER_MONTH = 365 / 12
RUN_INTERVAL = timedelta(hours=20)
RUN_RETENTION = 30

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS avd_assessment_runs (
    run_id VARCHAR NOT NULL,
    computed_at TIMESTAMPTZ NOT NULL,
    status VARCHAR NOT NULL,
    window_start DATE,
    window_end DATE,
    window_days INTEGER NOT NULL,
    pools INTEGER NOT NULL,
    eligible INTEGER NOT NULL,
    currency VARCHAR NOT NULL,
    message VARCHAR NOT NULL,
    method_version VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS avd_pool_assessments (
    run_id VARCHAR NOT NULL,
    computed_at TIMESTAMPTZ NOT NULL,
    host_pool_id VARCHAR NOT NULL,
    host_pool_name VARCHAR NOT NULL,
    subscription_id VARCHAR NOT NULL,
    resource_group VARCHAR NOT NULL,
    region VARCHAR NOT NULL,
    host_pool_type VARCHAR NOT NULL,
    scaling_plan VARCHAR NOT NULL,
    session_hosts INTEGER NOT NULL,
    host_hours_on INTEGER,
    excess_host_hours INTEGER,
    excess_share DOUBLE,
    billed_compute_cost DOUBLE,
    amortized_cost DOUBLE,
    billed_compute_per_host_hour DOUBLE,
    monthly_savings DOUBLE,
    annual_savings DOUBLE,
    current_monthly_cost DOUBLE,
    currency VARCHAR NOT NULL,
    confidence_label VARCHAR NOT NULL,
    title VARCHAR NOT NULL,
    reason VARCHAR NOT NULL,
    opportunity_eligible BOOLEAN NOT NULL,
    record_json VARCHAR NOT NULL
);

CREATE OR REPLACE VIEW avd_pool_assessments_current AS
SELECT assessment.*
FROM avd_pool_assessments AS assessment
JOIN (
    SELECT arg_max(run_id, computed_at) AS run_id
    FROM avd_assessment_runs
    WHERE status = 'succeeded'
) AS latest ON latest.run_id = assessment.run_id;
"""

OPPORTUNITY_BRANCH_SQL = """
                UNION ALL

                SELECT
                    'flux:' || assessment.host_pool_id || ':avd_excess_capacity' AS opportunity_id,
                    'flux_intelligence' AS source,
                    'avd_excess_capacity' AS kind,
                    'Cost' AS category,
                    'Medium' AS impact,
                    assessment.confidence_label AS confidence,
                    assessment.title,
                    assessment.reason,
                    assessment.host_pool_id AS resource_id,
                    '' AS related_resource_id,
                    assessment.host_pool_name AS resource_name,
                    'microsoft.desktopvirtualization/hostpools' AS resource_type,
                    assessment.subscription_id,
                    COALESCE(NULLIF(subscription.subscription_name, ''), assessment.subscription_id) AS subscription_name,
                    assessment.resource_group,
                    assessment.region,
                    assessment.monthly_savings AS estimated_monthly_savings,
                    assessment.annual_savings AS annual_savings_amount,
                    assessment.currency AS savings_currency,
                    assessment.current_monthly_cost AS actual_cost,
                    NULL::DOUBLE AS mtd_actual_cost,
                    NULL::DATE AS mtd_period_start,
                    NULL::DATE AS mtd_period_end,
                    '' AS current_sku,
                    '' AS recommended_sku,
                    NULL::TIMESTAMPTZ AS last_updated,
                    'https://learn.microsoft.com/azure/virtual-desktop/autoscale-create-assign-scaling-plan' AS learn_more_link,
                    assessment.computed_at AS observed_at,
                    'avd_excess_capacity' AS family
                FROM avd_pool_assessments_current AS assessment
                LEFT JOIN (
                    SELECT lower(subscription_id) AS subscription_id, any_value(subscription_name) AS subscription_name
                    FROM resources_current GROUP BY 1
                ) AS subscription
                  ON subscription.subscription_id = assessment.subscription_id
                WHERE assessment.opportunity_eligible
"""


def ensure_schema(db: Any) -> None:
    """Create the assessment tables and view; safe on every init."""
    db.execute(SCHEMA_SQL)


def opportunity_branch_sql(db: Any) -> str:
    """The branch when the current view exists on this connection, else "".

    A published snapshot can predate this feature; an absent view drops the
    branch rather than failing every opportunities read.
    """
    try:
        present = db.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_name = 'avd_pool_assessments_current'"
        ).fetchone()[0]
    except duckdb.Error:
        return ""
    return OPPORTUNITY_BRANCH_SQL if present else ""


def _subscription_of(resource_id: str) -> str:
    parts = str(resource_id or "").split("/")
    return parts[2].lower() if len(parts) > 2 and parts[1].lower() == "subscriptions" else ""


def _money(value: float | None, currency: str) -> str:
    if value is None:
        return "unknown"
    return f"{value:,.0f} {currency}".strip()


def assess_pools(cost: Mapping[str, Any], inventory: Mapping[str, Sequence[Mapping[str, Any]]]) -> list[dict[str, Any]]:
    """One record per host pool from a ``build_cost`` payload (pure)."""
    pools = {item.get("resourceId"): item for item in inventory.get(avd.KIND_HOST_POOL, [])}
    currency = str(cost.get("currency") or "")
    if currency == "Mixed":
        currency = ""
    window_days = int((cost.get("window") or {}).get("days") or WINDOW_DAYS)
    records = []
    for row in cost.get("hostPools") or []:
        pool = pools.get(row["id"], {})
        pool_type = str(row.get("hostPoolType") or pool.get("hostPoolType") or "")
        personal = pool_type.lower() == "personal"
        excess = row.get("excessHostHours")
        on_hours = row.get("hostHoursOn")
        billed_compute = row.get("billedComputeCost")
        rate = billed_compute / on_hours if billed_compute is not None and on_hours else None
        excess_billed = row.get("excessBilledComputeCost")
        # Scaled over the days the pool's heartbeats cover (the window, once collection has run that long).
        days = int(row.get("capacityDays") or window_days)
        monthly = round(excess_billed * DAYS_PER_MONTH / days, 2) if excess_billed is not None else None
        amortized = row.get("amortizedCost")
        actual = row.get("actualCost")
        current_monthly = round(actual * DAYS_PER_MONTH / window_days, 2) if actual is not None else None
        plan = str(row.get("scalingPlan") or "")
        eligible = bool(
            row.get("capacityMeasured")
            and currency
            and monthly is not None
            and monthly >= MIN_MONTHLY_SAVINGS
        )
        share = row.get("excessShare")
        name = str(row.get("name") or avd.resource_name(row["id"]))
        title = f"{name}: {share:.0f}% of host-hours carried no sessions" if share is not None else f"{name}: excess host capacity"
        if not plan:
            fix = (
                "No scaling plan is assigned. Assign a personal scaling plan and turn on Start VM on Connect, so "
                "unused desktops deallocate and start when their user connects."
                if personal
                else "No scaling plan is assigned. Assign one that ramps down to a minimum host count outside working "
                "hours, so hosts nobody needs are deallocated."
            )
            confidence = "Medium"
        else:
            fix = (
                f"Scaling plan {plan} still leaves hosts on beyond need: review its ramp-down and off-peak schedule, "
                "minimum host percentage and capacity threshold."
            )
            confidence = "Review"
        reason = (
            f"Over {days} days its {row.get('sessionHosts', 0)} session hosts were on for "
            f"{on_hours or 0:,} host-hours and sessions needed {(on_hours or 0) - (excess or 0):,}. "
            f"The {excess or 0:,} excess host-hours cost {_money(excess_billed, currency)} in billed compute "
            f"(about {_money(monthly, currency)} a month). {fix} Savings count billed pay-as-you-go compute only: "
            "hosts covered by a reservation or savings plan save nothing, and the excess is under-stated by design "
            "(Virtual Desktop > Cost & efficiency)."
        )
        records.append(
            {
                "hostPoolId": row["id"],
                "hostPoolName": name,
                "subscriptionId": str(pool.get("subscriptionId") or _subscription_of(row["id"])),
                "resourceGroup": str(pool.get("resourceGroup") or ""),
                "region": str(pool.get("location") or ""),
                "hostPoolType": pool_type,
                "scalingPlan": plan,
                "startVmOnConnect": bool(pool.get("startVmOnConnect")),
                "sessionHosts": int(row.get("sessionHosts") or 0),
                "hostHoursOn": on_hours,
                "excessHostHours": excess,
                "excessShare": share,
                "billedComputeCost": billed_compute,
                "amortizedCost": amortized,
                "billedComputePerHostHour": round(rate, 4) if rate is not None else None,
                "monthlySavings": monthly,
                "annualSavings": round(monthly * 12, 2) if monthly is not None else None,
                "currentMonthlyCost": current_monthly,
                "currency": currency,
                "confidence": confidence,
                "title": title,
                "reason": reason,
                "opportunityEligible": eligible,
            }
        )
    return records


def _valuation_row(run_id: str, computed_at: datetime, window: Mapping[str, Any], record: Mapping[str, Any]) -> list[Any]:
    monthly = record["monthlySavings"]
    current = record.get("currentMonthlyCost")
    return [
        f"{VALUATION_SNAPSHOT_PREFIX}{run_id}", computed_at, record["hostPoolId"], OPPORTUNITY_FAMILY,
        "flux_intelligence", "valued_no_confidence", monthly, None, record["currency"],
        "avd_excess_billed_compute",
        (
            "Excess host-hours (hosts on beyond ceil(sessions / max sessions per host)) times the pool's billed "
            f"compute cost per host-hour on, over {window.get('days')} days scaled to a month; "
            "see Virtual Desktop > Cost & efficiency."
        ),
        "", "ActualCost", window.get("start"), window.get("end"), None, METHOD_VERSION,
        current, round(current - monthly, 2) if current is not None and monthly is not None else None,
        "Billed cost of the pool's session host VMs, disks and NICs per month.",
        "The same cost less the billed compute of the excess host-hours.",
        "", "", None, None, "", "", "", None, "", "", record.get("region") or "", "", "",
    ]


def store_run(database: Any, *, run: Mapping[str, Any], records: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Persist one run and its records; replace the family's valuations."""
    run_id = str(run["runId"])
    computed_at = run["computedAt"]
    window = run.get("window") or {}
    rows = [
        [
            run_id, computed_at, record["hostPoolId"], record["hostPoolName"], record["subscriptionId"],
            record["resourceGroup"], record["region"], record["hostPoolType"], record["scalingPlan"],
            record["sessionHosts"], record["hostHoursOn"], record["excessHostHours"], record["excessShare"],
            record["billedComputeCost"], record["amortizedCost"], record["billedComputePerHostHour"],
            record["monthlySavings"], record["annualSavings"], record["currentMonthlyCost"], record["currency"],
            record["confidence"], record["title"], record["reason"], bool(record["opportunityEligible"]),
            json.dumps(record, default=str, separators=(",", ":")),
        ]
        for record in records
    ]
    valuations = [_valuation_row(run_id, computed_at, window, record) for record in records if record["opportunityEligible"]]
    with database.writer_lease(), database.connect() as db:
        ensure_schema(db)
        db.execute("BEGIN TRANSACTION")
        try:
            db.execute(
                "INSERT INTO avd_assessment_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    run_id, computed_at, run["status"], window.get("start"), window.get("end"),
                    int(window.get("days") or WINDOW_DAYS), len(records), len(valuations),
                    str(run.get("currency") or ""), str(run.get("message") or "")[:2000], METHOD_VERSION,
                ],
            )
            if rows:
                db.executemany(
                    "INSERT INTO avd_pool_assessments VALUES (" + ", ".join("?" for _ in range(25)) + ")", rows,
                )
            retired = [
                str(row[0])
                for row in db.execute(
                    "SELECT run_id FROM avd_assessment_runs ORDER BY computed_at DESC OFFSET ?", [RUN_RETENTION]
                ).fetchall()
            ]
            if retired:
                placeholders = ", ".join("?" for _ in retired)
                db.execute(f"DELETE FROM avd_pool_assessments WHERE run_id IN ({placeholders})", retired)
                db.execute(f"DELETE FROM avd_assessment_runs WHERE run_id IN ({placeholders})", retired)
            if run["status"] == "succeeded":
                db.execute("DELETE FROM opportunity_valuation_snapshots_v2 WHERE opportunity_type = ?", [OPPORTUNITY_FAMILY])
                if valuations:
                    db.executemany(
                        """
                        INSERT INTO opportunity_valuation_snapshots_v2 (
                            snapshot_id, computed_at, resource_id,
                            opportunity_type, source, valuation_status,
                            monthly_gross, monthly_risk_adjusted, currency,
                            value_source, valuation_basis, cost_snapshot_id,
                            cost_type, cost_period_start, cost_period_end,
                            confidence, method_version, current_monthly_cost,
                            target_monthly_cost, current_cost_basis,
                            target_price_basis, target_price_snapshot_id,
                            target_price_status, target_hourly_price,
                            target_hours_per_month, target_meter_id,
                            target_meter_name, target_product_name,
                            target_price_effective_start, current_sku, target_sku,
                            price_region, operating_system, license_model
                        ) VALUES (
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                        )
                        """,
                        valuations,
                    )
            db.execute("COMMIT")
        except Exception:
            try:
                db.execute("ROLLBACK")
            except Exception as rollback_error:  # noqa: BLE001 - keep the original error
                _logger.warning("AVD assessment rollback failed", exc_info=rollback_error)
            raise
    refresh = getattr(database, "_refresh_opportunity_scores", None)
    if callable(refresh) and run["status"] == "succeeded":
        # Rebuilds the materialized valuation table under its own short lease hold.
        with database.writer_lease():
            refresh("valuation")
    return {"assessments": len(rows), "valuations": len(valuations)}


def last_run_at(database: Any) -> datetime | None:
    with database.connect(read_only=True) as db:
        try:
            row = db.execute("SELECT max(computed_at) FROM avd_assessment_runs").fetchone()
        except duckdb.CatalogException:
            return None
    return row[0] if row and row[0] else None


def assess(database: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """Assess every pool over the last WINDOW_DAYS billed days and store it."""
    now = now or datetime.now(timezone.utc)
    run_id = str(uuid4())
    cost = build_cost(database, AvdFilters.parse(days=WINDOW_DAYS, now=now))
    if cost.get("status") != "ok":
        run = {"runId": run_id, "computedAt": now, "status": "skipped", "message": str(cost.get("message") or "no cost")}
        store_run(database, run=run, records=[])
        return {"status": "skipped", "message": run["message"]}
    inventory = store.load_inventory(database, [avd.KIND_HOST_POOL])
    records = assess_pools(cost, inventory)
    eligible = [record for record in records if record["opportunityEligible"]]
    message = (
        f"{len(records)} host pool(s) assessed over {cost['window']['start']} to {cost['window']['end']}; "
        f"{len(eligible)} with excess billed compute of at least {MIN_MONTHLY_SAVINGS:,.0f} a month."
    )
    run = {
        "runId": run_id, "computedAt": now, "status": "succeeded", "window": cost["window"],
        "currency": cost.get("currency") or "", "message": message,
    }
    stored = store_run(database, run=run, records=records)
    return {"status": "succeeded", "message": message, **stored}


def assess_if_due(database: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """Run ``assess`` at most once per RUN_INTERVAL (the collector runs every 2 hours)."""
    now = now or datetime.now(timezone.utc)
    last = last_run_at(database)
    if last is not None and now - last < RUN_INTERVAL:
        return {"status": "not_due", "lastRun": avd.iso(last)}
    return assess(database, now=now)

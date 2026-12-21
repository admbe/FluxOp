"""Seed a synthetic Flux estate for the development lab (docs/DEV-LAB.md).

Every row this writes is generated here from a fixed random seed: fictitious
subscriptions (00000000-0000-4000-8000-0000000000aN), resource groups,
resources, Advisor recommendations, daily and monthly costs and reservations.
Nothing is read from Azure, a FOCUS export, a snapshot or any other database,
so the result holds no customer data and can be shared, discarded and rebuilt.

It writes through the same FluxDatabase store methods the collectors use, then
runs the derived steps a synchronization runs (confidence, valuation, cost
anomalies, current tables), so the pages read the data the way they read
collected data.

    python scripts/lab_seed.py                    # FLUX_DUCKDB_PATH or data/flux.duckdb
    python scripts/lab_seed.py --path /tmp/x.duckdb --resources 40 --days 45
    python scripts/lab_seed.py --force            # seed even if inventory exists

Idempotent: a database that already holds inventory is left alone unless
--force is given.
"""
from __future__ import annotations

import argparse
from datetime import date, timedelta
import os
from pathlib import Path
import random
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SEED = 20261017
SOURCE = "synthetic_lab"
SUBSCRIPTIONS = (
    ("00000000-0000-4000-8000-0000000000a1", "Lab Platform Production"),
    ("00000000-0000-4000-8000-0000000000a2", "Lab Data Production"),
    ("00000000-0000-4000-8000-0000000000a3", "Lab Shared Services"),
    ("00000000-0000-4000-8000-0000000000a4", "Lab Dev Test"),
)
REGIONS = ("eastus2", "westus3", "centralus", "northeurope")
OWNERS = ("platform", "data", "web", "identity", "finance-apps")

# (resource type, ARM provider path, service name, SKUs, monthly cost range,
#  utilization range or None, relative weight)
CATALOG: tuple[tuple[str, str, str, tuple[str, ...], tuple[float, float], tuple[float, float] | None, int], ...] = (
    ("microsoft.compute/virtualmachines", "Microsoft.Compute/virtualMachines", "Virtual Machines",
     ("Standard_D2s_v5", "Standard_D4s_v5", "Standard_D8s_v5", "Standard_E4as_v5", "Standard_B2ms"),
     (70.0, 900.0), (2.0, 85.0), 30),
    ("microsoft.compute/disks", "Microsoft.Compute/disks", "Storage",
     ("Premium_LRS", "StandardSSD_LRS", "Standard_LRS"), (4.0, 160.0), None, 22),
    ("microsoft.sql/servers/databases", "Microsoft.Sql/servers/databases", "SQL Database",
     ("GP_Gen5_2", "GP_Gen5_4", "BC_Gen5_2", "S2"), (60.0, 1400.0), (5.0, 80.0), 8),
    ("microsoft.storage/storageaccounts", "Microsoft.Storage/storageAccounts", "Storage",
     ("Standard_LRS", "Standard_GRS", "Standard_RAGRS"), (2.0, 420.0), None, 12),
    ("microsoft.web/sites", "Microsoft.Web/sites", "Azure App Service",
     ("P1v3", "P2v3", "S1"), (55.0, 380.0), (3.0, 70.0), 8),
    ("microsoft.operationalinsights/workspaces", "Microsoft.OperationalInsights/workspaces", "Log Analytics",
     ("PerGB2018",), (30.0, 950.0), None, 4),
    ("microsoft.network/publicipaddresses", "Microsoft.Network/publicIPAddresses", "Virtual Network",
     ("Standard",), (3.0, 4.5), None, 8),
    ("microsoft.containerservice/managedclusters", "Microsoft.ContainerService/managedClusters", "Azure Kubernetes Service",
     ("Standard",), (70.0, 220.0), (20.0, 75.0), 3),
    ("microsoft.app/containerapps", "Microsoft.App/containerApps", "Azure Container Apps",
     ("Consumption",), (5.0, 190.0), (5.0, 60.0), 5),
)

OPPORTUNITY_REASONS = {
    "low_utilization": "Average CPU utilization is below 10%; validate sizing and schedule.",
    "unattached_disk": "Managed disk has no owning resource.",
    "unattached_public_ip": "Public IP has no owning resource.",
}


def _months_back(month: date, back: int) -> date:
    index = month.year * 12 + month.month - 1 - back
    return date(index // 12, index % 12 + 1, 1)


def build_estate(resource_count: int, rng: random.Random) -> list[dict[str, Any]]:
    weights = [item[6] for item in CATALOG]
    counters: dict[str, int] = {}
    resources: list[dict[str, Any]] = []
    for index in range(resource_count):
        rtype, provider, service, skus, cost_range, util_range, _ = rng.choices(CATALOG, weights=weights)[0]
        subscription_id, subscription_name = SUBSCRIPTIONS[index % len(SUBSCRIPTIONS)]
        short = provider.rsplit("/", 1)[-1].lower()[:10]
        counters[short] = counters.get(short, 0) + 1
        owner = rng.choice(OWNERS)
        env = "dev" if subscription_name.endswith("Dev Test") else "prod"
        name = f"lab-{owner}-{short}-{counters[short]:03d}"
        group = f"rg-lab-{owner}-{env}"
        region = rng.choice(REGIONS)
        sku = rng.choice(skus)
        cost = round(rng.uniform(*cost_range), 2)
        utilization = round(rng.uniform(*util_range), 1) if util_range else None
        opportunity = None
        managed_by = f"/subscriptions/{subscription_id}/resourceGroups/{group}/providers/Microsoft.Compute/virtualMachines/owner"
        if rtype == "microsoft.compute/virtualmachines" and rng.random() < 0.25:
            opportunity, utilization = "low_utilization", round(rng.uniform(1.0, 9.0), 1)
        elif rtype == "microsoft.compute/disks" and rng.random() < 0.3:
            opportunity = "unattached_disk"
        elif rtype == "microsoft.network/publicipaddresses" and rng.random() < 0.4:
            opportunity = "unattached_public_ip"
        tags = {"environment": env, "owner": owner, "costCenter": f"CC-{1000 + OWNERS.index(owner)}"}
        if rng.random() < 0.15:
            tags = {}  # untagged resources for the governance views
        resource_id = f"/subscriptions/{subscription_id}/resourceGroups/{group}/providers/{provider}/{name}"
        if rtype == "microsoft.sql/servers/databases":
            resource_id = f"/subscriptions/{subscription_id}/resourceGroups/{group}/providers/Microsoft.Sql/servers/lab-sql-{owner}/databases/{name}"
        resources.append(
            {
                "resourceId": resource_id,
                "name": name,
                "resourceType": rtype,
                "subscriptionId": subscription_id,
                "subscriptionName": subscription_name,
                "resourceGroup": group,
                "region": region,
                "kind": "",
                "sku": sku,
                "provisioningState": "Succeeded",
                "managedBy": "" if opportunity in {"unattached_disk", "unattached_public_ip"} else (managed_by if rtype == "microsoft.compute/disks" else ""),
                "tags": tags,
                "estimatedMonthlyCost": cost,
                "costSource": SOURCE,
                "utilizationPercent": utilization,
                "utilizationSource": SOURCE if utilization is not None else None,
                "opportunityKind": opportunity,
                "opportunityReason": OPPORTUNITY_REASONS.get(opportunity or ""),
                "estimatedMonthlySavings": round(cost * (0.5 if opportunity == "low_utilization" else 1.0), 2) if opportunity else None,
                "raw": {"synthetic": True, "serviceName": service},
            }
        )
    return resources


def build_advisor(resources: list[dict[str, Any]], rng: random.Random) -> list[dict[str, Any]]:
    advisor = []
    for item in resources:
        if item["opportunityKind"] is None and not (item["resourceType"] == "microsoft.compute/virtualmachines" and rng.random() < 0.2):
            continue
        right_size = item["resourceType"] == "microsoft.compute/virtualmachines"
        monthly = round(float(item["estimatedMonthlyCost"]) * (0.45 if right_size else 1.0), 2)
        advisor.append(
            {
                "recommendationId": f"lab-advisor-{len(advisor) + 1:04d}",
                "resourceId": item["resourceId"],
                "subscriptionId": item["subscriptionId"],
                "subscriptionName": item["subscriptionName"],
                "resourceType": item["resourceType"],
                "category": "Cost",
                "impact": "High" if monthly > 200 else ("Medium" if monthly > 50 else "Low"),
                "problem": "Right-size or shutdown underutilized virtual machines" if right_size else "Delete unattached resources",
                "solution": "Resize to a smaller SKU" if right_size else "Delete the resource after confirming it is unused",
                "savingsAmount": round(monthly * 12, 2),
                "annualSavingsAmount": round(monthly * 12, 2),
                "savingsCurrency": "USD",
                "recommendationTypeId": "lab-rightsize" if right_size else "lab-orphan",
                "currentSku": item["sku"],
                "recommendedSku": "Standard_D2s_v5" if right_size else "",
                "lastUpdated": date.today().isoformat(),
                "raw": {"synthetic": True},
            }
        )
    return advisor


def build_daily_costs(resources: list[dict[str, Any]], days: int, rng: random.Random) -> dict[str, list[dict[str, Any]]]:
    """Resource-level daily amortized cost per subscription, with weekly shape and two spikes.

    Cost anomalies are evaluated on the newest day at least two days old (the
    collection latency), so one spike day is exactly that day and the cost
    anomaly pages have findings to show.
    """
    today = date.today()
    start = today - timedelta(days=days)
    spike_days = {today - timedelta(days=2), today - timedelta(days=16)}
    by_subscription: dict[str, list[dict[str, Any]]] = {}
    for item in resources:
        base = float(item["estimatedMonthlyCost"]) / 30.0
        trend = rng.uniform(-0.0015, 0.003)
        spiky = rng.random() < 0.05
        rows = by_subscription.setdefault(item["subscriptionId"], [])
        for offset in range(days):
            day = start + timedelta(days=offset)
            weekday = 0.88 if day.weekday() >= 5 and item["resourceType"].endswith("virtualmachines") else 1.0
            amount = base * (1 + trend * offset) * weekday * rng.uniform(0.94, 1.06)
            if spiky and day in spike_days:
                amount *= rng.uniform(4.0, 8.0)
            rows.append(
                {
                    "usageDate": day.isoformat(),
                    "resourceId": item["resourceId"],
                    "serviceName": item["raw"]["serviceName"],
                    "amount": round(amount, 4),
                    "currency": "USD",
                    "source": SOURCE,
                }
            )
    return by_subscription


def seed(database: Any, *, resource_count: int, days: int) -> dict[str, int]:
    from api.database import _bulk_insert, canonical_service_name, utc_now

    rng = random.Random(SEED)
    snapshot_id = f"lab-{int(time.time())}"
    resources = build_estate(resource_count, rng)
    advisor = build_advisor(resources, rng)
    today = date.today()
    month_start = today.replace(day=1)
    costs = [
        {
            "periodStart": month_start.isoformat(),
            "periodEnd": today.isoformat(),
            "costType": cost_type,
            "subscriptionId": item["subscriptionId"],
            "resourceId": item["resourceId"],
            "amount": round(float(item["estimatedMonthlyCost"]) * max(today.day - 1, 1) / 30 * scale, 2),
            "currency": "USD",
            "source": SOURCE,
        }
        for item in resources
        for cost_type, scale in (("AmortizedCost", 1.0), ("ActualCost", 0.97))
    ]
    cost_scopes = [(sub, cost_type) for sub, _ in SUBSCRIPTIONS for cost_type in ("AmortizedCost", "ActualCost")]
    phase = time.monotonic()

    def lap(name: str) -> None:
        nonlocal phase
        print(f"lab-seed: {name} {time.monotonic() - phase:.1f}s")
        phase = time.monotonic()

    database.store_snapshot(
        snapshot_id,
        resources,
        costs=costs,
        cost_scopes=cost_scopes,
        advisor=advisor,
        advisor_collected=True,
    )
    lap("inventory, advisor and current costs")

    # The rows store_daily_cost_scope writes (same columns, canonical service
    # names and source_sync_state entry), inserted with the repository's one-
    # statement _bulk_insert: its per-row executemany took 200 s for 57,600
    # rows, which would hold every lab pod start for minutes.
    daily_rows = 0
    observed_at = utc_now()
    with database.connect() as db:
        for subscription_id, rows in build_daily_costs(resources, days, rng).items():
            for cost_type, scale in (("AmortizedCost", 1.0), ("ActualCost", 0.97)):
                scope_id = f"{snapshot_id}:daily:{subscription_id}:{cost_type}"
                _bulk_insert(
                    db,
                    "daily_cost_history",
                    None,
                    [
                        [scope_id, observed_at, row["usageDate"], cost_type, subscription_id.lower(),
                         row["resourceId"].lower(), canonical_service_name(row["serviceName"]),
                         round(row["amount"] * scale, 4), row["currency"], row["source"]]
                        for row in rows
                    ],
                )
                db.execute(
                    "INSERT INTO source_sync_state VALUES (?, ?, ?, ?, ?)",
                    [scope_id, observed_at, f"Daily{cost_type}", subscription_id.lower(), len(rows)],
                )
                daily_rows += len(rows)

    lap("daily cost history")
    monthly_rows = 0
    for subscription_id, _ in SUBSCRIPTIONS:
        base = sum(float(r["estimatedMonthlyCost"]) for r in resources if r["subscriptionId"] == subscription_id)
        for cost_type, scale in (("AmortizedCost", 1.0), ("ActualCost", 0.97)):
            records = []
            for back in range(13, -1, -1):
                month = _months_back(month_start, back)
                amount = base * (1.012 ** (13 - back)) / (1.012 ** 13) * (1 + 0.05 * ((month.month * 7) % 5 - 2) / 2) * scale
                if month == month_start:
                    amount *= max(today.day - 1, 1) / 30
                records.append({"month": month.isoformat(), "costType": cost_type, "subscriptionId": subscription_id,
                                "amount": round(amount, 2), "currency": "USD", "source": SOURCE})
            monthly_rows += database.store_monthly_cost_scope(
                f"{snapshot_id}:monthly:{subscription_id}:{cost_type}",
                subscription_id,
                cost_type,
                records,
                start_month=date.fromisoformat(records[0]["month"]),
                end_month=month_start,
            )

    database.store_commitments(
        f"{snapshot_id}:commitments",
        [
            {"reservationId": "lab-ri-d4", "orderId": "lab-order-1", "displayName": "VM_RI_lab_d4",
             "sku": "Standard_D4s_v5", "resourceType": "VirtualMachines", "region": "eastus2", "quantity": 6,
             "term": "P3Y", "scopeType": "Shared", "state": "Succeeded",
             "expiryDate": (today + timedelta(days=95)).isoformat(),
             "utilization1d": 100.0, "utilization7d": 98.2, "utilization30d": 97.5},
            {"reservationId": "lab-ri-e4", "orderId": "lab-order-2", "displayName": "VM_RI_lab_e4",
             "sku": "Standard_E4as_v5", "resourceType": "VirtualMachines", "region": "westus3", "quantity": 3,
             "term": "P1Y", "scopeType": "Single subscription", "state": "Succeeded",
             "expiryDate": (today + timedelta(days=240)).isoformat(),
             "utilization1d": 66.0, "utilization7d": 68.9, "utilization30d": 71.3},
            {"reservationId": "lab-ri-old", "orderId": "lab-order-3", "displayName": "VM_RI_lab_expired",
             "sku": "Standard_D8s_v5", "resourceType": "VirtualMachines", "region": "centralus", "quantity": 2,
             "term": "P1Y", "scopeType": "Single subscription", "state": "Expired",
             "expiryDate": (today - timedelta(days=150)).isoformat(),
             "utilization1d": None, "utilization7d": None, "utilization30d": None},
        ],
        [],
    )

    lap("monthly cost history and reservations")
    now = utc_now()
    with database.operational_connect() as db:
        db.execute(
            """
            INSERT INTO sync_runs (
                id, provider, started_at, completed_at, status,
                resource_count, message, trigger, stage, stage_message
            ) VALUES (?, 'synthetic', ?, ?, 'succeeded', ?, 'Synthetic lab estate loaded.',
                'seed', 'complete', 'Synthetic lab estate loaded.')
            """,
            [snapshot_id, now, now, len(resources)],
        )

    # The derived steps a synchronization runs after storing its sources.
    derived: dict[str, str] = {}
    steps = (
        ("confidence", lambda: database.compute_opportunity_confidence(snapshot_id)),
        ("valuation", lambda: database.compute_opportunity_valuation(snapshot_id)),
        ("anomalies", lambda: database.compute_cost_anomalies(
            f"{snapshot_id}:anomalies", latency_days=2, minimum_history_days=28,
            minimum_baseline_points=4, baseline_weeks=8, threshold_k=3.5, minimum_increase=10)),
        ("current-tables", database.refresh_current_views),
    )
    for name, step in steps:
        try:
            step()
            derived[name] = "ok"
            lap(name)
        except Exception as error:  # a derived step must not lose the seeded sources
            derived[name] = f"failed: {type(error).__name__}: {error}"
    for name, outcome in derived.items():
        print(f"lab-seed: {name}: {outcome}")
    return {
        "resources": len(resources),
        "opportunities": sum(1 for r in resources if r["opportunityKind"]),
        "advisor": len(advisor),
        "currentCosts": len(costs),
        "dailyCostRows": daily_rows,
        "monthlyCostRows": monthly_rows,
        "reservations": 3,
        "derivedFailures": sum(1 for v in derived.values() if v != "ok"),
    }


def open_database(path: Path) -> Any:
    from api.database import FluxDatabase

    database = FluxDatabase(path, operational_duckdb_path=path)
    database.init_operational()
    database.init()
    return database


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--path", type=Path,
                        default=Path(os.getenv("FLUX_DUCKDB_PATH", str(ROOT / "data" / "flux.duckdb"))))
    parser.add_argument("--resources", type=int, default=240)
    parser.add_argument("--days", type=int, default=120)
    parser.add_argument("--force", action="store_true", help="seed even if the database already holds inventory")
    args = parser.parse_args(argv)
    if os.getenv("WEBSITE_SITE_NAME"):
        print("lab-seed: refusing to run on App Service (WEBSITE_SITE_NAME is set)", file=sys.stderr)
        return 2
    args.path.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    database = open_database(args.path)
    with database.connect(read_only=True) as db:
        existing = db.execute("SELECT COUNT(*) FROM resource_snapshots").fetchone()[0]
    if existing and not args.force:
        print(f"lab-seed: {args.path} already holds {existing} resource rows; leaving it alone (--force to add)")
        return 0
    counts = seed(database, resource_count=args.resources, days=args.days)
    size_mb = args.path.stat().st_size / 1_048_576 if args.path.exists() else 0.0
    print(
        "lab-seed: " + ", ".join(f"{k} {v:,}" for k, v in counts.items())
        + f"; {size_mb:.1f} MB at {args.path} in {time.monotonic() - started:.1f}s"
    )
    return 1 if counts["derivedFailures"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

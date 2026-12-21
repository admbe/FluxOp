"""Monthly reservation / savings plan utilization from FOCUS charges."""
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from api.database import FluxDatabase
from tests.test_geography_report import seed_manifest


def seed(database: FluxDatabase, *, when: datetime, effective: float,
         commitment: str = "", status: str | None = None,
         category: str = "Usage") -> None:
    seed_manifest(database)
    raw = {"CommitmentDiscountStatus": status} if status else {}
    with database.connect() as db:
        db.execute(
            """
            INSERT INTO focus_cost_charges (
                charge_id, manifest_id, charge_period_start, billed_cost,
                effective_cost, contracted_cost, list_cost,
                billing_currency, charge_category, charge_class,
                charge_frequency, charge_description, pricing_category,
                consumed_unit, pricing_unit, commitment_discount_id,
                commitment_discount_name, commitment_discount_category,
                commitment_discount_type, service_category, service_name,
                resource_id, resource_name, resource_type, resource_group,
                subscription_id, subscription_name, provider_name,
                publisher_name, region_name, sku_id, sku_price_id,
                meter_id, meter_name, meter_category, meter_subcategory,
                tags_json, raw_json
            ) VALUES (?, 'm1', ?, ?, ?, NULL, NULL, 'USD', ?, 'Standard',
                'Usage', 'test', ?, 'Hours', 'Hours', ?, ?, '', ?,
                'Compute', 'Virtual Machines', 'rid', 'res', 'type', 'rg',
                'sub-1', 'prod-sub', 'Microsoft', 'Microsoft', 'westus3',
                'sku', 'skuprice', 'meter', 'meter', 'cat', '', '{}', ?)
            """,
            [
                str(uuid4()), when, effective, effective, category,
                "Committed" if commitment else "Standard",
                commitment, commitment and f"{commitment}-name",
                "Reservation" if commitment else "", json.dumps(raw),
            ],
        )
        db.commit()


def month(value: str) -> datetime:
    year, number = value.split("-")
    return datetime(int(year), int(number), 10, tzinfo=timezone.utc)


class CommitmentUtilizationTrendTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "flux.duckdb")
        self.database.init()

    def tearDown(self):
        self.temp.cleanup()

    def test_no_charges_is_unavailable(self):
        self.assertEqual(self.database.commitment_utilization_trend(), {"available": False})

    def test_monthly_utilization_coverage_and_gaps(self):
        # August: 80 used, 20 unused on one reservation; no on-demand.
        seed(self.database, when=month("2026-08"), effective=80.0, commitment="ri-1", status="Used")
        seed(self.database, when=month("2026-08"), effective=20.0, commitment="ri-1", status="Unused")
        # September: 50 used / 50 unused, plus 100 of on-demand usage.
        seed(self.database, when=month("2026-09"), effective=50.0, commitment="ri-1", status="Used")
        seed(self.database, when=month("2026-09"), effective=50.0, commitment="ri-1", status="Unused")
        seed(self.database, when=month("2026-09"), effective=100.0)
        # June: on-demand only -- nothing committed to use.
        seed(self.database, when=month("2026-06"), effective=40.0)

        report = self.database.commitment_utilization_trend(months=4)
        self.assertTrue(report["available"])
        self.assertEqual(report["currency"], "USD")
        by_month = {item["month"]: item for item in report["months"]}
        self.assertEqual(list(by_month), ["2026-06", "2026-07", "2026-08", "2026-09"])

        june = by_month["2026-06"]
        self.assertTrue(june["hasCharges"])
        self.assertIsNone(june["utilizationPercent"], "no commitment charges is not 0% utilization")
        self.assertEqual(june["coveragePercent"], 0.0)
        self.assertEqual(june["commitmentCount"], 0)

        july = by_month["2026-07"]
        self.assertFalse(july["hasCharges"])
        self.assertIsNone(july["usedCost"], "a month with no charges has no figures, not zeros")
        self.assertIsNone(july["coveragePercent"])

        august = by_month["2026-08"]
        self.assertEqual((august["usedCost"], august["unusedCost"]), (80.0, 20.0))
        self.assertEqual(august["utilizationPercent"], 80.0)
        # 80 used + 20 unused commitment usage, no on-demand: fully covered.
        self.assertEqual(august["coveragePercent"], 100.0)
        self.assertEqual(august["commitmentCount"], 1)

        september = by_month["2026-09"]
        self.assertEqual(september["utilizationPercent"], 50.0)
        # 100 committed usage against 100 on-demand usage.
        self.assertEqual(september["coveragePercent"], 50.0)

    def test_status_missing_counts_as_used_like_the_report(self):
        seed(self.database, when=month("2026-09"), effective=30.0, commitment="sp-1")
        report = self.database.commitment_utilization_trend(months=1)
        only = report["months"][0]
        self.assertEqual(only["usedCost"], 30.0)
        self.assertEqual(only["utilizationPercent"], 100.0)

    def test_months_are_bounded(self):
        seed(self.database, when=month("2026-09"), effective=10.0, commitment="ri-1", status="Used")
        self.assertEqual(len(self.database.commitment_utilization_trend(months=500)["months"]), 36)
        self.assertEqual(len(self.database.commitment_utilization_trend(months=0)["months"]), 1)


if __name__ == "__main__":
    unittest.main()

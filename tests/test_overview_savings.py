"""The home page's savings view: realized savings by month + pipeline."""
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

import duckdb

from api.database import FluxDatabase
from tests.test_geography_report import seed_manifest


def seed(database: FluxDatabase, *, when: datetime, list_cost: float | None,
         contracted: float | None, effective: float,
         category: str = "Usage", currency: str = "USD") -> None:
    seed_manifest(database)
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
            ) VALUES (?, 'm1', ?, ?, ?, ?, ?, ?, ?, 'Standard',
                'Usage', 'test', 'Standard', 'Hours', 'Hours', '', '', '',
                '', 'Compute', 'Virtual Machines', 'rid', 'res', 'type',
                'rg', 'sub-1', 'prod-sub', 'Microsoft', 'Microsoft',
                'westus3', 'sku', 'skuprice', 'meter', 'meter', 'cat', '',
                '{}', '{}')
            """,
            [str(uuid4()), when, effective, effective, contracted,
             list_cost, currency, category],
        )
        db.commit()


def at(year: int, month: int, day: int = 10) -> datetime:
    return datetime(year, month, day, tzinfo=timezone.utc)


class OverviewSavingsTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "flux.duckdb")
        self.database.init()

    def tearDown(self):
        self.temp.cleanup()

    def test_no_charges_has_no_trend_but_still_a_pipeline(self):
        result = self.database.overview_savings()
        self.assertEqual(result["trend"], {"available": False})
        self.assertEqual(result["pipeline"]["realizedMonthly"], 0.0)
        self.assertEqual(result["pipeline"]["acceptedCount"], 0)

    def test_monthly_components_and_rate(self):
        # August: list 100, contracted 90, effective 60 -> negotiated 10,
        # commitment 30, total 40, ESR 40%.
        seed(self.database, when=at(2026, 8), list_cost=100.0,
             contracted=90.0, effective=60.0)
        # September, through its last day: list 200, contracted 200,
        # effective 150 -> negotiated 0, commitment 50, ESR 25%.
        seed(self.database, when=at(2026, 9, 30), list_cost=200.0,
             contracted=200.0, effective=150.0)
        result = self.database.overview_savings(months=3)
        trend = result["trend"]
        self.assertTrue(trend["available"])
        self.assertEqual(trend["currency"], "USD")
        self.assertEqual([m["month"] for m in trend["months"]],
                         ["2026-07", "2026-08", "2026-09"])
        july, august, september = trend["months"]
        self.assertFalse(july["hasCharges"])
        self.assertIsNone(july["totalSavings"])
        self.assertEqual(august["negotiatedDiscount"], 10.0)
        self.assertEqual(august["commitmentSavings"], 30.0)
        self.assertEqual(august["totalSavings"], 40.0)
        self.assertEqual(august["esrPercent"], 40.0)
        self.assertEqual(september["commitmentSavings"], 50.0)
        self.assertEqual(september["esrPercent"], 25.0)
        # September has a charge on its last day, so it is complete.
        self.assertFalse(september["partial"])

    def test_latest_month_without_its_last_day_is_partial(self):
        seed(self.database, when=at(2026, 9, 12), list_cost=100.0,
             contracted=100.0, effective=80.0)
        months = self.database.overview_savings(months=2)["trend"]["months"]
        self.assertFalse(months[0]["partial"])
        self.assertTrue(months[-1]["partial"])

    def test_unpriced_charges_withhold_rather_than_zero(self):
        # Azure writes ListCost = 0 on reservation-covered usage: no
        # like-for-like set, so every figure is withheld, never 0 or -100%.
        seed(self.database, when=at(2026, 9), list_cost=0.0,
             contracted=0.0, effective=500.0)
        september = self.database.overview_savings(months=1)["trend"]["months"][0]
        self.assertTrue(september["hasCharges"])
        self.assertIsNone(september["totalSavings"])
        self.assertIsNone(september["esrPercent"])
        self.assertEqual(september["usageSpend"], 500.0)

    def test_minority_currency_is_excluded(self):
        seed(self.database, when=at(2026, 9), list_cost=100.0,
             contracted=100.0, effective=50.0)
        seed(self.database, when=at(2026, 9), list_cost=10.0,
             contracted=10.0, effective=1.0, currency="EUR")
        trend = self.database.overview_savings(months=1)["trend"]
        self.assertEqual(trend["currencyCount"], 2)
        self.assertEqual(trend["months"][0]["totalSavings"], 50.0)

    def test_oldest_month_keeps_its_first_day_west_of_utc(self):
        # A bare date bound against TIMESTAMPTZ is midnight in the session
        # zone: in Los Angeles that is 07:00Z, which dropped the charge
        # stamped 00:00Z on the oldest month's 1st.
        real_connect = duckdb.connect

        def zoned_connect(*args, **kwargs):
            connection = real_connect(*args, **kwargs)
            connection.execute("SET TimeZone = 'America/Los_Angeles'")
            return connection

        with patch("api.database.duckdb.connect", side_effect=zoned_connect):
            seed(self.database, when=datetime(2026, 7, 1, 0, 0, tzinfo=timezone.utc),
                 list_cost=100.0, contracted=100.0, effective=50.0)
            seed(self.database, when=at(2026, 9, 30), list_cost=100.0,
                 contracted=100.0, effective=80.0)
            with self.database.connect(read_only=True) as db:
                zone = db.execute(
                    "SELECT current_setting('TimeZone')"
                ).fetchone()[0]
            months = self.database.overview_savings(months=3)["trend"]["months"]
        self.assertEqual(zone, "America/Los_Angeles")
        july = months[0]
        self.assertEqual(july["month"], "2026-07")
        self.assertTrue(july["hasCharges"])
        self.assertEqual(july["totalSavings"], 50.0)


if __name__ == "__main__":
    unittest.main()

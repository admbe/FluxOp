"""Cost fields say what they hold: month to date, last month, or a run rate.

``actualMonthlyCost`` read as a month's cost while holding a month-to-date
sum (later a run rate); on the 12th of a 30-day month it showed about 12/30
of the month, and remediation savings derived from it were understated the
same way. Every consumer-facing name now carries its meaning
(api/cost_fields.py): ``actualM2DCost`` (1st of the month to the latest
billed day), ``actualLastMonthCost`` (the previous complete calendar month
from daily_cost_history, null unless fully covered) and
``actualMonthlyCostRunRate`` (the projection). The old keys stay for one
release as deprecated aliases. Identifiers and amounts are synthetic.
"""

from __future__ import annotations

import csv
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import duckdb

from api.cost_fields import EXPORT_LABELS, LastMonthCosts, last_month_window
from api.database import FluxDatabase
from api.valuation import monthly_run_rate, monthly_run_rate_sql


SUBSCRIPTION = "00000000-0000-4000-8000-000000000002"
DISK_ID = (
    f"/subscriptions/{SUBSCRIPTION}/resourcegroups/rg-app"
    "/providers/microsoft.compute/disks/disk-orphan"
)
SNAPSHOT = "cost-basis-snap"
# 40.00 of cost from 1 to 12 September, 12 observed days of a 30-day month:
# the full month is 40 * 30 / 12 = 100.00.
PERIOD_START = "2026-09-01"
PERIOD_END = "2026-09-12"
MTD_AMOUNT = 40.0
FULL_MONTH = 100.0
# August 2026 in daily_cost_history: 3.00 a day for all 31 days of
# ActualCost (93.00), but AmortizedCost stops on the 30th, so its month is
# not fully covered and has no last-month figure.
LAST_MONTH_START = date(2026, 8, 1)
LAST_MONTH_END = date(2026, 8, 31)
DAILY_AMOUNT = 3.0
LAST_MONTH_ACTUAL = 93.0


def seed(database: FluxDatabase) -> None:
    database.store_snapshot(
        SNAPSHOT,
        [
            {
                "resourceId": DISK_ID,
                "name": "disk-orphan",
                "resourceType": "microsoft.compute/disks",
                "subscriptionId": SUBSCRIPTION,
                "subscriptionName": "Synthetic",
                "resourceGroup": "rg-app",
                "region": "westus3",
                "tags": {},
            }
        ],
        costs=[
            {
                "periodStart": PERIOD_START,
                "periodEnd": PERIOD_END,
                "costType": cost_type,
                "subscriptionId": SUBSCRIPTION,
                "resourceId": DISK_ID,
                "amount": MTD_AMOUNT,
                "currency": "USD",
            }
            for cost_type in ("ActualCost", "AmortizedCost")
        ],
        cost_scopes=[(SUBSCRIPTION, "ActualCost"), (SUBSCRIPTION, "AmortizedCost")],
        advisor=[],
        advisor_collected=True,
        intelligence=[
            {
                "findingId": f"unattached_disk:{DISK_ID}",
                "ruleId": "unattached_disk",
                "source": "flux_intelligence",
                "resourceId": DISK_ID,
                "relatedResourceId": "",
                "subscriptionId": SUBSCRIPTION,
                "subscriptionName": "Synthetic",
                "resourceType": "microsoft.compute/disks",
                "resourceGroup": "rg-app",
                "region": "westus3",
                "category": "Cost",
                "impact": "Medium",
                "confidence": "High",
                "title": "disk-orphan: Unattached managed disk",
                "reason": "The managed disk is unattached.",
                "evidence": {},
                "estimatedMonthlySavings": None,
                "savingsCurrency": "",
                "ruleVersion": "test",
            }
        ],
        intelligence_collected=True,
    )
    database.refresh_current_views()


def seed_last_month(database: FluxDatabase) -> None:
    """August daily facts: ActualCost complete, AmortizedCost one day short."""
    for cost_type, last_day in (("ActualCost", LAST_MONTH_END), ("AmortizedCost", date(2026, 8, 30))):
        day = LAST_MONTH_START
        records = []
        while day <= last_day:
            records.append({
                "usageDate": day.isoformat(),
                "resourceId": DISK_ID,
                "serviceName": "Storage",
                "amount": DAILY_AMOUNT,
                "currency": "USD",
            })
            day += timedelta(days=1)
        database.store_daily_cost_scope(
            SNAPSHOT, SUBSCRIPTION, cost_type, records,
            start_date=LAST_MONTH_START, end_date=last_day,
        )


class RunRateSqlParityTests(unittest.TestCase):
    def test_sql_expression_matches_the_python_run_rate(self):
        cases = [
            (MTD_AMOUNT, date(2026, 9, 1), date(2026, 9, 12)),
            (1.005, date(2026, 9, 1), date(2026, 9, 30)),
            (2.675, date(2026, 7, 1), date(2026, 7, 24)),
            (0.125, date(2028, 2, 1), date(2028, 2, 3)),
            (12.66, date(2026, 2, 1), date(2026, 2, 28)),
            (-3.335, date(2026, 9, 1), date(2026, 9, 1)),
            (99.995, date(2026, 1, 20), date(2026, 2, 18)),
            (1234567.891, date(2026, 12, 5), date(2026, 12, 31)),
            (5.0, date(2026, 9, 12), date(2026, 9, 1)),
            (None, date(2026, 9, 1), date(2026, 9, 12)),
        ]
        expression = monthly_run_rate_sql("amount", "period_start", "period_end")
        connection = duckdb.connect()
        try:
            connection.execute(
                "CREATE TABLE cost (amount DOUBLE, period_start DATE, period_end DATE)"
            )
            connection.executemany("INSERT INTO cost VALUES (?, ?, ?)", cases)
            rows = connection.execute(
                f"SELECT amount, period_start, period_end, {expression} FROM cost"
            ).fetchall()
        finally:
            connection.close()
        self.assertEqual(len(rows), len(cases))
        for amount, start, end, sql_value in rows:
            expected = None if amount is None else monthly_run_rate(amount, start, end)
            self.assertEqual(sql_value, expected, (amount, start, end))


class LastMonthWindowTests(unittest.TestCase):
    def test_previous_calendar_month(self):
        self.assertEqual(last_month_window(date(2026, 9, 12)), (date(2026, 8, 1), date(2026, 8, 31)))
        self.assertEqual(last_month_window(date(2026, 3, 1)), (date(2026, 2, 1), date(2026, 2, 28)))
        self.assertEqual(last_month_window(date(2027, 1, 31)), (date(2026, 12, 1), date(2026, 12, 31)))


class OpportunityCostBasisTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "cost-basis.duckdb")
        self.database.init()
        seed(self.database)
        seed_last_month(self.database)

    def tearDown(self):
        self.temp.cleanup()

    def opportunities(self) -> dict:
        return self.database.opportunities(
            source="flux_intelligence", include_governance=True
        )

    def test_last_month_is_relative_to_the_latest_billed_day(self):
        # The M2D window ends 12 September, so last month is August.
        self.assertEqual(
            LastMonthCosts(self.database).window, (LAST_MONTH_START, LAST_MONTH_END)
        )

    def test_opportunity_names_m2d_last_month_and_run_rate(self):
        result = self.opportunities()
        self.assertEqual(result["total"], 1)
        item = result["items"][0]

        self.assertEqual(item["actualM2DCost"], MTD_AMOUNT)
        self.assertEqual(item["mtdPeriodStart"], PERIOD_START)
        self.assertEqual(item["mtdPeriodEnd"], PERIOD_END)
        self.assertEqual(item["actualLastMonthCost"], LAST_MONTH_ACTUAL)
        self.assertEqual(item["actualMonthlyCostRunRate"], FULL_MONTH)
        self.assertIn("calendar-month run rate", item["actualMonthlyCostBasis"])
        self.assertEqual(result["summary"]["costExposure"], FULL_MONTH)
        # The three figures are three different numbers on a partial month.
        self.assertNotEqual(item["actualM2DCost"], item["actualMonthlyCostRunRate"])
        self.assertNotEqual(item["actualM2DCost"], item["actualLastMonthCost"])

    def test_deprecated_aliases_carry_the_same_values(self):
        item = self.opportunities()["items"][0]
        self.assertEqual(item["actualMonthlyCost"], item["actualMonthlyCostRunRate"])
        self.assertEqual(item["mtdActualCost"], item["actualM2DCost"])
        # New names sit where the old ones did; aliases trail so Ask Flux's
        # first-80-keys bound keeps the meaningful names.
        keys = list(item)
        self.assertLess(keys.index("actualMonthlyCostRunRate"), keys.index("actualMonthlyCost"))
        self.assertLess(keys.index("actualM2DCost"), keys.index("mtdActualCost"))
        self.assertEqual(keys.index("actualLastMonthCost"), keys.index("actualM2DCost") + 1)

    def test_monthly_cost_reconciles_with_governed_savings(self):
        self.database.compute_opportunity_confidence(SNAPSHOT)
        self.database.compute_opportunity_valuation(SNAPSHOT)

        item = self.opportunities()["items"][0]

        self.assertEqual(item["valuationStatus"], "valued")
        self.assertEqual(item["monthlyGrossSavings"], FULL_MONTH)
        self.assertEqual(item["monthlyGrossSavings"], item["actualMonthlyCostRunRate"])

    def test_fleet_telemetry_names_all_three_figures(self):
        fleet = self.database.fleet_telemetry(resource_type="microsoft.compute/disks")

        self.assertEqual(fleet["returned"], 1)
        disk = fleet["items"][0]
        self.assertEqual(disk["actualMonthlyCostRunRate"], FULL_MONTH)
        self.assertEqual(disk["actualM2DCost"], MTD_AMOUNT)
        self.assertEqual(disk["actualLastMonthCost"], LAST_MONTH_ACTUAL)
        self.assertEqual(disk["mtdPeriodEnd"], PERIOD_END)
        self.assertEqual(disk["actualMonthlyCost"], FULL_MONTH)
        self.assertEqual(disk["mtdActualCost"], MTD_AMOUNT)

    def test_inventory_names_m2d_and_last_month_per_cost_type(self):
        item = self.database.inventory()["items"][0]
        self.assertEqual(item["estimatedM2DCost"], MTD_AMOUNT)
        self.assertEqual(item["amortizedM2DCost"], MTD_AMOUNT)
        self.assertEqual(item["estimatedLastMonthCost"], LAST_MONTH_ACTUAL)
        # AmortizedCost is one day short for August: no figure, not 90.00.
        self.assertIsNone(item["amortizedLastMonthCost"])
        self.assertEqual(item["estimatedMonthlyCost"], item["estimatedM2DCost"])
        self.assertEqual(item["amortizedMonthlyCost"], item["amortizedM2DCost"])

        exported = list(self.database.iter_inventory_export())
        self.assertEqual(exported[0]["estimatedLastMonthCost"], LAST_MONTH_ACTUAL)
        self.assertIsNone(exported[0]["amortizedLastMonthCost"])

    def test_overview_summary_is_month_to_date(self):
        summary = self.database.overview()["summary"]
        self.assertEqual(summary["estimatedM2DCost"], MTD_AMOUNT)
        self.assertEqual(summary["estimatedMonthlyCost"], MTD_AMOUNT)

    def test_remediation_package_values_savings_on_the_full_month(self):
        # 60 a month is above the disk's 40 month-to-date, below its 100 month.
        package = self.database.remediation_package(minimum_monthly_cost=60.0)

        self.assertEqual(
            [task["resource"]["diskName"] for task in package["tasks"]],
            ["disk-orphan"],
        )
        financials = package["tasks"][0]["financials"]
        self.assertEqual(financials["currentMonthlyCost"], FULL_MONTH)
        self.assertEqual(financials["estimatedMonthlySavings"], FULL_MONTH)
        self.assertEqual(financials["estimatedAnnualSavings"], FULL_MONTH * 12)
        self.assertEqual(financials["actualM2DCost"], MTD_AMOUNT)
        self.assertEqual(financials["actualLastMonthCost"], LAST_MONTH_ACTUAL)
        self.assertEqual(financials["mtdActualCost"], MTD_AMOUNT)

    def test_semantic_inventory_publishes_the_m2d_column(self):
        from api.semantic_layer import SemanticQuery, create_semantic_views

        with self.database.connect() as db:
            create_semantic_views(db)
            row = db.execute("SELECT estimated_m2d_cost FROM semantic_inventory").fetchone()
            self.assertEqual(row[0], None)  # enrichment column, not cost facts
            with self.assertRaises(duckdb.Error):
                db.execute("SELECT estimated_monthly_cost FROM semantic_inventory")
        result = self.database.run_semantic_query(
            SemanticQuery(model="inventory", measures=("estimated_m2d_cost",), dimensions=())
        )
        self.assertEqual([column["name"] for column in result["columns"]], ["estimated_m2d_cost"])


class UncoveredLastMonthTests(unittest.TestCase):
    def test_last_month_is_null_without_full_coverage(self):
        with TemporaryDirectory() as temp:
            database = FluxDatabase(Path(temp) / "uncovered.duckdb")
            database.init()
            seed(database)
            # No daily facts at all: nothing to sum, nothing to fake.
            item = database.opportunities(source="flux_intelligence", include_governance=True)["items"][0]
            self.assertIsNone(item["actualLastMonthCost"])
            self.assertEqual(item["actualM2DCost"], MTD_AMOUNT)
            # Thirty of thirty-one days is still not a month.
            database.store_daily_cost_scope(
                SNAPSHOT, SUBSCRIPTION, "ActualCost",
                [
                    {"usageDate": (LAST_MONTH_START + timedelta(days=offset)).isoformat(),
                     "resourceId": DISK_ID, "serviceName": "Storage",
                     "amount": DAILY_AMOUNT, "currency": "USD"}
                    for offset in range(30)
                ],
                start_date=LAST_MONTH_START, end_date=LAST_MONTH_START + timedelta(days=29),
            )
            item = database.opportunities(source="flux_intelligence", include_governance=True)["items"][0]
            self.assertIsNone(item["actualLastMonthCost"])
            self.assertIsNone(database.inventory()["items"][0]["estimatedLastMonthCost"])


class ExportHeaderTests(unittest.TestCase):
    def setUp(self):
        from api.auth import AuthService
        from api.config import Settings
        from api.main import app

        self.app = app
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "export.duckdb")
        self.database.init()
        seed(self.database)
        seed_last_month(self.database)
        self.original_auth = app.state.auth
        app.state.auth = AuthService(Settings(auth_mode="mock", allow_mock_auth=True))

    def tearDown(self):
        self.app.state.auth = self.original_auth
        self.temp.cleanup()

    def _get(self, mock_database, path: str):
        from fastapi.testclient import TestClient

        with patch("api.main.database", mock_database):
            response = TestClient(self.app, raise_server_exceptions=False).get(path)
        self.assertEqual(response.status_code, 200, response.text[:300])
        return list(csv.DictReader(StringIO(response.text.lstrip("﻿"))))

    def test_opportunity_export_headers_are_plain_labels(self):
        from unittest.mock import MagicMock

        result = self.database.opportunities(source="flux_intelligence", include_governance=True)
        mock_database = MagicMock()
        mock_database.opportunities.return_value = result
        rows = self._get(mock_database, "/api/opportunities/export?format=csv&source=flux_intelligence")

        self.assertEqual(len(rows), 1)
        header = list(rows[0].keys())
        for old in ("actualMonthlyCost", "mtdActualCost", "actualM2DCost", "actualLastMonthCost"):
            self.assertNotIn(old, header)
        for column in ("Actual cost (month to date)", "Actual cost (last month)",
                       "Actual monthly run rate", "mtdPeriodStart", "mtdPeriodEnd",
                       "actualMonthlyCostBasis"):
            self.assertIn(column, header)
        self.assertEqual(float(rows[0]["Actual cost (month to date)"]), MTD_AMOUNT)
        self.assertEqual(float(rows[0]["Actual cost (last month)"]), LAST_MONTH_ACTUAL)
        self.assertEqual(float(rows[0]["Actual monthly run rate"]), FULL_MONTH)
        self.assertEqual(rows[0]["mtdPeriodEnd"], PERIOD_END)

    def test_inventory_export_headers_are_plain_labels(self):
        from unittest.mock import MagicMock

        items = list(self.database.iter_inventory_export())
        mock_database = MagicMock()
        mock_database.iter_inventory_export.return_value = iter(items)
        rows = self._get(mock_database, "/api/inventory/export?format=csv")

        self.assertEqual(len(rows), 1)
        header = list(rows[0].keys())
        for old in ("mtdActualCost", "mtdAmortizedCost", "estimatedMonthlyCost", "amortizedMonthlyCost"):
            self.assertNotIn(old, header)
        for column in ("Actual cost (month to date)", "Actual cost (last month)",
                       "Amortized cost (month to date)", "Amortized cost (last month)"):
            self.assertIn(column, header)
        self.assertEqual(float(rows[0]["Actual cost (month to date)"]), MTD_AMOUNT)
        self.assertEqual(float(rows[0]["Actual cost (last month)"]), LAST_MONTH_ACTUAL)
        self.assertEqual(rows[0]["Amortized cost (last month)"], "")

    def test_export_labels_cover_every_renamed_column(self):
        self.assertEqual(EXPORT_LABELS["actualMonthlyCostRunRate"], "Actual monthly run rate")
        self.assertEqual(EXPORT_LABELS["estimatedLastMonthCost"], "Actual cost (last month)")


if __name__ == "__main__":
    unittest.main()

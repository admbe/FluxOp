from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from api.database import FluxDatabase


class CostAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = FluxDatabase(Path(self.temp.name) / "analysis.duckdb")
        self.db.init()
        self.db.save_integration({"name": "Azure", "enabled": True, "authMode": "managed_identity", "subscriptions": [
            {"subscriptionId": sub, "label": sub} for sub in ("one", "two", "three")
        ]})
        resources = [{"resourceId": f"/subscriptions/{sub}/resourcegroups/rg-{sub}/providers/test/vm", "name": f"vm-{sub}",
                      "subscriptionId": sub, "subscriptionName": sub, "resourceType": "test/vm", "resourceGroup": f"rg-{sub}", "region": "west" if sub == "one" else "east", "tags": {}}
                     for sub in ("one", "two", "three")]
        self.db.store_snapshot("snapshot", resources, costs=[], cost_scopes=[])
        for sub, multiplier in (("one", 1), ("two", 2), ("three", 4)):
            for basis in ("ActualCost", "AmortizedCost"):
                records = []
                for day in (1, 2):
                    for index in range(10):
                        records.append({"usageDate": f"2026-09-{day:02d}", "costType": basis, "subscriptionId": sub,
                                        "resourceId": resources[("one", "two", "three").index(sub)]["resourceId"],
                                        "serviceName": f"Service {index}", "currency": "USD", "amount": (index + 1) * multiplier if index != 9 else -2 * multiplier, "source": "test"})
                    records.append({"usageDate": f"2026-09-{day:02d}", "costType": basis, "subscriptionId": sub,
                                    "resourceId": "", "serviceName": "", "currency": "EUR", "amount": 9999, "source": "test"})
                self.db.store_daily_cost_scope(f"{sub}-{basis}", sub, basis, records, start_date=date(2026, 9, 1), end_date=date(2026, 9, 2))

    def report(self, **kwargs):
        return self.db.cost_report(cost_type="ActualCost", currency="USD", start_date=date(2026, 9, 1), end_date=date(2026, 9, 2), **kwargs)

    def test_multiscope_series_reconcile_and_keep_credits(self):
        result = self.report(subscription_ids=["ONE", "two"], group_by="service")
        self.assertEqual(result["summary"]["totalCost"], 258)
        self.assertAlmostEqual(sum(p["amount"] for p in result["groupedDaily"]), 258)
        self.assertEqual(len({p["id"] for p in result["groupedDaily"]}), 8)
        self.assertIn("__tail__", {p["id"] for p in result["groupedDaily"]})
        self.assertEqual({s["id"] for s in result["dataCoverage"]["scopes"]}, {"one", "two"})
        self.assertEqual(result["costTypeComparison"]["ActualCost"], 258)
        self.assertEqual(result["period"]["coverage"]["expectedScopeDays"], 4)

    def test_all_groupings_and_dimension_filters_share_the_same_scope(self):
        for group in ("service", "subscription", "resourceGroup", "region", "resource"):
            with self.subTest(group=group):
                result = self.report(subscription_ids=["one", "two"], resource_group="rg-one", region="west", group_by=group)
                self.assertEqual(result["summary"]["totalCost"], 86)
                self.assertEqual(result["costTypeComparison"]["ActualCost"], 86)
                self.assertAlmostEqual(sum(p["amount"] for p in result["groupedDaily"]), 86)
                self.assertIsNone(result["period"]["coverage"])

    def test_unmapped_filters_and_injection_are_literal(self):
        result = self.db.cost_report(cost_type="ActualCost", currency="EUR", subscription_ids=["one"], service_name="Unallocated", region="Global/unmapped", group_by="service", start_date=date(2026, 9, 1), end_date=date(2026, 9, 2))
        self.assertEqual(result["summary"]["totalCost"], 19998)
        empty = self.report(subscription_ids=["one') OR 1=1 --"], group_by="service")
        self.assertEqual(empty["summary"]["totalCost"], 0)
        self.assertEqual(empty["groupedDaily"], [])

    def test_empty_future_window_does_not_leak_comparison_totals(self):
        result = self.db.cost_report(cost_type="ActualCost", start_date=date(2027, 1, 1), end_date=date(2027, 1, 31), group_by="region")
        self.assertEqual(result["summary"]["totalCost"], 0)
        self.assertEqual(result["costTypeComparison"], {})
        self.assertEqual(result["groupedDaily"], [])

    def test_missing_currency_is_not_added_to_known_currencies(self):
        self.db.store_daily_cost_scope("unknown", "unknown", "ActualCost", [{
            "usageDate": "2026-09-01", "costType": "ActualCost", "subscriptionId": "unknown", "resourceId": "",
            "serviceName": "Unknown billing", "currency": "", "amount": 999999, "source": "test",
        }], start_date=date(2026, 9, 1), end_date=date(2026, 9, 2))
        result = self.db.cost_report(cost_type="ActualCost", start_date=date(2026, 9, 1), end_date=date(2026, 9, 2), group_by="service")
        self.assertEqual(result["summary"]["currency"], "")
        self.assertEqual(result["summary"]["totalCost"], 999999)
        self.assertEqual(sum(p["amount"] for p in result["groupedDaily"]), 999999)


class CostAnalysisRouteTests(unittest.TestCase):
    def test_repeated_subscription_query_and_group_validation(self):
        from fastapi.testclient import TestClient
        from api.main import app, database, require_reader
        previous = dict(app.dependency_overrides)
        self.addCleanup(lambda: (app.dependency_overrides.clear(), app.dependency_overrides.update(previous)))
        app.dependency_overrides[require_reader] = lambda: {}
        client = TestClient(app)
        with patch.object(database, "cost_report", return_value={}) as report:
            response = client.get("/api/reports/cost?subscriptionIds=one&subscriptionIds=two&groupBy=region&region=west&resourceGroup=rg-one")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(report.call_args.kwargs["subscription_ids"], ["one", "two"])
            self.assertEqual(report.call_args.kwargs["group_by"], "region")
            self.assertEqual(report.call_args.kwargs["resource_group"], "rg-one")
            self.assertEqual(client.get("/api/reports/cost?groupBy=arbitrary_sql").status_code, 422)

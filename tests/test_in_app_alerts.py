"""In-app alerts (api/in_app_alerts.py): digests over existing signals."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from api.in_app_alerts import collect_alerts


def anomaly(scope: str, *, severity: str = "medium", change: float = 150.0, review: str = "new") -> dict:
    return {
        "scopeType": "resource", "scopeId": scope, "evaluationDate": "2026-09-24",
        "evaluatedAt": "2026-09-25T06:00:00+00:00", "resourceName": scope.rsplit("/", 1)[-1],
        "serviceName": "Virtual Machines", "absoluteChange": change, "currency": "USD",
        "severity": severity, "reviewStatus": review,
    }


class FakeDatabase:
    def __init__(self, *, anomalies=(), sources=(), outlook=None, fail=()):
        self.anomalies = list(anomalies)
        self.sources = list(sources)
        self.outlook = outlook or {"fyBudget": None, "groups": []}
        self.fail = set(fail)

    def cost_anomalies(self, **kwargs):
        if "anomalies" in self.fail:
            raise RuntimeError("snapshot busy")
        self.anomaly_kwargs = kwargs
        return {"items": self.anomalies}

    def source_freshness(self):
        return self.sources

    def fiscal_year_outlook(self):
        if "budget" in self.fail:
            raise RuntimeError("outlook failed")
        return self.outlook


class InAppAlertTests(unittest.TestCase):
    def test_nothing_to_report_is_an_empty_list(self):
        result = collect_alerts(FakeDatabase(), latency_days=2)
        self.assertEqual(result["alerts"], [])
        self.assertEqual(result["errors"], [])

    def test_unreviewed_anomalies_become_one_digest(self):
        database = FakeDatabase(anomalies=[
            anomaly("/r/vm-a", severity="high", change=900),
            anomaly("/r/vm-b"),
            anomaly("/r/vm-c", review="acknowledged"),
        ])
        [alert] = collect_alerts(database, latency_days=2)["alerts"]
        self.assertEqual(alert["kind"], "anomaly")
        self.assertEqual(alert["severity"], "high")
        self.assertEqual(alert["title"], "2 new cost anomalies in the last 7 days")
        self.assertIn("vm-a +$900 a day", alert["detail"])
        self.assertIn("1 high, 1 medium", alert["detail"])
        self.assertEqual(alert["href"], "#/cost-anomalies?windowDays=7")
        self.assertEqual(database.anomaly_kwargs["latency_days"], 2)

    def test_digest_id_changes_only_when_the_set_changes(self):
        first = collect_alerts(FakeDatabase(anomalies=[anomaly("/r/a"), anomaly("/r/b")]), latency_days=0)
        reordered = collect_alerts(FakeDatabase(anomalies=[anomaly("/r/b"), anomaly("/r/a")]), latency_days=0)
        grown = collect_alerts(FakeDatabase(anomalies=[anomaly("/r/a"), anomaly("/r/b"), anomaly("/r/c")]), latency_days=0)
        self.assertEqual(first["alerts"][0]["id"], reordered["alerts"][0]["id"])
        self.assertNotEqual(first["alerts"][0]["id"], grown["alerts"][0]["id"])

    def test_stale_sources_say_why(self):
        database = FakeDatabase(sources=[
            {"source": "arg", "label": "Azure inventory", "health": "healthy"},
            {"source": "cost", "label": "Cost Management", "health": "stale", "observedAt": "2026-09-24T00:00:00Z",
             "ageHours": 50, "staleAfterHours": 36, "lastAttemptMessage": "Throttled (429)", "retainedLastGood": True},
            {"source": "lm", "label": "LogicMonitor", "health": "degraded", "observedAt": None, "ageHours": None},
        ])
        alerts = collect_alerts(database, latency_days=0)["alerts"]
        by_title = {alert["title"]: alert for alert in alerts}
        self.assertEqual(set(by_title), {"Cost Management is not current", "LogicMonitor is not current"})
        self.assertEqual(by_title["Cost Management is not current"]["detail"], "Throttled (429) Showing the last good data.")
        self.assertEqual(by_title["LogicMonitor is not current"]["severity"], "high")
        self.assertEqual(by_title["LogicMonitor is not current"]["detail"], "No data has been collected yet.")
        self.assertEqual(alerts[0]["title"], "LogicMonitor is not current")  # high first

    def test_budget_overruns_for_the_estate_and_each_group(self):
        database = FakeDatabase(outlook={
            "currency": "USD", "fyBudget": 1_535_004, "fyVarianceVsBudget": 719_400.0,
            "groups": [
                {"id": "us", "name": "US", "currency": "USD", "annualBudget": 785_000, "fyTotal": 1_500_000, "variance": 715_000},
                {"id": "intl", "name": "INTL", "currency": "USD", "annualBudget": 750_000, "fyTotal": 607_000, "variance": -143_000},
                {"id": "new", "name": "New", "currency": "USD", "annualBudget": 10, "fyTotal": None, "variance": None},
            ],
        })
        alerts = collect_alerts(database, latency_days=0)["alerts"]
        titles = [alert["title"] for alert in alerts]
        self.assertEqual(titles, [
            "Projected $719,400 over the fiscal-year budget",
            "US projected $715,000 over budget",
        ])
        self.assertEqual(alerts[0]["href"], "#/reports?tab=planning")

    def test_no_budget_configured_means_no_budget_alert(self):
        database = FakeDatabase(outlook={"fyBudget": 0, "fyVarianceVsBudget": None, "groups": []})
        self.assertEqual(collect_alerts(database, latency_days=0)["alerts"], [])

    def test_a_failing_kind_is_reported_and_the_rest_still_arrive(self):
        database = FakeDatabase(
            sources=[{"source": "cost", "label": "Cost Management", "health": "stale", "lastAttemptMessage": "x"}],
            fail={"anomalies", "budget"},
        )
        with self.assertLogs("api.in_app_alerts", level="WARNING"):
            result = collect_alerts(database, latency_days=0)
        self.assertEqual([alert["kind"] for alert in result["alerts"]], ["stale-source"])
        self.assertEqual(result["errors"], ["budget: RuntimeError", "anomalies: RuntimeError"])

    def test_no_snapshot_yet_is_one_info_line_per_kind_without_a_traceback(self):
        from api.database import SnapshotUnavailableError

        class Booting(FakeDatabase):
            def cost_anomalies(self, **kwargs):
                raise SnapshotUnavailableError()

            def source_freshness(self):
                raise SnapshotUnavailableError()

        with self.assertLogs("api.in_app_alerts", level="INFO") as logs:
            result = collect_alerts(Booting(), latency_days=2)
        self.assertEqual(
            result["errors"],
            ["anomalies: SnapshotUnavailableError", "sources: SnapshotUnavailableError"],
        )
        self.assertEqual([record.levelname for record in logs.records], ["INFO", "INFO"])
        self.assertTrue(all(record.exc_info is None for record in logs.records))

    def test_route_returns_the_digest(self):
        from fastapi.testclient import TestClient

        from api.auth import AuthService
        from api.config import Settings
        from api.main import app

        original_auth = app.state.auth
        app.state.auth = AuthService(Settings(auth_mode="mock", allow_mock_auth=True))
        self.addCleanup(setattr, app.state, "auth", original_auth)
        database = FakeDatabase(anomalies=[anomaly("/r/vm-a")])
        with patch("api.main.database", database):
            response = TestClient(app, raise_server_exceptions=False).get("/api/alerts")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(len(body["alerts"]), 1)
        self.assertEqual(body["errors"], [])


if __name__ == "__main__":
    unittest.main()

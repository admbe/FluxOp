"""SQL PaaS utilization: classification, pool candidates, runway, provider."""

import unittest
from datetime import datetime, timedelta, timezone

from api.sql_paas_metrics import (
    KIND_CONFIG,
    classify_database,
    pool_candidates,
    runway_label,
    storage_runway,
    SqlPaaSMetricsProvider,
)


def _stats(cpu=None, read=None, write=None, dtu=None, workers=None, coverage=100.0):
    def point(value):
        return {"p95": value, "average": value, "coveragePercent": coverage} if value is not None else {}
    return {
        "cpu_percent": point(cpu),
        "physical_data_read_percent": point(read),
        "log_write_percent": point(write),
        "dtu_consumption_percent": point(dtu),
        "workers_percent": point(workers),
    }


class ClassifyTests(unittest.TestCase):
    def test_idle_database(self):
        result = classify_database(_stats(cpu=2.0, read=1.0, write=0.5, dtu=3.0))
        self.assertEqual(result["status"], "idle")

    def test_hot_cpu(self):
        result = classify_database(_stats(cpu=85.0, read=10.0, write=5.0))
        self.assertEqual(result["status"], "hot")

    def test_hot_workers(self):
        result = classify_database(_stats(cpu=30.0, workers=90.0))
        self.assertEqual(result["status"], "hot")

    def test_low_band(self):
        result = classify_database(_stats(cpu=12.0, read=3.0, write=2.0))
        self.assertEqual(result["status"], "low")

    def test_balanced(self):
        result = classify_database(_stats(cpu=45.0, read=10.0, write=8.0, dtu=40.0))
        self.assertEqual(result["status"], "balanced")

    def test_thin_coverage_is_unknown(self):
        thin = {
            name: {**point, "coveragePercent": 10.0}
            for name, point in _stats(cpu=1.0).items()
        }
        self.assertEqual(classify_database(thin)["status"], "unknown")

    def test_empty_is_unknown(self):
        self.assertEqual(classify_database({})["status"], "unknown")


class PoolCandidateTests(unittest.TestCase):
    def _db(self, name, server, status="idle", edition="GeneralPurpose", dtu=4.0, pool=False):
        return {
            "databaseName": name, "resourceId": f"/db/{name}", "serverId": server,
            "serverName": server, "edition": edition, "inPool": pool,
            "status": status, "dtuP95": dtu,
        }

    def test_two_idle_same_server_is_candidate(self):
        candidates = pool_candidates([
            self._db("a", "srv1"), self._db("b", "srv1"), self._db("c", "srv2"),
        ])
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["databaseCount"], 2)
        self.assertAlmostEqual(candidates[0]["combinedDtuP95"], 8.0)

    def test_hot_and_hyperscale_never_group(self):
        candidates = pool_candidates([
            self._db("a", "srv1", status="hot"),
            self._db("b", "srv1", status="balanced"),
            self._db("c", "srv1", edition="Hyperscale"),
            self._db("d", "srv1", pool=True),
        ])
        self.assertEqual(candidates, [])


class RunwayTests(unittest.TestCase):
    def test_rising_projects(self):
        values = [40.0 + day * 2.0 for day in range(14)]
        result = storage_runway(values, [float(day) for day in range(14)])
        self.assertAlmostEqual(result["slopePctPerDay"], 2.0, places=2)
        self.assertIsNotNone(result["daysToFull"])
        self.assertEqual(runway_label(result), "breaching")

    def test_falling_has_no_date(self):
        values = [80.0 - day for day in range(14)]
        result = storage_runway(values, [float(day) for day in range(14)])
        self.assertLess(result["slopePctPerDay"], 0)
        self.assertIsNone(result["daysToFull"])
        self.assertEqual(runway_label(result), "falling")

    def test_few_points_unknown(self):
        result = storage_runway([50.0], [0.0])
        self.assertIsNone(result["daysToFull"])
        self.assertEqual(runway_label(result), "unknown")

    def test_legs_sum_note(self):
        self.assertEqual(set(KIND_CONFIG), {"database", "elasticPool", "managedInstance"})


class FakeCredential:
    def get_token(self, scope):
        class Token:
            token = "fake"
        return Token()


def _metric_block(name, values, start):
    return {
        "name": {"value": name},
        "unit": "Percent",
        "timeseries": [
            {
                "data": [
                    {"timeStamp": (start + timedelta(hours=index)).isoformat(), "average": value}
                    for index, value in enumerate(values)
                ]
            }
        ],
    }


class ProviderTests(unittest.TestCase):
    def test_batches_group_by_namespace(self):
        resources = [
            {"resourceId": "/db/a", "subscriptionId": "sub", "region": "West US 3", "kind": "database"},
            {"resourceId": "/mi/b", "subscriptionId": "sub", "region": "West US 3", "kind": "managedInstance"},
        ]
        batches = SqlPaaSMetricsProvider(FakeCredential(), "https://management.azure.com")._batches(resources)
        self.assertEqual(len(batches), 2)
        namespaces = {batch[2] for batch in batches}
        self.assertIn("Microsoft.Sql/servers/databases", namespaces)
        self.assertIn("Microsoft.Sql/managedInstances", namespaces)

    def test_storage_lineage_carries_runway(self):
        provider = SqlPaaSMetricsProvider(FakeCredential(), "https://management.azure.com", days=14)
        start = datetime.now(timezone.utc) - timedelta(days=14)
        values = [50.0 + index * 0.2 for index in range(24)]
        summaries = provider._summaries(
            "/db/a", "database", [_metric_block("storage_percent", values, start)], start,
            start + timedelta(days=14),
        )
        self.assertEqual(len(summaries), 1)
        runway = summaries[0]["lineage"]["runway"]
        self.assertGreater(runway["slopePctPerDay"], 0)
        self.assertIsNotNone(runway["daysToFull"])


if __name__ == "__main__":
    unittest.main()

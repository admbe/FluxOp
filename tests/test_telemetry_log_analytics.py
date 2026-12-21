"""Log Analytics guest memory: query parsing, formulas, windows, reconciliation, failure."""

import dataclasses
import json
import re
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from api.config import settings as base_settings
from api.database import FluxDatabase
from api.telemetry import TelemetryError
from api.telemetry_log_analytics import (
    FORMULA_COMMITTED,
    FORMULA_LINUX,
    FORMULA_SKU,
    LogAnalyticsQueryProvider,
    StaticSkuMemoryResolver,
    VmSkuMemoryResolver,
    build_query,
    build_samples,
    memory_used_percent,
    parse_rows,
    parse_sku_catalog,
    plan_windows,
    run_log_analytics_memory_sync,
)

VM_ID = (
    "/subscriptions/sub/resourceGroups/rg/providers/"
    "microsoft.compute/virtualMachines/vm-win"
).lower()
LINUX_ID = (
    "/subscriptions/sub/resourceGroups/rg/providers/"
    "microsoft.compute/virtualMachines/vm-linux"
).lower()
COLUMNS = [
    {"name": "Bucket", "type": "datetime"},
    {"name": "ResourceId", "type": "string"},
    {"name": "AvailableMB", "type": "real"},
    {"name": "CommittedPct", "type": "real"},
    {"name": "UsedPct", "type": "real"},
    {"name": "Samples", "type": "long"},
]


def payload(rows):
    return {"tables": [{"name": "PrimaryResult", "columns": COLUMNS, "rows": rows}]}


class Credential:
    def __init__(self):
        self.scopes = []

    def get_token(self, scope):
        self.scopes.append(scope)
        return type("Token", (), {"token": "test-token"})()


class QueryParsingTests(unittest.TestCase):
    def test_query_provider_uses_workspace_endpoint_and_token_audience(self):
        credential = Credential()
        response = payload(
            [
                ["2026-09-12T10:00:00.0000000Z", VM_ID, 4096.0, 61.0, None, 5],
                ["2026-09-12T10:05:00Z", LINUX_ID, None, None, 37.5, 5],
                ["2026-09-12T10:05:00Z", "", 1.0, 1.0, 1.0, 1],
            ]
        )
        with patch(
            "api.telemetry_log_analytics._request_json", return_value=response
        ) as request:
            provider = LogAnalyticsQueryProvider(credential, "workspace-guid")
            start = datetime(2026, 9, 12, 10, 0, tzinfo=timezone.utc)
            rows = parse_rows(provider.query(build_query(start, start + timedelta(hours=1))))

        self.assertEqual(credential.scopes, ["https://api.loganalytics.io/.default"])
        http_request = request.call_args.args[0]
        self.assertEqual(http_request.method, "POST")
        self.assertIn("/v1/workspaces/workspace-guid/query", http_request.full_url)
        self.assertEqual(http_request.get_header("Authorization"), "Bearer test-token")
        kql = json.loads(http_request.data)["query"]
        self.assertTrue(kql.startswith("Perf"))
        self.assertIn("TimeGenerated >= datetime(2026-09-12T10:00:00Z)", kql)
        self.assertIn("TimeGenerated < datetime(2026-09-12T11:00:00Z)", kql)
        self.assertIn('ObjectName in ("Memory", "Arbeitsspeicher")', kql)
        self.assertIn('CounterName == "% Used Memory", "used_pct"', kql)
        self.assertIn('"Available MBytes"', kql)
        self.assertIn("bin(TimeGenerated, 5m)", kql)
        self.assertIn("tolower(_ResourceId)", kql)

        # The blank resource id row is dropped; seven-digit fractions parse.
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["resourceId"], VM_ID)
        self.assertEqual(rows[0]["bucket"], datetime(2026, 9, 12, 10, 0, tzinfo=timezone.utc))
        self.assertEqual(rows[0]["availableMb"], 4096.0)
        self.assertEqual(rows[0]["committedPct"], 61.0)
        self.assertIsNone(rows[0]["usedPct"])
        self.assertEqual(rows[1]["usedPct"], 37.5)
        self.assertEqual(rows[1]["samples"], 5)

    def test_unexpected_columns_raise(self):
        with self.assertRaises(TelemetryError):
            parse_rows({"tables": [{"columns": [{"name": "Other"}], "rows": []}]})
        self.assertEqual(parse_rows({"tables": []}), [])


class FormulaTests(unittest.TestCase):
    def test_windows_uses_available_mbytes_over_sku_memory(self):
        row = {"availableMb": 4096.0, "committedPct": 61.0, "usedPct": None}
        self.assertEqual(memory_used_percent(row, 16384.0), (75.0, FORMULA_SKU))

    def test_linux_used_memory_is_direct(self):
        row = {"availableMb": 900.0, "committedPct": None, "usedPct": 42.5}
        self.assertEqual(memory_used_percent(row, 16384.0), (42.5, FORMULA_LINUX))
        self.assertEqual(memory_used_percent(row, None), (42.5, FORMULA_LINUX))

    def test_committed_bytes_is_only_a_fallback(self):
        row = {"availableMb": 4096.0, "committedPct": 61.0, "usedPct": None}
        self.assertEqual(memory_used_percent(row, None), (61.0, FORMULA_COMMITTED))
        self.assertIsNone(
            memory_used_percent({"availableMb": None, "committedPct": None, "usedPct": None}, 1.0)
        )

    def test_samples_carry_formula_and_sku_lineage(self):
        rows = [
            {"resourceId": VM_ID, "bucket": datetime(2026, 9, 12, tzinfo=timezone.utc),
             "availableMb": 2048.0, "committedPct": 70.0, "usedPct": None, "samples": 5},
            {"resourceId": LINUX_ID, "bucket": datetime(2026, 9, 12, tzinfo=timezone.utc),
             "availableMb": None, "committedPct": None, "usedPct": 30.0, "samples": 5},
            {"resourceId": "/subscriptions/sub/unknown", "bucket": datetime(2026, 9, 12, tzinfo=timezone.utc),
             "availableMb": 1.0, "committedPct": 1.0, "usedPct": None, "samples": 5},
        ]
        targets = {
            VM_ID: {"resourceId": VM_ID, "subscriptionId": "sub", "region": "westus3", "sku": "Standard_D2s_v5"},
            LINUX_ID: {"resourceId": LINUX_ID, "subscriptionId": "sub", "region": "westus3", "sku": "Standard_B2s"},
        }
        samples, outcomes = build_samples(
            rows, targets, StaticSkuMemoryResolver({"Standard_D2s_v5": 8192}), workspace_id="ws"
        )
        self.assertEqual(len(samples), 2)
        windows = samples[0]
        self.assertEqual(windows["source"], "log_analytics")
        self.assertEqual(windows["metric"], "Memory Used Percentage")
        self.assertEqual(windows["value"], 75.0)
        self.assertEqual(windows["lineage"]["formula"], FORMULA_SKU)
        self.assertEqual(windows["lineage"]["skuMemoryMb"], 8192.0)
        self.assertEqual(samples[1]["lineage"]["formula"], FORMULA_LINUX)
        self.assertEqual(outcomes[VM_ID]["formulas"][FORMULA_SKU], 1)
        self.assertNotIn("/subscriptions/sub/unknown", outcomes)

    def test_sku_catalog_parsing_and_resolver_cache(self):
        catalog = {
            "value": [
                {"resourceType": "virtualMachines", "name": "Standard_D4s_v5",
                 "capabilities": [{"name": "vCPUs", "value": "4"}, {"name": "MemoryGB", "value": "16"}]},
                {"resourceType": "disks", "name": "Premium_LRS",
                 "capabilities": [{"name": "MemoryGB", "value": "99"}]},
            ]
        }
        self.assertEqual(parse_sku_catalog(catalog), {"standard_d4s_v5": 16384.0})

        credential = Credential()
        with patch("api.telemetry_log_analytics._request_json", return_value=catalog) as request:
            resolver = VmSkuMemoryResolver(credential, "https://management.azure.com")
            self.assertEqual(resolver.memory_mb("sub", "West US 3", "standard_d4s_v5"), 16384.0)
            self.assertIsNone(resolver.memory_mb("sub", "westus3", "Standard_E8s_v5"))
        self.assertEqual(request.call_count, 1)
        self.assertEqual(credential.scopes, ["https://management.azure.com/.default"])
        url = request.call_args.args[0].full_url
        self.assertIn("/subscriptions/sub/providers/Microsoft.Compute/skus?", url)
        self.assertIn("location+eq+%27westus3%27", url)

        with patch("api.telemetry_log_analytics._request_json", side_effect=TelemetryError("HTTP 403")):
            failing = VmSkuMemoryResolver(Credential())
            self.assertIsNone(failing.memory_mb("sub", "westus3", "Standard_D4s_v5"))
            self.assertIsNone(failing.memory_mb("sub", "westus3", "Standard_D4s_v5"))
        self.assertEqual(list(failing.errors), [("sub", "westus3")])


class WindowTests(unittest.TestCase):
    now = datetime(2026, 9, 13, 12, 37, 42, tzinfo=timezone.utc)

    def test_first_run_backfills_in_daily_chunks(self):
        windows = plan_windows(None, self.now, backfill_days=14, maximum_hours=26, chunk_hours=24)
        self.assertEqual(len(windows), 14)
        self.assertEqual(windows[0][0], self.now.replace(minute=35, second=0, microsecond=0) - timedelta(days=14))
        self.assertEqual(windows[-1][1], self.now.replace(minute=35, second=0, microsecond=0))
        for (start, end), (next_start, _next_end) in zip(windows, windows[1:]):
            self.assertEqual(end - start, timedelta(hours=24))
            self.assertEqual(end, next_start)

    def test_incremental_window_resumes_at_checkpoint(self):
        checkpoint = self.now - timedelta(hours=6, minutes=2)
        windows = plan_windows(checkpoint, self.now, maximum_hours=26)
        self.assertEqual(
            windows,
            [(datetime(2026, 9, 13, 6, 35, tzinfo=timezone.utc), datetime(2026, 9, 13, 12, 35, tzinfo=timezone.utc))],
        )

    def test_stale_checkpoint_is_capped_per_run(self):
        checkpoint = self.now - timedelta(days=5)
        [(start, end)] = plan_windows(checkpoint, self.now, maximum_hours=26)
        self.assertEqual(end - start, timedelta(hours=26))
        self.assertEqual(plan_windows(self.now, self.now), [])
        naive = (self.now - timedelta(hours=1)).replace(tzinfo=None)
        self.assertEqual(plan_windows(naive, self.now)[0][0].tzinfo, timezone.utc)


def seed_estate(database, sku="Standard_D4s_v5"):
    database.init()
    database.store_snapshot(
        "inventory",
        [
            {
                "resourceId": VM_ID,
                "name": "vm-win",
                "resourceType": "microsoft.compute/virtualmachines",
                "subscriptionId": "sub",
                "subscriptionName": "Production",
                "resourceGroup": "rg",
                "region": "westus3",
                "sku": sku,
            }
        ],
    )
    # Materializes advisor_recommendations_current and friends, which
    # compute_rightsizing_recommendations joins even when Advisor is empty.
    database.refresh_current_views()


def summary(source, metric, p95, maximum, start, end, coverage=100.0, unit="Percent"):
    return {
        "resourceId": VM_ID,
        "source": source,
        "metric": metric,
        "unit": unit,
        "windowStart": start,
        "windowEnd": end,
        "sampleCount": 336,
        "coveragePercent": coverage,
        "average": p95 / 2,
        "p95": p95,
        "maximum": maximum,
        "lastValue": p95,
        "lastObservedAt": end,
    }


class ReconciliationTests(unittest.TestCase):
    start = datetime(2026, 8, 30, tzinfo=timezone.utc)
    end = datetime(2026, 9, 13, tzinfo=timezone.utc)

    def _seed_cpu_only_azure_monitor(self, database):
        run_id = database.start_telemetry_run("azure_monitor", "test")
        database.store_telemetry_summaries(
            run_id,
            [
                summary("azure_monitor", "Percentage CPU", 3, 10, self.start, self.end),
                summary("azure_monitor", "Network In Total", 1_000_000, 2_000_000, self.start, self.end, unit="Bytes"),
                summary("azure_monitor", "Network Out Total", 2_000_000, 3_000_000, self.start, self.end, unit="Bytes"),
            ],
        )
        database.store_telemetry_attempts(
            run_id,
            [{"resourceId": VM_ID, "source": "azure_monitor", "status": "covered", "metricCount": 3, "message": "ok"}],
        )
        database.finish_telemetry_run(run_id, "succeeded", 1, "ok")

    def _seed_guest_memory(self, database, coverage):
        run_id = database.start_telemetry_run("log_analytics", "test")
        database.store_telemetry_summaries(
            run_id,
            [summary("log_analytics", "Memory Used Percentage", 45, 60, self.start, self.end, coverage=coverage)],
        )
        database.finish_telemetry_run(run_id, "succeeded", 1, "ok")
        return run_id

    def test_azure_monitor_cpu_plus_log_analytics_memory_is_a_candidate(self):
        with TemporaryDirectory() as temp:
            database = FluxDatabase(Path(temp) / "reconcile.duckdb")
            seed_estate(database)
            self._seed_cpu_only_azure_monitor(database)

            # Without guest memory the VM is stuck at partial_telemetry.
            database.compute_rightsizing_recommendations("pre-run")
            before = database.resource_telemetry(VM_ID)["rightsizingAssessment"]
            self.assertEqual(before["status"], "partial_telemetry")

            run_id = self._seed_guest_memory(database, coverage=96.0)
            self.assertEqual(database.compute_rightsizing_recommendations(run_id), 1)
            item = database.rightsizing_recommendations(status="candidate")["items"][0]
            self.assertEqual(item["kind"], "shutdown")
            self.assertEqual(item["memoryP95"], 45.0)
            self.assertEqual(item["telemetrySource"], "azure_monitor+log_analytics")
            self.assertTrue(item["evidence"]["logAnalyticsMemoryUsed"])
            self.assertEqual(item["evidence"]["sourcesUsed"], ["azure_monitor", "log_analytics"])
            self.assertEqual(item["evidence"]["memorySources"], ["log_analytics"])
            self.assertIn("log_analytics", item["evidence"]["sourceEvidence"])
            # CPU disagreement is untouched: one CPU source, zero delta.
            self.assertEqual(item["evidence"]["cpuP95Delta"], 0)
            detail = database.resource_telemetry(VM_ID)["rightsizingAssessment"]
            self.assertIn("memory p95 is 45.0% from Log Analytics guest memory", detail["reason"])
            self.assertEqual(database.telemetry_status()["logAnalyticsMetricCovered"], 1)
            self.assertEqual(database.telemetry_status()["bySubscription"][0]["logAnalyticsCovered"], 1)

    def test_dual_cpu_source_windows_minutes_apart_still_classify(self):
        # Azure Monitor summary ends 10:00, LogicMonitor's ends 10:20, both
        # 14 days long. On main the intersected window truncated to 13 days
        # and the VM never left warming_up.
        azure_end = datetime(2026, 9, 13, 10, 0, tzinfo=timezone.utc)
        lm_end = azure_end + timedelta(minutes=20)
        with TemporaryDirectory() as temp:
            database = FluxDatabase(Path(temp) / "skew.duckdb")
            seed_estate(database)
            azure_run = database.start_telemetry_run("azure_monitor", "test")
            database.store_telemetry_summaries(
                azure_run,
                [
                    summary("azure_monitor", "Percentage CPU", 3, 10, azure_end - timedelta(days=14), azure_end),
                    summary("azure_monitor", "Network In Total", 1_000_000, 2_000_000, azure_end - timedelta(days=14), azure_end, unit="Bytes"),
                    summary("azure_monitor", "Network Out Total", 2_000_000, 3_000_000, azure_end - timedelta(days=14), azure_end, unit="Bytes"),
                ],
            )
            database.finish_telemetry_run(azure_run, "succeeded", 1, "ok")
            lm_run = database.start_telemetry_run("logicmonitor", "test")
            database.store_telemetry_summaries(
                lm_run,
                [
                    summary("logicmonitor", "Percentage CPU", 4, 12, lm_end - timedelta(days=14), lm_end),
                    summary("logicmonitor", "Memory Used Percentage", 40, 55, lm_end - timedelta(days=14), lm_end),
                    summary("logicmonitor", "Network In Total", 1_000_000, 2_000_000, lm_end - timedelta(days=14), lm_end, unit="Bytes"),
                    summary("logicmonitor", "Network Out Total", 2_000_000, 3_000_000, lm_end - timedelta(days=14), lm_end, unit="Bytes"),
                ],
            )
            database.finish_telemetry_run(lm_run, "succeeded", 1, "ok")

            self.assertEqual(database.compute_rightsizing_recommendations(lm_run), 1)
            assessment = database.resource_telemetry(VM_ID)["rightsizingAssessment"]
            self.assertEqual(assessment["telemetrySource"], "azure_monitor+logicmonitor")
            self.assertEqual(assessment["evidenceWindowDays"], 14)
            # Past the window gate (main: warming_up, 13 days). Memory is
            # still incomplete under the every-CPU-source rule because Azure
            # Monitor carries none, which is exactly what guest memory fills.
            self.assertEqual(assessment["status"], "partial_telemetry")
            self.assertIn("memory evidence is required", assessment["reason"])

            guest_run = self._seed_guest_memory(database, coverage=96.0)
            database.compute_rightsizing_recommendations(guest_run)
            assessment = database.resource_telemetry(VM_ID)["rightsizingAssessment"]
            self.assertEqual(assessment["status"], "candidate")
            self.assertEqual(assessment["kind"], "shutdown")
            self.assertEqual(assessment["evidenceWindowDays"], 14)
            self.assertEqual(
                assessment["telemetrySource"], "azure_monitor+logicmonitor+log_analytics"
            )

    def test_guest_memory_below_coverage_threshold_stays_partial(self):
        with TemporaryDirectory() as temp:
            database = FluxDatabase(Path(temp) / "warming.duckdb")
            seed_estate(database)
            self._seed_cpu_only_azure_monitor(database)
            run_id = self._seed_guest_memory(database, coverage=30.0)
            database.compute_rightsizing_recommendations(run_id, minimum_coverage_percent=70)
            assessment = database.resource_telemetry(VM_ID)["rightsizingAssessment"]
            self.assertEqual(assessment["status"], "partial_telemetry")
            self.assertEqual(assessment["telemetrySource"], "azure_monitor")
            self.assertFalse(assessment["evidence"]["logAnalyticsMemoryUsed"])
            self.assertEqual(assessment["evidence"]["logAnalyticsMemory"]["status"], "warming_up")
            self.assertEqual(assessment["evidence"]["logAnalyticsMemory"]["coveragePercent"], 30.0)


_WINDOW = re.compile(r"datetime\((\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})Z\)")


class FakeProvider:
    """Answers each window with one Windows VM at 4096 MB available every 5 minutes."""

    def __init__(self, failures=()):
        self.workspace_id = "ws-test"
        self.queries = []
        self.failures = list(failures)

    def query(self, kql):
        self.queries.append(kql)
        if self.failures:
            raise self.failures.pop(0)
        start_text, end_text = _WINDOW.findall(kql)
        start = datetime.fromisoformat(start_text).replace(tzinfo=timezone.utc)
        end = datetime.fromisoformat(end_text).replace(tzinfo=timezone.utc)
        rows = []
        cursor = start
        while cursor < end:
            rows.append([cursor.strftime("%Y-%m-%dT%H:%M:%S.0000000Z"), VM_ID, 4096.0, 61.0, None, 5])
            cursor += timedelta(minutes=5)
        return payload(rows)


def job_settings(temp):
    return dataclasses.replace(
        base_settings,
        database_path=Path(temp) / "job.duckdb",
        log_analytics_workspace_id="ws-test",
        log_analytics_backfill_days=14,
        log_analytics_maximum_window_hours=26,
        log_analytics_chunk_hours=24,
    )


def checkpoint(database):
    with database.connect(read_only=True) as db:
        return db.execute(
            "SELECT collected_through, status FROM telemetry_collection_checkpoints "
            "WHERE source = 'log_analytics'"
        ).fetchone()


class JobTests(unittest.TestCase):
    def test_disabled_without_workspace_id(self):
        with TemporaryDirectory() as temp:
            database = FluxDatabase(Path(temp) / "off.duckdb")
            settings = dataclasses.replace(job_settings(temp), log_analytics_workspace_id="")
            self.assertEqual(run_log_analytics_memory_sync(database, settings, Credential), 0)

    def test_backfill_then_forbidden_run_keeps_last_good_data(self):
        with TemporaryDirectory() as temp:
            database = FluxDatabase(Path(temp) / "job.duckdb")
            seed_estate(database)
            settings = job_settings(temp)
            provider = FakeProvider()
            resolver = StaticSkuMemoryResolver({"Standard_D4s_v5": 16384})

            exit_code = run_log_analytics_memory_sync(
                database,
                settings,
                Credential,
                provider_factory=lambda _credential, _workspace: provider,
                resolver_factory=lambda _credential: resolver,
            )
            self.assertEqual(exit_code, 0)
            # First run: the whole 14-day backfill in 24-hour chunks.
            self.assertEqual(len(provider.queries), 14)
            first_checkpoint = checkpoint(database)
            self.assertEqual(first_checkpoint[1], "succeeded")
            status = database.telemetry_status()
            self.assertEqual(status["logAnalyticsMetricCovered"], 1)
            self.assertIsNotNone(status["logAnalyticsCollectedThrough"])
            run = next(item for item in status["runs"] if item["source"] == "log_analytics")
            self.assertEqual(run["status"], "succeeded")
            self.assertIn("100 - Available MBytes / SKU memory", run["message"])
            detail = database.resource_telemetry(VM_ID)
            self.assertEqual(detail["logAnalyticsAttempt"]["status"], "covered")
            metric = next(item for item in detail["metrics"] if item["source"] == "log_analytics")
            self.assertEqual(metric["metric"], "Memory Used Percentage")
            self.assertAlmostEqual(metric["p95"], 75.0)
            self.assertGreaterEqual(metric["coveragePercent"], 99.0)
            self.assertEqual(metric["lineage"]["formulas"], [FORMULA_SKU])
            self.assertEqual(metric["lineage"]["skuMemoryMb"], 16384.0)
            with database.connect(read_only=True) as db:
                sample_count = db.execute(
                    "SELECT count(*) FROM telemetry_metric_samples WHERE source = 'log_analytics'"
                ).fetchone()[0]
            self.assertEqual(sample_count, 14 * 288)

            # Second run, six hours later: the workspace answers 403. The run
            # is recorded as failed, nothing is queried past the failure, and
            # the previous summaries, attempts and checkpoint stay current.
            later = datetime.now(timezone.utc) + timedelta(hours=6)
            provider.failures = [TelemetryError("HTTP 403: Forbidden")]
            with patch("api.database.utc_now", return_value=later):
                exit_code = run_log_analytics_memory_sync(
                    database,
                    settings,
                    Credential,
                    provider_factory=lambda _credential, _workspace: provider,
                    resolver_factory=lambda _credential: resolver,
                )
            self.assertEqual(exit_code, 1)
            status = database.telemetry_status()
            run = next(item for item in status["runs"] if item["source"] == "log_analytics")
            self.assertEqual(run["status"], "failed")
            self.assertIn("HTTP 403", run["message"])
            self.assertEqual(status["logAnalyticsMetricCovered"], 1)
            self.assertEqual(checkpoint(database), first_checkpoint)
            self.assertEqual(
                database.resource_telemetry(VM_ID)["logAnalyticsAttempt"]["status"], "covered"
            )

            # Third run resumes from the checkpoint with a single window.
            queries_before = len(provider.queries)
            with patch("api.database.utc_now", return_value=later):
                self.assertEqual(
                    run_log_analytics_memory_sync(
                        database,
                        settings,
                        Credential,
                        provider_factory=lambda _credential, _workspace: provider,
                        resolver_factory=lambda _credential: resolver,
                    ),
                    0,
                )
            self.assertEqual(len(provider.queries) - queries_before, 1)
            start_text, end_text = _WINDOW.findall(provider.queries[-1])
            self.assertEqual(datetime.fromisoformat(start_text).replace(tzinfo=timezone.utc), first_checkpoint[0].astimezone(timezone.utc))
            # Six hours plus at most one 5-minute bucket of clock drift
            # between the two runs' floor_bucket(now) values.
            span = datetime.fromisoformat(end_text) - datetime.fromisoformat(start_text)
            self.assertGreaterEqual(span, timedelta(hours=6))
            self.assertLessEqual(span, timedelta(hours=6, minutes=5))
            self.assertEqual(checkpoint(database)[0].astimezone(timezone.utc), datetime.fromisoformat(end_text).replace(tzinfo=timezone.utc))


if __name__ == "__main__":
    unittest.main()

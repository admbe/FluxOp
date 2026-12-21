"""Azure Virtual Desktop collection: windows, KQL parsing, diagnostics
discovery, store idempotency, the job with fake ARG/ARM/Log Analytics
transports, and the WebJob wiring.

Synthetic estate only: fictitious subscriptions, host pools, hosts and users.
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from api import avd
from api import avd_store as store
from api.avd_job import run_avd
from api.database import FluxDatabase
from api.telemetry import TelemetryError

UTC = timezone.utc
NOW = datetime(2026, 9, 18, 10, 20, tzinfo=UTC)
SUB = "00000000-0000-4000-8000-00000000aaaa"
RG = f"/subscriptions/{SUB}/resourcegroups/vdi-rg"
POOL = f"{RG}/providers/microsoft.desktopvirtualization/hostpools/pool-a"
POOL_DARK = f"{RG}/providers/microsoft.desktopvirtualization/hostpools/pool-dark"
PLAN = f"{RG}/providers/microsoft.desktopvirtualization/scalingplans/plan-a"
AVD_WS = f"{RG}/providers/microsoft.desktopvirtualization/workspaces/ws-a"
APP_GROUP = f"{RG}/providers/microsoft.desktopvirtualization/applicationgroups/pool-a-dag"
VM = f"{RG}/providers/microsoft.compute/virtualmachines/host-1"
LAW_OK = f"{RG}/providers/microsoft.operationalinsights/workspaces/law-ok"
LAW_DENIED = f"/subscriptions/{SUB}/resourcegroups/other-rg/providers/microsoft.operationalinsights/workspaces/law-denied"
CID_OK = "11111111-1111-4111-8111-111111111111"
CID_DENIED = "22222222-2222-4222-8222-222222222222"
CID_PERF = "33333333-3333-4333-8333-333333333333"
LAW_PERF = f"/subscriptions/{SUB}/resourcegroups/monitoring-rg/providers/microsoft.operationalinsights/workspaces/law-ama"


class Credential:
    def get_token(self, scope):
        return type("Token", (), {"token": "synthetic-token", "expires_on": 4102444800})()


def la_payload(columns, rows):
    return {"tables": [{"columns": [{"name": name} for name in columns], "rows": rows}]}


def connection_row(correlation, started, *, connected=True, errors=0, user="user.one@example.test"):
    values = {
        "CorrelationId": correlation,
        "StartedAt": started.isoformat(),
        "ConnectedAt": (started + timedelta(seconds=12)).isoformat() if connected else None,
        "CompletedAt": (started + timedelta(hours=1)).isoformat(),
        "LastSeen": (started + timedelta(hours=1)).isoformat(),
        "UserName": user,
        "SessionHostName": "host-1.corp.example.test",
        "SessionHostVmId": "vm-guid-1",
        "SessionHostPoolType": "SharedDesktop",
        "ClientOS": "WINDOWS 10.0",
        "ClientType": "com.microsoft.rdc.windows.msrdc.x64",
        "ClientVersion": "1.2.7214.0",
        "TransportType": "TCP Websocket",
        "GatewayRegion": "westus3",
        "ConnectionType": "DESKTOP",
        "ResourceAlias": "SessionDesktop",
        "ResourceId": POOL,
        "ErrorCount": errors,
        "FirstErrorSymbolic": "ConnectionFailedClientDisconnect" if errors else "",
        "FirstErrorService": "False" if errors else "",
        "RttP50": 42.0,
        "RttP95": 80.0,
        "BandwidthP50": 25000.0,
        "NetworkSamples": 10,
        "LogonMs": 1480.5,
        "GroupPolicyMs": 420.0,
        "NewSession": True,
        "ShellReadyMs": 5900.0,
        "ProfileLoadMs": 7383.0,
        "CredentialPromptMs": None,
        "FirstFrameAt": (started + timedelta(seconds=11)).isoformat(),
        "UdpType": "Shortpath_Direct_UDP",
        "DisconnectSymbolic": "UserLogoff",
    }
    return [values[name] for name in avd.CONNECTION_COLUMNS]


class WindowsTest(unittest.TestCase):
    def test_first_run_backfills_in_hour_aligned_chunks(self):
        windows = avd.plan_windows(None, NOW, backfill_days=2, overlap_hours=48, chunk_hours=24)
        self.assertEqual(windows[0][0], datetime(2026, 9, 16, 10, tzinfo=UTC))
        self.assertEqual(windows[-1][1], datetime(2026, 9, 18, 10, tzinfo=UTC))
        self.assertEqual(len(windows), 2)
        self.assertTrue(all(start.minute == 0 and end.minute == 0 for start, end in windows))

    def test_incremental_run_recollects_the_overlap(self):
        checkpoint = datetime(2026, 9, 18, 8, tzinfo=UTC)
        windows = avd.plan_windows(checkpoint, NOW, backfill_days=30, overlap_hours=2, chunk_hours=24)
        self.assertEqual(windows, [(datetime(2026, 9, 18, 6, tzinfo=UTC), datetime(2026, 9, 18, 10, tzinfo=UTC))])

    def test_overlap_never_reaches_past_the_backfill_horizon(self):
        checkpoint = datetime(2026, 9, 17, 12, tzinfo=UTC)
        windows = avd.plan_windows(checkpoint, NOW, backfill_days=1, overlap_hours=48, chunk_hours=24)
        self.assertEqual(windows[0][0], datetime(2026, 9, 17, 10, tzinfo=UTC))

    def test_nothing_to_do_within_the_current_hour_without_overlap(self):
        checkpoint = datetime(2026, 9, 18, 10, tzinfo=UTC)
        self.assertEqual(avd.plan_windows(checkpoint, NOW, backfill_days=30, overlap_hours=0, chunk_hours=24), [])


class ParsingTest(unittest.TestCase):
    def test_connection_outcomes(self):
        started = NOW - timedelta(hours=3)
        self.assertEqual(avd.classify_connection(started, started, None, 0, NOW), avd.OUTCOME_SUCCEEDED)
        self.assertEqual(avd.classify_connection(started, None, None, 1, NOW), avd.OUTCOME_FAILED)
        self.assertEqual(avd.classify_connection(started, None, started, 0, NOW), avd.OUTCOME_FAILED)
        recent = NOW - timedelta(minutes=5)
        self.assertEqual(avd.classify_connection(recent, None, None, 0, NOW), avd.OUTCOME_IN_PROGRESS)
        # Never "in progress" once it is older than the grace period.
        self.assertEqual(avd.classify_connection(started, None, None, 0, NOW), avd.OUTCOME_FAILED)

    def test_parse_connections(self):
        started = datetime(2026, 9, 18, 8, 0, 0, tzinfo=UTC)
        payload = la_payload(
            avd.CONNECTION_COLUMNS,
            [connection_row("ABC-1", started), connection_row("abc-2", started, connected=False, errors=2)],
        )
        rows = avd.parse_connections(payload, workspace_id=LAW_OK, collected_at=NOW)
        ok, failed = rows
        self.assertEqual(ok["correlationId"], "abc-1")
        self.assertEqual(ok["hostPoolId"], POOL)
        self.assertEqual(ok["sessionHostName"], "host-1")
        self.assertEqual(ok["outcome"], avd.OUTCOME_SUCCEEDED)
        self.assertEqual(ok["timeToConnectMs"], 12000.0)
        self.assertEqual(ok["timeToFirstFrameMs"], 11000.0)
        self.assertEqual(ok["sessionSeconds"], 3588.0)
        self.assertTrue(ok["shortpath"])
        self.assertTrue(ok["newSession"])
        self.assertEqual(ok["groupPolicyMs"], 420.0)
        self.assertEqual(failed["outcome"], avd.OUTCOME_FAILED)
        self.assertIsNone(failed["timeToConnectMs"])
        self.assertEqual(failed["errorCount"], 2)

    def test_unexpected_columns_raise(self):
        with self.assertRaises(ValueError):
            avd.parse_connections(la_payload(["CorrelationId"], [["x"]]), workspace_id=LAW_OK, collected_at=NOW)

    def test_numbers_tolerate_thousands_separators(self):
        self.assertEqual(avd.number("14,235"), 14235.0)
        self.assertIsNone(avd.number("n/a"))
        self.assertIsNone(avd.number(True))

    def test_host_health_failed_checks_are_labelled(self):
        columns = avd.HOST_HEALTH_COLUMNS
        row = {name: None for name in columns}
        row.update(
            Hour="2026-09-18T08:00:00Z", ResourceId=POOL.upper(), SessionHostName="HOST-1.corp.example.test",
            SessionHostResourceId=VM, Samples=60, AvailableSamples=58, UnavailableSamples=2,
            ShutdownSamples=0, UpgradingSamples=0, LastStatus="Available", AllowNewSessions="True",
            MaxActiveSessions=4, MaxInactiveSessions=1, FailedCheckSamples=2,
            LastFailedChecks=json.dumps(["4|Some URLs are not accessible"]),
        )
        [record] = avd.parse_host_health(la_payload(columns, [[row[name] for name in columns]]), workspace_id=LAW_OK)
        self.assertEqual(record["sessionHostName"], "host-1")
        self.assertEqual(record["hostPoolId"], POOL)
        self.assertTrue(record["allowNewSessions"])
        self.assertEqual(record["failedChecks"][0]["label"], "Required URLs reachable")

    def test_session_host_health_checks(self):
        record = avd.normalize_session_host(
            {
                "id": f"{POOL}/sessionhosts/host-1.corp.example.test",
                "name": "pool-a/host-1.corp.example.test",
                "vmResourceId": VM,
                "status": "Available",
                "healthChecks": [
                    {"healthCheckName": "DomainJoinedCheck", "healthCheckResult": "HealthCheckSucceeded"},
                    {"healthCheckName": "4", "healthCheckResult": "2", "additionalFailureDetails": {"message": "blocked"}},
                ],
            }
        )
        self.assertEqual(record["hostPoolId"], POOL)
        self.assertEqual(record["shortName"], "host-1")
        self.assertEqual(record["failedHealthChecks"], ["Required URLs reachable"])

    def test_query_error_classification(self):
        self.assertEqual(avd.classify_query_error('HTTP 403: {"error":{"code":"InsufficientAccessError"}}'), "forbidden")
        self.assertEqual(
            avd.classify_query_error("HTTP 400: Failed to resolve table or column expression named 'WVDAutoscaleEvaluationPooled'"),
            "missing_table",
        )
        self.assertEqual(avd.classify_query_error("HTTP 400: SEM0260 Unknown function"), "error")


class DiagnosticsTest(unittest.TestCase):
    def setting(self, workspace, categories=(), group=None):
        logs = [{"category": name, "enabled": True} for name in categories]
        if group:
            logs.append({"categoryGroup": group, "enabled": True})
        logs.append({"category": "Management", "enabled": False})
        return {"name": "to-law", "properties": {"workspaceId": workspace, "logs": logs}}

    def test_all_logs_covers_every_category(self):
        result = avd.parse_diagnostic_settings(POOL, avd.KIND_HOST_POOL, [self.setting(LAW_OK.upper(), group="allLogs")])
        self.assertTrue(result["hasDiagnostics"])
        self.assertEqual(result["workspaceIds"], [LAW_OK])
        self.assertEqual(result["missingCategories"], [])

    def test_missing_categories_and_no_settings(self):
        result = avd.parse_diagnostic_settings(POOL, avd.KIND_HOST_POOL, [self.setting(LAW_OK, ["Connection", "Error"])])
        self.assertEqual(
            result["missingCategories"],
            ["Checkpoint", "AgentHealthStatus", "NetworkData", "AutoscaleEvaluationPooled"],
        )
        dark = avd.parse_diagnostic_settings(POOL_DARK, avd.KIND_HOST_POOL, [])
        self.assertFalse(dark["hasDiagnostics"])

    def test_scaling_plans_have_no_required_category(self):
        plan = avd.parse_diagnostic_settings(PLAN, avd.KIND_SCALING_PLAN, [])
        self.assertEqual(plan["missingCategories"], [])


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.tmp.name) / "flux.duckdb")
        self.database.init()

    def tearDown(self):
        self.tmp.cleanup()

    def records(self, count, start):
        payload = la_payload(
            avd.CONNECTION_COLUMNS,
            [connection_row(f"id-{index}", start + timedelta(minutes=index)) for index in range(count)],
        )
        return avd.parse_connections(payload, workspace_id=LAW_OK, collected_at=NOW)

    def test_windowed_replace_is_idempotent_and_checkpointed(self):
        start = datetime(2026, 9, 18, 8, tzinfo=UTC)
        end = datetime(2026, 9, 18, 10, tzinfo=UTC)
        for _ in range(2):
            store.replace_stream_window(
                self.database, stream=avd.STREAM_CONNECTIONS, workspace_id=LAW_OK, window_start=start,
                window_end=end, records=self.records(3, start), run_id="run-1", collected_at=NOW,
            )
        self.assertEqual(store.table_counts(self.database)["avd_connections"], 3)
        self.assertEqual(store.read_checkpoint(self.database, LAW_OK, avd.STREAM_CONNECTIONS), end)
        # A later re-collection of the same window replaces, never appends.
        store.replace_stream_window(
            self.database, stream=avd.STREAM_CONNECTIONS, workspace_id=LAW_OK, window_start=start,
            window_end=end, records=self.records(1, start), run_id="run-2", collected_at=NOW,
        )
        self.assertEqual(store.table_counts(self.database)["avd_connections"], 1)

    def test_other_workspaces_are_untouched(self):
        start = datetime(2026, 9, 18, 8, tzinfo=UTC)
        end = datetime(2026, 9, 18, 10, tzinfo=UTC)
        store.replace_stream_window(
            self.database, stream=avd.STREAM_CONNECTIONS, workspace_id="other", window_start=start,
            window_end=end, records=[{**item, "workspaceId": "other"} for item in self.records(2, start)],
            run_id="run-1", collected_at=NOW,
        )
        store.replace_stream_window(
            self.database, stream=avd.STREAM_CONNECTIONS, workspace_id=LAW_OK, window_start=start,
            window_end=end, records=[], run_id="run-2", collected_at=NOW,
        )
        self.assertEqual(store.table_counts(self.database)["avd_connections"], 2)

    def test_prune_drops_rows_past_retention(self):
        old = NOW - timedelta(days=400)
        store.replace_stream_window(
            self.database, stream=avd.STREAM_CONNECTIONS, workspace_id=LAW_OK, window_start=old,
            window_end=old + timedelta(hours=2), records=self.records(2, old), run_id="run-1", collected_at=NOW,
        )
        deleted = store.prune(self.database, retention_days=395, now=NOW)
        self.assertEqual(deleted["avd_connections"], 2)


class FakeAzure:
    """Resource Graph + ARM + Log Analytics answers for a two-pool estate."""

    def __init__(self):
        self.la_queries: list[tuple[str, str]] = []
        self.perf_lookups = 0

    def arm(self, request):
        url = request.full_url
        if "Microsoft.ResourceGraph" in url:
            body = json.loads(request.data.decode("utf-8"))
            query = body["query"]
            if "hostpools/sessionhosts" in query:
                return {"data": [{
                    "id": f"{POOL}/sessionhosts/host-1.corp.example.test", "name": "pool-a/host-1.corp.example.test",
                    "subscriptionId": SUB, "status": "Available", "sessions": 2, "vmResourceId": VM,
                    "agentVersion": "1.0.1", "healthChecks": [],
                }]}
            if "desktopvirtualization/hostpools'" in query:
                return {"data": [
                    {"id": POOL, "name": "pool-a", "subscriptionId": SUB, "hostPoolType": "Pooled", "maxSessionLimit": 10},
                    {"id": POOL_DARK, "name": "pool-dark", "subscriptionId": SUB, "hostPoolType": "Pooled"},
                ]}
            if "applicationgroups" in query:
                return {"data": [{"id": APP_GROUP, "name": "pool-a-dag", "subscriptionId": SUB, "hostPoolId": POOL}]}
            if "desktopvirtualization/workspaces" in query:
                return {"data": [{"id": AVD_WS, "name": "ws-a", "subscriptionId": SUB}]}
            if "scalingplans" in query:
                return {"data": [{"id": PLAN, "name": "plan-a", "subscriptionId": SUB,
                                  "hostPoolReferences": [{"hostPoolArmPath": POOL, "scalingPlanEnabled": True}]}]}
            if "tostring(properties.customerId)) in" in query:
                self.perf_lookups += 1
                return {"data": [{"id": LAW_PERF, "name": "law-ama", "subscriptionId": SUB, "customerId": CID_PERF, "retentionInDays": 30}]}
            if "operationalinsights/workspaces" in query:
                return {"data": [
                    {"id": LAW_OK, "name": "law-ok", "subscriptionId": SUB, "customerId": CID_OK, "retentionInDays": 30},
                    {"id": LAW_DENIED, "name": "law-denied", "subscriptionId": SUB, "customerId": CID_DENIED},
                ]}
            raise AssertionError(f"unexpected ARG query {query[:80]}")
        if "diagnosticSettings" in url:
            if "/hostpools/pool-a/" in url:
                return {"value": [{"name": "d", "properties": {"workspaceId": LAW_OK, "logs": [{"categoryGroup": "allLogs", "enabled": True}]}}]}
            if "/scalingplans/plan-a/" in url:
                return {"value": [{"name": "d", "properties": {"workspaceId": LAW_DENIED, "logs": [{"categoryGroup": "allLogs", "enabled": True}]}}]}
            return {"value": []}
        raise AssertionError(f"unexpected ARM call {url}")

    def logs(self, request):
        customer = request.full_url.split("/workspaces/")[1].split("/")[0]
        query = json.loads(request.data.decode("utf-8"))["query"]
        self.la_queries.append((customer, query))
        if customer == CID_DENIED:
            raise TelemetryError('HTTP 403: {"error":{"code":"InsufficientAccessError"}}')
        if query.lstrip().startswith("let startTime"):
            return la_payload(avd.CONNECTION_COLUMNS, [connection_row("c-1", NOW - timedelta(hours=5))])
        if "WVDAutoscaleEvaluationPooled" in query:
            raise TelemetryError("HTTP 400: Failed to resolve table or column expression named 'WVDAutoscaleEvaluationPooled'")
        if "WVDErrors" in query:
            return la_payload(avd.ERROR_COLUMNS, [])
        if "WVDAgentHealthStatus" in query:
            return la_payload(avd.HOST_HEALTH_COLUMNS, [])
        if query.lstrip().startswith("let hosts"):
            if customer == CID_PERF:
                # A baseline AMA rule: Processor(_Total), Available MBytes, PhysicalDisk(_Total).
                hour = (NOW - timedelta(hours=3)).replace(minute=0, second=0, microsecond=0)
                values = {
                    "Hour": hour.isoformat(), "ResourceId": VM, "Computer": "host-1.corp.example.test",
                    "CpuAvg": 22.5, "CpuMax": 71.0, "AvailableMbAvg": 6100.0, "AvailableMbMin": 5200.0,
                    "DiskQueueAvg": 0.4, "InputDelayP95": None, "InputDelayMax": None,
                    "TcpRttAvg": None, "UdpRttAvg": None, "Samples": 180,
                }
                return la_payload(avd.HOST_PERF_COLUMNS, [[values.get(name) for name in avd.HOST_PERF_COLUMNS]])
            return la_payload(avd.HOST_PERF_COLUMNS, [])
        if customer == CID_PERF:
            raise AssertionError(f"a performance-only workspace was asked for {query[:60]}")
        raise AssertionError(f"unexpected KQL {query[:80]}")


class JobTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.tmp.name) / "flux.duckdb")
        self.database.init()
        self.azure = FakeAzure()

    def tearDown(self):
        self.tmp.cleanup()

    def run_once(self, now=NOW):
        return run_avd(
            self.database, credential=Credential(), subscription_ids=[SUB], transport=self.azure.arm,
            log_transport=self.azure.logs, now=now, config=avd.AvdConfig(backfill_days=1),
        )

    def test_collects_inventory_and_reports_access_gaps(self):
        outcome = self.run_once()
        self.assertEqual(outcome["status"], "partial")
        self.assertIn("law-denied", outcome["message"])
        self.assertIn("Log Analytics Reader", outcome["message"])
        inventory = store.load_inventory(self.database)
        self.assertEqual(len(inventory[avd.KIND_HOST_POOL]), 2)
        self.assertEqual(len(inventory[avd.KIND_LOG_WORKSPACE]), 2)
        dark = [item for item in inventory[avd.KIND_DIAGNOSTICS] if item["resourceId"] == POOL_DARK]
        self.assertFalse(dark[0]["hasDiagnostics"])
        # Autoscale logs are only required where a scaling plan is attached.
        self.assertEqual(dark[0]["missingCategories"], ["Connection", "Error", "Checkpoint", "AgentHealthStatus", "NetworkData"])
        self.assertEqual(outcome["inventory"]["hostPoolsWithoutDiagnostics"], 1)
        ok = outcome["workspaces"][LAW_OK]["streams"]
        self.assertEqual(ok[avd.STREAM_CONNECTIONS]["status"], "succeeded")
        self.assertEqual(ok[avd.STREAM_AUTOSCALE]["status"], "not_collected")
        self.assertEqual(outcome["workspaces"][LAW_DENIED]["status"], "forbidden")
        # A denied workspace is tried once, not once per stream.
        self.assertEqual(sum(1 for customer, _ in self.azure.la_queries if customer == CID_DENIED), 1)
        self.assertEqual(store.table_counts(self.database)["avd_connections"], 1)
        # Performance counters are filtered to the session host VMs.
        perf = [query for customer, query in self.azure.la_queries if query.lstrip().startswith("let hosts")]
        self.assertTrue(perf and VM in perf[0])

    def test_rerun_is_incremental_and_idempotent(self):
        self.run_once()
        first = len(self.azure.la_queries)
        self.run_once(NOW + timedelta(hours=2))
        self.assertEqual(store.table_counts(self.database)["avd_connections"], 1)
        # The second run only re-reads the overlap, not the whole backfill.
        self.assertLess(len(self.azure.la_queries) - first, first + 5)
        statuses = {(item["workspaceId"], item["stream"]): item["lastStatus"] for item in store.stream_status(self.database)}
        self.assertEqual(statuses[(LAW_OK, avd.STREAM_CONNECTIONS)], "succeeded")
        self.assertEqual(statuses[(LAW_DENIED, avd.STREAM_CONNECTIONS)], "forbidden")

    def test_performance_workspace_collects_host_perf_only(self):
        outcome = run_avd(
            self.database, credential=Credential(), subscription_ids=[SUB], transport=self.azure.arm,
            log_transport=self.azure.logs, now=NOW, config=avd.AvdConfig(backfill_days=1),
            perf_workspace_ids=[CID_PERF.upper(), CID_OK],
        )
        # CID_OK is already an AVD workspace: only the AMA one is added.
        self.assertEqual(self.azure.perf_lookups, 1)
        perf = outcome["workspaces"][LAW_PERF]
        self.assertEqual(set(perf["streams"]), {avd.STREAM_HOST_PERF})
        self.assertEqual(perf["streams"][avd.STREAM_HOST_PERF]["status"], "succeeded")
        self.assertEqual(perf["name"], "law-ama")
        queried = {query.lstrip().split("\n")[0] for customer, query in self.azure.la_queries if customer == CID_PERF}
        self.assertEqual(len(queried), 1)
        with self.database.connect(read_only=True) as db:
            row = db.execute(
                "SELECT workspace_id, cpu_avg, available_mb_min FROM avd_host_perf_hourly WHERE workspace_id = ?", [LAW_PERF]
            ).fetchone()
        self.assertEqual(row, (LAW_PERF, 22.5, 5200.0))
        workspaces = {item["resourceId"]: item for item in store.load_inventory(self.database)[avd.KIND_LOG_WORKSPACE]}
        self.assertTrue(workspaces[LAW_PERF]["perfOnly"])
        self.assertFalse(workspaces[LAW_OK].get("perfOnly", False))

    def test_host_perf_query_reads_both_counter_families(self):
        kql = avd.host_perf_query(NOW - timedelta(hours=1), NOW, [VM])
        self.assertIn('ObjectName in ("Processor Information", "Processor")', kql)
        self.assertIn('CounterName =~ "Available Mbytes"', kql)
        self.assertIn('ObjectName == "PhysicalDisk"', kql)

    def test_failed_inventory_keeps_collecting_from_the_last_good_one(self):
        self.run_once()
        original = self.azure.arm

        def broken(request):
            if "Microsoft.ResourceGraph" in request.full_url:
                raise TelemetryError("HTTP 500: graph down")
            return original(request)

        self.azure.arm = broken
        outcome = run_avd(
            self.database, credential=Credential(), subscription_ids=[SUB], transport=broken,
            log_transport=self.azure.logs, now=NOW + timedelta(hours=2), config=avd.AvdConfig(backfill_days=1),
        )
        self.assertEqual(outcome["inventory"]["status"], "failed")
        self.assertIn(LAW_OK, outcome["workspaces"])
        self.assertEqual(outcome["status"], "partial")
        self.assertEqual(len(store.load_inventory(self.database)[avd.KIND_HOST_POOL]), 2)


class WiringTest(unittest.TestCase):
    def test_webjob_definition(self):
        root = Path(__file__).resolve().parents[1] / "App_Data" / "jobs" / "triggered" / "flux-avd"
        settings = json.loads((root / "settings.job").read_text())
        self.assertEqual(settings["schedule"], "0 30 */2 * * *")
        self.assertTrue(settings["is_singleton"])
        self.assertIn("avd_sync()", (root / "run.py").read_text())

    def test_schema_is_created_by_init_and_freshness_hides_until_first_run(self):
        with TemporaryDirectory() as tmp:
            database = FluxDatabase(Path(tmp) / "flux.duckdb")
            database.init()
            self.assertEqual(store.table_counts(database)["avd_connections"], 0)
            sources = {item["source"] for item in database.source_freshness()}
            self.assertNotIn("avd", sources)
            run_id = database.start_telemetry_run(avd.SOURCE)
            database.finish_telemetry_run(run_id, "succeeded", 1, "ok")
            labels = {item["source"]: item["label"] for item in database.source_freshness()}
            self.assertEqual(labels.get("avd"), "Azure Virtual Desktop")


if __name__ == "__main__":
    unittest.main()

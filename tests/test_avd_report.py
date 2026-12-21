"""Virtual Desktop report payloads and routes over a synthetic estate:
filters, success rates, sign-in/new-session medians, errors, hosts, users,
utilization, clients, coverage, not-collected handling and reader gating.

Synthetic estate only: fictitious subscriptions, host pools, hosts and users.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from api import avd
from api import avd_report as report
from api import avd_store as store
from api.database import FluxDatabase

UTC = timezone.utc
# The route tests query through the real clock (AvdFilters.parse without ``now``
# uses datetime.now), so the synthetic estate is seeded relative to it. A fixed
# date aged out of the routes' 30-day window on 2026-10-18 and the suite went
# red for a month-old seed. One hour back, on the hour: the hourly buckets the
# utilization test counts never straddle the current, partial hour.
NOW = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
SUB_A = "00000000-0000-4000-8000-00000000000a"
SUB_B = "00000000-0000-4000-8000-00000000000b"
POOL_A = f"/subscriptions/{SUB_A}/resourcegroups/vdi/providers/microsoft.desktopvirtualization/hostpools/pool-a"
POOL_B = f"/subscriptions/{SUB_B}/resourcegroups/vdi/providers/microsoft.desktopvirtualization/hostpools/pool-b"
PLAN_A = f"/subscriptions/{SUB_A}/resourcegroups/vdi/providers/microsoft.desktopvirtualization/scalingplans/plan-a"
LAW = f"/subscriptions/{SUB_A}/resourcegroups/logs/providers/microsoft.operationalinsights/workspaces/law"
VM_A1 = f"/subscriptions/{SUB_A}/resourcegroups/vdi/providers/microsoft.compute/virtualmachines/a-1"
VM_B1 = f"/subscriptions/{SUB_B}/resourcegroups/vdi/providers/microsoft.compute/virtualmachines/b-1"


def connection(index, pool, user, *, outcome="succeeded", started=None, new=True, client="com.microsoft.rdc.windows.msrdc.x64", version="1.2.7000.0", error=""):
    started = started or NOW - timedelta(hours=2 + index)
    connected = started + timedelta(seconds=10 + index) if outcome == "succeeded" else None
    return {
        "workspaceId": LAW,
        "correlationId": f"c-{index}",
        "hostPoolId": pool,
        "sourceResourceId": pool,
        "userName": user,
        "sessionHostName": "a-1" if pool == POOL_A else "b-1",
        "sessionHostVmId": "",
        "hostPoolType": "SharedDesktop",
        "startedAt": started,
        "connectedAt": connected,
        "completedAt": started + timedelta(hours=1),
        "lastSeenAt": started + timedelta(hours=1),
        "outcome": outcome,
        "timeToConnectMs": (connected - started).total_seconds() * 1000 if connected else None,
        "timeToFirstFrameMs": None,
        "sessionSeconds": 3000.0 if connected else None,
        "logonMs": 12000.0 if new and connected else None,
        "groupPolicyMs": 3000.0 if new and connected else None,
        "newSession": new and connected is not None,
        "shellReadyMs": 6000.0 if connected else None,
        "profileLoadMs": 7000.0 if connected else None,
        "credentialPromptMs": None,
        "clientOs": "WINDOWS 10.0.26200",
        "clientType": client,
        "clientVersion": version,
        "transportType": "TCP Websocket",
        "udpType": "Shortpath_Direct_UDP" if connected else "",
        "shortpath": connected is not None,
        "gatewayRegion": "westus3",
        "connectionType": "DESKTOP",
        "resourceAlias": "SessionDesktop",
        "errorCount": 1 if error else 0,
        "firstErrorSymbolic": error,
        "firstErrorService": False,
        "disconnectSymbolic": "UserLogoff" if connected else "",
        "rttP50Ms": 30.0 if connected else None,
        "rttP95Ms": 60.0 if connected else None,
        "bandwidthP50Kbps": 20000.0 if connected else None,
        "networkSamples": 5 if connected else 0,
    }


def seed(database):
    store.store_inventory(
        database,
        run_id="inv-1",
        collected_at=NOW,
        records={
            avd.KIND_HOST_POOL: [
                {"resourceId": POOL_A, "name": "pool-a", "subscriptionId": SUB_A, "hostPoolType": "Pooled", "maxSessionLimit": 10, "location": "westus3"},
                {"resourceId": POOL_B, "name": "pool-b", "subscriptionId": SUB_B, "hostPoolType": "Pooled", "maxSessionLimit": 5, "location": "uksouth"},
            ],
            avd.KIND_SESSION_HOST: [
                {"resourceId": f"{POOL_A}/sessionhosts/a-1", "hostPoolId": POOL_A, "name": "a-1", "shortName": "a-1", "vmResourceId": VM_A1, "status": "Available", "allowNewSession": True, "sessions": 2, "agentVersion": "1.0.2", "failedHealthChecks": []},
                {"resourceId": f"{POOL_B}/sessionhosts/b-1", "hostPoolId": POOL_B, "name": "b-1", "shortName": "b-1", "vmResourceId": VM_B1, "status": "Unavailable", "allowNewSession": False, "sessions": 0, "agentVersion": "1.0.1", "failedHealthChecks": ["Required URLs reachable"]},
            ],
            avd.KIND_SCALING_PLAN: [
                {"resourceId": PLAN_A, "name": "plan-a", "hostPools": [{"hostPoolId": POOL_A, "enabled": True}]},
            ],
            avd.KIND_DIAGNOSTICS: [
                {"resourceId": POOL_A, "resourceKind": avd.KIND_HOST_POOL, "hasDiagnostics": True, "workspaceIds": [LAW], "missingCategories": ["AutoscaleEvaluationPooled"]},
                {"resourceId": POOL_B, "resourceKind": avd.KIND_HOST_POOL, "hasDiagnostics": False, "workspaceIds": [], "missingCategories": []},
            ],
            avd.KIND_LOG_WORKSPACE: [{"resourceId": LAW, "name": "law", "customerId": "cid", "retentionInDays": 30}],
        },
        status="succeeded",
        message="synthetic",
    )
    connections = [
        connection(0, POOL_A, "ann@example.test"),
        connection(1, POOL_A, "ann@example.test", new=False),
        connection(2, POOL_A, "bob@example.test", outcome="failed", error="ConnectionFailedClientDisconnect"),
        connection(3, POOL_B, "cat@example.test", client="com.microsoft.rdc.windows.wa.msrdc.msix.x64", version="2.0.1.0"),
        connection(4, POOL_B, "cat@example.test", outcome="failed", error="AuthenticationLogonFailed"),
        # Outside a 1-day window.
        connection(5, POOL_A, "old@example.test", started=NOW - timedelta(days=3)),
    ]
    window_start = NOW - timedelta(days=10)
    store.replace_stream_window(
        database, stream=avd.STREAM_CONNECTIONS, workspace_id=LAW, window_start=window_start,
        window_end=NOW, records=connections, run_id="r1", collected_at=NOW,
    )
    errors = [
        {"workspaceId": LAW, "occurredAt": NOW - timedelta(hours=4), "correlationId": "c-2", "sourceResourceId": POOL_A, "hostPoolId": POOL_A,
         "userName": "bob@example.test", "activityType": "Connection", "source": "RDStack", "code": "1", "codeSymbolic": "ConnectionFailedClientDisconnect",
         "message": "The client disconnected.", "serviceError": False, "operation": ""},
        {"workspaceId": LAW, "occurredAt": NOW - timedelta(hours=6), "correlationId": "c-4", "sourceResourceId": POOL_B, "hostPoolId": POOL_B,
         "userName": "cat@example.test", "activityType": "Connection", "source": "RDBroker", "code": "2", "codeSymbolic": "AuthenticationLogonFailed",
         "message": "Sign-in failed.", "serviceError": True, "operation": ""},
    ]
    store.replace_stream_window(
        database, stream=avd.STREAM_ERRORS, workspace_id=LAW, window_start=window_start,
        window_end=NOW, records=errors, run_id="r1", collected_at=NOW,
    )
    hours = []
    for offset in range(1, 5):
        hour = NOW - timedelta(hours=offset)
        hours.append({"workspaceId": LAW, "hour": hour, "hostPoolId": POOL_A, "sessionHostName": "a-1", "vmResourceId": VM_A1,
                      "samples": 60, "availableSamples": 60, "unavailableSamples": 0, "shutdownSamples": 0, "upgradingSamples": 0,
                      "lastStatus": "Available", "agentVersion": "1.0.2", "sxsStackVersion": "", "osVersion": "", "allowNewSessions": True,
                      "upgradeState": "", "upgradeError": "", "lastHeartbeat": hour, "maxActiveSessions": offset, "maxInactiveSessions": 0,
                      "failedCheckSamples": 0, "failedChecks": []})
        hours.append({"workspaceId": LAW, "hour": hour, "hostPoolId": POOL_B, "sessionHostName": "b-1", "vmResourceId": VM_B1,
                      "samples": 60, "availableSamples": 30, "unavailableSamples": 30, "shutdownSamples": 0, "upgradingSamples": 0,
                      "lastStatus": "Unavailable", "agentVersion": "1.0.1", "sxsStackVersion": "", "osVersion": "", "allowNewSessions": False,
                      "upgradeState": "", "upgradeError": "", "lastHeartbeat": hour, "maxActiveSessions": 0, "maxInactiveSessions": 0,
                      "failedCheckSamples": 60, "failedChecks": [{"check": "4", "label": "Required URLs reachable", "message": "blocked"}]})
    store.replace_stream_window(
        database, stream=avd.STREAM_HOST_HEALTH, workspace_id=LAW, window_start=window_start,
        window_end=NOW, records=hours, run_id="r1", collected_at=NOW,
    )


class ReportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        cls.database = FluxDatabase(Path(cls.tmp.name) / "flux.duckdb")
        cls.database.init()
        seed(cls.database)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def filters(self, days=1, **kwargs):
        return report.AvdFilters.parse(days=days, now=NOW, **kwargs)

    def test_overview_summary_and_window(self):
        data = report.build_overview(self.database, self.filters())
        summary = data["summary"]
        self.assertEqual(summary["connections"], 5)  # the 3-day-old connection is outside
        self.assertEqual(summary["failed"], 2)
        self.assertEqual(summary["successRate"], 60.0)
        self.assertEqual(summary["users"], 3)
        self.assertEqual(summary["usersWithFailures"], 2)
        self.assertEqual(summary["newSessions"], 2)
        self.assertEqual(summary["logonP50Ms"], 12000.0)
        self.assertEqual(summary["groupPolicyP50Ms"], 3000.0)
        self.assertEqual(summary["sessionHosts"]["unavailable"], 1)
        self.assertEqual(summary["sessionHosts"]["drain"], 1)
        self.assertEqual(summary["errors"], 2)
        self.assertEqual(data["filters"]["bucket"], "hour")
        names = [row["name"] for row in data["hostPools"]]
        self.assertEqual(names, ["pool-a", "pool-b"])

    def test_host_pool_and_subscription_filters(self):
        pool = report.build_overview(self.database, self.filters(host_pools=[POOL_A.upper()]))
        self.assertEqual(pool["summary"]["connections"], 3)
        subscription = report.build_overview(self.database, self.filters(subscriptions=SUB_B))
        self.assertEqual(subscription["summary"]["connections"], 2)
        # A pool outside the chosen subscription matches nothing, not everything.
        none = report.build_overview(self.database, self.filters(host_pools=[POOL_A], subscriptions=SUB_B))
        self.assertEqual(none["summary"]["connections"], 0)

    def test_longer_window_uses_daily_buckets(self):
        data = report.build_overview(self.database, self.filters(days=7))
        self.assertEqual(data["summary"]["connections"], 6)
        self.assertEqual(data["filters"]["bucket"], "day")

    def test_reliability(self):
        data = report.build_reliability(self.database, self.filters())
        reasons = {row["reason"]: row["connections"] for row in data["failureReasons"]}
        self.assertEqual(reasons, {"ConnectionFailedClientDisconnect": 1, "AuthenticationLogonFailed": 1})
        self.assertEqual(data["byHostPool"][0]["name"], "pool-b")  # 50% before 66.7%
        self.assertEqual({row["user"] for row in data["topFailingUsers"]}, {"bob@example.test", "cat@example.test"})

    def test_errors(self):
        data = report.build_errors(self.database, self.filters())
        self.assertEqual(data["summary"]["errors"], 2)
        service = [row for row in data["byCode"] if row["serviceError"]]
        self.assertEqual(service[0]["codeSymbolic"], "AuthenticationLogonFailed")
        self.assertEqual(data["recent"][0]["hostPool"], "pool-a")

    def test_performance(self):
        data = report.build_performance(self.database, self.filters())
        self.assertEqual(data["logon"]["logonP50Ms"], 12000.0)
        self.assertEqual(data["logon"]["groupPolicyP50Ms"], 3000.0)
        bands = {row["band"]: row["connections"] for row in data["timeToConnectBands"]}
        self.assertEqual(bands["10–20 s"], 3)
        transports = {row["transport"]: row["connections"] for row in data["transport"]}
        self.assertEqual(transports["UDP Shortpath (direct)"], 3)
        self.assertEqual(transports["TCP (gateway WebSocket)"], 2)

    def test_session_hosts(self):
        data = report.build_session_hosts(self.database, self.filters())
        hosts = {row["name"]: row for row in data["hosts"]}
        self.assertEqual(hosts["b-1"]["availabilityPercent"], 50.0)
        self.assertEqual(hosts["b-1"]["hoursFailingChecks"], 4)
        self.assertEqual(hosts["a-1"]["peakSessions"], 4)
        self.assertEqual(data["summary"]["latestAgentVersion"], "1.0.2")
        self.assertEqual(data["summary"]["behindLatestAgent"], 1)

    def test_users_and_detail(self):
        data = report.build_users(self.database, self.filters())
        self.assertEqual(data["total"], 3)
        ann = [row for row in data["users"] if row["user"] == "ann@example.test"][0]
        self.assertEqual(ann["connections"], 2)
        self.assertEqual(report.build_users(self.database, self.filters(), search="CAT")["total"], 1)
        detail = report.build_user_detail(self.database, self.filters(), "ANN@example.test")
        self.assertEqual(detail["summary"]["connections"], 2)
        self.assertEqual(sorted(item["newSession"] for item in detail["connections"]), [False, True])
        self.assertEqual(report.build_user_detail(self.database, self.filters(), " ")["status"], "invalid")

    def test_utilization(self):
        data = report.build_utilization(self.database, self.filters())
        self.assertEqual(data["summary"]["peakActiveSessions"], 4)
        pools = {row["name"]: row for row in data["hostPools"]}
        # pool-b had a host available half of each hour but no sessions.
        self.assertEqual(pools["pool-b"]["idleHostHours"], 4)
        self.assertEqual(pools["pool-a"]["peakOccupancyPercent"], 40.0)
        # The demand profile: peak equals the summary's, occupied desktops
        # are active plus disconnected, and the licence curve names the
        # measured peaks among its steps.
        demand = data["demand"]
        self.assertEqual(demand["measures"]["active"]["peak"], 4)
        self.assertGreaterEqual(demand["measures"]["total"]["peak"], demand["measures"]["active"]["peak"])
        self.assertEqual(demand["hours"], len(data["concurrency"]))
        labels = {row["label"] for row in demand["licenceCurve"] if row["label"]}
        self.assertIn("peak active", labels)
        capped = next(row for row in demand["licenceCurve"] if row["licences"] == 4)
        self.assertEqual(capped["hoursOverActive"], 0.0)

    def test_clients(self):
        data = report.build_clients(self.database, self.filters())
        labels = {row["label"] for row in data["byClient"]}
        self.assertIn("Windows App (Windows)", labels)
        self.assertIn("Windows App / Remote Desktop (Windows x64)", labels)
        newest = [row for row in data["versions"] if row["latestSeenForClient"]]
        self.assertEqual(len(newest), 2)

    def test_coverage(self):
        data = report.build_coverage(self.database, self.filters())
        summary = data["summary"]
        self.assertEqual(summary["hostPoolsWithoutDiagnostics"], 1)
        self.assertEqual(summary["scaledPoolsWithoutAutoscaleLogs"], 1)
        self.assertEqual(summary["pooledWithoutScalingPlan"], 1)
        self.assertEqual(summary["unhealthyHosts"], 1)
        self.assertEqual(data["workspaces"][0]["access"], "ok")

    def test_meta(self):
        meta = report.build_meta(self.database)
        self.assertEqual([item["name"] for item in meta["hostPools"]], ["pool-a", "pool-b"])
        self.assertEqual(meta["subscriptions"], [SUB_A, SUB_B])
        self.assertEqual(meta["collection"]["dataRange"]["connections"], 6)


class EmptyTest(unittest.TestCase):
    def test_every_tab_reports_not_collected(self):
        with TemporaryDirectory() as tmp:
            database = FluxDatabase(Path(tmp) / "flux.duckdb")
            database.init()
            filters = report.AvdFilters.parse(days=7, now=NOW)
            for builder in (
                report.build_overview, report.build_reliability, report.build_performance,
                report.build_session_hosts, report.build_users, report.build_utilization,
                report.build_clients, report.build_coverage,
            ):
                self.assertEqual(builder(database, filters)["status"], "not_collected", builder.__name__)
            self.assertEqual(report.build_meta(database)["status"], "not_collected")


class RouteTest(unittest.TestCase):
    def test_reader_routes(self):
        from fastapi.testclient import TestClient

        from api.auth import AuthService
        from api.config import Settings
        from api.main import app

        with TemporaryDirectory() as tmp:
            database = FluxDatabase(Path(tmp) / "flux.duckdb")
            database.init()
            seed(database)
            app.state.auth = AuthService(Settings(auth_mode="mock", allow_mock_auth=True))
            client = TestClient(app, raise_server_exceptions=False)
            with patch("api.main.database", database):
                meta = client.get("/api/avd/meta")
                self.assertEqual(meta.status_code, 200, meta.text)
                self.assertEqual(len(meta.json()["hostPools"]), 2)
                for path in ("overview", "reliability", "errors", "performance", "session-hosts", "users", "utilization", "clients", "coverage"):
                    response = client.get(f"/api/avd/{path}?days=30&hostPools={POOL_A}")
                    self.assertEqual(response.status_code, 200, (path, response.text[:300]))
                    self.assertEqual(response.json()["filters"]["hostPools"], [POOL_A])
                detail = client.get("/api/avd/users/detail", params={"user": "ann@example.test", "days": 30})
                self.assertEqual(detail.json()["summary"]["connections"], 2)
                self.assertEqual(client.get("/api/avd/overview?days=0").status_code, 422)
                self.assertEqual(client.get("/api/avd/users/detail").status_code, 422)

    def test_export_csv_and_xlsx(self):
        """Each table exports under the page's filters, like the other pages."""
        from io import BytesIO

        from fastapi.testclient import TestClient
        from openpyxl import load_workbook

        from api.auth import AuthService
        from api.avd_export import DATASETS
        from api.config import Settings
        from api.main import app

        with TemporaryDirectory() as tmp:
            database = FluxDatabase(Path(tmp) / "flux.duckdb")
            database.init()
            seed(database)
            app.state.auth = AuthService(Settings(auth_mode="mock", allow_mock_auth=True))
            client = TestClient(app, raise_server_exceptions=False)
            with patch("api.main.database", database):
                for dataset in DATASETS:
                    response = client.get(f"/api/avd/export?dataset={dataset}&days=30")
                    self.assertEqual(response.status_code, 200, (dataset, response.text[:200]))
                    self.assertIn(f"flux-avd-{dataset}.csv", response.headers["content-disposition"])
                    self.assertIn(DATASETS[dataset].fields[0], response.text.splitlines()[0])

                hosts = client.get(f"/api/avd/export?dataset=session-hosts&days=30&hostPools={POOL_A}&format=xlsx")
                self.assertEqual(hosts.status_code, 200, hosts.text[:200])
                book = load_workbook(BytesIO(hosts.content))
                self.assertEqual(book["Data"].cell(row=1, column=1).value, "name")
                names = {row[0].value for row in book["Data"].iter_rows(min_row=2)}
                self.assertIn("a-1", names)
                # Provenance: the Metadata sheet carries the applied filters.
                metadata = {row[0].value: row[1].value for row in book["Metadata"].iter_rows()}
                self.assertEqual(metadata["filter:hostPools"], POOL_A)
                self.assertEqual(metadata["filter:days"], "30")
                self.assertEqual(metadata["dataset"], "Session hosts")

                unknown = client.get("/api/avd/export?dataset=nope")
                self.assertEqual(unknown.status_code, 400)
                self.assertIn("Unknown dataset", unknown.json()["detail"])

    def test_requires_a_reader(self):
        from fastapi.testclient import TestClient

        from api.auth import AuthService
        from api.config import Settings
        from api.main import app

        app.state.auth = AuthService(
            Settings(auth_mode="entra", entra_tenant_id="00000000-0000-4000-8000-000000000001", allow_mock_auth=False)
        )
        client = TestClient(app, raise_server_exceptions=False)
        response = client.get("/api/avd/overview")
        self.assertIn(response.status_code, (401, 403))


if __name__ == "__main__":
    unittest.main()


class DemandDaysTest(unittest.TestCase):
    def test_days_are_utc_days_regardless_of_the_hour_string_zone(self):
        from api.avd_report import demand_profile
        # 48 hourly points over two UTC days, rendered in a -04:00 zone: the
        # local dates span three, the UTC days are two.
        series = []
        for offset in range(48):
            moment = datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc) + timedelta(hours=offset)
            local = moment.astimezone(timezone(timedelta(hours=-4)))
            series.append({"hour": local.isoformat(), "activeSessions": 300 + (offset % 3), "disconnectedSessions": 0})
        demand = demand_profile(series)
        self.assertEqual(demand["days"], 2)
        self.assertEqual(demand["hours"], 48)
        # Per-30-day scaling uses the UTC day count (2), so the lowest step,
        # which every day exceeds, reports exactly 30 days.
        step_200 = next(item for item in demand["licenceCurve"] if item["licences"] == 200)
        self.assertEqual(step_200["daysOverActive"], 30.0)
        self.assertEqual(step_200["hoursOverActive"], round(48 * 30 / 2, 1))


    def test_rolling_window_hours_scale_by_measured_hours(self):
        from api.avd_report import demand_profile
        # A rolling 30 x 24 h window starting mid-day touches 31 UTC dates.
        start = datetime(2026, 8, 17, 13, 0, tzinfo=timezone.utc)
        series = [
            {"hour": (start + timedelta(hours=offset)).isoformat(), "activeSessions": 300, "disconnectedSessions": 0}
            for offset in range(30 * 24)
        ]
        demand = demand_profile(series)
        self.assertEqual(demand["days"], 31)
        step = next(item for item in demand["licenceCurve"] if item["licences"] == 200)
        # Every hour is over the cap: that is all 720 hours of 30 days, not 720 x 30/31.
        self.assertEqual(step["hoursOverActive"], 720.0)
        self.assertEqual(step["daysOverActive"], 30.0)

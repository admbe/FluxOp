"""Virtual Desktop estate cost: hosts autoscale created and deleted, profile
storage attributed to pools, shared cost in the AVD groups, monthly and annual
run rates, and the reductions already measured -- over a synthetic estate.

Synthetic estate only: fictitious subscriptions, host pools, hosts, accounts
and users.
"""

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from api import avd
from api import avd_store as store
from api.avd_cost import build_cost, host_stem
from api.avd_estate import build_estate, bucket_for
from api.avd_report import AvdFilters
from api.database import FluxDatabase

UTC = timezone.utc
END_DAY = date(2026, 9, 16)
NOW = datetime(2026, 9, 18, 12, 0, tzinfo=UTC)
DAYS = 3
START = END_DAY - timedelta(days=DAYS - 1)
SUB = "00000000-0000-4000-8000-0000000000e1"
RG = f"/subscriptions/{SUB}/resourcegroups/vdi/providers"
POOL = f"{RG}/microsoft.desktopvirtualization/hostpools/erp-fd"
POOL_IDLE = f"{RG}/microsoft.desktopvirtualization/hostpools/planner"
VM1 = f"{RG}/microsoft.compute/virtualmachines/h-1"
VM2 = f"{RG}/microsoft.compute/virtualmachines/h-2"
VM3 = f"{RG}/microsoft.compute/virtualmachines/h-3"          # heartbeat only: autoscale created and deleted it
VM4 = f"{RG}/microsoft.compute/virtualmachines/h-4"          # never seen: named like the pool's hosts
VM5 = f"{RG}/microsoft.compute/virtualmachines/p-1"          # the idle pool's host
DISK1 = f"{RG}/microsoft.compute/disks/h-1-os"
DISK3 = f"{RG}/microsoft.compute/disks/h-3_osdisk_1_0123abcd"
NIC1 = f"{RG}/microsoft.network/networkinterfaces/h-1-nic"
PROFILE_IN = f"{RG}/microsoft.storage/storageaccounts/vdiprofiles"
PROFILE_OUT = f"/subscriptions/{SUB}/resourcegroups/fslogix-rg/providers/microsoft.storage/storageaccounts/erpprofilesuks"
DIAG = f"{RG}/microsoft.storage/storageaccounts/vdidiag"
SNAPSHOT = f"{RG}/microsoft.compute/snapshots/gold-snap"
WORKSPACE = f"{RG}/microsoft.operationalinsights/workspaces/avd-logs"
ELSEWHERE = f"/subscriptions/{SUB}/resourcegroups/erp-app/providers/microsoft.compute/virtualmachines/erp-db-1"


def resource_row(resource_id, resource_type, managed_by="", raw=None):
    return [
        "snap", NOW, resource_id, resource_id.rsplit("/", 1)[-1], resource_type, resource_id.split("/")[2], "Sub",
        "vdi", "westus3", "", "", "Succeeded", managed_by, "{}", None, None, None, None, None, None, None,
        json.dumps(raw or {}),
    ]


def seed(database):
    store.store_inventory(
        database, run_id="inv", collected_at=NOW, status="succeeded", message="synthetic",
        records={
            avd.KIND_HOST_POOL: [
                {"resourceId": POOL, "name": "erp-fd", "subscriptionId": SUB, "hostPoolType": "Pooled", "maxSessionLimit": 4, "location": "westus3"},
                {"resourceId": POOL_IDLE, "name": "planner", "subscriptionId": SUB, "hostPoolType": "Pooled", "maxSessionLimit": 4, "location": "westus3"},
            ],
            avd.KIND_SESSION_HOST: [
                {"resourceId": f"{POOL}/sessionhosts/h-1", "hostPoolId": POOL, "name": "h-1", "vmResourceId": VM1},
                {"resourceId": f"{POOL}/sessionhosts/h-2", "hostPoolId": POOL, "name": "h-2", "vmResourceId": VM2},
                {"resourceId": f"{POOL_IDLE}/sessionhosts/p-1", "hostPoolId": POOL_IDLE, "name": "p-1", "vmResourceId": VM5},
            ],
            avd.KIND_LOG_WORKSPACE: [{"resourceId": WORKSPACE, "name": "avd-logs", "customerId": "c1"}],
        },
    )
    start_day = END_DAY - timedelta(days=DAYS - 1)
    with database.writer_lease(), database.connect() as db:
        db.executemany(
            "INSERT INTO resources_current VALUES (" + ", ".join("?" for _ in range(22)) + ")",
            [
                resource_row(VM1, "microsoft.compute/virtualmachines"),
                resource_row(VM2, "microsoft.compute/virtualmachines"),
                resource_row(VM5, "microsoft.compute/virtualmachines"),
                resource_row(DISK1, "microsoft.compute/disks", managed_by=VM1),
                resource_row(NIC1, "microsoft.network/networkinterfaces", raw={"attachedVmId": VM1}),
            ],
        )
        rows = []
        daily = [
            (VM1, "Virtual Machines", 24.0), (VM2, "Virtual Machines", 24.0), (DISK1, "Storage", 2.0), (NIC1, "Bandwidth", 1.0),
            (VM3, "Virtual Machines", 10.0), (DISK3, "Storage", 1.0), (VM4, "Virtual Machines", 5.0),
            (VM5, "Virtual Machines", 8.0),
            (PROFILE_IN, "Storage", 20.0), (PROFILE_OUT, "Storage", 10.0), (DIAG, "Storage", 4.0),
            (SNAPSHOT, "Storage", 1.0), (WORKSPACE, "Log Analytics", 2.0), (ELSEWHERE, "Virtual Machines", 99.0),
        ]
        for offset in range(DAYS):
            day = start_day + timedelta(days=offset)
            for cost_type in ("AmortizedCost", "ActualCost"):
                for resource_id, service, amount in daily:
                    rows.append(["s", NOW, day, cost_type, SUB, resource_id, service, amount, "USD", "azure_focus_export"])
        db.executemany("INSERT INTO daily_cost_history VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    # Heartbeats on the last day: h-1 busy for ten hours, h-2 on and idle,
    # h-3 on and idle with no VM id recorded (the register never saw it).
    hours = []
    last = datetime(END_DAY.year, END_DAY.month, END_DAY.day, tzinfo=UTC)
    for hour in range(24):
        moment = last + timedelta(hours=hour)
        for host, sessions in (("h-1", 2 if 8 <= hour < 18 else 0), ("h-2", 0), ("h-3.example.test", 0)):
            hours.append({"workspaceId": "law", "hour": moment, "hostPoolId": POOL, "sessionHostName": host, "vmResourceId": "",
                          "samples": 60, "availableSamples": 60, "unavailableSamples": 0, "shutdownSamples": 0, "upgradingSamples": 0,
                          "lastStatus": "Available", "agentVersion": "", "sxsStackVersion": "", "osVersion": "", "allowNewSessions": True,
                          "upgradeState": "", "upgradeError": "", "lastHeartbeat": moment, "maxActiveSessions": sessions,
                          "maxInactiveSessions": 0, "failedCheckSamples": 0, "failedChecks": []})
    for offset in range(DAYS):
        day_start = datetime(START.year, START.month, START.day, tzinfo=UTC) + timedelta(days=offset)
        for hour in range(24):
            moment = day_start + timedelta(hours=hour)
            hours.append({"workspaceId": "law", "hour": moment, "hostPoolId": POOL_IDLE, "sessionHostName": "p-1", "vmResourceId": VM5,
                          "samples": 60, "availableSamples": 60, "unavailableSamples": 0, "shutdownSamples": 0, "upgradingSamples": 0,
                          "lastStatus": "Available", "agentVersion": "", "sxsStackVersion": "", "osVersion": "", "allowNewSessions": True,
                          "upgradeState": "", "upgradeError": "", "lastHeartbeat": moment, "maxActiveSessions": 0,
                          "maxInactiveSessions": 0, "failedCheckSamples": 0, "failedChecks": []})
    store.replace_stream_window(
        database, stream=avd.STREAM_HOST_HEALTH, workspace_id="law", window_start=last - timedelta(days=5),
        window_end=last + timedelta(days=1), records=hours, run_id="r", collected_at=NOW,
    )
    connections = []
    for index, (user, seconds) in enumerate((("ann@example.test", 3 * 3600), ("bob@example.test", 3600))):
        started = last + timedelta(hours=9, minutes=index)
        connections.append({
            "workspaceId": "law", "correlationId": f"c{index}", "hostPoolId": POOL, "sourceResourceId": POOL, "userName": user,
            "sessionHostName": "h-1", "sessionHostVmId": "", "hostPoolType": "", "startedAt": started, "connectedAt": started,
            "completedAt": started + timedelta(seconds=seconds), "lastSeenAt": started, "outcome": "succeeded",
            "timeToConnectMs": 1000.0, "timeToFirstFrameMs": None, "sessionSeconds": float(seconds), "logonMs": None,
            "groupPolicyMs": None, "newSession": True, "shellReadyMs": None, "profileLoadMs": None, "credentialPromptMs": None,
            "clientOs": "", "clientType": "", "clientVersion": "", "transportType": "", "udpType": "", "shortpath": False,
            "gatewayRegion": "", "connectionType": "", "resourceAlias": "", "errorCount": 0, "firstErrorSymbolic": "",
            "firstErrorService": False, "disconnectSymbolic": "", "rttP50Ms": None, "rttP95Ms": None,
            "bandwidthP50Kbps": None, "networkSamples": 0,
        })
    store.replace_stream_window(
        database, stream=avd.STREAM_CONNECTIONS, workspace_id="law", window_start=last - timedelta(days=5),
        window_end=last + timedelta(days=1), records=connections, run_id="r", collected_at=NOW,
    )
    store.store_profile_shares(
        database, run_id="ps", collected_at=NOW, status="succeeded", message="synthetic",
        records=[
            {"accountId": PROFILE_IN, "accountName": "vdiprofiles", "subscriptionId": SUB, "resourceGroup": "vdi", "location": "westus3",
             "sku": "Premium_LRS", "kind": "FileStorage", "shareName": "fslogix-profiles", "provisionedGib": 1000.0, "usedGib": 100.0,
             "accessTier": "Premium", "tags": {}},
            {"accountId": PROFILE_OUT, "accountName": "erpprofilesuks", "subscriptionId": SUB, "resourceGroup": "fslogix-rg", "location": "westus3",
             "sku": "Premium_ZRS", "kind": "FileStorage", "shareName": "fslogix-erp", "provisionedGib": 500.0, "usedGib": 400.0,
             "accessTier": "Premium", "tags": {}},
        ],
    )


class EstateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        cls.database = FluxDatabase(Path(cls.tmp.name) / "flux.duckdb")
        cls.database.init()
        seed(cls.database)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def filters(self, **kwargs):
        return AvdFilters.parse(days=kwargs.pop("days", DAYS), now=NOW, **kwargs)

    def test_hosts_autoscale_created_are_priced_from_heartbeats_and_names(self):
        data = build_cost(self.database, self.filters())
        pool = next(row for row in data["hostPools"] if row["name"] == "erp-fd")
        # h-3 heartbeated with no VM id: its id is built from the pool's
        # resource group; its disk is matched by name. h-4 never heartbeated
        # but is named like the pool's hosts in the same group.
        self.assertEqual(pool["sessionHosts"], 2)
        self.assertEqual(pool["hostsSeen"], 4)
        self.assertEqual(pool["hostsUnregistered"], 2)
        self.assertEqual(pool["computeCost"], 144.0 + 30.0 + 15.0)
        self.assertEqual(pool["storageCost"], 6.0 + 3.0)
        self.assertEqual(pool["amortizedCost"], 201.0)
        self.assertEqual(pool["unregisteredCost"], 48.0)
        self.assertEqual(pool["monthlyCost"], round(201.0 * 365 / 12 / DAYS, 2))
        self.assertEqual(pool["annualCost"], round(201.0 * 365 / DAYS))
        self.assertTrue(any("without being in the current session host register" in item and "erp-fd (2)" in item for item in data["limitations"]))
        # The idle pool's registered host is untouched by the name rule.
        idle = next(row for row in data["hostPools"] if row["name"] == "planner")
        self.assertEqual(idle["hostsSeen"], 1)
        self.assertEqual(idle["amortizedCost"], 24.0)

    def test_host_stem(self):
        self.assertEqual(host_stem("prod-erpfd-45"), "prod-erpfd")
        self.assertEqual(host_stem("prod-erpfd-45.example.local"), "prod-erpfd")
        self.assertEqual(host_stem("HEK-AVD-P01"), "hek-avd-p")
        self.assertEqual(host_stem("CorpAVDSept-0"), "corpavdsept")
        self.assertEqual(host_stem("vm"), "vm")

    def test_estate_stack_and_totals(self):
        data = build_estate(self.database, self.filters())
        self.assertEqual(data["status"], "ok")
        stack = {item["key"]: item for item in data["stack"]}
        self.assertEqual(stack["hosts"]["cost"], 201.0 + 24.0 - 48.0)
        self.assertEqual(stack["hostsUnregistered"]["cost"], 48.0)
        self.assertEqual(stack["profileStorage"]["cost"], 90.0)
        self.assertEqual(stack["otherStorage"]["cost"], 12.0)
        self.assertEqual(stack["disks"]["cost"], 3.0)
        self.assertEqual(stack["monitoring"]["cost"], 6.0)
        self.assertEqual(stack["network"]["cost"], 0.0)
        # The ERP database VM in another group is nobody's AVD cost.
        self.assertNotIn(ELSEWHERE, {item["resourceId"] for item in data["shared"]})
        total = data["summary"]["total"]
        self.assertEqual(total["window"], 336.0)
        self.assertEqual(total["monthly"], round(336.0 * 365 / 12 / DAYS, 2))
        self.assertEqual(total["annual"], round(336.0 * 365 / DAYS))
        self.assertEqual(data["summary"]["pools"]["window"], 225.0)
        self.assertEqual(data["summary"]["shared"]["window"], 111.0)
        self.assertEqual(data["summary"]["users"], 2)
        self.assertEqual(data["summary"]["costPerUserMonth"], round(336.0 * 365 / 12 / DAYS / 2, 2))

    def test_profile_storage_is_attributed_and_right_sized(self):
        data = build_estate(self.database, self.filters())
        profile = {item["name"]: item for item in data["profileStorage"]}
        # In the pool's own resource group.
        self.assertEqual(profile["vdiprofiles"]["attribution"], "resource-group")
        self.assertEqual(profile["vdiprofiles"]["hostPools"], ["erp-fd", "planner"])
        # Outside, matched by the share name's token against the pool name.
        self.assertEqual(profile["erpprofilesuks"]["attribution"], "name")
        self.assertEqual(profile["erpprofilesuks"]["hostPools"], ["erp-fd"])
        self.assertEqual(profile["vdiprofiles"]["usedPercent"], 10.0)
        # 1,000 GiB provisioned for 100 used: target 130, rate capped at the
        # premium list rate scaled to a 3-day window.
        self.assertAlmostEqual(profile["vdiprofiles"]["rightsizeSaving"], round(870 * 0.20 * DAYS / 30.4375, 2), places=2)
        self.assertEqual(profile["erpprofilesuks"]["rightsizeSaving"], 0.0)
        pools = {item["name"]: item for item in data["hostPools"]}
        # vdiprofiles (60) is split by users: erp-fd has 2, planner none, so
        # erp-fd takes it all; erpprofilesuks (30) is erp-fd's alone.
        self.assertEqual(pools["erp-fd"]["profileCost"], 90.0)
        self.assertEqual(pools["erp-fd"]["totalCost"], 291.0)
        self.assertEqual(pools["planner"]["profileCost"], 0.0)
        self.assertTrue(pools["planner"]["idle"])

    def test_reductions_and_planning_figure(self):
        data = build_estate(self.database, self.filters(), headroom_percent=10)
        reductions = {item["key"]: item for item in data["reductions"]}
        self.assertEqual(reductions["idlePools"]["cost"], 24.0)
        self.assertIn("planner", reductions["idlePools"]["basis"])
        self.assertAlmostEqual(reductions["rightsize"]["cost"], round(870 * 0.20 * DAYS / 30.4375, 2), places=2)
        self.assertIsNotNone(reductions["excess"]["cost"])
        summary = data["summary"]
        expected = 336.0 - sum(item["cost"] for item in data["reductions"])
        self.assertAlmostEqual(summary["optimised"]["window"], round(expected, 2), places=2)
        self.assertAlmostEqual(summary["planning"]["window"], round(expected * 1.1, 2), places=1)
        self.assertEqual(summary["headroomPercent"], 10.0)
        zero = build_estate(self.database, self.filters(), headroom_percent=0)
        self.assertAlmostEqual(zero["summary"]["planning"]["window"], zero["summary"]["optimised"]["window"], places=2)

    def test_bucket_for(self):
        self.assertEqual(bucket_for(SNAPSHOT, profile_accounts=set()), "disks")
        self.assertEqual(bucket_for(PROFILE_IN, profile_accounts={PROFILE_IN}), "profileStorage")
        self.assertEqual(bucket_for(DIAG, profile_accounts={PROFILE_IN}), "otherStorage")
        self.assertEqual(bucket_for(WORKSPACE, profile_accounts=set()), "monitoring")
        self.assertEqual(bucket_for(f"{RG}/microsoft.network/natgateways/nat", profile_accounts=set()), "network")
        self.assertEqual(bucket_for(f"{RG}/microsoft.compute/galleries/g/images/i/versions/1.0.0", profile_accounts=set()), "images")
        self.assertEqual(bucket_for(f"{RG}/microsoft.recoveryservices/vaults/v", profile_accounts=set()), "backup")
        self.assertEqual(bucket_for(POOL, profile_accounts=set()), "control")

    def test_not_collected_passes_through(self):
        with TemporaryDirectory() as tmp:
            database = FluxDatabase(Path(tmp) / "flux.duckdb")
            database.init()
            self.assertEqual(build_estate(database, self.filters())["status"], "not_collected")


if __name__ == "__main__":
    unittest.main()


class ReviewFindingsTest(unittest.TestCase):
    """2026-09-21 workbook review: #80 double count, #81 idle needs coverage, #84 missing VMs, #85 omitted amount."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        cls.database = FluxDatabase(Path(cls.tmp.name) / "flux.duckdb")
        cls.database.init()
        seed(cls.database)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def estate(self, **kwargs):
        return build_estate(self.database, AvdFilters.parse(days=DAYS, now=NOW), **kwargs)

    def test_excess_line_excludes_pools_retired_in_full(self):
        data = self.estate()
        reductions = {item["key"]: item for item in data["reductions"]}
        pools = {item["name"]: item for item in data["hostPools"]}
        self.assertTrue(pools["planner"]["idle"])
        planner_excess = pools["planner"]["excessBilledComputeCost"] or 0.0
        self.assertGreater(planner_excess, 0.0, "an always-on host with no sessions is all excess")
        estate_excess = data["summary"]["excessBilledComputeCost"] if "excessBilledComputeCost" in data["summary"] else None
        # The switch-off line is the estate excess minus what the retire line already takes.
        self.assertAlmostEqual(reductions["excess"]["cost"] + planner_excess, sum((p["excessBilledComputeCost"] or 0.0) for p in data["hostPools"]), places=2)
        self.assertIn("Excludes", reductions["excess"]["basis"])
        self.assertEqual(reductions["idlePools"]["cost"], pools["planner"]["totalCost"])

    def test_no_users_without_coverage_is_not_idle(self):
        # A pool with cost, no users and no heartbeat in the window: unmeasured, never retired.
        with TemporaryDirectory() as tmp:
            database = FluxDatabase(Path(tmp) / "flux.duckdb")
            database.init()
            seed(database)
            with database.writer_lease(), database.connect() as db:
                db.execute("DELETE FROM avd_host_health_hourly WHERE host_pool_id = ?", [POOL_IDLE])
            data = build_estate(database, AvdFilters.parse(days=DAYS, now=NOW))
            pools = {item["name"]: item for item in data["hostPools"]}
            self.assertFalse(pools["planner"]["idle"])
            self.assertTrue(pools["planner"]["idleUnmeasured"])
            reductions = {item["key"]: item for item in data["reductions"]}
            self.assertEqual(reductions["idlePools"]["cost"], 0.0)
            self.assertTrue(any("not proposed for retirement" in item and "planner" in item for item in data["limitations"]))

    def _planner_after(self, *statements):
        with TemporaryDirectory() as tmp:
            database = FluxDatabase(Path(tmp) / "flux.duckdb")
            database.init()
            seed(database)
            with database.writer_lease(), database.connect() as db:
                for sql, params in statements:
                    db.execute(sql, params)
            data = build_estate(database, AvdFilters.parse(days=DAYS, now=NOW))
            pools = {item["name"]: item for item in data["hostPools"]}
            reductions = {item["key"]: item for item in data["reductions"]}
            return pools["planner"], reductions["idlePools"]

    def test_idle_needs_connection_history(self):
        planner, _ = self._planner_after()
        self.assertTrue(planner["connectionsMeasured"])
        # No connection stream ever collected: zero users is unknown, not idle.
        planner, retire = self._planner_after(
            ("DELETE FROM avd_source_runs WHERE source = ?", [avd.STREAM_CONNECTIONS]),
            ("DROP TABLE avd_connections", []),
        )
        self.assertFalse(planner["idle"])
        self.assertTrue(planner["idleUnmeasured"])
        self.assertEqual(retire["cost"], 0.0)

    def test_failed_or_lagging_connection_stream_is_not_idle(self):
        # The workspace's connection stream stopped before the window ended.
        planner, retire = self._planner_after(
            ("UPDATE avd_source_runs SET window_end = ? WHERE source = ?", [datetime(2026, 9, 15, tzinfo=UTC), avd.STREAM_CONNECTIONS]),
        )
        self.assertFalse(planner["connectionsMeasured"])
        self.assertFalse(planner["idle"])
        self.assertTrue(planner["idleUnmeasured"])
        self.assertEqual(retire["cost"], 0.0)
        # History that starts inside the window has not covered it either.
        planner, _ = self._planner_after(
            ("UPDATE avd_source_runs SET window_start = ? WHERE source = ?", [datetime(2026, 9, 15, tzinfo=UTC), avd.STREAM_CONNECTIONS]),
        )
        self.assertFalse(planner["idle"])

    def test_sessions_in_heartbeats_mean_not_idle(self):
        planner, retire = self._planner_after(
            ("UPDATE avd_host_health_hourly SET max_active_sessions = 1 WHERE host_pool_id = ? AND hour = ?",
             [POOL_IDLE, datetime(2026, 9, 15, 10, tzinfo=UTC)]),
        )
        self.assertEqual(planner["users"], 0)
        self.assertEqual(planner["peakSessions"], 1)
        self.assertFalse(planner["idle"])
        self.assertTrue(planner["idleUnmeasured"])
        self.assertEqual(retire["cost"], 0.0)

    def test_registered_host_without_vm_is_counted_apart(self):
        with TemporaryDirectory() as tmp:
            database = FluxDatabase(Path(tmp) / "flux.duckdb")
            database.init()
            seed(database)
            with database.writer_lease(), database.connect() as db:
                db.execute("DELETE FROM resources_current WHERE lower(resource_id) = ?", [VM2.lower()])
            data = build_estate(database, AvdFilters.parse(days=DAYS, now=NOW))
            pools = {item["name"]: item for item in data["hostPools"]}
            self.assertEqual(pools["erp-fd"]["sessionHosts"], 1)
            self.assertEqual(data["summary"]["hostsMissingVm"], 1)
            self.assertIsNotNone(data["summary"]["registerCollectedAt"])
            self.assertTrue(any("no VM in the current inventory" in item and "erp-fd (1)" in item for item in data["limitations"]))

    def test_skipped_subscription_limitation_names_the_omitted_amount(self):
        data = self.estate()
        skipped = [item for item in data["limitations"] if "left out" in item]
        for item in skipped:
            self.assertIn("$", item)


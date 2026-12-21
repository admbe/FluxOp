"""Virtual Desktop cost and efficiency: VM + disk + NIC cost per host pool,
coverage gaps, unit costs, excess host-hours and showback, over a synthetic
estate.

Synthetic estate only: fictitious subscriptions, host pools, hosts and users.
"""

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from api import avd
from api import avd_store as store
from api.avd_cost import build_cost
from api.avd_report import AvdFilters
from api.database import FluxDatabase

UTC = timezone.utc
END_DAY = date(2026, 9, 16)
NOW = datetime(2026, 9, 18, 12, 0, tzinfo=UTC)
SUB = "00000000-0000-4000-8000-0000000000c1"
SUB_GAP = "00000000-0000-4000-8000-0000000000c2"
RG = f"/subscriptions/{SUB}/resourcegroups/vdi/providers"
POOL = f"{RG}/microsoft.desktopvirtualization/hostpools/pool-a"
POOL_GAP = f"/subscriptions/{SUB_GAP}/resourcegroups/vdi/providers/microsoft.desktopvirtualization/hostpools/pool-gap"
VM1 = f"{RG}/microsoft.compute/virtualmachines/h-1"
VM2 = f"{RG}/microsoft.compute/virtualmachines/h-2"
VM_GAP = f"/subscriptions/{SUB_GAP}/resourcegroups/vdi/providers/microsoft.compute/virtualmachines/g-1"
DISK1 = f"{RG}/microsoft.compute/disks/h-1-os"
NIC1 = f"{RG}/microsoft.network/networkinterfaces/h-1-nic"


def resource_row(resource_id, resource_type, managed_by="", raw=None):
    return [
        "snap", NOW, resource_id, resource_id.rsplit("/", 1)[-1], resource_type, resource_id.split("/")[2], "Sub",
        "vdi", "westus3", "", "", "Succeeded", managed_by, "{}", None, None, None, None, None, None, None,
        json.dumps(raw or {}),
    ]


def seed(database, *, days=3):
    store.store_inventory(
        database, run_id="inv", collected_at=NOW, status="succeeded", message="synthetic",
        records={
            avd.KIND_HOST_POOL: [
                {"resourceId": POOL, "name": "pool-a", "subscriptionId": SUB, "hostPoolType": "Pooled", "maxSessionLimit": 4},
                {"resourceId": POOL_GAP, "name": "pool-gap", "subscriptionId": SUB_GAP, "hostPoolType": "Pooled", "maxSessionLimit": 4},
            ],
            avd.KIND_SESSION_HOST: [
                {"resourceId": f"{POOL}/sessionhosts/h-1", "hostPoolId": POOL, "name": "h-1", "vmResourceId": VM1},
                {"resourceId": f"{POOL}/sessionhosts/h-2", "hostPoolId": POOL, "name": "h-2", "vmResourceId": VM2},
                {"resourceId": f"{POOL_GAP}/sessionhosts/g-1", "hostPoolId": POOL_GAP, "name": "g-1", "vmResourceId": VM_GAP},
            ],
        },
    )
    start_day = END_DAY - timedelta(days=days - 1)
    with database.writer_lease(), database.connect() as db:
        db.executemany(
            "INSERT INTO resources_current VALUES (" + ", ".join("?" for _ in range(22)) + ")",
            [
                resource_row(VM1, "microsoft.compute/virtualmachines"),
                resource_row(VM2, "microsoft.compute/virtualmachines"),
                resource_row(VM_GAP, "microsoft.compute/virtualmachines"),
                resource_row(DISK1, "microsoft.compute/disks", managed_by=VM1.upper()),
                resource_row(NIC1, "microsoft.network/networkinterfaces", raw={"attachedVmId": VM1}),
            ],
        )
        rows = []
        for offset in range(days):
            day = start_day + timedelta(days=offset)
            for cost_type, factor in (("AmortizedCost", 1.0), ("ActualCost", 1.1)):
                rows += [
                    ["s", NOW, day, cost_type, SUB, VM1.upper(), "Virtual Machines", 24.0 * factor, "USD", "azure_focus_export"],
                    ["s", NOW, day, cost_type, SUB, VM2, "Virtual Machines", 24.0 * factor, "USD", "azure_focus_export"],
                    ["s", NOW, day, cost_type, SUB, DISK1, "Storage", 2.0 * factor, "USD", "azure_focus_export"],
                    ["s", NOW, day, cost_type, SUB, NIC1, "Bandwidth", 1.0 * factor, "USD", "azure_focus_export"],
                ]
                # The gap subscription misses its first day.
                if offset:
                    rows.append(["s", NOW, day, cost_type, SUB_GAP, VM_GAP, "Virtual Machines", 10.0, "USD", "azure_focus_export"])
        db.executemany("INSERT INTO daily_cost_history VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    # Hours: both hosts on for 24 h of the last day; 2 sessions, so 1 host needed.
    hours = []
    last = datetime(END_DAY.year, END_DAY.month, END_DAY.day, tzinfo=UTC)
    for hour in range(24):
        moment = last + timedelta(hours=hour)
        for host, sessions in (("h-1", 2 if 8 <= hour < 18 else 0), ("h-2", 0)):
            hours.append({"workspaceId": "law", "hour": moment, "hostPoolId": POOL, "sessionHostName": host, "vmResourceId": "",
                          "samples": 60, "availableSamples": 60, "unavailableSamples": 0, "shutdownSamples": 0, "upgradingSamples": 0,
                          "lastStatus": "Available", "agentVersion": "", "sxsStackVersion": "", "osVersion": "", "allowNewSessions": True,
                          "upgradeState": "", "upgradeError": "", "lastHeartbeat": moment, "maxActiveSessions": sessions,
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


class CostTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        cls.database = FluxDatabase(Path(cls.tmp.name) / "flux.duckdb")
        cls.database.init()
        seed(cls.database)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def cost(self, **kwargs):
        return build_cost(self.database, AvdFilters.parse(days=kwargs.pop("days", 3), now=NOW, **kwargs))

    def test_window_ends_at_the_latest_billed_day(self):
        data = self.cost()
        self.assertEqual(data["window"], {"start": "2026-09-14", "end": "2026-09-16", "days": 3})
        self.assertEqual(data["currency"], "USD")

    def test_pool_cost_includes_disks_and_nics(self):
        pool = [row for row in self.cost()["hostPools"] if row["name"] == "pool-a"][0]
        self.assertEqual(pool["computeCost"], 144.0)
        self.assertEqual(pool["storageCost"], 6.0)
        self.assertEqual(pool["networkCost"], 3.0)
        self.assertEqual(pool["amortizedCost"], 153.0)
        self.assertAlmostEqual(pool["actualCost"], 168.3)

    def test_uncovered_subscription_has_no_cost_not_zero(self):
        data = self.cost()
        gap = [row for row in data["hostPools"] if row["name"] == "pool-gap"][0]
        self.assertIsNone(gap["amortizedCost"])
        self.assertIsNone(data["summary"]["amortizedCost"])
        self.assertTrue(any(SUB_GAP in item for item in data["limitations"]))
        # Filtered to the covered pool, the totals are known.
        covered = self.cost(host_pools=[POOL])
        self.assertEqual(covered["summary"]["amortizedCost"], 153.0)

    def test_unit_costs_and_showback(self):
        data = self.cost(host_pools=[POOL])
        pool = data["hostPools"][0]
        self.assertEqual(pool["users"], 2)
        self.assertEqual(pool["sessionHours"], 4.0)
        # Connection history starts on the last day, so unit costs and
        # showback use that day's cost (51), not the window's 153.
        self.assertEqual(pool["unitCostBasis"], 51.0)
        self.assertEqual(pool["costPerUser"], 25.5)
        self.assertEqual(pool["costPerSessionHour"], 12.75)
        self.assertEqual(data["summary"]["unitCostFrom"], "2026-09-16")
        self.assertTrue(any("Connection history starts on 2026-09-16" in item for item in data["limitations"]))
        users = {row["user"]: row["allocatedCost"] for row in data["users"]}
        self.assertAlmostEqual(users["ann@example.test"], 38.25)
        self.assertAlmostEqual(users["bob@example.test"], 12.75)

    def test_excess_host_hours(self):
        pool = self.cost(host_pools=[POOL])["hostPools"][0]
        # 48 host-hours on; 10 busy hours need 1 host, 14 idle hours need 0.
        self.assertEqual(pool["hostHoursOn"], 48)
        self.assertEqual(pool["excessHostHours"], 38)
        self.assertEqual(pool["idleHostHours"], 38)
        self.assertEqual(pool["hostsOnAtPeak"], 2)
        self.assertEqual(pool["hostsNeededAtPeak"], 1)
        # Heartbeats cover one day: that day's compute (48) over its 48
        # host-hours = 1.00 per host-hour, not the window's 144 / 48.
        self.assertEqual(pool["capacityDays"], 1)
        self.assertEqual(pool["computeCostPerHostHour"], 1.0)
        self.assertEqual(pool["excessComputeCost"], 38.0)
        self.assertEqual(pool["excessComputeCostAnnualized"], 38.0 * 365)
        # Billed compute is 1.1x amortized in this estate.
        self.assertAlmostEqual(pool["excessBilledComputeCost"], 41.8)
        self.assertEqual(pool["scalingPlan"], "")

    def test_unmeasured_pools_stay_out_of_the_excess_totals(self):
        data = self.cost()
        gap = [row for row in data["hostPools"] if row["name"] == "pool-gap"][0]
        # pool-gap sends no heartbeat: unmeasured, not zero excess.
        self.assertFalse(gap["capacityMeasured"])
        self.assertIsNone(gap["excessHostHours"])
        self.assertIsNone(gap["hostHoursOn"])
        self.assertEqual(data["summary"]["excessHostHours"], 38)
        self.assertEqual(data["summary"]["excessComputeCost"], 38.0)
        self.assertTrue(any("cover fewer than the 3 days" in item and "pool-a" in item for item in data["limitations"]))
        self.assertTrue(any("not measured" in item and "pool-gap" in item for item in data["limitations"]))

    def test_daily_series(self):
        data = self.cost(host_pools=[POOL])
        self.assertEqual([item["date"] for item in data["daily"]], ["2026-09-14", "2026-09-15", "2026-09-16"])
        self.assertEqual(data["daily"][-1]["total"], 51.0)
        self.assertEqual(data["daily"][-1]["sessionHours"], 4.0)

    def test_window_ends_where_every_subscription_has_cost(self):
        """A subscription one day behind must still be priced.

        Sources differ in freshness (a FOCUS-export subscription trails the
        Query API by about a day). Ending the window on the newest day the
        fastest subscription had left the slower one short of the window in
        every view, so its pools showed no cost at all, permanently
        (2026-09-19: CorpAVD-Pool1). The window ends a day earlier instead.
        """
        with TemporaryDirectory() as tmp:
            database = FluxDatabase(Path(tmp) / "flux.duckdb")
            database.init()
            seed(database)
            with database.writer_lease(), database.connect() as db:
                # The gap subscription is complete but one day behind.
                db.execute("DELETE FROM daily_cost_history WHERE subscription_id = ?", [SUB_GAP])
                rows = []
                for offset in range(3):
                    day = END_DAY - timedelta(days=offset + 1)
                    for cost_type in ("AmortizedCost", "ActualCost"):
                        rows.append(["s", NOW, day, cost_type, SUB_GAP, VM_GAP, "Virtual Machines", 10.0, "USD", "azure_focus_export"])
                db.executemany("INSERT INTO daily_cost_history VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
            data = build_cost(database, AvdFilters.parse(days=2, now=NOW))
            # END_DAY - 1: the newest day both subscriptions have.
            self.assertEqual(data["window"], {"start": "2026-09-14", "end": "2026-09-15", "days": 2})
            by_name = {row["name"]: row for row in data["hostPools"]}
            self.assertEqual(by_name["pool-gap"]["amortizedCost"], 20.0)
            self.assertEqual(by_name["pool-a"]["amortizedCost"], 102.0)
            self.assertEqual(data["summary"]["amortizedCost"], 122.0)
            self.assertFalse([item for item in data["limitations"] if "gaps in daily cost history" in item])

    def test_not_collected_without_inventory_or_history(self):
        with TemporaryDirectory() as tmp:
            database = FluxDatabase(Path(tmp) / "flux.duckdb")
            database.init()
            self.assertEqual(build_cost(database, AvdFilters.parse(days=7, now=NOW))["status"], "not_collected")
            store.store_inventory(
                database, run_id="inv", collected_at=NOW, status="succeeded", message="",
                records={avd.KIND_SESSION_HOST: [{"resourceId": f"{POOL}/sessionhosts/h-1", "hostPoolId": POOL, "vmResourceId": VM1}]},
            )
            data = build_cost(database, AvdFilters.parse(days=7, now=NOW))
            self.assertEqual(data["status"], "not_collected")
            self.assertIn("cost history", data["message"])


if __name__ == "__main__":
    unittest.main()


class EmptyPoolTest(unittest.TestCase):
    """prod-infsys lost every session host; "unknown" blanked the whole
    estate page (2026-09-25). A pool with no hosts bills nothing for hosts."""

    def test_pool_with_no_hosts_costs_zero_and_totals_stay(self):
        with TemporaryDirectory() as tmp:
            database = FluxDatabase(Path(tmp) / "flux.duckdb")
            database.init()
            seed(database)
            inventory = store.load_inventory(database)
            pools = inventory[avd.KIND_HOST_POOL] + [
                {"resourceId": POOL + "-empty", "name": "pool-empty", "subscriptionId": SUB, "hostPoolType": "Pooled", "maxSessionLimit": 4},
            ]
            store.store_inventory(
                database, run_id="inv2", collected_at=NOW, status="succeeded", message="synthetic",
                records={avd.KIND_HOST_POOL: pools, avd.KIND_SESSION_HOST: inventory[avd.KIND_SESSION_HOST]},
            )
            # Users still connected in the window (as for prod-infsys), but no
            # VM is left behind any session host.
            last = datetime(END_DAY.year, END_DAY.month, END_DAY.day, tzinfo=UTC)
            started = last + timedelta(hours=9)
            connection = {
                "workspaceId": "law2", "correlationId": "e0", "hostPoolId": POOL + "-empty", "sourceResourceId": POOL + "-empty",
                "userName": "cat@example.test", "sessionHostName": "e-1", "sessionHostVmId": "", "hostPoolType": "",
                "startedAt": started, "connectedAt": started, "completedAt": started + timedelta(hours=1), "lastSeenAt": started,
                "outcome": "succeeded", "timeToConnectMs": 1000.0, "timeToFirstFrameMs": None, "sessionSeconds": 3600.0,
                "logonMs": None, "groupPolicyMs": None, "newSession": True, "shellReadyMs": None, "profileLoadMs": None,
                "credentialPromptMs": None, "clientOs": "", "clientType": "", "clientVersion": "", "transportType": "",
                "udpType": "", "shortpath": False, "gatewayRegion": "", "connectionType": "", "resourceAlias": "",
                "errorCount": 0, "firstErrorSymbolic": "", "firstErrorService": False, "disconnectSymbolic": "",
                "rttP50Ms": None, "rttP95Ms": None, "bandwidthP50Kbps": None, "networkSamples": 0,
            }
            store.replace_stream_window(
                database, stream=avd.STREAM_CONNECTIONS, workspace_id="law2", window_start=last - timedelta(days=5),
                window_end=last + timedelta(days=1), records=[connection], run_id="r2", collected_at=NOW,
            )
            data = build_cost(database, AvdFilters.parse(days=3, now=NOW, host_pools=[POOL, POOL + "-empty"]))
            empty = [row for row in data["hostPools"] if row["id"].endswith("-empty")][0]
            self.assertEqual(empty["amortizedCost"], 0.0)
            self.assertEqual(data["summary"]["amortizedCost"], 153.0)


class CompleteDayTest(unittest.TestCase):
    """#83: a newest day far below the preceding week is still landing, not complete."""

    def test_partial_newest_day_steps_back(self):
        from api.avd_cost import _complete_day, latest_billed_day
        with TemporaryDirectory() as tmp:
            database = FluxDatabase(Path(tmp) / "flux.duckdb")
            database.init()
            seed(database, days=9)
            self.assertEqual(latest_billed_day(database, [SUB]), END_DAY)
            with database.writer_lease(), database.connect() as db:
                # Shrink the newest day to a fifth of its run rate.
                db.execute("UPDATE daily_cost_history SET amount = amount * 0.2 WHERE usage_date = ?", [END_DAY])
            self.assertEqual(_complete_day(database, [SUB], END_DAY), END_DAY - timedelta(days=1))
            self.assertEqual(latest_billed_day(database, [SUB]), END_DAY - timedelta(days=1))


    def test_complete_weekend_day_is_not_mistaken_for_partial(self):
        """A complete Sunday under 60% of a weekday is kept; a partial one is not."""
        from api.avd_cost import _complete_day
        sunday = date(2026, 9, 13)
        self.assertEqual(sunday.weekday(), 6)
        with TemporaryDirectory() as tmp:
            database = FluxDatabase(Path(tmp) / "flux.duckdb")
            database.init()
            seed(database, days=22)
            with database.writer_lease(), database.connect() as db:
                # Pools scale in at weekends: 40% of a weekday's spend.
                db.execute("UPDATE daily_cost_history SET amount = amount * 0.4 WHERE dayofweek(usage_date) IN (0, 6)")
            self.assertEqual(_complete_day(database, [SUB], sunday), sunday)
            with database.writer_lease(), database.connect() as db:
                db.execute("UPDATE daily_cost_history SET amount = amount * 0.3 WHERE usage_date = ?", [sunday])
            self.assertEqual(_complete_day(database, [SUB], sunday), sunday - timedelta(days=1))


class UnitCostCoverageTest(unittest.TestCase):
    """Unit costs count users and hours on the same days as their cost."""

    def test_users_outside_the_heartbeat_days_do_not_dilute_unit_costs(self):
        with TemporaryDirectory() as tmp:
            database = FluxDatabase(Path(tmp) / "flux.duckdb")
            database.init()
            seed(database)
            # A user on the day before: connection history now covers two
            # days, heartbeats still cover only END_DAY.
            day_before = datetime(END_DAY.year, END_DAY.month, END_DAY.day, tzinfo=UTC) - timedelta(days=1)
            started = day_before + timedelta(hours=9)
            record = {
                "workspaceId": "law2", "correlationId": "c-cat", "hostPoolId": POOL, "sourceResourceId": POOL, "userName": "cat@example.test",
                "sessionHostName": "h-1", "sessionHostVmId": "", "hostPoolType": "", "startedAt": started, "connectedAt": started,
                "completedAt": started + timedelta(hours=5), "lastSeenAt": started, "outcome": "succeeded",
                "timeToConnectMs": 1000.0, "timeToFirstFrameMs": None, "sessionSeconds": 5 * 3600.0, "logonMs": None,
                "groupPolicyMs": None, "newSession": True, "shellReadyMs": None, "profileLoadMs": None, "credentialPromptMs": None,
                "clientOs": "", "clientType": "", "clientVersion": "", "transportType": "", "udpType": "", "shortpath": False,
                "gatewayRegion": "", "connectionType": "", "resourceAlias": "", "errorCount": 0, "firstErrorSymbolic": "",
                "firstErrorService": False, "disconnectSymbolic": "", "rttP50Ms": None, "rttP95Ms": None,
                "bandwidthP50Kbps": None, "networkSamples": 0,
            }
            store.replace_stream_window(
                database, stream=avd.STREAM_CONNECTIONS, workspace_id="law2", window_start=day_before,
                window_end=day_before + timedelta(days=1), records=[record], run_id="r2", collected_at=NOW,
            )
            data = build_cost(database, AvdFilters.parse(days=3, now=NOW, host_pools=[POOL]))
            pool = data["hostPools"][0]
            self.assertEqual(pool["users"], 3, "the window still shows every user")
            self.assertEqual(pool["sessionHours"], 9.0)
            # Heartbeats cover END_DAY only: 51 of cost, over END_DAY's 2 users and 4 hours.
            self.assertEqual(pool["unitCostBasis"], 51.0)
            self.assertEqual(pool["unitUsers"], 2)
            self.assertEqual(pool["costPerUser"], 25.5)
            self.assertEqual(pool["costPerSessionHour"], 12.75)
            self.assertEqual(data["summary"]["costPerUser"], 25.5)
            users = {row["user"]: row["allocatedCost"] for row in data["users"]}
            self.assertAlmostEqual(users["ann@example.test"], 38.25)
            self.assertAlmostEqual(users["cat@example.test"], 0.0)

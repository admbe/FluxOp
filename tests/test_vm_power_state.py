"""VM power state as inventory data, plus the permanent daily rollup.

Resource Graph code -> snapshot row -> inventory item, and the per-day VM
counts written to the operational store after a successful inventory sync
(PostgreSQL in production; the DuckDB development backend here).
"""
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from api.azure import ARG_QUERY, normalize_arg_resources
from api.database import FluxDatabase
from api.power_state import aggregate_vm_power_state, normalize_power_state
from api.synchronization import execute_azure_sync


SUBSCRIPTIONS = [{"subscriptionId": "sub-1", "label": "Production"}]


def arg_vm(
    name,
    code,
    *,
    os_type="Linux",
    size="Standard_D2s_v5",
    publisher="",
):
    return {
        "id": (
            "/subscriptions/sub-1/resourceGroups/rg/providers/"
            f"Microsoft.Compute/virtualMachines/{name}"
        ),
        "name": name,
        "resourceType": "Microsoft.Compute/virtualMachines",
        "subscriptionId": "SUB-1",
        "resourceGroup": "rg",
        "location": "westus3",
        "vmSize": size,
        "osType": os_type,
        "provisioningState": "Succeeded",
        "managedBy": "",
        "tags": {},
        "powerState": code,
        "planPublisher": publisher,
    }


def arg_disk():
    return {
        "id": "/subscriptions/sub-1/resourceGroups/rg/providers/Microsoft.Compute/disks/disk-1",
        "name": "disk-1",
        "resourceType": "Microsoft.Compute/disks",
        "subscriptionId": "sub-1",
        "resourceGroup": "rg",
        "location": "westus3",
        "skuName": "Premium_LRS",
        "tags": {},
        "powerState": "",
        "planPublisher": "",
    }


def sync_config():
    return SimpleNamespace(
        cost_management_enabled=False,
        drift_min_baseline_points=5,
        drift_mad_threshold=3.0,
        backup_storage_account_url="",
    )


class NormalizePowerStateTests(unittest.TestCase):
    def test_resource_graph_codes_map_to_short_states(self):
        for code, expected in (
            ("PowerState/running", "running"),
            ("PowerState/stopped", "stopped"),
            ("PowerState/deallocated", "deallocated"),
            ("PowerState/starting", "starting"),
            ("PowerState/stopping", "stopping"),
            ("PowerState/deallocating", "deallocating"),
            ("powerstate/RUNNING", "running"),
            (" PowerState/deallocated ", "deallocated"),
        ):
            with self.subTest(code=code):
                self.assertEqual(normalize_power_state(code), expected)

    def test_missing_or_unrecognised_codes_are_unknown(self):
        for code in (None, "", "PowerState/unknown", "PowerState/hibernated",
                     "ProvisioningState/succeeded"):
            with self.subTest(code=code):
                self.assertEqual(normalize_power_state(code), "unknown")


class ArgSnapshotMappingTests(unittest.TestCase):
    def test_arg_query_projects_power_state_and_plan_publisher(self):
        self.assertIn(
            "powerState = tostring(properties.extended.instanceView.powerState.code)",
            ARG_QUERY,
        )
        self.assertIn("planPublisher = tostring(plan.publisher)", ARG_QUERY)
        projection = ARG_QUERY.split("| project", 1)[1].split("| order by", 1)[0]
        self.assertIn("powerState", projection)
        self.assertIn("planPublisher", projection)

    def test_projected_arg_fields_land_in_snapshot_raw_json(self):
        resources = normalize_arg_resources(
            [
                arg_vm("vm-1", "PowerState/deallocated", publisher="cis"),
                arg_disk(),
            ],
            SUBSCRIPTIONS,
        )
        vm = next(item for item in resources if item["name"] == "vm-1")
        self.assertEqual(vm["raw"]["powerState"], "PowerState/deallocated")
        self.assertEqual(vm["raw"]["planPublisher"], "cis")

        with TemporaryDirectory() as temp:
            database = FluxDatabase(Path(temp) / "arg.duckdb")
            database.init()
            database.store_snapshot("sync-1", resources)
            with database.connect(read_only=True) as db:
                for table in ("resource_snapshots", "resources_current"):
                    rows = db.execute(
                        "SELECT name, "
                        "json_extract_string(raw_json, '$.powerState'), "
                        "json_extract_string(raw_json, '$.planPublisher') "
                        f"FROM {table} ORDER BY name"
                    ).fetchall()
                    self.assertEqual(
                        rows,
                        [("disk-1", "", ""), ("vm-1", "PowerState/deallocated", "cis")],
                        table,
                    )
                    # Read from raw_json, never added as columns:
                    # resource_snapshots is ART-indexed and must not be ALTERed.
                    columns = {
                        row[0]
                        for row in db.execute(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_name = ?",
                            [table],
                        ).fetchall()
                    }
                    self.assertFalse({"power_state", "plan_publisher"} & columns, table)


class InventoryPowerStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "inventory.duckdb")
        self.database.init()
        self.database.store_snapshot(
            "sync-1",
            normalize_arg_resources(
                [
                    arg_vm("vm-running", "PowerState/running", publisher="cis"),
                    arg_vm("vm-deallocated", "PowerState/deallocated"),
                    arg_vm("vm-unknown", ""),
                    arg_disk(),
                ],
                SUBSCRIPTIONS,
            ),
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_inventory_items_expose_power_state_for_virtual_machines(self):
        result = self.database.inventory()
        items = {item["name"]: item for item in result["items"]}

        self.assertEqual(items["vm-running"]["powerState"], "running")
        self.assertEqual(items["vm-running"]["powerStateCode"], "PowerState/running")
        self.assertEqual(items["vm-running"]["planPublisher"], "cis")
        self.assertEqual(items["vm-deallocated"]["powerState"], "deallocated")
        self.assertEqual(items["vm-unknown"]["powerState"], "unknown")
        self.assertIsNone(items["disk-1"]["powerState"])
        self.assertEqual(items["disk-1"]["powerStateCode"], "")
        self.assertEqual(
            result["facets"]["powerStates"], ["running", "deallocated", "unknown"]
        )

    def test_power_state_filter_matches_the_normalized_state(self):
        def names(state):
            return [
                item["name"]
                for item in self.database.inventory(power_state=state)["items"]
            ]

        self.assertEqual(names("deallocated"), ["vm-deallocated"])
        self.assertEqual(names("unknown"), ["vm-unknown"])
        self.assertEqual(names("stopped"), [])
        exported = list(self.database.iter_inventory_export(power_state="running"))
        self.assertEqual([item["name"] for item in exported], ["vm-running"])
        self.assertEqual(exported[0]["powerState"], "running")

    def test_older_snapshot_rows_without_the_keys_read_as_unknown(self):
        # Rows written before ARG_QUERY projected these keys have no
        # $.powerState or $.planPublisher in raw_json: NULL, i.e. unknown.
        legacy = arg_vm("vm-legacy", "")
        del legacy["powerState"], legacy["planPublisher"]
        self.database.store_snapshot(
            "sync-legacy", normalize_arg_resources([legacy], SUBSCRIPTIONS)
        )

        result = self.database.inventory()
        self.assertEqual([item["name"] for item in result["items"]], ["vm-legacy"])
        item = result["items"][0]
        self.assertEqual(item["powerState"], "unknown")
        self.assertEqual(item["powerStateCode"], "")
        self.assertEqual(item["planPublisher"], "")
        self.assertEqual(result["facets"]["powerStates"], ["unknown"])
        self.assertEqual(self.database.inventory(power_state="unknown")["total"], 1)
        self.assertEqual(self.database.inventory(power_state="running")["total"], 0)


class VmPowerStateRollupTests(unittest.TestCase):
    def test_aggregate_counts_only_virtual_machines_by_dimension(self):
        resources = normalize_arg_resources(
            [
                arg_vm("a", "PowerState/running"),
                arg_vm("b", "PowerState/running"),
                arg_vm("c", "PowerState/deallocated"),
                arg_vm("d", "PowerState/running", os_type="Windows", size="Standard_D4s_v5"),
                arg_vm("e", ""),
                arg_disk(),
            ],
            SUBSCRIPTIONS,
        )

        rows = aggregate_vm_power_state(resources)

        self.assertEqual(
            {(row["osType"], row["vmSize"], row["powerState"]): row["vmCount"] for row in rows},
            {
                ("Linux", "Standard_D2s_v5", "running"): 2,
                ("Linux", "Standard_D2s_v5", "deallocated"): 1,
                ("Linux", "Standard_D2s_v5", "unknown"): 1,
                ("Windows", "Standard_D4s_v5", "running"): 1,
            },
        )
        self.assertEqual({row["subscriptionId"] for row in rows}, {"sub-1"})
        self.assertEqual({row["subscriptionName"] for row in rows}, {"Production"})
        self.assertEqual({row["location"] for row in rows}, {"westus3"})

    def test_rollup_replaces_the_utc_day_and_reports_daily_totals(self):
        with TemporaryDirectory() as temp:
            database = FluxDatabase(Path(temp) / "rollup.duckdb")
            database.init()
            first = normalize_arg_resources(
                [arg_vm("a", "PowerState/running"), arg_vm("b", "PowerState/stopped"), arg_disk()],
                SUBSCRIPTIONS,
            )
            self.assertEqual(
                database.record_vm_power_state_daily(
                    first, captured_at=datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)
                ),
                2,
            )
            # 01:00 at UTC+5 is still 2026-09-10 in UTC: replaces, never adds.
            database.record_vm_power_state_daily(
                normalize_arg_resources([arg_vm("a", "PowerState/deallocated")], SUBSCRIPTIONS),
                captured_at=datetime(2026, 9, 11, 1, 0, tzinfo=timezone(timedelta(hours=5))),
            )
            database.record_vm_power_state_daily(
                normalize_arg_resources(
                    [arg_vm("a", "PowerState/running"), arg_vm("b", "PowerState/running")],
                    SUBSCRIPTIONS,
                ),
                captured_at=datetime(2026, 9, 11, 10, 0, tzinfo=timezone.utc),
            )

            self.assertEqual(
                database.vm_power_state_daily_totals(date(2026, 9, 1), date(2026, 9, 30)),
                [
                    {"date": "2026-09-10", "total": 1, "powerStates": {"deallocated": 1}},
                    {"date": "2026-09-11", "total": 2, "powerStates": {"running": 2}},
                ],
            )
            self.assertEqual(
                database.vm_power_state_daily_totals(date(2026, 9, 12), date(2026, 9, 30)),
                [],
            )

    @patch("api.synchronization._clients")
    def test_successful_inventory_sync_records_the_daily_rollup(self, clients):
        provider = Mock()
        provider.fetch.return_value = normalize_arg_resources(
            [arg_vm("a", "PowerState/running"), arg_vm("b", "PowerState/deallocated"), arg_disk()],
            SUBSCRIPTIONS,
        )
        clients.return_value = (provider, Mock())
        with TemporaryDirectory() as temp:
            database = FluxDatabase(Path(temp) / "sync.duckdb")
            database.init()
            sync_id = database.start_sync("managed_identity", sources=["inventory"])

            execute_azure_sync(
                database,
                sync_config(),
                sync_id,
                {"authMode": "managed_identity", "subscriptions": SUBSCRIPTIONS},
                ["inventory"],
            )

            self.assertEqual(database.latest_sync()["status"], "succeeded")
            today = datetime.now(timezone.utc).date()
            totals = database.vm_power_state_daily_totals(
                today - timedelta(days=1), today + timedelta(days=1)
            )
            self.assertEqual(len(totals), 1)
            self.assertEqual(totals[0]["powerStates"], {"deallocated": 1, "running": 1})

    @patch("api.synchronization._clients")
    def test_rollup_failure_does_not_fail_the_inventory_sync(self, clients):
        provider = Mock()
        provider.fetch.return_value = normalize_arg_resources(
            [arg_vm("a", "PowerState/running")], SUBSCRIPTIONS
        )
        clients.return_value = (provider, Mock())
        with TemporaryDirectory() as temp:
            database = FluxDatabase(Path(temp) / "sync-fail.duckdb")
            database.init()
            sync_id = database.start_sync("managed_identity", sources=["inventory"])

            with patch.object(
                database,
                "record_vm_power_state_daily",
                side_effect=RuntimeError("operational store unavailable"),
            ), self.assertLogs("api.synchronization", level="ERROR"):
                execute_azure_sync(
                    database,
                    sync_config(),
                    sync_id,
                    {"authMode": "managed_identity", "subscriptions": SUBSCRIPTIONS},
                    ["inventory"],
                )

            self.assertEqual(database.latest_sync()["status"], "succeeded")
            self.assertEqual(database.inventory()["total"], 1)


if __name__ == "__main__":
    unittest.main()

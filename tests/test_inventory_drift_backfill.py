"""Inventory -> Changes must report every resource created or deleted in the
selected window.

Each drift run diffs one inventory snapshot against its immediate
predecessor, and it used to run only at the tail of the synchronization that
stored the snapshot. A sync that failed after storing inventory, or was
recovered after a worker restart, left its snapshot without a run; the next
run then diffed against that un-diffed snapshot, so every create and delete in
the interval was never recorded. The window was also applied to when a run was
computed, and "All retained history" (windowDays=0) returned only the newest
run. These tests reproduce those undercounts with synthetic snapshots; every
identifier is fabricated.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from api.database import FluxDatabase
from api.synchronization import execute_azure_sync


SUBSCRIPTION = "00000000-0000-4000-8000-000000000001"
INVENTORY_SOURCE = "AzureResourceGraph"
INVENTORY_SCOPE = "configured-subscriptions"


def resource(
    name: str,
    resource_type: str = "microsoft.compute/disks",
    *,
    group: str = "rg-app",
    sku: str = "",
) -> dict:
    return {
        "resourceId": (
            f"/subscriptions/{SUBSCRIPTION}/resourceGroups/{group}"
            f"/providers/{resource_type}/{name}"
        ),
        "name": name,
        "resourceType": resource_type,
        "subscriptionId": SUBSCRIPTION,
        "subscriptionName": "Synthetic",
        "resourceGroup": group,
        "region": "westus3",
        "kind": "",
        "sku": sku,
        "managedBy": "",
        "tags": {},
    }


def names(result: dict, change_type: str) -> set[str]:
    return {
        item["resourceName"]
        for item in result["items"]
        if item["changeType"] == change_type
    }


class DriftBackfillTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "drift.duckdb")
        self.database.init()
        self.now = datetime.now(timezone.utc)

    def tearDown(self):
        self.temp.cleanup()

    def store(self, snapshot_id: str, resources: list[dict], days_ago: float) -> None:
        observed_at = self.now - timedelta(days=days_ago)
        with patch("api.database.utc_now", return_value=observed_at):
            self.database.store_snapshot(snapshot_id, resources)

    def changes(self, window_days: int) -> dict:
        return self.database.changes(window_days=window_days, limit=2000)

    def test_snapshot_without_a_drift_run_no_longer_hides_its_changes(self):
        baseline = [
            resource("disk-keep"),
            resource("disk-retired"),
            resource("vm-keep", "microsoft.compute/virtualmachines", sku="Standard_D2s_v5"),
        ]
        day_two = [item for item in baseline if item["name"] != "disk-retired"] + [
            resource("disk-new"),
            resource("nic-new", "microsoft.network/networkinterfaces"),
            resource("vm-new", "microsoft.compute/virtualmachines", sku="Standard_D4s_v5"),
        ]
        day_three = day_two + [
            resource("vm-new-monitor-agent", "microsoft.compute/virtualmachines/extensions"),
            resource("app-new", "microsoft.app/containerapps"),
        ]
        self.store("sync-1", baseline, days_ago=6)
        self.database.compute_inventory_drift("sync-1")
        # sync-2 stored its inventory, then failed (or its worker restarted)
        # before computing drift.
        self.store("sync-2", day_two, days_ago=4)
        self.store("sync-3", day_three, days_ago=1)
        self.database.compute_inventory_drift("sync-3")

        result = self.changes(7)

        self.assertEqual(
            names(result, "created"),
            {"disk-new", "nic-new", "vm-new", "vm-new-monitor-agent", "app-new"},
        )
        self.assertEqual(names(result, "deleted"), {"disk-retired"})
        self.assertEqual(result["summary"]["created"], 5)
        self.assertEqual(result["summary"]["deleted"], 1)
        # The newest run is still the one the latest-run views resolve to.
        anomalies = self.database.change_anomalies()["items"]
        self.assertTrue(anomalies)
        self.assertEqual({item["snapshotId"] for item in anomalies}, {"sync-3"})

    def test_window_follows_snapshot_observation_not_backfill_time(self):
        baseline = [resource("disk-keep")]
        self.store("sync-1", baseline, days_ago=40)
        self.database.compute_inventory_drift("sync-1")
        self.store("sync-2", baseline + [resource("disk-month-old")], days_ago=30)
        self.store(
            "sync-3",
            baseline + [resource("disk-month-old"), resource("disk-this-week")],
            days_ago=2,
        )
        # Backfills sync-2 now, 30 days after it was observed.
        self.database.compute_inventory_drift("sync-3")

        self.assertEqual(names(self.changes(7), "created"), {"disk-this-week"})
        ninety = self.changes(90)
        self.assertEqual(
            names(ninety, "created"), {"disk-month-old", "disk-this-week"}
        )
        observed = {
            item["resourceName"]: datetime.fromisoformat(item["observedAt"])
            for item in ninety["items"]
        }
        self.assertLess(
            abs(observed["disk-month-old"] - (self.now - timedelta(days=30))),
            timedelta(seconds=1),
        )

    def test_all_retained_history_is_not_only_the_newest_run(self):
        self.store("sync-1", [resource("disk-keep")], days_ago=3)
        self.database.compute_inventory_drift("sync-1")
        self.store("sync-2", [resource("disk-keep"), resource("disk-added")], days_ago=2)
        self.database.compute_inventory_drift("sync-2")
        retagged = resource("disk-keep")
        retagged["tags"] = {"owner": "platform"}
        self.store("sync-3", [retagged, resource("disk-added")], days_ago=1)
        self.database.compute_inventory_drift("sync-3")

        everything = self.changes(0)

        self.assertEqual(names(everything, "created"), {"disk-added"})
        self.assertEqual(names(everything, "retagged"), {"disk-keep"})

    def test_resource_id_casing_change_is_not_a_create_and_delete(self):
        mixed_case = resource("disk-case", group="RG-App")
        lower_case = resource("disk-case", group="RG-App")
        lower_case["resourceId"] = lower_case["resourceId"].lower()
        self.store("sync-1", [mixed_case], days_ago=2)
        self.database.compute_inventory_drift("sync-1")
        self.store("sync-2", [lower_case], days_ago=1)
        self.database.compute_inventory_drift("sync-2")

        result = self.changes(7)

        self.assertEqual(names(result, "created"), set())
        self.assertEqual(names(result, "deleted"), set())


def sync_config() -> SimpleNamespace:
    return SimpleNamespace(
        cost_management_enabled=False,
        drift_min_baseline_points=5,
        drift_mad_threshold=3.0,
        backup_storage_account_url="",
    )


class SynchronizationDriftTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "sync-drift.duckdb")
        self.database.init()
        self.integration = {
            "authMode": "managed_identity",
            "subscriptions": [{"subscriptionId": SUBSCRIPTION, "label": "Synthetic"}],
        }
        self.day_one = [resource("disk-keep")]
        self.day_two = self.day_one + [
            resource("disk-new"),
            resource("vm-new", "microsoft.compute/virtualmachines", sku="Standard_D2s_v5"),
        ]

    def tearDown(self):
        self.temp.cleanup()

    def run_inventory_sync(self, sync_id: str) -> None:
        execute_azure_sync(
            self.database, sync_config(), sync_id, self.integration, ["inventory"]
        )

    def new_sync(self) -> str:
        return self.database.start_sync("managed_identity", sources=["inventory"])

    def created(self) -> set[str]:
        return names(self.database.changes(window_days=7, limit=2000), "created")

    @patch("api.synchronization._clients")
    def test_recovered_sync_computes_drift_for_the_snapshot_it_stored(self, clients):
        provider = Mock()
        provider.fetch.return_value = self.day_one
        clients.return_value = (provider, Mock())
        self.run_inventory_sync(self.new_sync())

        # The second sync stores its inventory, then its worker restarts
        # before drift; a replacement worker recovers the same sync.
        recovered = self.new_sync()
        self.database.begin_sync_source(recovered, INVENTORY_SOURCE, INVENTORY_SCOPE)
        self.database.store_snapshot(recovered, self.day_two)
        self.database.finish_sync_source(
            recovered,
            INVENTORY_SOURCE,
            INVENTORY_SCOPE,
            "succeeded",
            len(self.day_two),
            "Collected before the restart.",
        )
        provider.fetch.reset_mock()
        self.run_inventory_sync(recovered)

        provider.fetch.assert_not_called()
        self.assertEqual(self.created(), {"disk-new", "vm-new"})
        self.assertEqual(self.database.latest_sync()["status"], "succeeded")

    @patch("api.synchronization._clients")
    def test_drift_failure_is_a_warning_and_the_next_sync_backfills_it(self, clients):
        provider = Mock()
        clients.return_value = (provider, Mock())
        provider.fetch.return_value = self.day_one
        self.run_inventory_sync(self.new_sync())

        provider.fetch.return_value = self.day_two
        with patch.object(
            self.database,
            "compute_inventory_drift",
            side_effect=RuntimeError("database transaction failed"),
        ):
            self.run_inventory_sync(self.new_sync())
        latest = self.database.latest_sync()
        self.assertEqual(latest["status"], "succeeded")
        self.assertIn("Inventory drift deferred", json.dumps(latest, default=str))
        self.assertEqual(self.created(), set())

        provider.fetch.return_value = self.day_two + [resource("disk-later")]
        self.run_inventory_sync(self.new_sync())

        self.assertEqual(self.created(), {"disk-new", "vm-new", "disk-later"})


if __name__ == "__main__":
    unittest.main()

"""A device deleted in LogicMonitor must not starve healthy devices or fail the metrics job.

Production 2026-09-12: device 133 answered 404 "device not found" on every run. It never received a
checkpoint, so the oldest-checkpoint-first target ordering kept it at the front of each 12-target
batch, and the job failed every 30 minutes with "LogicMonitor returned no completed metric targets".
"""
import dataclasses
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from api import jobs
from api.database import FluxDatabase
from api.telemetry import TelemetryError

MISSING = 'HTTP 404: {"errorMessage":"device<133> is not found","errorCode":1404,"errorDetail":null}'


def vm(name):
    return f"/subscriptions/sub/resourceGroups/rg/providers/microsoft.compute/virtualmachines/{name}"


def seed(database, devices):
    database.init()
    database.store_snapshot("inventory", [
        {"resourceId": vm(name), "name": name, "resourceType": "microsoft.compute/virtualmachines", "subscriptionId": "sub"}
        for _, name in devices
    ])
    run = database.start_telemetry_run("logicmonitor", "test")
    database.store_source_matches(run, [
        {"source": "logicmonitor", "sourceResourceId": device_id, "sourceName": name, "resourceId": vm(name),
         "status": "matched", "method": "azure_resource_id", "confidence": "high", "details": {"platform": "Windows"}}
        for device_id, name in devices
    ])
    database.finish_telemetry_run(run, "succeeded", len(devices), "matched")


def checkpoints(database):
    with database.connect(read_only=True) as db:
        return db.execute(
            "SELECT source_resource_id, status FROM telemetry_collection_checkpoints ORDER BY source_resource_id"
        ).fetchall()


def failing_provider(message):
    class Provider:
        def __init__(self, *args, **kwargs):
            pass

        def fetch_metrics(self, target, start, end, **kwargs):
            raise TelemetryError(message)

    return Provider


class MissingDeviceRulesTests(unittest.TestCase):
    def test_only_http_404_counts_as_a_missing_device(self):
        self.assertTrue(jobs._logicmonitor_device_missing(MISSING))
        self.assertFalse(jobs._logicmonitor_device_missing("HTTP 500: server error"))
        self.assertFalse(jobs._logicmonitor_device_missing("<urlopen error timed out>"))

    def test_a_run_fails_only_when_real_errors_leave_nothing_completed(self):
        self.assertFalse(jobs._logicmonitor_run_failed(3, 0, 3))
        self.assertTrue(jobs._logicmonitor_run_failed(3, 0, 2))
        self.assertFalse(jobs._logicmonitor_run_failed(3, 1, 2))
        self.assertFalse(jobs._logicmonitor_run_failed(0, 0, 0))


class MissingDeviceRotationTests(unittest.TestCase):
    def test_a_not_found_checkpoint_moves_the_device_behind_healthy_ones(self):
        with TemporaryDirectory() as temp:
            database = FluxDatabase(Path(temp) / "rotation.duckdb")
            seed(database, [("133", "a-deleted-vm"), ("42", "b-healthy-vm")])
            first = database.logicmonitor_metric_targets(1, initial_hours=8, maximum_window_hours=12)[0]
            self.assertEqual(first["sourceResourceId"], "133")

            database.update_telemetry_checkpoint("133", first["windowEnd"], status="not_found", message=MISSING)

            after = database.logicmonitor_metric_targets(2, initial_hours=8, maximum_window_hours=12)
            self.assertEqual([target["sourceResourceId"] for target in after], ["42", "133"])


class MetricsJobTests(unittest.TestCase):
    def run_job(self, temp, database, provider):
        # The summary and right-sizing steps after collection read tables other syncs create; they are
        # outside this behaviour, so they are stubbed. Target selection and checkpoints are real.
        settings = dataclasses.replace(jobs.settings, database_path=Path(temp) / "job.duckdb")
        with patch.object(jobs, "database", database), patch.object(jobs, "settings", settings), \
                patch.object(jobs, "LogicMonitorProvider", provider), \
                patch.object(database, "summarize_logicmonitor_samples", return_value=0), \
                patch.object(database, "compute_rightsizing_recommendations", return_value=0):
            return jobs.logicmonitor_metrics_sync()

    def test_a_batch_of_missing_devices_succeeds_and_records_not_found_checkpoints(self):
        with TemporaryDirectory() as temp:
            database = FluxDatabase(Path(temp) / "job.duckdb")
            seed(database, [("133", "a-deleted-vm"), ("134", "b-deleted-vm")])

            self.assertEqual(self.run_job(temp, database, failing_provider(MISSING)), 0)

            self.assertEqual(checkpoints(database), [("133", "not_found"), ("134", "not_found")])

    def test_real_errors_with_nothing_completed_still_fail_and_leave_no_checkpoint(self):
        with TemporaryDirectory() as temp:
            database = FluxDatabase(Path(temp) / "job.duckdb")
            seed(database, [("42", "a-healthy-vm")])

            self.assertEqual(self.run_job(temp, database, failing_provider("HTTP 500: server error")), 1)

            self.assertEqual(checkpoints(database), [])


if __name__ == "__main__":
    unittest.main()

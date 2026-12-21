"""The embedded sync worker must outlive database errors (incident 2026-09-14).

PostgreSQL restarted at 07:49 UTC. The lost connection escaped the worker loop,
the thread ended, and nothing restarted it, so four scheduled syncs sat queued
for seven hours while every job that queued them reported success. Earlier that
day two advisor syncs failed outright because they met a busy analytical writer.
"""

import unittest
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from api import synchronization
from api.database import DatabaseBusyError, FluxDatabase


class _Stop:
    """A stop event that records waits instead of sleeping."""

    def __init__(self):
        self.stopped = False
        self.waits = []

    def is_set(self):
        return self.stopped

    def wait(self, seconds):
        self.waits.append(seconds)
        return self.stopped

    def set(self):
        self.stopped = True


def _config(path):
    return SimpleNamespace(
        database_path=path,
        sync_worker_poll_seconds=5,
        analytics_snapshot_publish=False,
    )


class WorkerLoopTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = _config(Path(temp.name) / "flux.duckdb")
        lease = patch.object(synchronization, "deployment_lease", lambda path: nullcontext())
        lease.start()
        self.addCleanup(lease.stop)

    def test_worker_survives_a_lost_database_connection_and_keeps_polling(self):
        stop = _Stop()
        calls = []

        def process(database, config):
            calls.append(1)
            if len(calls) == 1:
                raise ConnectionError("the database system is shutting down")
            stop.set()
            return False

        with patch.object(synchronization, "process_sync_queue_once", side_effect=process):
            with self.assertLogs("api.synchronization", level="ERROR") as logs:
                synchronization._run_sync_worker(MagicMock(), self.config, stop)

        self.assertEqual(len(calls), 2)
        self.assertEqual(stop.waits[0], synchronization.WORKER_ERROR_BACKOFF_SECONDS)
        self.assertIn("the database system is shutting down", "\n".join(logs.output))

    def test_backoff_doubles_to_the_cap_and_resets_after_a_clean_poll(self):
        stop = _Stop()
        outcomes = [RuntimeError("down")] * 6 + [False, RuntimeError("down again"), "stop"]

        def process(database, config):
            outcome = outcomes.pop(0)
            if outcome == "stop":
                stop.set()
                return False
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with patch.object(synchronization, "process_sync_queue_once", side_effect=process):
            with self.assertLogs("api.synchronization", level="ERROR"):
                synchronization._run_sync_worker(MagicMock(), self.config, stop)

        self.assertEqual(stop.waits[:6], [15.0, 30.0, 60.0, 120.0, 240.0, 300.0])
        # A clean poll waits the normal interval, and the next error starts over.
        self.assertEqual(stop.waits[6:8], [5, 15.0])

    def test_worker_retries_initialisation_after_a_database_error(self):
        stop = _Stop()
        database = MagicMock()
        database.init.side_effect = [ConnectionError("connection refused"), None]

        def process(database, config):
            stop.set()
            return False

        with patch.object(synchronization, "process_sync_queue_once", side_effect=process):
            with self.assertLogs("api.synchronization", level="ERROR"):
                synchronization._run_sync_worker(database, self.config, stop)

        self.assertEqual(database.init.call_count, 2)


class DeferredSyncTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.database = FluxDatabase(Path(temp.name) / "test.duckdb")
        self.database.init()
        self.config = _config(self.database.path)

    def _claimed_sync(self):
        sync_id = self.database.start_sync("managed_identity", trigger="scheduled", sources=["advisor"])
        self.assertEqual(self.database.claim_next_sync()["id"], sync_id)
        return sync_id

    def test_busy_writer_hands_the_sync_back_for_a_later_retry(self):
        sync_id = self._claimed_sync()

        with patch.object(synchronization, "_clients", side_effect=DatabaseBusyError(15.0)):
            with self.assertRaises(synchronization.SyncDeferred):
                synchronization.execute_azure_sync(self.database, self.config, sync_id, {}, ["advisor"])

        queued = self.database.latest_sync()
        self.assertEqual(queued["status"], "queued")
        self.assertIsNone(queued["claimedAt"])
        self.assertIn("busy behind a long-running writer", queued["stageMessage"])
        # Not claimable again until its retry-after time has passed...
        self.assertIsNone(self.database.claim_next_sync())
        with self.database.operational_connect() as db:
            db.execute(
                "UPDATE sync_runs SET claim_expires_at = ? WHERE id = ?",
                [datetime(2000, 1, 1, tzinfo=timezone.utc), sync_id],
            )
        # ...then it is claimed like any queued sync, not as a recovery.
        retried = self.database.claim_next_sync()
        self.assertEqual(retried["id"], sync_id)
        self.assertFalse(retried["recovered"])

    def test_other_errors_still_fail_the_sync(self):
        sync_id = self._claimed_sync()

        with patch.object(synchronization, "_clients", side_effect=RuntimeError("bad credential")):
            synchronization.execute_azure_sync(self.database, self.config, sync_id, {}, ["advisor"])

        self.assertEqual(self.database.latest_sync()["status"], "failed")

    def test_a_deferred_sync_is_not_reported_as_processed(self):
        self.database.start_sync("managed_identity", trigger="scheduled", sources=["advisor"])

        with patch.object(synchronization, "execute_azure_sync", side_effect=synchronization.SyncDeferred("busy")):
            self.assertFalse(synchronization.process_sync_queue_once(self.database, self.config))


if __name__ == "__main__":
    unittest.main()

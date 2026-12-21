"""Production fixes of 2026-09-13 (branch fix/ops-snapshot-space-lease-and-log-noise).

1. Snapshot publication stages where there is room (ENOSPC on /tmp) and the
   web's snapshot cache never holds more than the active + one incoming file.
2. Scheduled jobs wait FLUX_WRITER_LEASE_WAIT_SECONDS for the writer lease
   and exit with the retry-next-run code when it stays busy.
3. Disk tiering writes take database.writer_lease().
4. A server-dropped idle PostgreSQL connection is counted, not warned with a
   traceback.
5. retail_price_snapshots is pruned without ever losing a key's newest row
   or newest matched price.
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
import time
import unittest
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pg8000.dbapi

from api import analytics_snapshot as snapshots
from api import disk_tiering_store as tiering
from api import jobs
from api.analytics_snapshot import (
    STAGING_OWNER_FILE,
    STAGING_PREFIX,
    AnalyticsSnapshotManager,
    LocalSnapshotStorage,
    SnapshotPublisher,
    SnapshotStagingError,
    SnapshotValidationError,
    choose_staging_directory,
    remove_stale_staging,
)
from api.database import DatabaseBusyError, FluxDatabase
from api.operational_store import OperationalStore, WriterLeaseTimeout
from api.retail_price_retention import prune_retail_price_snapshots

UTC = timezone.utc
Usage = namedtuple("Usage", "total used free")
GIB = 1024 ** 3


def _usage_by_path(spaces: dict[Path, int]):
    """A shutil.disk_usage stand-in: free bytes per directory, else 1 TiB."""

    def disk_usage(path: str) -> Usage:
        free = spaces.get(Path(path), 1024 * GIB)
        return Usage(total=2 * free + 1, used=free + 1, free=free)

    return disk_usage


# -- 1. snapshot staging ---------------------------------------------------------


class StagingDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.database_path = self.root / "data" / "flux.duckdb"
        self.database_path.parent.mkdir(parents=True)
        self.database_path.write_bytes(b"x" * 1000)
        self.tmp = self.root / "tmp"
        self.configured = self.root / "configured"
        self.beside = self.database_path.parent / ".snapshot-staging"

    def tearDown(self):
        self.temp.cleanup()

    def choose(self, spaces, configured=None, required=1200):
        return choose_staging_directory(
            self.database_path,
            required,
            configured=configured,
            disk_usage=_usage_by_path(spaces),
            temp_directory=self.tmp,
        )

    def test_configured_directory_is_preferred_when_it_has_room(self):
        chosen, free = self.choose({self.configured: 5000}, configured=self.configured)
        self.assertEqual(chosen, self.configured)
        self.assertEqual(free, 5000)
        self.assertTrue(self.configured.is_dir())

    def test_temp_directory_is_the_default(self):
        chosen, _free = self.choose({})
        self.assertEqual(chosen, self.tmp)

    def test_full_temp_falls_back_next_to_the_database(self):
        # The production case: /tmp had less than the 23.6 GB copy needs
        # while the /home share had 457 GB free.
        chosen, free = self.choose({self.tmp: 100, self.configured: 100}, configured=self.configured)
        self.assertEqual(chosen, self.beside)
        self.assertGreaterEqual(free, 1200)
        self.assertTrue(self.beside.is_dir())

    def test_requirement_is_database_plus_wal_times_headroom(self):
        (self.root / "data" / "flux.duckdb.wal").write_bytes(b"w" * 500)
        self.assertEqual(snapshots.snapshot_staging_requirement(self.database_path), 1800)

    def test_no_room_anywhere_lists_every_candidate(self):
        with self.assertRaises(SnapshotStagingError) as raised:
            self.choose({self.tmp: 10, self.beside: 20})
        message = str(raised.exception)
        self.assertIn(str(self.tmp), message)
        self.assertIn(str(self.beside), message)
        self.assertIn("FLUX_SNAPSHOT_STAGING_DIRECTORY", message)

    def test_stale_staging_directories_are_removed_but_live_ones_kept(self):
        self.tmp.mkdir()
        crashed = self.tmp / f"{STAGING_PREFIX}crashed"
        crashed.mkdir()
        (crashed / "candidate.duckdb").write_bytes(b"c" * 100)
        live = self.tmp / f"{STAGING_PREFIX}live"
        live.mkdir()
        (live / STAGING_OWNER_FILE).write_text(str(os.getpid()))
        unrelated = self.tmp / "something-else"
        unrelated.mkdir()

        removed = remove_stale_staging(self.tmp)

        self.assertEqual(removed, [crashed.name])
        self.assertFalse(crashed.exists())
        self.assertTrue(live.exists())
        self.assertTrue(unrelated.exists())

    def test_choose_removes_stale_directories_before_measuring(self):
        self.tmp.mkdir()
        crashed = self.tmp / f"{STAGING_PREFIX}old"
        crashed.mkdir()
        chosen, _free = self.choose({})
        self.assertEqual(chosen, self.tmp)
        self.assertFalse(crashed.exists())


class _RecordingStorage(LocalSnapshotStorage):
    def __init__(self, directory: Path):
        super().__init__(directory)
        self.uploaded_from: list[Path] = []
        self.downloads = 0

    def upload(self, source: Path, name: str, metadata=None) -> None:
        self.uploaded_from.append(Path(source))
        super().upload(source, name, metadata)

    def download(self, name: str, target: Path) -> None:
        self.downloads += 1
        super().download(name, target)


class PublisherStagingTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.database = FluxDatabase(self.root / "data" / "flux.duckdb")
        self.database.init()
        self.storage = _RecordingStorage(self.root / "snapshots")

    def tearDown(self):
        self.database.attach_read_snapshot(None)
        self.temp.cleanup()

    def test_publication_stages_beside_the_database_when_tmp_is_full(self):
        import tempfile

        beside = self.database.path.parent / ".snapshot-staging"
        publisher = SnapshotPublisher(
            self.database,
            self.storage,
            disk_usage=_usage_by_path({Path(tempfile.gettempdir()): 0, beside: 500 * GIB}),
        )
        publication = publisher.publish()
        self.assertEqual(publication["status"], "approved")
        self.assertEqual(len(self.storage.uploaded_from), 1)
        staged = self.storage.uploaded_from[0]
        self.assertEqual(staged.parent.parent, beside)
        self.assertTrue(staged.parent.name.startswith(STAGING_PREFIX))
        # The staging directory is gone once the publication completes.
        self.assertEqual(list(beside.glob(f"{STAGING_PREFIX}*")), [])

    def test_publication_fails_clearly_when_no_volume_has_room(self):
        publisher = SnapshotPublisher(
            self.database, self.storage, disk_usage=lambda path: Usage(1, 1, 0)
        )
        with self.assertRaises(SnapshotStagingError):
            publisher.publish()
        self.assertEqual(self.storage.uploaded_from, [])
        self.assertIsNone(self.database.latest_analytics_publication())


class ManagerCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.database = FluxDatabase(self.root / "flux.duckdb")
        self.database.init()
        self.storage = _RecordingStorage(self.root / "snapshots")
        self.cache = self.root / "snapshot-cache"
        self.publisher = SnapshotPublisher(self.database, self.storage, retention=5)
        self.manager = AnalyticsSnapshotManager(self.database, self.storage, self.cache)

    def tearDown(self):
        self.database.attach_read_snapshot(None)
        self.temp.cleanup()

    def cached(self) -> list[str]:
        return sorted(path.name for path in self.cache.glob("flux-analytics-*.duckdb"))

    def test_cache_holds_only_the_active_snapshot_after_a_refresh(self):
        first = self.publisher.publish()
        self.cache.mkdir(parents=True, exist_ok=True)
        # Leftovers from an earlier process life and a junk newer name.
        (self.cache / "flux-analytics-00000000.duckdb").write_bytes(b"old")
        (self.cache / "flux-analytics-99999999.duckdb").write_bytes(b"junk")

        self.assertTrue(self.manager.refresh_once())

        self.assertEqual(self.cached(), [first["fileName"]])

    def test_previous_version_is_dropped_after_a_swap(self):
        first = self.publisher.publish()
        self.assertTrue(self.manager.refresh_once())
        second = self.publisher.publish(force=True)
        self.assertTrue(self.manager.refresh_once())
        self.assertEqual(self.manager.active_version, second["version"])
        names = self.cached()
        self.assertIn(second["fileName"], names)
        # Never more than the active file plus one other (the previous
        # version until its unlink succeeds, which Linux does at once).
        self.assertLessEqual(len(names), 2)
        if os.name == "posix":
            self.assertEqual(names, [second["fileName"]])
        else:
            self.assertLessEqual(set(names), {first["fileName"], second["fileName"]})

    def test_snapshot_failing_validation_is_discarded_and_not_retried(self):
        publication = self.publisher.publish()
        with patch.object(
            snapshots, "validate_candidate",
            side_effect=SnapshotValidationError("torn segment"),
        ):
            self.assertFalse(self.manager.refresh_once())
            self.assertEqual(self.cached(), [])
            downloads = self.storage.downloads
            # The same version is not downloaded again on the next tick.
            self.assertFalse(self.manager.refresh_once())
            self.assertEqual(self.storage.downloads, downloads)
        self.assertIsNone(self.manager.active_version)
        self.assertIsNone(self.database.read_snapshot_path)
        # A newer approved version is adopted normally.
        newer = self.publisher.publish(force=True)
        self.assertGreater(newer["version"], publication["version"])
        self.assertTrue(self.manager.refresh_once())
        self.assertEqual(self.cached(), [newer["fileName"]])


# -- 2. writer lease wait --------------------------------------------------------


class WriterLeaseWaitTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(
            Path(self.temp.name) / "flux.duckdb", writer_lease_wait_seconds=300
        )

    def tearDown(self):
        self.temp.cleanup()

    def _fake_global_lease(self, seen: list[float]):
        @contextlib.contextmanager
        def lease(timeout: float = -1.0):
            seen.append(timeout)
            yield

        return lease

    def test_jobs_database_waits_the_configured_seconds_by_default(self):
        seen: list[float] = []
        with patch.object(
            self.database._operational, "duckdb_writer_lease", self._fake_global_lease(seen)
        ):
            with self.database.writer_lease():
                pass
            with self.database.writer_lease(timeout=-1):
                pass
        self.assertEqual(seen, [300.0, -1])

    def test_web_database_keeps_the_fail_fast_default(self):
        web = FluxDatabase(Path(self.temp.name) / "web.duckdb")
        seen: list[float] = []
        with patch.object(web._operational, "duckdb_writer_lease", self._fake_global_lease(seen)):
            with web.writer_lease():
                pass
        self.assertEqual(seen, [0.0])

    def test_app_service_mutable_open_without_explicit_lease_takes_global_lease(self):
        # The embedded sync worker's database.init() opens the mutable file
        # without writer_lease(). On 2026-09-19 a fail-closed check refused
        # that on App Service and the worker never initialised; connect()
        # takes the global lease itself, so the open must proceed under it.
        seen: list[float] = []
        with patch.dict(os.environ, {"WEBSITE_SITE_NAME": "FluxFinOps"}), patch.object(
            self.database._operational, "database_url", "postgresql://flux.example/flux"
        ), patch.object(
            self.database._operational, "duckdb_writer_lease", self._fake_global_lease(seen)
        ):
            with self.database.connect() as db:
                self.assertEqual(db.execute("SELECT 1").fetchone()[0], 1)
        self.assertEqual(len(seen), 1)

    def test_timeout_message_states_the_real_wait_and_the_holder(self):
        error = WriterLeaseTimeout(300.2, "FluxFinOps/flux-cost-history pid 4242, active")
        self.assertEqual(error.waited, 300.2)
        self.assertIn("300.2s", str(error))
        self.assertIn("held by FluxFinOps/flux-cost-history pid 4242", str(error))
        self.assertNotIn("held by", str(WriterLeaseTimeout(0.0)))

    def test_busy_message_for_jobs_names_wait_setting_and_holder(self):
        message = jobs.writer_lease_busy_message(
            "FOCUS Cost import", WriterLeaseTimeout(300.0, "FluxFinOps/flux-cost pid 7")
        )
        self.assertTrue(message.startswith("FOCUS Cost import skipped"))
        self.assertIn("waited 300.0s", message)
        self.assertIn("FLUX_WRITER_LEASE_WAIT_SECONDS=", message)
        self.assertIn("held by FluxFinOps/flux-cost pid 7", message)
        self.assertIn("next scheduled run retries", message)
        # connect()'s bounded wait carries no holder; the message still reads.
        fallback = jobs.writer_lease_busy_message("Job", DatabaseBusyError(15.0))
        self.assertIn("gave up after 15.0s", fallback)

    def test_retry_code_is_the_partial_warning_class_not_a_failure(self):
        self.assertEqual(jobs.EXIT_RETRY_NEXT_RUN, jobs.EXIT_PARTIAL)
        self.assertNotEqual(jobs.EXIT_RETRY_NEXT_RUN, 1)


class _FakeJobDatabase:
    """Just enough of FluxDatabase for the job wrappers under test."""

    def __init__(self):
        self.focus_finished: list[dict] = []
        self.telemetry_finished: list[tuple] = []

    def init(self):
        pass

    def integration(self):
        return {
            "enabled": True,
            "authMode": "managed_identity",
            "tenantId": "",
            "subscriptions": [{"subscriptionId": "sub-1", "label": "One"}],
        }

    @contextlib.contextmanager
    def singleton_lease(self, name):
        yield

    def start_focus_import(self, run_id):
        pass

    def finish_focus_import(self, run_id, **kwargs):
        self.focus_finished.append(kwargs)

    def start_telemetry_run(self, source):
        return "run-1"

    def finish_telemetry_run(self, run_id, status, count, message):
        self.telemetry_finished.append((status, count, message))


class JobLeaseBusyExitTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.fake = _FakeJobDatabase()
        self.patches = [
            patch.object(jobs, "database", self.fake),
            patch.object(jobs, "deployment_lease", lambda path: contextlib.nullcontext()),
            patch.object(
                jobs,
                "settings",
                dataclasses.replace(
                    jobs.settings,
                    focus_cost_enabled=True,
                    focus_local_path=Path(self.temp.name),
                    writer_lease_wait_seconds=300.0,
                ),
            ),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in self.patches:
            item.stop()
        self.temp.cleanup()

    def test_focus_import_exits_retry_next_run_and_records_skipped(self):
        busy = WriterLeaseTimeout(300.0, "FluxFinOps/flux-cost-history pid 99, active")
        with patch.object(jobs, "local_manifests", return_value=[]), \
                patch.object(jobs, "import_manifests", side_effect=busy):
            code = jobs.focus_cost_sync()
        self.assertEqual(code, jobs.EXIT_RETRY_NEXT_RUN)
        self.assertEqual(len(self.fake.focus_finished), 1)
        finished = self.fake.focus_finished[0]
        self.assertEqual(finished["status"], "skipped")
        self.assertIn("waited 300.0s", finished["message"])
        self.assertIn("flux-cost-history pid 99", finished["message"])

    def test_other_errors_still_fail_the_focus_import(self):
        with patch.object(jobs, "local_manifests", return_value=[]), \
                patch.object(jobs, "import_manifests", side_effect=RuntimeError("boom")):
            self.assertEqual(jobs.focus_cost_sync(), 1)
        self.assertEqual(self.fake.focus_finished[0]["status"], "failed")

    def test_disk_tiering_exits_retry_next_run_when_the_lease_is_busy(self):
        from api import disk_tiering_job

        with patch.object(
            disk_tiering_job, "run_disk_tiering", side_effect=WriterLeaseTimeout(300.0)
        ):
            code = disk_tiering_job.disk_tiering_sync()
        self.assertEqual(code, jobs.EXIT_RETRY_NEXT_RUN)
        status, _count, message = self.fake.telemetry_finished[-1]
        self.assertEqual(status, "failed")
        self.assertIn("Disk tiering skipped", message)


# -- 3. disk tiering writes under the lease --------------------------------------


class DiskTieringLeaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "flux.duckdb")
        self.database.init()

    def tearDown(self):
        self.temp.cleanup()

    def test_every_mutable_write_holds_the_writer_lease(self):
        database = self.database
        depths: list[int] = []
        original_connect = database.connect

        @contextlib.contextmanager
        def connect(read_only: bool = False):
            if not read_only:
                depths.append(database._writer_lease_depth)
            with original_connect(read_only=read_only) as db:
                yield db

        now = datetime(2026, 9, 13, 12, 0, tzinfo=UTC)
        with patch.object(database, "connect", connect):
            stored = tiering.store_round(
                database,
                run_id="disk-tiering-test",
                ingested_at=now,
                io_rows=[
                    {"disk_id": "/disks/a", "hour_start": now - timedelta(hours=1), "samples": 12,
                     "read_iops_avg": 1.0, "read_iops_peak": 2.0}
                ],
                io_windows=[(["/disks/a"], now - timedelta(hours=2), now)],
                checkpoints=[("/disks/a", tiering.IO_STREAM, now, "covered", "Collected.")],
            )
            pruned = tiering.prune_rollups(database, cutoff=now - timedelta(days=35))
            counts = tiering.store_assessment_run(
                database,
                run={
                    "runId": "disk-tiering-test", "computedAt": now, "status": "succeeded",
                    "windowStart": now - timedelta(days=14), "windowEnd": now, "windowDays": 14,
                    "diskCount": 0, "pricedCount": 0, "currency": "USD",
                    "thresholds": {}, "collection": {}, "message": "test",
                },
                records=[],
            )
        self.assertEqual(stored, 1)
        self.assertEqual(pruned, {"disk_io_hourly": 0, "disk_lun_hourly": 0})
        self.assertEqual(counts, {"assessments": 0, "valuations": 0})
        # store_round, prune_rollups, store_assessment_run and its valuation
        # refresh: four mutable opens, each inside writer_lease() (depth
        # >= 1), none held across calls.
        self.assertEqual(len(depths), 4)
        self.assertTrue(all(depth >= 1 for depth in depths), depths)
        self.assertEqual(database._writer_lease_depth, 0)


# -- 4. dropped idle PostgreSQL connections --------------------------------------


class _FakePgConnection:
    def __init__(self, *, dead: bool = False, close_error: Exception | None = None):
        self.dead = dead
        self.close_error = close_error
        self.pings = 0
        self.closed = False

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        self.pings += 1
        if self.dead:
            raise pg8000.dbapi.InterfaceError("network error")

    def fetchone(self):
        return (1,)

    def close(self):
        self.closed = True
        if self.close_error is not None:
            raise self.close_error

    def commit(self):
        pass

    def rollback(self):
        pass


class DroppedIdleConnectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.store = OperationalStore(
            database_url="postgresql://flux:secret@db.example.invalid/flux",
            duckdb_path=Path(self.temp.name) / "operational.duckdb",
        )
        self.fresh = _FakePgConnection()
        self.new_patch = patch.object(
            OperationalStore, "_new_connection", lambda store: self.fresh
        )
        self.new_patch.start()

    def tearDown(self):
        self.new_patch.stop()
        self.temp.cleanup()

    def _park(self, connection, idle_for: float):
        self.store._idle.put_nowait((connection, time.monotonic() - idle_for))

    def test_dropped_idle_connection_is_replaced_and_counted_without_warning(self):
        dead = _FakePgConnection(
            dead=True, close_error=pg8000.dbapi.InterfaceError("network error")
        )
        self._park(dead, idle_for=3600)
        with self.assertNoLogs("flux.operational_store", level="WARNING"), \
                self.assertLogs("flux.operational_store", level="DEBUG") as logs:
            connection = self.store._acquire()
        self.store._release(connection, healthy=True)
        self.assertIs(connection, self.fresh)
        self.assertTrue(dead.closed)
        self.assertEqual(self.store.pool_metrics()["droppedIdle"], 1)
        self.assertTrue(any("dropped by the server" in line for line in logs.output))

    def test_later_drops_are_only_counted(self):
        for _ in range(3):
            self._park(_FakePgConnection(dead=True), idle_for=3600)
            connection = self.store._acquire()
            self.store._release(connection, healthy=False)
        self.assertEqual(self.store.pool_metrics()["droppedIdle"], 3)

    def test_recently_idle_connection_is_not_pinged(self):
        parked = _FakePgConnection()
        self._park(parked, idle_for=1)
        connection = self.store._acquire()
        self.store._release(connection, healthy=True)
        self.assertIs(connection, parked)
        self.assertEqual(parked.pings, 0)

    def test_long_idle_connection_is_pinged(self):
        parked = _FakePgConnection()
        self._park(parked, idle_for=3600)
        connection = self.store._acquire()
        self.store._release(connection, healthy=True)
        self.assertIs(connection, parked)
        self.assertEqual(parked.pings, 1)

    def test_unexpected_close_error_still_warns_without_traceback(self):
        odd = _FakePgConnection(close_error=pg8000.dbapi.DatabaseError("catalog on fire"))
        self._park(odd, idle_for=0)
        connection = self.store._acquire()
        with self.assertLogs("flux.operational_store", level="WARNING") as logs:
            self.store._release(connection, healthy=False)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("close failed", logs.output[0])
        self.assertIn("catalog on fire", logs.output[0])
        self.assertNotIn("Traceback", logs.output[0])
        self.assertEqual(self.store.pool_metrics()["droppedIdle"], 0)

    def test_application_name_carries_the_webjob_name(self):
        from api.operational_store import _process_application_name

        with patch.dict(os.environ, {"WEBJOBS_NAME": "flux-cost-history"}):
            self.assertEqual(_process_application_name(), "FluxFinOps/flux-cost-history")
        with patch.dict(os.environ, {"WEBJOBS_NAME": ""}):
            self.assertEqual(_process_application_name(), "FluxFinOps")


# -- 5. retail price retention ---------------------------------------------------


class RetailPriceRetentionTests(unittest.TestCase):
    NOW = datetime(2026, 9, 13, 12, 0, tzinfo=UTC)

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "flux.duckdb")
        self.database.init()

    def tearDown(self):
        self.temp.cleanup()

    def _run(self, snapshot_id: str, age_days: int, rows: list[tuple[str, str, float | None]]):
        prices = [
            {
                "region": "eastus", "targetSku": sku, "operatingSystem": "linux",
                "licenseModel": "", "priceProfile": "linux", "currency": "USD",
                "status": status, "hourlyPrice": price,
                "monthlyPrice": None if price is None else price * 730,
                "message": "", "raw": {},
            }
            for sku, status, price in rows
        ]
        self.database.store_retail_prices(snapshot_id, prices, complete=False)
        with self.database.connect() as db:
            db.execute(
                "UPDATE retail_price_snapshots SET observed_at = ? WHERE snapshot_id = ?",
                [self.NOW - timedelta(days=age_days), snapshot_id],
            )

    def _current(self) -> dict[str, tuple[str, float | None]]:
        with self.database.connect(read_only=True) as db:
            return {
                row[0]: (row[1], row[2])
                for row in db.execute(
                    "SELECT arm_sku_name, snapshot_id, hourly_price FROM retail_prices_current"
                ).fetchall()
            }

    def _rows(self) -> set[tuple[str, str]]:
        with self.database.connect(read_only=True) as db:
            return {
                (row[0], row[1])
                for row in db.execute(
                    "SELECT arm_sku_name, snapshot_id FROM retail_price_snapshots"
                ).fetchall()
            }

    def test_keeps_newest_attempt_newest_matched_price_and_the_window(self):
        # A: last good price is old, later attempts errored -> keep r1 and r3.
        # B: matched every run -> only the newest survives past the window.
        # C: one old matched row -> kept forever.
        # D: two errors inside the window -> both kept.
        self._run("r1", 200, [("A", "matched", 1.0), ("B", "matched", 2.0), ("C", "matched", 3.0)])
        self._run("r2", 100, [("A", "error", None), ("B", "matched", 2.1)])
        self._run("r3", 1, [("A", "error", None), ("B", "matched", 2.2)])
        self._run("r4", 60, [("D", "error", None)])
        self._run("r5", 30, [("D", "error", None)])
        before = self._current()

        result = prune_retail_price_snapshots(self.database, retention_days=90, now=self.NOW)

        # Gone: A r2 (superseded error), B r1 and B r2 (superseded prices).
        self.assertEqual(result["deleted"], 3)
        self.assertEqual(
            self._rows(),
            {("A", "r1"), ("A", "r3"), ("B", "r3"), ("C", "r1"), ("D", "r4"), ("D", "r5")},
        )
        self.assertEqual(result["remaining"], 6)
        self.assertEqual(self._current(), before)
        self.assertEqual(before["A"], ("r1", 1.0))
        self.assertEqual(before["B"], ("r3", 2.2))

    def test_zero_retention_disables_the_sweep(self):
        self._run("r1", 400, [("A", "error", None), ("A2", "error", None)])
        self._run("r2", 1, [("A", "error", None)])
        result = prune_retail_price_snapshots(self.database, retention_days=0, now=self.NOW)
        self.assertTrue(result["disabled"])
        self.assertEqual(result["deleted"], 0)
        self.assertEqual(len(self._rows()), 3)

    def test_sweep_runs_inside_the_writer_lease(self):
        self._run("r1", 400, [("A", "matched", 1.0)])
        self._run("r2", 1, [("A", "matched", 1.1)])
        depths: list[int] = []
        original_connect = self.database.connect

        @contextlib.contextmanager
        def connect(read_only: bool = False):
            if not read_only:
                depths.append(self.database._writer_lease_depth)
            with original_connect(read_only=read_only) as db:
                yield db

        with patch.object(self.database, "connect", connect):
            result = prune_retail_price_snapshots(self.database, retention_days=90, now=self.NOW)
        self.assertEqual(result["deleted"], 1)
        self.assertEqual(depths, [1])


if __name__ == "__main__":
    unittest.main()

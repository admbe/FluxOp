"""Concurrency contracts of the PostgreSQL operational plane.

These run real threads against a real PostgreSQL (FLUX_TEST_POSTGRES_URL;
CI starts one with scripts/ci_postgres.py) and skip without it. Every
"instance" below is a separate FluxDatabase / OperationalStore with its own
connection pool, which is what separate App Service instances and WebJobs
are: nothing is shared but the database.

Contracts under test:
- claim_next_sync() hands each queued sync to exactly one claimant
  (FOR UPDATE SKIP LOCKED), and an expired claim is reclaimed exactly once.
- duckdb_writer_lease() is a global mutex (pg advisory lock): a second
  holder waits, times out with WriterLeaseTimeout naming the holder, and gets
  the lease once the first releases; waiters release their pooled connection
  between polls, so more waiters than pool slots never exhaust the pool.
- FluxDatabase.writer_lease() is reentrant via its depth counter.
- singleton_lease() refuses a second holder, frees the name on exit, and
  frees it when the holding session dies.
"""
from __future__ import annotations

from datetime import timedelta
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

from api import operational_store
from api.database import FluxDatabase, utc_now
from api.operational_store import (
    OperationalPoolTimeout,
    OperationalStore,
    SingletonLeaseUnavailable,
    WriterLeaseTimeout,
)


POSTGRES_URL = os.getenv("FLUX_TEST_POSTGRES_URL", "").strip()
SKIP_REASON = "Set FLUX_TEST_POSTGRES_URL to run PostgreSQL concurrency tests."


def _advisory_locks(store: OperationalStore) -> int:
    with store.connect(read_only=True) as db:
        row = db.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted"
        ).fetchone()
    return int(row[0])


def _run_threads(count: int, target, *args) -> list[BaseException]:
    """Start ``count`` threads on ``target(index, *args)``; return their errors."""
    errors: list[BaseException] = []
    lock = threading.Lock()

    def wrapper(index: int) -> None:
        try:
            target(index, *args)
        except BaseException as error:  # noqa: BLE001 - reported to the test
            with lock:
                errors.append(error)

    threads = [threading.Thread(target=wrapper, args=(i,), daemon=True) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
        if thread.is_alive():
            errors.append(TimeoutError(f"{thread.name} did not finish"))
    return errors


@unittest.skipUnless(POSTGRES_URL, SKIP_REASON)
class SyncClaimConcurrencyTests(unittest.TestCase):
    WORKERS = 8
    QUEUED = 40

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.database = self._instance()
        self.database.init()
        with self.database.operational_connect() as db:
            db.execute("TRUNCATE TABLE sync_source_runs, sync_runs")
        self.instances: list[FluxDatabase] = []

    def tearDown(self) -> None:
        for instance in self.instances + [self.database]:
            instance._operational.close()
        self.temp.cleanup()

    def _instance(self) -> FluxDatabase:
        # The analytical file is never opened by the claim path; each
        # instance only brings its own operational pool.
        return FluxDatabase(
            self.root / "analytics.duckdb",
            operational_database_url=POSTGRES_URL,
            operational_duckdb_path=self.root / "unused-operational.duckdb",
        )

    def _workers(self, count: int) -> list[FluxDatabase]:
        self.instances = [self._instance() for _ in range(count)]
        return self.instances

    def _statuses(self) -> dict[str, str]:
        with self.database.operational_connect(read_only=True) as db:
            rows = db.execute("SELECT id, status FROM sync_runs").fetchall()
        return {row[0]: row[1] for row in rows}

    def test_concurrent_claimants_claim_every_sync_exactly_once(self) -> None:
        queued = {self.database.start_sync("managed_identity") for _ in range(self.QUEUED)}
        workers = self._workers(self.WORKERS)
        barrier = threading.Barrier(self.WORKERS)
        claims: list[list[str]] = [[] for _ in range(self.WORKERS)]

        def claim_until_empty(index: int) -> None:
            barrier.wait(timeout=30)
            while True:
                claimed = workers[index].claim_next_sync()
                if claimed is None:
                    return
                self.assertFalse(claimed["recovered"])
                claims[index].append(claimed["id"])

        errors = _run_threads(self.WORKERS, claim_until_empty)
        self.assertEqual(errors, [])

        flat = [sync_id for per_worker in claims for sync_id in per_worker]
        self.assertEqual(
            len(flat), len(set(flat)),
            "A sync was claimed by more than one claimant.",
        )
        self.assertEqual(set(flat), queued, "A queued sync was never claimed.")
        self.assertEqual(set(self._statuses().values()), {"running"})
        # With live claim leases nothing is left to claim.
        self.assertIsNone(self.database.claim_next_sync())

    def test_expired_claim_is_recovered_and_live_claim_is_not(self) -> None:
        sync_id = self.database.start_sync("managed_identity")
        first = self.database.claim_next_sync()
        self.assertEqual(first["id"], sync_id)
        self.assertFalse(first["recovered"])

        # The lease is live: a second worker must not steal it.
        self.assertIsNone(self._instance().claim_next_sync())

        # The worker died; its lease lapsed.
        with self.database.operational_connect() as db:
            db.execute(
                "UPDATE sync_runs SET claim_expires_at = ? WHERE id = ?",
                [utc_now() - timedelta(seconds=5), sync_id],
            )
        recovered = self._instance().claim_next_sync()
        self.assertIsNotNone(recovered)
        self.assertEqual(recovered["id"], sync_id)
        self.assertTrue(recovered["recovered"])

        with self.database.operational_connect(read_only=True) as db:
            status, expires = db.execute(
                "SELECT status, claim_expires_at FROM sync_runs WHERE id = ?",
                [sync_id],
            ).fetchone()
        self.assertEqual(status, "running")
        self.assertGreater(expires.replace(tzinfo=None), utc_now().replace(tzinfo=None))
        # The recovery renewed the lease, so nobody can reclaim it now.
        self.assertIsNone(self.database.claim_next_sync())

    def test_expired_claim_is_recovered_by_exactly_one_racing_worker(self) -> None:
        expired = set()
        for _ in range(3):
            sync_id = self.database.start_sync("managed_identity")
            expired.add(sync_id)
        while self.database.claim_next_sync() is not None:
            pass
        with self.database.operational_connect() as db:
            db.execute(
                "UPDATE sync_runs SET claim_expires_at = ?",
                [utc_now() - timedelta(minutes=1)],
            )
        fresh = self.database.start_sync("managed_identity")

        workers = self._workers(self.WORKERS)
        barrier = threading.Barrier(self.WORKERS)
        claims: list[dict] = []
        lock = threading.Lock()

        def claim_once(index: int) -> None:
            barrier.wait(timeout=30)
            claimed = workers[index].claim_next_sync()
            if claimed is not None:
                with lock:
                    claims.append(claimed)

        self.assertEqual(_run_threads(self.WORKERS, claim_once), [])
        ids = [claim["id"] for claim in claims]
        self.assertEqual(len(ids), len(set(ids)), "An expired claim was recovered twice.")
        self.assertEqual(set(ids), expired | {fresh})
        # Expired running work is preferred over queued work, and flagged.
        self.assertEqual({c["id"] for c in claims if c["recovered"]}, expired)
        self.assertEqual({c["id"] for c in claims if not c["recovered"]}, {fresh})


@unittest.skipUnless(POSTGRES_URL, SKIP_REASON)
class AdvisoryLeaseConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.stores: list[OperationalStore] = []
        self.observer = self._store()
        # A lease leaked by an earlier test would make every result here
        # meaningless; fail loudly instead.
        self.assertEqual(_advisory_locks(self.observer), 0, "advisory lock leaked into setUp")

    def tearDown(self) -> None:
        try:
            self.assertEqual(
                _advisory_locks(self.observer), 0,
                "an advisory lock outlived its lease",
            )
        finally:
            for store in self.stores:
                store.close()
            self.temp.cleanup()

    def _store(self) -> OperationalStore:
        store = OperationalStore(
            database_url=POSTGRES_URL,
            duckdb_path=self.root / f"op-{len(self.stores)}.duckdb",
        )
        self.stores.append(store)
        return store

    # duckdb_writer_lease -------------------------------------------------

    def test_second_writer_times_out_while_first_holds_then_acquires(self) -> None:
        first, second = self._store(), self._store()
        with first.duckdb_writer_lease():
            started = time.monotonic()
            with self.assertRaises(WriterLeaseTimeout) as raised:
                with second.duckdb_writer_lease(timeout=0.6):
                    self.fail("Two instances held the writer lease at once.")
            self.assertGreaterEqual(time.monotonic() - started, 0.5)
            self.assertGreaterEqual(raised.exception.waited, 0.5)
            # The timeout names the session that holds the lock.
            self.assertIn("FluxFinOps", raised.exception.holder)
            # A timed-out waiter keeps no connection checked out.
            self.assertEqual(second.pool_metrics()["inUse"], 0)
        with second.duckdb_writer_lease(timeout=2.0):
            pass

    def test_long_hold_is_logged_with_the_holding_frame(self) -> None:
        # Sprint 1.2: a waiter only logs its own wait; the holder must say
        # how long it held the lease and in which function.
        store = self._store()

        def hold_for_compute() -> None:
            with store.duckdb_writer_lease():
                time.sleep(0.05)

        with mock.patch.object(operational_store, "_WRITER_LEASE_HOLD_LOG_SECONDS", 0.01):
            with self.assertLogs("flux.operational_store", level="WARNING") as logs:
                hold_for_compute()
        line = next(item for item in logs.output if "held for" in item)
        self.assertIn("by FluxFinOps", line)
        self.assertIn("hold_for_compute", line)

    def test_short_hold_is_not_logged(self) -> None:
        store = self._store()
        with self.assertNoLogs("flux.operational_store", level="WARNING"):
            with store.duckdb_writer_lease():
                pass

    def test_indefinite_waiter_acquires_when_holder_releases(self) -> None:
        first, second = self._store(), self._store()
        holding = threading.Event()
        release = threading.Event()
        acquired_at: list[float] = []
        released_at: list[float] = []

        def holder() -> None:
            with first.duckdb_writer_lease():
                holding.set()
                release.wait(timeout=30)
                released_at.append(time.monotonic())

        def waiter() -> None:
            holding.wait(timeout=30)
            with second.duckdb_writer_lease(timeout=-1):
                acquired_at.append(time.monotonic())

        threads = [threading.Thread(target=holder), threading.Thread(target=waiter)]
        for thread in threads:
            thread.start()
        holding.wait(timeout=30)
        time.sleep(0.8)
        self.assertEqual(acquired_at, [], "The waiter got the lease while it was held.")
        release.set()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(len(acquired_at), 1)
        self.assertGreaterEqual(acquired_at[0], released_at[0])

    def test_more_waiters_than_pool_slots_never_exhaust_the_pool(self) -> None:
        holder_store = self._store()
        # One instance, one pool of 8 (the production default), 12 waiters.
        waiters_store = self._store()
        waiters_store._acquire_timeout = 3.0
        self.assertEqual(waiters_store._pool_size, 8)
        waiter_count = 12
        inside = 0
        max_inside = 0
        entered = 0
        counter_lock = threading.Lock()
        release = threading.Event()
        holding = threading.Event()

        def holder() -> None:
            with holder_store.duckdb_writer_lease():
                holding.set()
                release.wait(timeout=60)

        def waiter(_index: int) -> None:
            nonlocal inside, max_inside, entered
            holding.wait(timeout=30)
            with waiters_store.duckdb_writer_lease(timeout=-1):
                with counter_lock:
                    inside += 1
                    entered += 1
                    max_inside = max(max_inside, inside)
                time.sleep(0.02)
                with counter_lock:
                    inside -= 1

        holder_thread = threading.Thread(target=holder)
        holder_thread.start()
        self.assertTrue(holding.wait(timeout=30))
        results: list[list[BaseException]] = []
        waiters_thread = threading.Thread(
            target=lambda: results.append(_run_threads(waiter_count, waiter))
        )
        waiters_thread.start()
        # Let all 12 poll for a while. They must be sharing the 8 slots, not
        # camping on them: an ordinary checkout on the same pool succeeds.
        time.sleep(1.5)
        for _ in range(5):
            with waiters_store.connect(read_only=True) as db:
                self.assertEqual(db.execute("SELECT 1").fetchone()[0], 1)
            time.sleep(0.1)
        self.assertEqual(entered, 0, "A waiter entered while the lease was held.")
        release.set()
        holder_thread.join(timeout=30)
        waiters_thread.join(timeout=120)

        self.assertEqual(results and results[0], [], "a waiter failed (pool exhausted?)")
        self.assertEqual(entered, waiter_count)
        self.assertEqual(max_inside, 1, "The writer lease admitted two holders at once.")
        self.assertEqual(waiters_store.pool_metrics()["inUse"], 0)

    def test_waiter_polls_do_not_raise_pool_timeouts(self) -> None:
        # Pool of one: if a waiter held its connection between polls, the
        # second waiter's checkout would time out with OperationalPoolTimeout
        # instead of reporting WriterLeaseTimeout.
        holder_store = self._store()
        tiny = self._store()
        tiny._pool_size = 1
        tiny._capacity = threading.BoundedSemaphore(1)
        tiny._acquire_timeout = 2.0
        outcomes: list[type] = []
        lock = threading.Lock()

        def waiter(_index: int) -> None:
            try:
                with tiny.duckdb_writer_lease(timeout=1.5):
                    pass
            except (WriterLeaseTimeout, OperationalPoolTimeout) as error:
                with lock:
                    outcomes.append(type(error))

        with holder_store.duckdb_writer_lease():
            self.assertEqual(_run_threads(3, waiter), [])
        self.assertEqual(outcomes, [WriterLeaseTimeout] * 3)

    # FluxDatabase.writer_lease reentrancy -------------------------------

    def test_writer_lease_is_reentrant_and_holds_until_outermost_exit(self) -> None:
        database = FluxDatabase(
            self.root / "analytics.duckdb",
            operational_database_url=POSTGRES_URL,
            operational_duckdb_path=self.root / "unused-operational.duckdb",
        )
        self.stores.append(database._operational)
        other = self._store()
        with database.writer_lease(timeout=2.0):
            self.assertEqual(database._writer_lease_depth, 1)
            # Nested on the same call stack: must not wait on itself.
            with database.writer_lease(timeout=2.0):
                self.assertEqual(database._writer_lease_depth, 2)
                with database.writer_lease(timeout=2.0):
                    self.assertEqual(database._writer_lease_depth, 3)
            self.assertEqual(database._writer_lease_depth, 1)
            # Leaving the inner levels must not release the global lock.
            with self.assertRaises(WriterLeaseTimeout):
                with other.duckdb_writer_lease(timeout=0.4):
                    self.fail("Inner exit released the outer lease.")
            self.assertEqual(_advisory_locks(self.observer), 1)
        self.assertEqual(database._writer_lease_depth, 0)
        with other.duckdb_writer_lease(timeout=2.0):
            pass

    # singleton_lease ------------------------------------------------------

    def test_singleton_lease_excludes_other_instances_until_released(self) -> None:
        first, second = self._store(), self._store()
        with first.singleton_lease("flux-test-job"):
            with self.assertRaises(SingletonLeaseUnavailable):
                with second.singleton_lease("flux-test-job"):
                    self.fail("Two instances held one singleton lease.")
            # Same process, second acquisition: refused too, matching the
            # DuckDB fallback (the lease is per job, not per session).
            with self.assertRaises(SingletonLeaseUnavailable):
                with first.singleton_lease("flux-test-job"):
                    self.fail("A nested acquisition shared the singleton lease.")
            # Other names are independent.
            with second.singleton_lease("flux-test-other-job"):
                pass
            # A refused attempt returns its connection.
            self.assertEqual(second.pool_metrics()["inUse"], 0)
        with second.singleton_lease("flux-test-job"):
            pass

    def test_concurrent_singleton_contenders_admit_exactly_one(self) -> None:
        contenders = [self._store() for _ in range(6)]
        barrier = threading.Barrier(len(contenders))
        release = threading.Event()
        winners: list[int] = []
        refused: list[int] = []
        lock = threading.Lock()

        def contend(index: int) -> None:
            barrier.wait(timeout=30)
            try:
                with contenders[index].singleton_lease("flux-test-race"):
                    with lock:
                        winners.append(index)
                    release.wait(timeout=5)
            except SingletonLeaseUnavailable:
                with lock:
                    refused.append(index)
                    if len(refused) == len(contenders) - 1:
                        release.set()

        self.assertEqual(_run_threads(len(contenders), contend), [])
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(refused), len(contenders) - 1)

    def test_singleton_lease_is_freed_when_the_holding_session_dies(self) -> None:
        first, second = self._store(), self._store()
        with first.singleton_lease("flux-test-crash"):
            with self.observer.connect() as db:
                pids = db.execute(
                    """
                    SELECT pid FROM pg_locks
                    WHERE locktype = 'advisory' AND granted
                      AND objid = (hashtext(?)::bigint & 4294967295)::oid
                    """,
                    ["flux-test-crash"],
                ).fetchall()
                self.assertEqual(len(pids), 1)
                db.execute("SELECT pg_terminate_backend(?)", [pids[0][0]])
            # The holder is gone; the lease must not wedge its successor.
            deadline = time.monotonic() + 5
            while True:
                try:
                    with second.singleton_lease("flux-test-crash"):
                        break
                except SingletonLeaseUnavailable:
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.1)
        # The dead holder's exit discarded its connection instead of raising
        # or returning a broken session to the pool.
        self.assertEqual(first.pool_metrics()["inUse"], 0)
        with first.singleton_lease("flux-test-crash"):
            pass


if __name__ == "__main__":
    unittest.main()

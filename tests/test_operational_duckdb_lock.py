"""OperationalStore on DuckDB: a bounded retry when another process holds the file.

In development and single-host deployments the operational store shares
``flux.duckdb`` with the analytical plane, and a web process (embedded sync
worker, direct-mode reads) opens the same file at its own pace. DuckDB then
answers ``duckdb.connect`` with ``IO Error: Could not set lock on file ...
Conflicting lock is held in PID ...``. ``FluxDatabase._open_connection`` has
retried that since the App Service days; ``OperationalStore.connect`` did not,
so a job could run for minutes and fail on its last bookkeeping write.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import duckdb

from api.operational_store import OperationalStore


LOCK_MESSAGE = (
    'IO Error: Could not set lock on file "/data/flux.duckdb": Conflicting lock '
    "is held in PID 0. See also https://duckdb.org/docs/connect/concurrency"
)


class OperationalDuckDBLockRetryTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.path = Path(self.temp.name) / "operational.duckdb"
        self.real_connect = duckdb.connect
        self.sleeps: list[float] = []

    def tearDown(self):
        self.temp.cleanup()

    def _flaky_connect(self, failures: int, message: str = LOCK_MESSAGE):
        calls = {"n": 0}

        def connect(path, read_only=False):
            calls["n"] += 1
            if calls["n"] <= failures:
                raise duckdb.IOException(message)
            return self.real_connect(path, read_only=read_only)

        return connect, calls

    def test_retries_a_held_lock_then_opens(self):
        store = OperationalStore(duckdb_path=self.path, duckdb_lock_wait_seconds=30.0)
        connect, calls = self._flaky_connect(failures=3)
        with patch("api.operational_store.duckdb.connect", connect), patch(
            "api.operational_store.time.sleep", self.sleeps.append
        ):
            with store.connect() as db:
                self.assertEqual(db.execute("SELECT 1").fetchone()[0], 1)
        self.assertEqual(calls["n"], 4)
        self.assertEqual(self.sleeps, [0.25, 0.5, 1.0])

    def test_gives_up_after_the_bounded_wait(self):
        store = OperationalStore(duckdb_path=self.path, duckdb_lock_wait_seconds=0.0)
        connect, calls = self._flaky_connect(failures=10)
        with patch("api.operational_store.duckdb.connect", connect), patch(
            "api.operational_store.time.sleep", self.sleeps.append
        ):
            with self.assertRaises(duckdb.IOException) as raised:
                with store.connect():
                    pass
        self.assertIn("Conflicting lock", str(raised.exception))
        self.assertEqual(calls["n"], 1)
        self.assertEqual(self.sleeps, [])

    def test_other_io_errors_are_not_retried(self):
        store = OperationalStore(duckdb_path=self.path, duckdb_lock_wait_seconds=30.0)
        connect, calls = self._flaky_connect(
            failures=10, message="IO Error: Cannot open file: permission denied"
        )
        with patch("api.operational_store.duckdb.connect", connect), patch(
            "api.operational_store.time.sleep", self.sleeps.append
        ):
            with self.assertRaises(duckdb.IOException):
                with store.connect():
                    pass
        self.assertEqual(calls["n"], 1)
        self.assertEqual(self.sleeps, [])

    def test_default_wait_is_bounded_and_positive(self):
        store = OperationalStore(duckdb_path=self.path)
        self.assertGreater(store.duckdb_lock_wait_seconds, 0.0)
        self.assertLessEqual(store.duckdb_lock_wait_seconds, 120.0)


if __name__ == "__main__":
    unittest.main()

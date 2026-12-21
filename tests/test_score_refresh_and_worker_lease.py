"""Regression tests for the 2026-10-02 valuation OOM and 2026-10-04 lease race."""

from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from api.database import DatabaseBusyError, FluxDatabase

# The statement the materialized score tables used until 2026-10-05. It is the
# reference the rewritten statements must agree with.
_LEGACY = """
    WITH ranked AS (
        SELECT s.*, row_number() OVER (
            PARTITION BY resource_id, opportunity_type
            ORDER BY computed_at DESC, snapshot_id DESC
        ) AS rank
        FROM {table} AS s
    )
    SELECT * EXCLUDE (rank) FROM ranked WHERE rank = 1
"""


class ScoreRefreshTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "flux.duckdb")
        self.database.init()

    def tearDown(self):
        self.temp.cleanup()

    def _seed(self, db, table: str) -> None:
        columns = [
            (row[0], row[1])
            for row in db.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_name = ? ORDER BY ordinal_position",
                [table],
            ).fetchall()
        ]
        keys = {
            "snapshot_id": "'snap-' || (i % 7)::VARCHAR",
            # Several rows share a computed_at so snapshot_id breaks the tie.
            "computed_at": "TIMESTAMPTZ '2026-09-01 00:00:00+00' + INTERVAL (i % 5) DAY",
            "resource_id": "'/subscriptions/s/vm-' || (i % 11)::VARCHAR",
            "opportunity_type": "'type-' || (i % 3)::VARCHAR",
        }
        select = []
        for name, data_type in columns:
            if name in keys:
                select.append(keys[name])
            elif data_type == "JSON":
                select.append("'{\"i\":' || i::VARCHAR || '}'")
            elif data_type == "VARCHAR":
                select.append("'v' || i::VARCHAR")
            elif data_type == "BOOLEAN":
                select.append("i % 2 = 0")
            elif data_type.startswith("TIMESTAMP"):
                select.append("TIMESTAMPTZ '2026-09-01 00:00:00+00'")
            elif data_type == "DATE":
                select.append("DATE '2026-09-01'")
            else:
                select.append("i")
        db.execute(
            f"INSERT INTO {table} SELECT {', '.join(select)} "
            "FROM range(35 * 11 * 3) AS t(i)"
        )

    def test_rewritten_statements_match_the_window_form(self):
        tables = {
            "opportunity_confidence_current": "opportunity_confidence_snapshots",
            "opportunity_valuation_current": "opportunity_valuation_snapshots_v2",
        }
        with self.database.connect() as db:
            for current, history in tables.items():
                self._seed(db, history)
                statement = self.database._MATERIALIZED_TABLES[current]
                self.assertNotIn("row_number", statement)
                new = db.execute(
                    f"SELECT * FROM ({statement}) ORDER BY ALL"
                ).fetchall()
                legacy = db.execute(
                    f"SELECT * FROM ({_LEGACY.format(table=history)}) ORDER BY ALL"
                ).fetchall()
                self.assertEqual(len(new), 11 * 3)
                self.assertEqual(new, legacy)

    def test_refresh_rebuilds_the_materialized_table(self):
        with self.database.connect() as db:
            self._seed(db, "opportunity_valuation_snapshots_v2")
        self.database._refresh_opportunity_scores("valuation")
        with self.database.connect() as db:
            count = db.execute(
                "SELECT count(*) FROM opportunity_valuation_current"
            ).fetchone()[0]
        self.assertEqual(count, 11 * 3)


class WorkerLeaseWaitTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.path = Path(self.temp.name) / "flux.duckdb"
        self.holder = FluxDatabase(self.path)
        self.holder.init()
        # The web process's handle: fail-fast on both waits.
        self.web = FluxDatabase(self.path, connect_timeout_seconds=0.2)

    def tearDown(self):
        self.temp.cleanup()

    def _hold_lease(self, seconds: float) -> threading.Thread:
        ready = threading.Event()

        def hold():
            with self.holder.writer_lease(timeout=5):
                ready.set()
                time.sleep(seconds)

        thread = threading.Thread(target=hold)
        thread.start()
        self.assertTrue(ready.wait(5))
        return thread

    def test_request_thread_still_fails_fast(self):
        thread = self._hold_lease(1.0)
        try:
            with self.assertRaises(DatabaseBusyError):
                with self.web.connect():
                    pass
        finally:
            thread.join()

    def test_worker_thread_waits_for_the_lease(self):
        thread = self._hold_lease(1.0)
        try:
            with self.web.mutable_read_plane(lease_wait_seconds=10):
                with self.web.connect() as db:
                    self.assertEqual(db.execute("SELECT 1").fetchone()[0], 1)
                with self.web.writer_lease():
                    pass
        finally:
            thread.join()
        # The override ends with the context; the web default is back.
        self.assertEqual(self.web._thread_lease_wait(0.2), 0.2)

    def test_override_is_thread_scoped(self):
        seen = {}
        with self.web.mutable_read_plane(lease_wait_seconds=10):
            other = threading.Thread(
                target=lambda: seen.setdefault(
                    "wait", self.web._thread_lease_wait(0.2)
                )
            )
            other.start()
            other.join()
            self.assertEqual(self.web._thread_lease_wait(0.2), 10)
        self.assertEqual(seen["wait"], 0.2)


if __name__ == "__main__":
    unittest.main()

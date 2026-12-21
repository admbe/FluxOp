"""A mutable DuckDB open without an explicit lease is reported once per call site.

Sprint 2026-10-17 task 1.5: the line was logged at WARNING on every open,
about 15,000 times a week, and buried real warnings.
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from api import database as database_module
from api.database import FluxDatabase


@contextmanager
def _no_global_lease(timeout=-1.0):
    yield


class UnleasedOpenLogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.database = FluxDatabase(Path(self.tmp.name) / "flux.duckdb")
        # The check only runs in production (an operational PostgreSQL URL).
        self.database._operational.database_url = "postgresql://test"
        self.database._operational.duckdb_writer_lease = _no_global_lease
        patcher = patch.object(database_module, "_unleased_open_sites", set())
        patcher.start()
        self.addCleanup(patcher.stop)

    def open_from_a_job(self):
        with self.database.connect() as db:
            db.execute("SELECT 1")

    def test_logged_once_per_call_site_at_info_with_the_caller(self):
        with self.assertLogs("flux.database", level="INFO") as logs:
            for _ in range(3):
                self.open_from_a_job()
            with self.database.connect() as db:
                db.execute("SELECT 1")
        lines = [record for record in logs.records if "outside an explicit" in record.getMessage()]
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(record.levelname == "INFO" for record in lines))
        self.assertIn("open_from_a_job", lines[0].getMessage())
        self.assertIn("test_logged_once_per_call_site_at_info_with_the_caller", lines[1].getMessage())

    def test_explicit_lease_is_not_logged(self):
        with patch.object(database_module._logger, "info") as info:
            with self.database.writer_lease(timeout=-1):
                with self.database.connect() as db:
                    db.execute("SELECT 1")
        self.assertFalse(any("outside an explicit" in str(call) for call in info.call_args_list))


if __name__ == "__main__":
    unittest.main()

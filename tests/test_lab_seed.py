"""scripts/lab_seed.py builds a synthetic estate the pages can read (docs/DEV-LAB.md).

The development lab serves only this generated data, so the seed must keep
working as the schema changes, must stay synthetic (fictitious subscription
ids, no other source) and must leave an existing database alone.
"""
from __future__ import annotations

import contextlib
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts import lab_seed


class LabSeedTests(unittest.TestCase):
    def test_seeds_synthetic_estate_and_derived_tables(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "flux.duckdb"
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = lab_seed.main(["--path", str(path), "--resources", "40", "--days", "45"])
            self.assertEqual(code, 0, out.getvalue())

            database = lab_seed.open_database(path)
            synthetic = {sub for sub, _ in lab_seed.SUBSCRIPTIONS}
            with database.connect(read_only=True) as db:
                resources = db.execute("SELECT COUNT(*) FROM resources_current").fetchone()[0]
                subscriptions = {
                    row[0]
                    for table in ("resource_snapshots", "daily_cost_history", "monthly_cost_history", "advisor_recommendation_snapshots")
                    for row in db.execute(f"SELECT DISTINCT lower(subscription_id) FROM {table}").fetchall()
                }
                daily = db.execute("SELECT COUNT(*), COUNT(DISTINCT usage_date) FROM daily_cost_history").fetchone()
                valued = db.execute("SELECT COUNT(*) FROM opportunity_valuation_current").fetchone()[0]

            self.assertEqual(resources, 40)
            self.assertTrue(subscriptions)
            self.assertLessEqual(subscriptions, synthetic)
            self.assertEqual(daily[1], 45)
            self.assertEqual(daily[0], 40 * 45 * 2)
            self.assertGreater(valued, 0)

    def test_leaves_existing_inventory_alone(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "flux.duckdb"
            args = ["--path", str(path), "--resources", "8", "--days", "30"]
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(lab_seed.main(args), 0)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(lab_seed.main(args), 0)
            self.assertIn("leaving it alone", out.getvalue())
            with lab_seed.open_database(path).connect(read_only=True) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM resource_snapshots").fetchone()[0], 8)


if __name__ == "__main__":
    unittest.main()

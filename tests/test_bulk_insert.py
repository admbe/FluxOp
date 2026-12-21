"""_bulk_insert stores exactly what executemany stored, in one statement.

Opportunity valuation and confidence wrote ~7,600 rows per run with
executemany while holding the DuckDB writer lease: 201 s on production
(2026-10-17). The bulk path must be faster without changing a single stored
value, and fall back to executemany for anything JSON cannot carry exactly.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from api.database import FluxDatabase, _bulk_insert

VALUATION_COLUMNS = (
    "snapshot_id", "computed_at", "resource_id",
    "opportunity_type", "source", "valuation_status",
    "monthly_gross", "monthly_risk_adjusted", "currency",
    "value_source", "valuation_basis", "cost_snapshot_id",
    "cost_type", "cost_period_start", "cost_period_end",
    "confidence", "method_version", "current_monthly_cost",
    "target_monthly_cost", "current_cost_basis",
    "target_price_basis", "target_price_snapshot_id",
    "target_price_status", "target_hourly_price",
    "target_hours_per_month", "target_meter_id",
    "target_meter_name", "target_product_name",
    "target_price_effective_start", "current_sku", "target_sku",
    "price_region", "operating_system", "license_model",
)
COMPUTED_AT = datetime(2026, 10, 17, 7, 18, 27, 787444, tzinfo=timezone.utc)


def valuation_row(index: int) -> list:
    valued = index % 3 != 0
    return [
        "snap-1", COMPUTED_AT, f"/subscriptions/s/resourcegroups/rg/providers/x/vm-{index}",
        "compute_shutdown" if index % 2 else "unattached_disk", "azure_advisor",
        "valued" if valued else "unvalued",
        (123.456789012345 + index) if valued else None,
        (98.7654321 * index) if valued else None,
        "USD", "advisor" if valued else "", "basis \"quoted\" 'and' unicode é",
        "cost-snap", "AmortizedCost", date(2026, 9, 1), date(2026, 9, 30),
        0.8125, "v3", Decimal("100.25") if index % 4 == 0 else 100.25, None,
        "AmortizedCost amount normalized from 2026-09-01 through 2026-09-30.",
        "", "price-snap", "matched", 0.104, 730.0, "meter", "D2s v5", "Virtual Machines",
        datetime(2025, 1, 1, tzinfo=timezone.utc) if index % 2 else None,
        "Standard_D4s_v5", "Standard_D2s_v5", "westus3", "linux", "linux",
    ]


def confidence_row(index: int) -> list:
    return [
        "snap-1", COMPUTED_AT, f"/r/{index}", "compute_shutdown",
        COMPUTED_AT - timedelta(days=index), COMPUTED_AT, index, index % 2 == 0,
        0.5 + index / 1000, "medium",
        '{"score": 0.5, "sourceCount": 2, "note": "a \\"quote\\""}', "v1",
    ]


class BulkInsertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.database = FluxDatabase(Path(self.tmp.name) / "flux.duckdb")
        self.database.init()

    def stored(self, db, table: str, snapshot_id: str) -> list[tuple]:
        return db.execute(
            f"SELECT * EXCLUDE (snapshot_id) FROM {table} WHERE snapshot_id = ? ORDER BY resource_id",
            [snapshot_id],
        ).fetchall()

    def assert_same_as_executemany(self, table: str, columns, make_row, count: int) -> None:
        bulk_rows = [make_row(index) for index in range(count)]
        slow_rows = [["slow", *row[1:]] for row in bulk_rows]
        target = f"{table} ({', '.join(columns)})" if columns else table
        width = len(bulk_rows[0])
        with self.database.connect() as db:
            with self.assertNoLogs("flux.database", level="WARNING"):
                _bulk_insert(db, table, columns, bulk_rows)
            db.executemany(
                f"INSERT INTO {target} VALUES ({', '.join('?' for _ in range(width))})",
                slow_rows,
            )
            bulk = self.stored(db, table, "snap-1")
            slow = self.stored(db, table, "slow")
            types = db.execute(
                f"SELECT DISTINCT typeof(COLUMNS(*)) FROM {table}"
            ).fetchall()
        self.assertEqual(len(bulk), count)
        self.assertEqual(bulk, slow)
        self.assertTrue(types)

    def test_valuation_rows_match_executemany(self):
        self.assert_same_as_executemany(
            "opportunity_valuation_snapshots_v2", VALUATION_COLUMNS, valuation_row, 250
        )

    def test_confidence_rows_match_executemany(self):
        self.assert_same_as_executemany(
            "opportunity_confidence_snapshots", None, confidence_row, 250
        )
        with self.database.connect() as db:
            factors = db.execute(
                "SELECT typeof(factors_json), factors_json->>'note' FROM opportunity_confidence_snapshots"
                " WHERE snapshot_id = 'snap-1' LIMIT 1"
            ).fetchone()
        # A JSON column holds the object, not a JSON string of it.
        self.assertEqual(factors, ("JSON", 'a "quote"'))

    def test_value_json_cannot_carry_falls_back_to_executemany(self):
        rows = [confidence_row(0), confidence_row(1)]
        rows[1][8] = float("nan")
        with self.database.connect() as db:
            with self.assertLogs("flux.database", level="WARNING") as logs:
                _bulk_insert(db, "opportunity_confidence_snapshots", None, rows)
            stored = db.execute(
                "SELECT count(*), count(*) FILTER (WHERE isnan(confidence))"
                " FROM opportunity_confidence_snapshots WHERE snapshot_id = 'snap-1'"
            ).fetchone()
        self.assertIn("fell back to executemany", logs.output[0])
        self.assertEqual(stored, (2, 1))

    def test_no_rows_is_a_no_op(self):
        with self.database.connect() as db:
            _bulk_insert(db, "opportunity_confidence_snapshots", None, [])
            count = db.execute("SELECT count(*) FROM opportunity_confidence_snapshots").fetchone()[0]
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()

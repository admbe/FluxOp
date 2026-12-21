"""Regression tests for the autonomous audit fix batch (2026-09-30).

Each test fails without its fix and passes with it:
- telemetry._series skips malformed timestamps instead of aborting the batch
- avd_report.demand_profile coerces malformed session counts to zero
- avd_report.build_users escapes LIKE wildcards in the search term
- vm_power_hours_store._as_date returns None (skip) on malformed dates
- storage_audit_routes._export_row coerces non-numeric cost/size to None
- jobs.WRITER_LEASE_BUSY includes filelock.Timeout (issue #140)
"""

import unittest
from datetime import datetime, timedelta, timezone


class TelemetrySeriesMalformedTimestampTest(unittest.TestCase):
    def test_non_numeric_timestamp_skips_point_not_batch(self):
        from api.telemetry import LogicMonitorProvider

        client = LogicMonitorProvider("example", "token", (), delay_ms=0)
        calls = []

        def fake_request_json(request, delay_ms=0):
            calls.append(request)
            return {
                "dataPoints": ["cpu"],
                "time": ["not-a-time", 1_700_000_000_000],
                "values": [[10.0], [20.0]],
            }

        import api.telemetry as telemetry

        original = telemetry._request_json
        telemetry._request_json = fake_request_json
        try:
            result = client._series(
                "dev", "ds", "inst", ["cpu"],
                datetime(2024, 1, 1, tzinfo=timezone.utc),
                datetime(2024, 1, 1, 1, tzinfo=timezone.utc),
            )
        finally:
            telemetry._request_json = original
        # The good point survives; the malformed one is skipped, not fatal.
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(result["cpu"]), 1)
        self.assertAlmostEqual(result["cpu"][0][1], 20.0)


class AvdDemandProfileMalformedCountsTest(unittest.TestCase):
    def test_malformed_counts_coerce_to_zero(self):
        from api.avd_report import demand_profile

        series = [
            {"hour": "2026-09-01T00:00:00+00:00", "activeSessions": "many", "disconnectedSessions": None},
            {"hour": "2026-09-01T01:00:00+00:00", "activeSessions": 5, "disconnectedSessions": "3"},
        ]
        demand = demand_profile(series)
        self.assertEqual(demand["hours"], 2)
        self.assertEqual(demand["measures"]["active"]["peak"], 5)

    def test_safe_session_count(self):
        from api.avd_report import _safe_session_count

        self.assertEqual(_safe_session_count("12"), 12)
        self.assertEqual(_safe_session_count(None), 0)
        self.assertEqual(_safe_session_count("junk"), 0)
        self.assertEqual(_safe_session_count(-4), 0)


class AvdUserSearchEscapeTest(unittest.TestCase):
    def test_wildcards_are_escaped(self):
        from api.avd_report import _escape_like

        self.assertEqual(_escape_like("100%"), "100\\%")
        self.assertEqual(_escape_like("a_b"), "a\\_b")
        self.assertEqual(_escape_like("back\\slash"), "back\\\\slash")


class VmPowerAsDateTest(unittest.TestCase):
    def test_malformed_returns_none(self):
        from api.vm_power_hours_store import _as_date

        self.assertIsNone(_as_date("not-a-date"))
        self.assertIsNone(_as_date(""))
        self.assertIsNotNone(_as_date("2026-09-30"))
        self.assertIsNotNone(_as_date(datetime(2026, 9, 30, 12, 0)))


class StorageExportRowTest(unittest.TestCase):
    def test_non_numeric_coerces_to_none(self):
        from api.storage_audit_routes import _export_row

        row = _export_row({"cost30": "garbage", "sizeBytes": "huge", "name": "x"})
        self.assertIsNone(row["costAnnualized"])
        self.assertIsNone(row["sizeGiB"])
        row = _export_row({"cost30": 30.0, "sizeBytes": 2 * 1024 ** 3, "name": "x"})
        self.assertAlmostEqual(row["costAnnualized"], 365.0)
        self.assertAlmostEqual(row["sizeGiB"], 2.0)


class WriterLeaseBusyTimeoutTest(unittest.TestCase):
    def test_filelock_timeout_is_lease_busy(self):
        import ast
        from pathlib import Path

        source = Path(__file__).parent.parent.joinpath("api", "jobs.py").read_text()
        tree = ast.parse(source)
        assignment = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "WRITER_LEASE_BUSY" for t in node.targets)
        )
        names = {
            elt.id for elt in ast.walk(assignment)
            if isinstance(elt, ast.Name) and elt.id not in {"WRITER_LEASE_BUSY"}
        }
        self.assertIn("Timeout", names)


if __name__ == "__main__":
    unittest.main()

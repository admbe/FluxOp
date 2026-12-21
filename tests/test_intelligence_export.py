"""Ask Flux answer export: Markdown table parsing, chart rows, and the
reader-callable POST /api/intelligence/export through the governed tabular
export (formula escaping, XLSX Metadata sheet with request id, question,
model, and generation time). No model is involved."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from api.auth import AuthService
from api.config import Settings
from api.database import FluxDatabase
from api.intelligence_export import (
    ROW_LIMIT,
    IntelligenceExportRequest,
    build_answer_export,
    chart_export,
    parse_markdown_tables,
    table_export,
)
from api.main import app, limiter


TABLE = """Intro line.

| Server | CPU p95 | Cost |
|:---|---:|---|
| **AZWAPP01** | 12.5 | 1,234.50 |
| azwdb02 \\| standby | 3 | n/a |
| azwweb03 | 8.25 |

Trailing prose.
"""


class ParserTests(unittest.TestCase):
    def test_header_separator_escaped_pipes_and_ragged_rows(self):
        tables = parse_markdown_tables(TABLE)
        self.assertEqual(len(tables), 1)
        headers, rows = tables[0]
        self.assertEqual(headers, ["Server", "CPU p95", "Cost"])
        self.assertEqual(rows, [
            ["AZWAPP01", 12.5, 1234.5],
            ["azwdb02 | standby", 3, "n/a"],
            ["azwweb03", 8.25, ""],
        ])

    def test_outer_pipes_are_optional_and_alignment_colons_are_accepted(self):
        text = "a | b\n:-: | --:\n1 | two\n3 | four | extra"
        headers, rows = parse_markdown_tables(text)[0]
        self.assertEqual(headers, ["a", "b"])
        self.assertEqual(rows, [[1, "two"], [3, "four"]])

    def test_multiple_tables_and_table_index(self):
        text = "| x |\n|---|\n| 1 |\n\n| y | z |\n|---|---|\n| 2 | 3 |\n"
        tables = parse_markdown_tables(text)
        self.assertEqual([headers for headers, _ in tables], [["x"], ["y", "z"]])
        fields, rows = table_export(text, 1)
        self.assertEqual(fields, ["y", "z"])
        self.assertEqual(rows, [{"y": 2, "z": 3}])
        with self.assertRaisesRegex(ValueError, "out of range"):
            table_export(text, 2)

    def test_prose_dashes_and_pipes_are_not_a_table(self):
        self.assertEqual(parse_markdown_tables("Plain prose with a - dash --- and | pipe."), [])
        self.assertEqual(parse_markdown_tables("| only a header |\n"), [])
        self.assertEqual(parse_markdown_tables("| h |\n| not a separator |\n| 1 |"), [])
        with self.assertRaisesRegex(ValueError, "No Markdown table"):
            table_export("no table here")

    def test_duplicate_and_empty_headers_get_unique_names(self):
        headers, _ = parse_markdown_tables("| name | | name |\n|---|---|---|\n| a | b | c |")[0]
        self.assertEqual(headers, ["name", "column_2", "name"])
        fields, rows = table_export("| name | | name |\n|---|---|---|\n| a | b | c |")
        self.assertEqual(fields, ["name", "column_2", "name_2"])
        self.assertEqual(rows, [{"name": "a", "column_2": "b", "name_2": "c"}])

    def test_numeric_detection_leaves_units_and_currency_as_text(self):
        headers, rows = parse_markdown_tables(
            "| v |\n|---|\n| 12% |\n| $5 |\n| -3.5 |\n| 1,000 |\n| 1,00 |\n| `42` |"
        )[0]
        self.assertEqual([row[0] for row in rows], ["12%", "$5", -3.5, 1000, "1,00", 42])

    def test_chart_rows_put_the_category_first_then_series_then_extras(self):
        fields, rows = chart_export(
            "name", ["cost", "cost"],
            [{"cost": 10, "name": "a", "note": "x"}, {"name": "b", "cost": 5}],
        )
        self.assertEqual(fields, ["name", "cost", "note"])
        self.assertEqual(rows, [{"name": "a", "cost": 10, "note": "x"}, {"name": "b", "cost": 5, "note": ""}])
        with self.assertRaisesRegex(ValueError, "no data rows"):
            chart_export("name", ["cost"], [])
        fields, _ = chart_export("", [], [{"k": 1}])
        self.assertEqual(fields, ["k"])

    def test_request_model_bounds_rows(self):
        IntelligenceExportRequest(kind="chart", data=[{"a": 1}] * 3)
        with self.assertRaises(ValueError):
            IntelligenceExportRequest(kind="chart", data=[{"a": 1}] * (ROW_LIMIT + 1))
        with self.assertRaises(ValueError):
            IntelligenceExportRequest(kind="chart", data=[{"a": {"nested": 1}}])
        with self.assertRaises(ValueError):
            IntelligenceExportRequest(kind="report")


class _FakeOperational:
    def __init__(self, model):
        self.model = model

    def execute(self, sql, params):
        self.sql, self.params = sql, params
        return self

    def fetchone(self):
        return (self.model,) if self.model else None


class _FakeDatabase:
    def __init__(self, model="gpt-5-mini"):
        self.operational = _FakeOperational(model)

    def operational_connect(self, read_only=False):
        from contextlib import contextmanager

        @contextmanager
        def connection():
            yield self.operational

        return connection()


class BuildExportTests(unittest.TestCase):
    def test_metadata_carries_request_question_model_and_truncation(self):
        payload = IntelligenceExportRequest(
            kind="table", markdown=TABLE, title="Servers: CPU & cost",
            request_id="req-1", question="Give me CPU and cost for these servers",
        )
        export = build_answer_export(payload, _FakeDatabase())
        self.assertEqual(export["fields"], ["Server", "CPU p95", "Cost"])
        self.assertEqual(len(export["rows"]), 3)
        self.assertEqual(export["filenameBase"], "flux-answer-servers-cpu-cost")
        self.assertFalse(export["truncated"])
        metadata = export["metadata"]
        self.assertEqual(metadata["requestId"], "req-1")
        self.assertEqual(metadata["question"], "Give me CPU and cost for these servers")
        self.assertEqual(metadata["model"], "gpt-5-mini")
        self.assertEqual(metadata["block"], "Servers: CPU & cost")
        self.assertEqual(metadata["rowCount"], 3)

    def test_model_lookup_failure_never_blocks_the_download(self):
        class Broken:
            def operational_connect(self, read_only=False):
                raise RuntimeError("operational store down")

        export = build_answer_export(
            IntelligenceExportRequest(kind="chart", x_key="name", y_keys=["v"], data=[{"name": "a", "v": 1}], request_id="req-2"),
            Broken(),
        )
        self.assertEqual(export["metadata"]["model"], "")
        self.assertEqual(export["filenameBase"], "flux-answer-chart")


class ExportApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory()
        cls.database = FluxDatabase(Path(cls.temp.name) / "export.duckdb")
        cls.database.init()
        cls.database.record_intelligence_usage(
            request_id="req-export-1", user_hash="u", provider="openrouter",
            model="gpt-5-mini", status="succeeded", latency_ms=10,
            prompt_tokens=1, cached_prompt_tokens=0, completion_tokens=1,
            estimated_cost_usd=0.0, tool_names=["get_fleet_telemetry"],
            error_code="", retention_days=30,
        )

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def setUp(self):
        try:
            limiter.reset()
        except Exception:
            pass
        self._orig_auth = app.state.auth
        app.state.auth = AuthService(Settings(auth_mode="mock", allow_mock_auth=True))
        self.client = TestClient(app, raise_server_exceptions=False)
        self._database = patch("api.main.database", self.database)
        self._database.start()

    def tearDown(self):
        self._database.stop()
        app.state.auth = self._orig_auth

    def _export(self, **payload):
        return self.client.post("/api/intelligence/export", json=payload)

    def test_csv_of_a_markdown_table_escapes_formulas(self):
        response = self._export(
            kind="table", format="csv",
            markdown="| a | b |\n|---|---|\n| =SUM(1) | +x |\n| x | 2 |",
            requestId="req-export-1", question="q",
        )
        self.assertEqual(response.status_code, 200, response.text[:500])
        self.assertTrue(response.headers["content-type"].startswith("text/csv"))
        self.assertIn("flux-answer-table.csv", response.headers["content-disposition"])
        self.assertEqual(response.headers["x-flux-row-count"], "2")
        self.assertEqual(response.headers["x-flux-truncated"], "false")
        rows = list(csv.reader(StringIO(response.text)))
        self.assertEqual(rows, [["a", "b"], ["'=SUM(1)", "'+x"], ["x", "2"]])

    def test_xlsx_of_a_chart_carries_the_metadata_sheet(self):
        response = self._export(
            kind="chart", format="xlsx", title="Cost by server",
            xKey="name", yKeys=["cost"],
            data=[{"name": "azwapp01", "cost": 10.5}, {"name": "=azwdb02", "cost": 3}],
            requestId="req-export-1", question="Cost for these servers?",
        )
        self.assertEqual(response.status_code, 200, response.text[:500])
        self.assertIn("flux-answer-cost-by-server.xlsx", response.headers["content-disposition"])
        book = load_workbook(BytesIO(response.content))
        self.assertEqual(book.sheetnames, ["Data", "Metadata"])
        data = list(book["Data"].iter_rows(values_only=True))
        self.assertEqual(data[0], ("name", "cost"))
        self.assertEqual(data[1], ("azwapp01", 10.5))
        self.assertEqual(data[2], ("'=azwdb02", 3))
        metadata = {row[0]: row[1] for row in book["Metadata"].iter_rows(values_only=True)}
        self.assertIn("generatedAt", metadata)
        datetime.fromisoformat(metadata["generatedAt"]).astimezone(timezone.utc)
        self.assertEqual(metadata["requestId"], "req-export-1")
        self.assertEqual(metadata["question"], "Cost for these servers?")
        self.assertEqual(metadata["model"], "gpt-5-mini")
        self.assertEqual(metadata["block"], "Cost by server")
        self.assertEqual(metadata["blockKind"], "chart")
        self.assertEqual(metadata["rowCount"], "2")

    def test_unknown_request_id_still_downloads_without_a_model(self):
        response = self._export(
            kind="chart", format="xlsx", xKey="n", yKeys=["v"],
            data=[{"n": "a", "v": 1}], requestId="req-missing",
        )
        self.assertEqual(response.status_code, 200, response.text[:500])
        book = load_workbook(BytesIO(response.content))
        metadata = {row[0]: row[1] for row in book["Metadata"].iter_rows(values_only=True)}
        # openpyxl reads an empty string cell back as None.
        self.assertIn(metadata["model"], ("", None))

    def test_bad_blocks_are_422_and_row_bound_is_enforced(self):
        response = self._export(kind="table", markdown="no table")
        self.assertEqual(response.status_code, 422)
        self.assertIn("No Markdown table", response.json()["detail"])
        response = self._export(kind="chart", data=[])
        self.assertEqual(response.status_code, 422)
        response = self._export(kind="chart", xKey="n", yKeys=["v"], data=[{"n": "a", "v": 1}] * (ROW_LIMIT + 1))
        self.assertEqual(response.status_code, 422)

    def test_requires_a_session(self):
        app.state.auth = AuthService(Settings(auth_mode="entra", allow_mock_auth=False))
        response = self._export(kind="chart", xKey="n", yKeys=["v"], data=[{"n": "a", "v": 1}])
        self.assertIn(response.status_code, (401, 403))


if __name__ == "__main__":
    unittest.main()

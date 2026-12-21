"""SQL console features and Ask Flux steering, over HTTP and on synthetic data.

Covers the review that catches a virtual tag read as a resource type, the
correction round and surfaced warnings on POST /api/semantic/expert, the
governed CSV/XLSX export, the schema browser endpoints, and the validator
hole the export would otherwise have widened (subqueries in CTE bodies and
IN/EXISTS were never relation-checked).
"""

from __future__ import annotations

import csv
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook

import api.main as main_module
from api.auth import AuthService
from api.config import Settings
from api.expert_explorer import ExpertQueryError, validate_expert_sql
from api.intelligence_assistant import IntelligenceProviderError
from api.main import app, limiter
from api.semantic_console import console_examples, review_expert_sql
from tests.test_semantic_virtual_tags import build_synthetic_estate

VIEWS = {"semantic_daily_cost", "semantic_inventory", "semantic_virtual_tag_spend"}

# What production generated for "report on the highest spend by flux virtual
# tag": valid, governed, and wrong twice over. (The column was
# estimated_monthly_cost before the 2026-09 rename; the review catches both.)
MISSTEERED_SQL = (
    "SELECT COALESCE(json_extract_string(tags_json, '$.department'), 'Unknown')"
    " AS tag_value, SUM(estimated_m2d_cost) AS monthly_spend"
    " FROM semantic_inventory WHERE resource_type ILIKE '%virtual%'"
    " GROUP BY 1 ORDER BY 2 DESC"
)
GOOD_SQL = (
    "SELECT tag_value, dimension_name, currency,"
    " SUM(amortized_cost) AS amortized_cost"
    " FROM semantic_virtual_tag_spend"
    " WHERE assignment_method <> 'unclassified'"
    " GROUP BY dimension_key, dimension_name, tag_value, currency"
    " ORDER BY amortized_cost DESC"
)
QUESTION = "report on the highest spend by flux virtual tag"


def _codes(warnings):
    return {item["code"] for item in warnings}


class ReviewTests(unittest.TestCase):
    def test_flags_the_production_missteer(self):
        codes = _codes(review_expert_sql(QUESTION, MISSTEERED_SQL))
        self.assertEqual(
            codes,
            {"virtual_tag_resource_type", "virtual_tag_view_missing",
             "inventory_estimate_for_spend"},
        )

    def test_resource_type_spellings_are_caught(self):
        for predicate in (
            "lower(resource_type) LIKE '%virtual%'",
            "i.resource_type = 'Virtual'",
            "contains(resource_type, 'virtual')",
            "resource_type IN ('virtual', 'other')",
        ):
            with self.subTest(predicate=predicate):
                sql = f"SELECT COUNT(*) FROM semantic_inventory i WHERE {predicate}"
                self.assertIn(
                    "virtual_tag_resource_type",
                    _codes(review_expert_sql("spend per virtual tag", sql)),
                )

    def test_real_azure_types_and_other_questions_are_not_flagged(self):
        vm_filter = (
            "SELECT tag_value, SUM(actual_cost) AS actual_cost"
            " FROM semantic_virtual_tag_spend"
            " WHERE dimension_key = 'department'"
            " AND resource_type = 'microsoft.compute/virtualmachines'"
            " GROUP BY 1"
        )
        self.assertEqual(review_expert_sql("VM spend by virtual tag", vm_filter), [])
        # No virtual tag in the question: the resource_type filter is the
        # user's business, but spend from the estimate still is not.
        codes = _codes(review_expert_sql("which VMs cost the most?", MISSTEERED_SQL))
        self.assertEqual(codes, {"inventory_estimate_for_spend"})
        self.assertEqual(
            review_expert_sql("what is the estimated monthly cost?", MISSTEERED_SQL),
            [],
        )

    def test_unscoped_virtual_tag_views_are_flagged_without_a_question(self):
        sql = "SELECT tag_value, SUM(actual_cost) FROM semantic_virtual_tag_spend GROUP BY 1"
        self.assertEqual(
            _codes(review_expert_sql("", sql)), {"virtual_tag_dimension_unscoped"}
        )
        self.assertEqual(review_expert_sql(QUESTION, GOOD_SQL), [])


class ValidatorSubqueryTests(unittest.TestCase):
    """A FROM inside parens that merely look like a call is still a FROM."""

    def test_subqueries_are_relation_checked(self):
        for sql in (
            "WITH x AS (SELECT * FROM daily_cost_history) SELECT * FROM x",
            "WITH x AS (SELECT * FROM '/etc/passwd') SELECT * FROM x",
            "WITH x AS MATERIALIZED (FROM '/etc/passwd') SELECT * FROM x",
            "SELECT * FROM semantic_daily_cost WHERE amount IN"
            " (SELECT amount FROM daily_cost_history)",
            "SELECT * FROM semantic_daily_cost WHERE EXISTS"
            " (SELECT 1 FROM '/etc/passwd')",
            "SELECT ARRAY(SELECT resource_id FROM resources_current)"
            " FROM semantic_daily_cost",
            "SELECT coalesce((SELECT 1 FROM daily_cost_history LIMIT 1), 0)"
            " FROM semantic_daily_cost",
        ):
            with self.subTest(sql=sql), self.assertRaises(ExpertQueryError):
                validate_expert_sql(sql, VIEWS)

    def test_argument_syntax_and_governed_subqueries_still_validate(self):
        for sql in (
            "SELECT extract(month FROM usage_date) FROM semantic_daily_cost",
            "SELECT trim(BOTH ' ' FROM service_name) FROM semantic_daily_cost",
            "SELECT substring(service_name FROM 1 FOR 3) FROM semantic_daily_cost",
            "WITH m AS (SELECT currency FROM semantic_daily_cost GROUP BY 1)"
            " SELECT * FROM semantic_daily_cost"
            " WHERE currency IN (SELECT currency FROM m)",
            "SELECT * FROM semantic_daily_cost WHERE EXISTS"
            " (SELECT 1 FROM semantic_inventory)",
        ):
            with self.subTest(sql=sql):
                self.assertEqual(validate_expert_sql(sql, VIEWS), sql)


class ExportShapingTests(unittest.TestCase):
    def test_repeated_names_and_cell_types_are_export_safe(self):
        from datetime import datetime, timezone
        from decimal import Decimal

        from api.semantic_console import export_table

        fields, rows = export_table(
            ["cost", "cost", "cost_2", ""],
            [[Decimal("1.50"), datetime(2026, 9, 1, tzinfo=timezone.utc), [1, 2], None]],
        )
        self.assertEqual(fields, ["cost", "cost_2", "cost_2_2", "column_4"])
        self.assertEqual(rows, [{
            "cost": 1.5,
            "cost_2": "2026-09-01T00:00:00+00:00",
            "cost_2_2": "[1,2]",
            "column_4": None,
        }])


def _reset_limiter() -> None:
    try:
        limiter.reset()
    except Exception:
        pass


class _SyntheticApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory()
        cls.database = build_synthetic_estate(Path(cls.temp.name))

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def setUp(self):
        _reset_limiter()
        limiter.enabled = True
        self._orig_auth = app.state.auth
        app.state.auth = AuthService(Settings(auth_mode="mock", allow_mock_auth=True))
        self.client = TestClient(app, raise_server_exceptions=False)
        self._database = patch("api.main.database", self.database)
        self._database.start()

    def tearDown(self):
        self._database.stop()
        app.state.auth = self._orig_auth
        _reset_limiter()


class ExpertSteeringApiTests(_SyntheticApiTest):
    def _ask(self, *answers):
        with patch.object(
            main_module.intelligence_assistant, "expert_sql", side_effect=list(answers)
        ) as generator:
            response = self.client.post(
                "/api/semantic/expert", json={"question": QUESTION}
            )
        return response, generator

    def test_missteer_gets_one_correction_round(self):
        response, generator = self._ask(
            {"sql": MISSTEERED_SQL, "explanation": "guess"},
            {"sql": GOOD_SQL, "explanation": "virtual tag spend"},
        )
        self.assertEqual(response.status_code, 200, response.text[:500])
        body = response.json()
        self.assertEqual(body["sql"], GOOD_SQL)
        self.assertEqual(body["warnings"], [])
        self.assertEqual(body["rows"][0][0], "Finance")
        self.assertEqual(generator.call_count, 2)
        feedback = generator.call_args_list[1].args[3]
        self.assertIn("resource_type", feedback)
        self.assertIn("semantic_virtual_tag_spend", feedback)

    def test_a_persistent_missteer_is_returned_with_warnings(self):
        response, _ = self._ask({"sql": MISSTEERED_SQL}, {"sql": MISSTEERED_SQL})
        self.assertEqual(response.status_code, 200, response.text[:500])
        body = response.json()
        self.assertEqual(body["sql"], MISSTEERED_SQL)
        self.assertIn("virtual_tag_resource_type", _codes(body["warnings"]))

    def test_a_failed_retry_falls_back_to_the_first_answer(self):
        for retry in ({"sql": "DROP TABLE semantic_inventory"},
                      IntelligenceProviderError("provider down")):
            with self.subTest(retry=repr(retry)):
                _reset_limiter()
                response, _ = self._ask({"sql": MISSTEERED_SQL}, retry)
                self.assertEqual(response.status_code, 200, response.text[:500])
                body = response.json()
                self.assertEqual(body["sql"], MISSTEERED_SQL)
                self.assertTrue(body["warnings"])

    def test_console_sql_carries_question_free_warnings(self):
        response = self.client.post(
            "/api/semantic/sql",
            json={"sql": "SELECT tag_value, SUM(actual_cost) AS cost"
                         " FROM semantic_virtual_tag_spend GROUP BY 1"},
        )
        self.assertEqual(response.status_code, 200, response.text[:500])
        self.assertEqual(
            _codes(response.json()["warnings"]), {"virtual_tag_dimension_unscoped"}
        )


class ExportApiTests(_SyntheticApiTest):
    SPEND_SQL = (
        "SELECT tag_value, SUM(actual_cost) AS actual_cost"
        " FROM semantic_virtual_tag_spend"
        " WHERE dimension_key = 'department' AND currency = 'USD'"
        " GROUP BY 1 ORDER BY 2 DESC"
    )
    ESCAPE_SQL = (
        "SELECT '=HYPERLINK(\"http://example.invalid\")' AS formula,"
        " '+1' AS plus, -5 AS negative, dimension_key, dimension_key"
        " FROM semantic_virtual_tag_assignments ORDER BY resource_name LIMIT 1"
    )

    def _export(self, sql, export_format):
        return self.client.post(
            "/api/semantic/sql/export", json={"sql": sql, "format": export_format}
        )

    def test_csv_export_matches_spend_by_virtual_tag(self):
        response = self._export(self.SPEND_SQL, "csv")
        self.assertEqual(response.status_code, 200, response.text[:500])
        self.assertTrue(response.headers["content-type"].startswith("text/csv"))
        self.assertIn("flux-query.csv", response.headers["content-disposition"])
        self.assertEqual(response.headers["x-flux-row-count"], "5")
        self.assertEqual(response.headers["x-flux-truncated"], "false")
        rows = list(csv.reader(StringIO(response.text)))
        self.assertEqual(rows[0], ["tag_value", "actual_cost"])
        self.assertEqual(
            [(row[0], float(row[1])) for row in rows[1:]],
            [("Finance", 110.0), ("ERP", 90.0), ("Mixed-Case Ghost", 30.0),
             ("Research", 20.0), ("Unclassified", 10.0)],
        )

    def test_csv_export_escapes_formulas_and_keeps_repeated_columns(self):
        response = self._export(self.ESCAPE_SQL, "csv")
        self.assertEqual(response.status_code, 200, response.text[:500])
        header, first = list(csv.reader(StringIO(response.text)))[:2]
        # DuckDB renames a repeated output column itself; export_table's own
        # de-duplication (unit-tested below) is the net for anything else.
        self.assertEqual(
            header, ["formula", "plus", "negative", "dimension_key", "dimension_key_1"]
        )
        self.assertEqual(first[0], "'=HYPERLINK(\"http://example.invalid\")")
        self.assertEqual(first[1], "'+1")
        self.assertEqual(first[2], "-5")

    def test_xlsx_export_carries_escaping_and_metadata(self):
        response = self._export(self.ESCAPE_SQL, "xlsx")
        self.assertEqual(response.status_code, 200, response.text[:500])
        self.assertIn("flux-query.xlsx", response.headers["content-disposition"])
        book = load_workbook(BytesIO(response.content))
        self.assertEqual(book.sheetnames, ["Data", "Metadata"])
        cell = book["Data"]["A2"]
        self.assertEqual(cell.value, "'=HYPERLINK(\"http://example.invalid\")")
        self.assertEqual(cell.data_type, "s")
        metadata = {row[0]: row[1] for row in book["Metadata"].iter_rows(values_only=True)}
        self.assertIn("generatedAt", metadata)
        self.assertIn("semantic_virtual_tag_assignments", metadata["filter:sql"])
        self.assertEqual(metadata["filter:rowLimit"], "50000")

    def test_export_reports_truncation_at_the_row_cap(self):
        with patch("api.semantic_console.EXPORT_ROW_LIMIT", 2):
            response = self._export(self.SPEND_SQL, "xlsx")
        self.assertEqual(response.status_code, 200, response.text[:500])
        self.assertEqual(response.headers["x-flux-truncated"], "true")
        book = load_workbook(BytesIO(response.content))
        self.assertEqual(book["Data"].max_row, 3)
        metadata = {row[0]: row[1] for row in book["Metadata"].iter_rows(values_only=True)}
        self.assertEqual(metadata["filter:truncated"], "True")

    def test_export_uses_the_console_validator(self):
        for sql, message in (
            ("DROP TABLE semantic_inventory", "Only SELECT"),
            ("SELECT * FROM daily_cost_history", "not a governed semantic view"),
        ):
            with self.subTest(sql=sql):
                response = self._export(sql, "csv")
                self.assertEqual(response.status_code, 422)
                self.assertIn(message, response.json()["detail"])


class SchemaBrowserApiTests(_SyntheticApiTest):
    def test_examples_gallery_includes_virtual_tag_spend(self):
        response = self.client.get("/api/semantic/examples")
        self.assertEqual(response.status_code, 200)
        examples = {item["id"]: item for item in response.json()["examples"]}
        self.assertEqual(
            set(examples), {item["id"] for item in console_examples()}
        )
        worked = examples["virtual-tag-highest-spend"]
        self.assertTrue(worked["worked"])
        self.assertIn("semantic_virtual_tag_spend", worked["sql"])

    def test_columns_carry_types_and_descriptions(self):
        response = self.client.get(
            "/api/semantic/columns", params={"view": "semantic_virtual_tag_spend"}
        )
        self.assertEqual(response.status_code, 200, response.text[:500])
        body = response.json()
        self.assertTrue(body["available"])
        self.assertEqual(body["partitionDimension"], "dimension_key")
        columns = {column["name"]: column for column in body["columns"]}
        self.assertEqual(columns["usage_date"]["type"], "DATE")
        self.assertEqual(columns["usage_date"]["role"], "time")
        self.assertEqual(columns["tag_value"]["role"], "dimension")
        self.assertTrue(all(column["description"] for column in body["columns"]))
        missing = self.client.get(
            "/api/semantic/columns", params={"view": "daily_cost_history"}
        )
        self.assertEqual(missing.status_code, 404)

    def test_sample_values_and_ranges(self):
        top = self.client.get(
            "/api/semantic/columns/values",
            params={"view": "semantic_virtual_tag_assignments",
                    "column": "assignment_method"},
        )
        self.assertEqual(top.status_code, 200, top.text[:500])
        body = top.json()
        self.assertEqual(body["kind"], "top")
        self.assertEqual(
            {item["value"]: item["rows"] for item in body["values"]},
            {"unclassified": 4, "override": 3, "rule": 1},
        )
        ranged = self.client.get(
            "/api/semantic/columns/values",
            params={"view": "semantic_virtual_tag_spend", "column": "usage_date"},
        )
        self.assertEqual(ranged.status_code, 200, ranged.text[:500])
        self.assertEqual(ranged.json()["kind"], "range")
        self.assertEqual(ranged.json()["range"]["total"], 36)
        unknown = self.client.get(
            "/api/semantic/columns/values",
            params={"view": "semantic_virtual_tag_spend", "column": "amount; DROP"},
        )
        self.assertEqual(unknown.status_code, 404)


if __name__ == "__main__":
    unittest.main()

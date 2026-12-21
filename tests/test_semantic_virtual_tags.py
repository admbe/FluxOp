"""Flux virtual tags in the semantic layer, on synthetic data.

"Report on the highest spend by flux virtual tag" returned $0: the semantic
layer had no virtual tag views, so the model filtered resource_type on
'virtual' and summed an inventory estimate. These tests pin the views that
replaced the guess -- to the cent against the virtual tag report, for both
cost types -- plus the catalog, prompt, and examples that steer to them.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import duckdb

from api.analytics_snapshot import LocalSnapshotStorage, SnapshotPublisher
from api.database import FluxDatabase, utc_now
from api.expert_explorer import run_expert_query, validate_expert_sql
from api.semantic_console import EXAMPLES, expert_prompt_guidance, review_expert_sql
from api.semantic_layer import (
    SEMANTIC_MODELS,
    SemanticQuery,
    SemanticQueryError,
    build_semantic_query,
    find_model,
    semantic_catalog,
)
from api.semantic_virtual_tags import (
    VirtualTagInputs,
    load_virtual_tag_inputs,
    write_virtual_tag_tables,
)

SUBSCRIPTION = "00000000-0000-0000-0000-00000000a001"
GOVERNED_VIEWS = {model.view_name for model in SEMANTIC_MODELS}


def _resource(name, resource_type, group, tags=None):
    return {
        "resourceId": (
            f"/subscriptions/{SUBSCRIPTION}/resourceGroups/{group}"
            f"/providers/{resource_type}/{name}"
        ),
        "name": name,
        "resourceType": resource_type,
        "subscriptionId": SUBSCRIPTION,
        "subscriptionName": "Synthetic Production",
        "resourceGroup": group,
        "region": "westeurope",
        "kind": "",
        "sku": "",
        "provisioningState": "Succeeded",
        "managedBy": "",
        "tags": tags or {},
        # Deliberately large and wrong: nothing here may read it as spend.
        "estimatedMonthlyCost": 9999.0,
        "costSource": "synthetic",
        "utilizationPercent": None,
        "utilizationSource": None,
        "opportunityKind": None,
        "opportunityReason": None,
        "estimatedMonthlySavings": None,
        "raw": {"synthetic": True},
    }


VM = _resource("vm-erp-01", "Microsoft.Compute/virtualMachines", "Prod-ERP-RG")
SQL = _resource("sql-erp-01", "Microsoft.Sql/servers/databases", "Prod-ERP-RG")
WEB = _resource(
    "web-shop-01", "Microsoft.Web/sites", "prod-shop-rg",
    tags={"department": "Retail"},
)
DISK = _resource("disk-lab-01", "Microsoft.Compute/disks", "lab-rg")
GONE_ID = (
    f"/subscriptions/{SUBSCRIPTION}/resourceGroups/old-rg/providers/"
    "Microsoft.Compute/virtualMachines/gone-vm"
)

RULES = (
    {
        "name": "ERP by resource group", "tagKey": "department",
        "tagValue": "ERP", "priority": 10,
        "conditions": {"resourceGroups": ["prod-erp-rg"]},
    },
    {
        # Inactive, and would otherwise beat the native Retail tag.
        "name": "Inactive shop rule", "tagKey": "department",
        "tagValue": "Ghost", "priority": 1, "status": "inactive",
        "conditions": {"resourceGroups": ["prod-shop-rg"]},
    },
    {
        # Reads a cost-line field: applies per service, not per resource.
        "name": "Storage is backup", "tagKey": "application",
        "tagValue": "Backup", "priority": 20,
        "conditions": {
            "combinator": "and",
            "conditions": [
                {"field": "serviceName", "operator": "equals", "value": "Storage"}
            ],
        },
    },
    {
        "name": "Lab storage is not backup", "tagKey": "application",
        "tagValue": "", "effect": "exclude", "priority": 5,
        "conditions": {"nameContains": ["lab"]},
    },
)

# (resource id, service, actual, amortized, currency, day)
LINES = (
    (VM["resourceId"], "Virtual Machines", 100.0, 90.0, "USD", "last"),
    (SQL["resourceId"], "SQL Database", 50.0, 55.0, "USD", "last"),
    (WEB["resourceId"], "App Service", 30.0, 30.0, "USD", "last"),
    (DISK["resourceId"], "Storage", 20.0, 20.0, "USD", "last"),
    (VM["resourceId"], "Storage", 10.0, 10.0, "USD", "last"),
    (GONE_ID, "Virtual Machines", 7.0, 7.0, "USD", "last"),
    ("", "Support", 3.0, 3.0, "USD", "last"),
    (SQL["resourceId"], "SQL Database", 40.0, 44.0, "USD", "older"),
    (WEB["resourceId"], "App Service", 5.0, 5.0, "EUR", "last_next"),
)


def _months_back(start: date, count: int) -> date:
    for _ in range(count):
        start = (start - timedelta(days=1)).replace(day=1)
    return start


def synthetic_dates() -> dict[str, date]:
    this_month = date.today().replace(day=1)
    last_start = _months_back(this_month, 1)
    return {
        "last_start": last_start,
        "last_end": this_month - timedelta(days=1),
        "last": last_start + timedelta(days=4),
        "last_next": last_start + timedelta(days=5),
        "older": _months_back(this_month, 3) + timedelta(days=4),
    }


def build_synthetic_estate(root: Path) -> FluxDatabase:
    """Four resources, two dimensions, rules, overrides, and cost lines."""
    database = FluxDatabase(root / "virtual-tags.duckdb")
    database.init()
    database.store_snapshot("synthetic-inventory", [VM, SQL, WEB, DISK])
    database.save_virtual_tag_dimension(
        {"key": "department", "name": "Department", "description": "Owner"},
        actor="test",
    )
    for rule in RULES:
        database.save_virtual_tag_rule(dict(rule), actor="test")
    database.import_virtual_tag_overrides(
        [
            {"resourceId": VM["resourceId"], "tagKey": "department",
             "tagValue": "Finance", "source": "imported"},
            {"resourceId": DISK["resourceId"], "tagKey": "department",
             "tagValue": "Research", "source": "manual"},
        ],
        actor="test",
    )
    # Stored with a mixed-case id, as a direct database import can leave it.
    # Resource IDs are case-insensitive, so the report and the views apply it.
    with database.operational_connect() as db:
        db.execute(
            "INSERT INTO virtual_tag_overrides VALUES (?, ?, ?, ?, ?, ?, ?)",
            [WEB["resourceId"], "department", "Mixed-Case Ghost", "manual",
             "", "test", utc_now()],
        )
    dates = synthetic_dates()
    rows = []
    for resource_id, service, actual, amortized, currency, day in LINES:
        for cost_type, amount in (("ActualCost", actual), ("AmortizedCost", amortized)):
            rows.append([
                "synthetic-cost", dates[day], cost_type, SUBSCRIPTION,
                resource_id, service, amount, currency, "synthetic",
            ])
    with database.connect() as db:
        db.executemany(
            "INSERT INTO daily_cost_history (snapshot_id, usage_date,"
            " cost_type, subscription_id, resource_id, service_name, amount,"
            " currency, source, observed_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, now())",
            rows,
        )
    database.refresh_current_views()
    return database


def _query(database: FluxDatabase, sql: str, params=None):
    with database.connect(read_only=True) as db:
        return db.execute(sql, params or []).fetchall()


def _spend(database, dimension, start=None, end=None, currency="USD"):
    sql = (
        "SELECT tag_value, round(SUM(actual_cost), 2), round(SUM(amortized_cost), 2)"
        " FROM semantic_virtual_tag_spend WHERE dimension_key = ? AND currency = ?"
    )
    params: list = [dimension, currency]
    if start is not None:
        sql += " AND usage_date BETWEEN ? AND ?"
        params += [start, end]
    sql += " GROUP BY 1"
    return {row[0]: (row[1], row[2]) for row in _query(database, sql, params)}


class VirtualTagViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory()
        cls.database = build_synthetic_estate(Path(cls.temp.name))
        cls.dates = synthetic_dates()

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_spend_by_value_for_the_last_complete_month(self):
        department = _spend(
            self.database, "department",
            self.dates["last_start"], self.dates["last_end"],
        )
        self.assertEqual(department, {
            # Imported override beats the ERP rule, on both of its services.
            "Finance": (110.0, 100.0),
            "ERP": (50.0, 55.0),
            # The manual override stored with a mixed-case id beats the
            # native Retail tag; the inactive rule loses.
            "Mixed-Case Ghost": (30.0, 30.0),
            "Research": (20.0, 20.0),
            # A resource gone from inventory and a line with no resource.
            "Unclassified": (10.0, 10.0),
        })
        application = _spend(
            self.database, "application",
            self.dates["last_start"], self.dates["last_end"],
        )
        # Only the VM's Storage line: the lab disk's is excluded by rule.
        self.assertEqual(application, {
            "Backup": (10.0, 10.0),
            "Unclassified": (210.0, 205.0),
        })
        self.assertEqual(
            _spend(self.database, "department", currency="EUR"),
            {"Mixed-Case Ghost": (5.0, 5.0)},
        )

    def test_every_dimension_reconciles_to_the_cost_facts(self):
        facts = dict(_query(
            self.database,
            "SELECT cost_type, round(SUM(amount), 2) FROM daily_cost_history"
            " WHERE currency = 'USD' GROUP BY 1",
        ))
        for dimension in ("department", "application"):
            values = _spend(self.database, dimension)
            self.assertAlmostEqual(
                sum(item[0] for item in values.values()), facts["ActualCost"]
            )
            self.assertAlmostEqual(
                sum(item[1] for item in values.values()), facts["AmortizedCost"]
            )

    def test_spend_matches_the_virtual_tag_report_for_both_cost_types(self):
        for dimension in ("department", "application"):
            for cost_type, index in (("ActualCost", 0), ("AmortizedCost", 1)):
                with self.subTest(dimension=dimension, cost_type=cost_type):
                    report = self.database.virtual_tag_report(
                        dimension=dimension, cost_type=cost_type, currency="USD"
                    )
                    expected = {item["value"]: item["cost"] for item in report["values"]}
                    actual = {
                        value: amounts[index]
                        for value, amounts in _spend(self.database, dimension).items()
                    }
                    self.assertEqual(actual, expected)
                    sources = {
                        row[0]: set(row[1].split(","))
                        for row in _query(
                            self.database,
                            "SELECT tag_value, string_agg(DISTINCT assignment_source, ',')"
                            " FROM semantic_virtual_tag_spend"
                            " WHERE dimension_key = ? AND currency = 'USD' GROUP BY 1",
                            [dimension],
                        )
                    }
                    self.assertEqual(
                        sources,
                        {item["value"]: set(item["sources"]) for item in report["values"]},
                    )

    def test_assignments_record_how_each_value_was_assigned(self):
        rows = _query(
            self.database,
            "SELECT resource_name, tag_value, assignment_method,"
            " assignment_source, rule_name, dimension_name, resource_id"
            " FROM semantic_virtual_tag_assignments"
            " WHERE dimension_key = 'department' ORDER BY resource_name",
        )
        self.assertEqual(
            [row[:5] for row in rows],
            [
                ("disk-lab-01", "Research", "override", "manual", None),
                ("sql-erp-01", "ERP", "rule", "rule", "ERP by resource group"),
                ("vm-erp-01", "Finance", "override", "imported", None),
                ("web-shop-01", "Mixed-Case Ghost", "override", "manual", None),
            ],
        )
        self.assertEqual({row[5] for row in rows}, {"Department"})
        # Inventory casing survives for display.
        self.assertIn(VM["resourceId"], {row[6] for row in rows})
        # A rule on a cost-line field has no resource-level value.
        application = _query(
            self.database,
            "SELECT DISTINCT tag_value, assignment_method"
            " FROM semantic_virtual_tag_assignments WHERE dimension_key = 'application'",
        )
        self.assertEqual(application, [("Unclassified", "unclassified")])

    def test_structured_queries_must_scope_the_dimension(self):
        with self.assertRaises(SemanticQueryError) as caught:
            build_semantic_query(SemanticQuery(
                model="virtual_tag_spend",
                measures=("actual_cost",),
                dimensions=("tag_value",),
            ))
        self.assertIn("dimension_key", str(caught.exception))
        result = self.database.run_semantic_query(SemanticQuery(
            model="virtual_tag_spend",
            measures=("actual_cost", "amortized_cost"),
            dimensions=("tag_value",),
            filters={"dimension_key": ("department",), "currency": ("USD",)},
            start=self.dates["last_start"],
            end=self.dates["last_end"],
        ))
        totals = {row[0]: (row[1], row[2]) for row in result["rows"]}
        self.assertEqual(totals["Finance"], (110.0, 100.0))
        self.assertEqual(result["rows"][0][0], "Finance")

    def test_catalog_describes_every_column_of_the_new_views(self):
        catalog = {model["name"]: model for model in semantic_catalog()["models"]}
        for name in ("virtual_tag_assignments", "virtual_tag_spend"):
            model = catalog[name]
            self.assertTrue(model["description"])
            self.assertEqual(model["partitionDimension"], "dimension_key")
            self.assertTrue(model["columns"])
            for column in model["columns"]:
                self.assertTrue(column["description"], f"{name}.{column['name']}")
        # Described columns are exactly what the served views carry.
        for model in SEMANTIC_MODELS:
            if not model.columns:
                continue
            with self.subTest(model=model.name):
                served = {
                    row[0] for row in _query(
                        self.database,
                        "SELECT column_name FROM information_schema.columns"
                        " WHERE table_name = ?",
                        [model.view_name],
                    )
                }
                self.assertEqual({column.name for column in model.columns}, served)
        served_catalog = {
            model["name"]: model
            for model in self.database.semantic_catalog()["models"]
        }
        self.assertTrue(served_catalog["virtual_tag_spend"]["available"])
        self.assertTrue(served_catalog["virtual_tag_assignments"]["available"])
        self.assertEqual(
            served_catalog["virtual_tag_spend"]["dataThrough"],
            served_catalog["daily_cost"]["dataThrough"],
        )
        self.assertIsNotNone(served_catalog["virtual_tag_spend"]["dataThrough"])

    def test_prompt_steers_spend_and_virtual_tag_questions(self):
        from api.config import settings
        from api.intelligence_assistant import IntelligenceAssistant

        assistant = IntelligenceAssistant(self.database, settings)
        prompt = assistant._EXPERT_SYSTEM_PROMPT
        self.assertIn("never means a resource_type", prompt)
        self.assertIn("semantic_inventory.estimated_m2d_cost", prompt)
        text, views = assistant._expert_catalog_text()
        self.assertIn("semantic_virtual_tag_spend", views)
        self.assertIn("semantic_virtual_tag_assignments", views)
        self.assertIn("every row repeats once per dimension_key", text)
        self.assertIn("never use it to report spend", text)
        guidance = expert_prompt_guidance(self.database)
        self.assertIn("department (Department)", guidance)
        self.assertIn("application", guidance)
        self.assertIn("Report on the highest spend by Flux virtual tag", guidance)
        self.assertIn("FROM semantic_virtual_tag_spend", guidance)

    def test_examples_validate_run_and_pass_review(self):
        for example in EXAMPLES:
            with self.subTest(example=example.id):
                sql = validate_expert_sql(example.sql, GOVERNED_VIEWS)
                result = run_expert_query(self.database, sql)
                self.assertTrue(result["columns"])
                self.assertEqual(review_expert_sql(example.question, sql), [])

    def test_highest_spend_worked_example_ranks_virtual_tag_values(self):
        example = next(e for e in EXAMPLES if e.id == "virtual-tag-highest-spend")
        self.assertTrue(example.worked)
        result = run_expert_query(
            self.database, validate_expert_sql(example.sql, GOVERNED_VIEWS)
        )
        rows = [dict(zip(result["columns"], row)) for row in result["rows"]]
        self.assertEqual(
            [(row["tag_value"], row["currency"], row["amortized_cost"]) for row in rows],
            [
                ("Finance", "USD", 100.0), ("ERP", "USD", 55.0),
                ("Mixed-Case Ghost", "USD", 30.0), ("Research", "USD", 20.0),
                ("Backup", "USD", 10.0), ("Mixed-Case Ghost", "EUR", 5.0),
            ],
        )
        self.assertEqual(rows[0]["actual_cost"], 110.0)
        self.assertEqual(rows[0]["dimension_name"], "Department")
        self.assertEqual(rows[0]["resources"], 1)
        methods = next(e for e in EXAMPLES if e.id == "virtual-tag-assignment-methods")
        counted = run_expert_query(
            self.database, validate_expert_sql(methods.sql, GOVERNED_VIEWS)
        )["rows"]
        self.assertIn(("Department", "override", 3), [tuple(row) for row in counted])


class VirtualTagMaterializationTests(unittest.TestCase):
    def test_materialization_fails_soft(self):
        self.assertIsNone(load_virtual_tag_inputs(object()))
        connection = duckdb.connect(":memory:")
        try:
            self.assertIsNone(write_virtual_tag_tables(connection, None))
            # Sources missing: nothing written, nothing raised.
            self.assertIsNone(write_virtual_tag_tables(
                connection, VirtualTagInputs(dimensions=(), rules=())
            ))
        finally:
            connection.close()

    def test_publication_evaluates_assignments_onto_the_snapshot(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            database = build_synthetic_estate(root)
            # An override changed after the last refresh: the mutable views
            # are stale, the next publication must not be.
            database.import_virtual_tag_overrides(
                [{"resourceId": SQL["resourceId"], "tagKey": "department",
                  "tagValue": "Data", "source": "manual"}],
                actor="test",
            )
            sql_value = (
                "SELECT tag_value, assignment_method FROM semantic_virtual_tag_assignments"
                " WHERE dimension_key = 'department' AND resource_name = 'sql-erp-01'"
            )
            self.assertEqual(_query(database, sql_value), [("ERP", "rule")])
            storage = LocalSnapshotStorage(root / "snapshots")
            publication = SnapshotPublisher(database, storage).publish()
            self.assertIsNotNone(publication)
            self.assertEqual(publication["status"], "approved")
            snapshot = duckdb.connect(
                str(storage.directory / publication["fileName"]), read_only=True
            )
            try:
                self.assertEqual(
                    snapshot.execute(sql_value).fetchall(), [("Data", "override")]
                )
            finally:
                snapshot.close()


if __name__ == "__main__":
    unittest.main()

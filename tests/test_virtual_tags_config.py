"""Virtual-tag editor and configuration transfer.

Covers the export -> import round trip (JSON, XLSX, CSV), validation errors,
that a dry run writes nothing, atomic apply with an audit record, rollback
with its concurrency guard, the override editor, ordering, closed value
lists (allowedValues), and that every route is admin-only.
"""

import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from api.auth import AuthService
from api.config import Settings
from api.database import FluxDatabase
from api.virtual_tags import rule_matches, validate_rule
from api.virtual_tags_config import (
    CONFIG_FORMAT,
    DIMENSION_FIELDS,
    OVERRIDE_FIELDS,
    RULE_FIELDS,
    SCHEMA_VERSION,
    ConfigProblems,
    VirtualTagConfigConflict,
    VirtualTagConfigError,
    normalize_document,
    parse_upload,
    plan_import,
    reordered_priorities,
    to_csv,
    to_xlsx,
)

# Fictitious inventory: no real subscriptions, names or owners.
RESOURCES = [
    {
        "resourceId": "/subscriptions/sub-1/resourceGroups/prod-erp-rg/providers/Microsoft.Compute/virtualMachines/hceaos004",
        "name": "HCEAOS004",
        "resourceType": "microsoft.compute/virtualmachines",
        "subscriptionId": "sub-1",
        "subscriptionName": "Production",
        "resourceGroup": "prod-erp-rg",
        "region": "westeurope",
        "tags": {"env": "Production"},
        "raw": {},
    },
    {
        "resourceId": "/subscriptions/sub-1/resourceGroups/web-rg/providers/Microsoft.Compute/virtualMachines/vm-web01",
        "name": "vm-web01",
        "resourceType": "microsoft.compute/virtualmachines",
        "subscriptionId": "sub-1",
        "subscriptionName": "Production",
        "resourceGroup": "web-rg",
        "region": "eastus",
        "tags": {"env": "QA", "CostCenter": "CC-100"},
        "raw": {},
    },
    {
        "resourceId": "/subscriptions/sub-1/resourceGroups/data-rg/providers/Microsoft.Storage/storageAccounts/stgdata01",
        "name": "stgdata01",
        "resourceType": "microsoft.storage/storageaccounts",
        "subscriptionId": "sub-1",
        "subscriptionName": "Production",
        "resourceGroup": "data-rg",
        "region": "westeurope",
        "tags": {},
        "raw": {},
    },
]

ERP_CONDITIONS = {
    "combinator": "and",
    "conditions": [{"field": "name", "operator": "matches", "value": "hce*"}],
    "groups": [
        {
            "combinator": "or",
            "conditions": [
                {"field": "nativeTag", "key": "env", "operator": "in", "values": ["Production", "QA"]},
                {"field": "region", "operator": "equals", "value": "eastus"},
            ],
            "groups": [],
        }
    ],
}


def seed(database: FluxDatabase) -> None:
    database.store_snapshot("sync-1", RESOURCES)
    database.save_virtual_tag_dimension(
        {"key": "BusinessRegion", "name": "Business region", "description": "Showback axis"}, actor="seed"
    )
    database.save_virtual_tag_dimension({"key": "Application", "name": "Application"}, actor="seed")
    database.reorder_virtual_tag_dimensions(["Application", "BusinessRegion"], "seed")
    database.save_virtual_tag_rule(
        {
            "name": "EU by region", "tagKey": "BusinessRegion", "tagValue": "EU",
            "priority": 50, "conditions": {"regions": ["westeurope"]},
        },
        actor="seed",
    )
    database.save_virtual_tag_rule(
        {
            "name": "ERP servers", "tagKey": "Application", "tagValue": "ERP",
            "priority": 10, "effectiveFrom": "2026-01-01", "conditions": ERP_CONDITIONS,
        },
        actor="seed",
    )
    database.save_virtual_tag_rule(
        {
            "name": "No storage in region", "tagKey": "BusinessRegion", "tagValue": "",
            "effect": "exclude", "priority": 5,
            "conditions": {
                "combinator": "and",
                "conditions": [{"field": "resourceType", "operator": "starts_with", "value": "microsoft.storage"}],
                "groups": [],
            },
        },
        actor="seed",
    )
    database.save_virtual_tag_rule(
        {
            "name": "Old US rule", "tagKey": "BusinessRegion", "tagValue": "US",
            "priority": 60, "status": "inactive", "effectiveTo": "2026-12-31",
            "conditions": {"regions": ["eastus"]},
        },
        actor="seed",
    )
    database.import_virtual_tag_overrides(
        [
            {
                "resourceId": RESOURCES[1]["resourceId"], "tagKey": "Application",
                "tagValue": "Web portal", "source": "manual", "note": "Owner confirmed",
            },
            {
                # Formula-looking value: guarded in CSV, a plain string in XLSX.
                "resourceId": RESOURCES[2]["resourceId"], "tagKey": "BusinessRegion",
                "tagValue": "=EU+Storage", "source": "imported",
            },
        ],
        actor="seed",
    )


def canonical(document: dict) -> dict:
    return {
        "dimensions": [{field: item[field] for field in DIMENSION_FIELDS} for item in document.get("dimensions", [])],
        "rules": [{field: item[field] for field in RULE_FIELDS} for item in document.get("rules", [])],
        "overrides": [{field: item[field] for field in OVERRIDE_FIELDS} for item in document.get("overrides", [])],
    }


def snapshot(database: FluxDatabase) -> dict:
    """Everything an import could touch, including audit and versions."""
    with database.operational_connect(read_only=True) as db:
        audits = db.execute("SELECT count(*) FROM virtual_tag_rule_audit").fetchone()[0]
        change_sets = db.execute("SELECT count(*) FROM virtual_tag_change_sets").fetchone()[0]
    document = database.virtual_tag_config_document()
    return {
        "config": canonical(document),
        "versions": sorted(
            [(item["ruleId"], item["version"]) for item in document["rules"]]
            + [(item["key"], item["version"]) for item in document["dimensions"]]
        ),
        "audits": audits,
        "changeSets": change_sets,
    }


def import_file(database: FluxDatabase, content: bytes, fmt: str, *, mode: str = "merge", actor: str = "importer"):
    dry = database.virtual_tag_config_dry_run(content, fmt=fmt, mode=mode, source_name=f"upload.{fmt}")
    if not dry["valid"]:
        raise AssertionError(dry["errors"])
    result = database.apply_virtual_tag_config(
        content,
        fmt=fmt,
        mode=mode,
        source_name=f"upload.{fmt}",
        actor=actor,
        base_fingerprint=dry["baseFingerprint"],
        expected_plan_fingerprint=dry["planFingerprint"],
    )
    return dry, result


class PatternOperatorTests(unittest.TestCase):
    def test_matches_operator_globs_any_field_case_insensitively(self):
        resource = RESOURCES[0]
        self.assertTrue(rule_matches({"conditions": [{"field": "name", "operator": "matches", "value": "hce*00?"}]}, resource))
        self.assertTrue(
            rule_matches(
                {"conditions": [{"field": "nativeTag", "key": "ENV", "operator": "matches", "values": ["qa", "prod*"]}]},
                resource,
            )
        )
        self.assertFalse(rule_matches({"conditions": [{"field": "name", "operator": "matches", "value": "vm-*"}]}, resource))
        self.assertEqual(
            validate_rule(
                {
                    "name": "glob", "tagKey": "Application", "tagValue": "ERP",
                    "conditions": {"conditions": [{"field": "resourceGroup", "operator": "matches", "value": "prod-*"}]},
                }
            ),
            [],
        )


class TransferParsingTests(unittest.TestCase):
    def parse(self, payload, fmt="json"):
        problems = ConfigProblems()
        content = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        raw = parse_upload(content, fmt, problems)
        document = normalize_document(raw, problems) if raw is not None else None
        return document, problems

    def test_rejects_unsupported_schema_version_foreign_format_and_bad_json(self):
        _, problems = self.parse({"format": CONFIG_FORMAT, "schemaVersion": 2, "rules": []})
        self.assertIn("schemaVersion", problems.errors[0]["message"])
        _, problems = self.parse({"format": "something.else", "schemaVersion": 1, "rules": []})
        self.assertIn("format", problems.errors[0]["message"])
        _, problems = self.parse(b"{not json")
        self.assertIn("not valid JSON", problems.errors[0]["message"])
        _, problems = self.parse(b"", "csv")
        self.assertIn("empty", problems.errors[0]["message"])
        _, problems = self.parse(b"PK\x03\x04 not a workbook", "xlsx")
        self.assertIn("xlsx", problems.errors[0]["message"])

    def test_rule_and_override_problems_are_located_by_field(self):
        _, problems = self.parse(
            {
                "format": CONFIG_FORMAT,
                "schemaVersion": 1,
                "rules": [
                    {
                        "name": "", "tagKey": "bad key!", "tagValue": "x", "priority": 5000,
                        "effectiveFrom": "01/02/2026",
                        "conditions": {"combinator": "xor", "conditions": [{"field": "colour", "operator": "equals", "value": "red"}]},
                    }
                ],
                "overrides": [{"resourceId": "", "tagKey": "Application", "tagValue": "", "source": "robot"}],
            }
        )
        located = {(item["location"], item["field"]) for item in problems.errors}
        for expected in (
            ("rules[0]", "name"), ("rules[0]", "tagKey"), ("rules[0]", "priority"),
            ("rules[0]", "effectiveFrom"), ("rules[0]", "conditions"),
            ("overrides[0]", "resourceId"), ("overrides[0]", "tagValue"), ("overrides[0]", "source"),
        ):
            self.assertIn(expected, located)

    def test_csv_needs_export_columns_and_valid_conditions_json(self):
        _, problems = self.parse(b"ruleId,name,tagKey\n,Rule,Application\n", "csv")
        self.assertIn("Missing column", problems.errors[0]["message"])
        header = "ruleId,tagKey,name,effect,tagValue,priority,status,effectiveFrom,effectiveTo,conditions\n"
        _, problems = self.parse((header + ",Application,Broken,include,ERP,10,active,,,{oops\n").encode(), "csv")
        self.assertEqual(problems.errors[0]["location"], "row 2")
        self.assertEqual(problems.errors[0]["field"], "conditions")

    def test_duplicates_are_errors(self):
        document, problems = self.parse(
            {
                "format": CONFIG_FORMAT,
                "schemaVersion": 1,
                "dimensions": [{"key": "Region", "name": "Region"}, {"key": "REGION", "name": "Again"}],
                "rules": [
                    {"ruleId": "r-1", "name": "A", "tagKey": "Region", "tagValue": "EU", "conditions": {"regions": ["westeurope"]}},
                    {"ruleId": "r-1", "name": "B", "tagKey": "Region", "tagValue": "US", "conditions": {"regions": ["eastus"]}},
                ],
                "overrides": [
                    {"resourceId": "/subscriptions/s/r/vm-1", "tagKey": "Region", "tagValue": "EU", "source": "manual"},
                    {"resourceId": "/SUBSCRIPTIONS/S/R/VM-1", "tagKey": "Region", "tagValue": "US", "source": "manual"},
                ],
            }
        )
        self.assertEqual(problems.error_count, 0)
        plan_import({"dimensions": [], "rules": [], "overrides": []}, document, mode="merge", problems=problems)
        self.assertEqual({item["section"] for item in problems.errors}, {"dimensions", "rules", "overrides"})

    def test_reordered_priorities_are_strictly_increasing(self):
        self.assertEqual(reordered_priorities([{"priority": 50}, {"priority": 10}, {"priority": 90}]), [10, 50, 90])
        self.assertEqual(reordered_priorities([{"priority": 100}, {"priority": 100}, {"priority": 100}]), [100, 101, 102])
        self.assertEqual(reordered_priorities([{"priority": 1000}, {"priority": 1000}]), [10, 20])


class TransferPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.db = self.new_database("source")
        seed(self.db)

    def tearDown(self):
        self.temp.cleanup()

    def new_database(self, name: str) -> FluxDatabase:
        database = FluxDatabase(Path(self.temp.name) / f"{name}.duckdb")
        database.init()
        return database

    def test_json_export_import_round_trip_is_lossless(self):
        exported = self.db.virtual_tag_config_document(actor="exporter")
        self.assertEqual((exported["format"], exported["schemaVersion"]), (CONFIG_FORMAT, SCHEMA_VERSION))
        self.assertEqual([item["position"] for item in exported["dimensions"]], [1, 2])
        target = self.new_database("json-target")
        dry, result = import_file(target, json.dumps(exported).encode("utf-8"), "json")
        self.assertEqual(dry["summary"]["rules"]["added"], 4)
        self.assertEqual(dry["summary"]["overrides"]["added"], 2)
        self.assertTrue(result["applied"])
        self.assertEqual(canonical(target.virtual_tag_config_document()), canonical(exported))

    def test_xlsx_and_csv_round_trips_are_lossless(self):
        exported = self.db.virtual_tag_config_document()
        xlsx_target = self.new_database("xlsx-target")
        import_file(xlsx_target, to_xlsx(exported), "xlsx")
        self.assertEqual(canonical(xlsx_target.virtual_tag_config_document()), canonical(exported))

        overrides_csv = to_csv("overrides", exported["overrides"])
        self.assertIn(b"'=EU+Storage", overrides_csv)
        csv_target = self.new_database("csv-target")
        for section in ("dimensions", "rules"):
            import_file(csv_target, to_csv(section, exported[section]), "csv")
        import_file(csv_target, overrides_csv, "csv")
        self.assertEqual(canonical(csv_target.virtual_tag_config_document()), canonical(exported))

    def test_reimporting_an_export_changes_nothing(self):
        content = json.dumps(self.db.virtual_tag_config_document()).encode("utf-8")
        before = snapshot(self.db)
        dry, result = import_file(self.db, content, "json", mode="replace")
        self.assertFalse(dry["hasChanges"])
        self.assertFalse(result["applied"])
        self.assertIsNone(result["changeSetId"])
        self.assertEqual(snapshot(self.db), before)

    def test_dry_run_makes_no_changes(self):
        document = self.db.virtual_tag_config_document()
        next(rule for rule in document["rules"] if rule["name"] == "ERP servers")["tagValue"] = "Changed"
        document["overrides"] = document["overrides"][:1]
        document["dimensions"].append(
            {"key": "CostCenter", "name": "Cost center", "description": "", "status": "active", "position": 3}
        )
        before = snapshot(self.db)
        dry = self.db.virtual_tag_config_dry_run(
            json.dumps(document).encode("utf-8"), fmt="json", mode="replace", source_name="changes.json"
        )
        self.assertTrue(dry["valid"], dry["errors"])
        self.assertTrue(dry["hasChanges"])
        self.assertEqual(dry["summary"]["rules"]["changed"], 1)
        self.assertEqual(dry["summary"]["overrides"]["removed"], 1)
        self.assertEqual(dry["summary"]["dimensions"]["added"], 1)
        self.assertEqual(dry["diff"]["rules"]["changed"][0]["fields"], ["tagValue"])
        self.assertEqual(snapshot(self.db), before)

    def test_validation_errors_block_apply_and_change_nothing(self):
        bad = json.dumps(
            {
                "format": CONFIG_FORMAT,
                "schemaVersion": 1,
                "rules": [{"name": "No conditions", "tagKey": "Application", "tagValue": "X", "conditions": {}}],
            }
        ).encode("utf-8")
        before = snapshot(self.db)
        dry = self.db.virtual_tag_config_dry_run(bad, fmt="json", mode="merge")
        self.assertFalse(dry["valid"])
        self.assertEqual(dry["errors"][0]["location"], "rules[0]")
        self.assertIsNone(dry["planFingerprint"])
        with self.assertRaises(VirtualTagConfigError):
            self.db.apply_virtual_tag_config(
                bad, fmt="json", mode="merge", source_name="bad.json", actor="importer",
                base_fingerprint="stale", expected_plan_fingerprint="stale",
            )
        self.assertEqual(snapshot(self.db), before)

    def test_closed_vocabulary_parsing_and_membership(self):
        from api.virtual_tags_config import (
            allowed_set,
            parse_allowed_values,
            value_allowed,
        )

        self.assertIsNone(parse_allowed_values(None))
        self.assertIsNone(parse_allowed_values(""))
        self.assertIsNone(parse_allowed_values([]))
        self.assertEqual(
            parse_allowed_values('["EU", "US", "eu", "  "]'), ["EU", "US"]
        )
        self.assertEqual(
            parse_allowed_values("EU, US;APAC\nLATAM"), ["EU", "US", "APAC", "LATAM"]
        )
        with self.assertRaises(ValueError):
            parse_allowed_values('{"not": "a list"}')
        with self.assertRaises(ValueError):
            parse_allowed_values("[broken")
        with self.assertRaises(ValueError):
            parse_allowed_values('"just a string"')
        self.assertEqual(allowed_set('["EU", "us"]'), {"eu", "us"})
        self.assertIsNone(allowed_set(None))
        self.assertIsNone(allowed_set("[]"))
        # Open vocabulary allows everything; a blank value is never the gate's call.
        self.assertTrue(value_allowed({}, "Anything"))
        self.assertTrue(value_allowed({"allowedValues": None}, "Anything"))
        self.assertTrue(value_allowed({"allowedValues": ["EU"]}, ""))
        self.assertTrue(value_allowed({"allowedValues": ["EU", "US"]}, "eu"))
        self.assertFalse(value_allowed({"allowedValues": ["EU", "US"]}, "APAC"))

    def test_closed_vocabulary_dimension_round_trip(self):
        from api.virtual_tags_config import parse_allowed_values

        self.db.save_virtual_tag_dimension(
            {"key": "Region", "name": "Region", "allowedValues": ["EU", "US"]},
            actor="tester",
        )
        dimensions = {item["key"]: item for item in self.db.virtual_tag_dimensions()}
        self.assertEqual(dimensions["Region"]["allowedValues"], ["EU", "US"])
        document = self.db.virtual_tag_config_document()
        region = next(item for item in document["dimensions"] if item["key"] == "Region")
        self.assertEqual(region["allowedValues"], ["EU", "US"])
        self.assertEqual(parse_allowed_values(region["allowedValues"]), ["EU", "US"])
        # Clearing the list reopens the vocabulary.
        self.db.save_virtual_tag_dimension(
            {"key": "Region", "name": "Region", "allowedValues": []}, actor="tester"
        )
        dimensions = {item["key"]: item for item in self.db.virtual_tag_dimensions()}
        self.assertIsNone(dimensions["Region"]["allowedValues"])

    def test_rule_save_rejects_value_outside_allowed_list(self):
        self.db.save_virtual_tag_dimension(
            {"key": "Region", "name": "Region", "allowedValues": ["EU", "US"]},
            actor="tester",
        )
        with self.assertRaises(ValueError) as caught:
            self.db.save_virtual_tag_rule(
                {
                    "name": "APAC rule", "tagKey": "Region", "tagValue": "APAC",
                    "priority": 10, "conditions": {"regions": ["eastus"]},
                },
                actor="tester",
            )
        self.assertIn("APAC", str(caught.exception))
        # Case-insensitive match passes; blank exclusion targets always pass.
        self.db.save_virtual_tag_rule(
            {
                "name": "EU rule", "tagKey": "Region", "tagValue": "eu",
                "priority": 10, "conditions": {"regions": ["westeurope"]},
            },
            actor="tester",
        )
        self.db.save_virtual_tag_rule(
            {
                "name": "Exclude all", "tagKey": "Region", "tagValue": "",
                "effect": "exclude", "priority": 11,
                "conditions": {"regions": ["eastus"]},
            },
            actor="tester",
        )
        # Open vocabulary (no list) still accepts anything.
        self.db.save_virtual_tag_dimension(
            {"key": "App", "name": "App"}, actor="tester"
        )
        self.db.save_virtual_tag_rule(
            {
                "name": "Anything", "tagKey": "App", "tagValue": "Whatever",
                "priority": 10, "conditions": {"regions": ["eastus"]},
            },
            actor="tester",
        )

    def test_override_save_and_import_reject_value_outside_allowed_list(self):
        self.db.save_virtual_tag_dimension(
            {"key": "Region", "name": "Region", "allowedValues": ["EU", "US"]},
            actor="tester",
        )
        with self.assertRaises(VirtualTagConfigError):
            self.db.save_virtual_tag_override(
                {
                    "resourceId": RESOURCES[0]["resourceId"], "tagKey": "Region",
                    "tagValue": "APAC", "source": "manual", "note": "",
                },
                actor="tester",
            )
        bad = json.dumps(
            {
                "format": CONFIG_FORMAT,
                "schemaVersion": 1,
                "rules": [],
                "overrides": [
                    {
                        "resourceId": RESOURCES[0]["resourceId"], "tagKey": "Region",
                        "tagValue": "APAC", "source": "manual", "note": "",
                    }
                ],
            }
        ).encode("utf-8")
        dry = self.db.virtual_tag_config_dry_run(bad, fmt="json", mode="merge")
        self.assertFalse(dry["valid"])
        self.assertTrue(any("APAC" in error["message"] for error in dry["errors"]))

    def test_apply_is_atomic_when_a_write_fails(self):
        document = self.db.virtual_tag_config_document()
        next(rule for rule in document["rules"] if rule["name"] == "ERP servers")["tagValue"] = "ERP-EU"
        document["dimensions"][0]["name"] = "Renamed"
        document["overrides"].append(
            {"resourceId": RESOURCES[0]["resourceId"], "tagKey": "BusinessRegion", "tagValue": "EMEA", "source": "manual", "note": ""}
        )
        content = json.dumps(document).encode("utf-8")
        dry = self.db.virtual_tag_config_dry_run(content, fmt="json", mode="merge")
        before = snapshot(self.db)
        with patch.object(FluxDatabase, "_record_virtual_tag_change_set", side_effect=RuntimeError("disk full")):
            with self.assertRaises(RuntimeError):
                self.db.apply_virtual_tag_config(
                    content, fmt="json", mode="merge", source_name="c.json", actor="importer",
                    base_fingerprint=dry["baseFingerprint"], expected_plan_fingerprint=dry["planFingerprint"],
                )
        self.assertEqual(snapshot(self.db), before)

    def test_apply_records_audit_and_rollback_restores_previous_state(self):
        original = snapshot(self.db)
        document = self.db.virtual_tag_config_document()
        next(rule for rule in document["rules"] if rule["name"] == "ERP servers")["tagValue"] = "ERP-EU"
        document["rules"].append(
            {
                "ruleId": "", "name": "Default application", "tagKey": "Application",
                "tagValue": "Unassigned", "priority": 1000,
                "conditions": {
                    "combinator": "and",
                    "conditions": [{"field": "nativeTag", "key": "Application", "operator": "not_exists"}],
                    "groups": [],
                },
            }
        )
        document["dimensions"][0]["name"] = "Renamed"
        document["overrides"].pop()
        document["overrides"].append(
            {"resourceId": RESOURCES[0]["resourceId"], "tagKey": "BusinessRegion", "tagValue": "EMEA", "source": "manual", "note": "added"}
        )
        _, result = import_file(self.db, json.dumps(document).encode("utf-8"), "json", mode="replace", actor="Ada Admin")
        self.assertTrue(result["applied"])

        latest = self.db.virtual_tag_change_sets()[0]
        self.assertEqual(latest["changeSetId"], result["changeSetId"])
        self.assertEqual((latest["kind"], latest["actor"], latest["mode"]), ("import", "Ada Admin", "replace"))
        self.assertIsNotNone(latest["createdAt"])
        self.assertEqual(latest["summary"]["rules"], {"added": 1, "changed": 1, "removed": 0, "unchanged": 3})
        with self.db.operational_connect(read_only=True) as db:
            audited = db.execute(
                "SELECT action, actor FROM virtual_tag_rule_audit WHERE strpos(snapshot_json, ?) > 0 ORDER BY action",
                [result["changeSetId"]],
            ).fetchall()
        self.assertEqual(audited, [("created", "Ada Admin"), ("updated", "Ada Admin")])
        changed = canonical(self.db.virtual_tag_config_document())
        self.assertNotEqual(changed, original["config"])

        check = self.db.rollback_virtual_tag_change_set(result["changeSetId"], "Ada Admin", dry_run=True)
        self.assertEqual(check["conflictCount"], 0)
        self.assertEqual(canonical(self.db.virtual_tag_config_document()), changed)
        rolled = self.db.rollback_virtual_tag_change_set(result["changeSetId"], "Ada Admin")
        self.assertEqual(rolled["restored"], check["restorable"])
        self.assertEqual(canonical(self.db.virtual_tag_config_document()), original["config"])

        history = {item["changeSetId"]: item for item in self.db.virtual_tag_change_sets()}
        self.assertEqual(history[result["changeSetId"]]["status"], "rolled_back")
        self.assertEqual(history[result["changeSetId"]]["rolledBackBy"], "Ada Admin")
        self.assertEqual(history[rolled["rollbackChangeSetId"]]["rollbackOf"], result["changeSetId"])
        with self.assertRaises(VirtualTagConfigConflict):
            self.db.rollback_virtual_tag_change_set(result["changeSetId"], "Ada Admin")

    def test_stale_dry_run_or_different_mode_is_rejected(self):
        document = self.db.virtual_tag_config_document()
        next(rule for rule in document["rules"] if rule["name"] == "ERP servers")["tagValue"] = "ERP-EU"
        content = json.dumps(document).encode("utf-8")
        dry = self.db.virtual_tag_config_dry_run(content, fmt="json", mode="merge")
        with self.assertRaises(VirtualTagConfigConflict):
            self.db.apply_virtual_tag_config(
                content, fmt="json", mode="replace", source_name="c.json", actor="importer",
                base_fingerprint=dry["baseFingerprint"], expected_plan_fingerprint=dry["planFingerprint"],
            )
        self.db.save_virtual_tag_rule(
            {"name": "Meanwhile", "tagKey": "Application", "tagValue": "CRM", "conditions": {"nameContains": ["crm"]}},
            actor="someone else",
        )
        before = snapshot(self.db)
        with self.assertRaises(VirtualTagConfigConflict):
            self.db.apply_virtual_tag_config(
                content, fmt="json", mode="merge", source_name="c.json", actor="importer",
                base_fingerprint=dry["baseFingerprint"], expected_plan_fingerprint=dry["planFingerprint"],
            )
        self.assertEqual(snapshot(self.db), before)

    def test_rollback_never_overwrites_later_edits(self):
        resource_id = RESOURCES[0]["resourceId"]
        document = {
            "format": CONFIG_FORMAT,
            "schemaVersion": 1,
            "overrides": [
                {"resourceId": resource_id, "tagKey": "Application", "tagValue": "ERP", "source": "imported", "note": ""},
                {"resourceId": resource_id, "tagKey": "BusinessRegion", "tagValue": "EMEA", "source": "imported", "note": ""},
            ],
        }
        _, result = import_file(self.db, json.dumps(document).encode("utf-8"), "json")
        self.db.save_virtual_tag_override(
            {"resourceId": resource_id, "tagKey": "Application", "tagValue": "ERP (edited later)", "source": "manual"},
            "later editor",
        )
        check = self.db.rollback_virtual_tag_change_set(result["changeSetId"], "Ada Admin", dry_run=True)
        self.assertEqual((check["restorable"], check["conflictCount"]), (1, 1))
        with self.assertRaises(VirtualTagConfigConflict):
            self.db.rollback_virtual_tag_change_set(result["changeSetId"], "Ada Admin")

        def values():
            items = self.db.virtual_tag_overrides_for([resource_id]).get(resource_id.lower(), [])
            return {item["tagKey"]: item["tagValue"] for item in items}

        self.assertEqual(values(), {"Application": "ERP (edited later)", "BusinessRegion": "EMEA"})
        partial = self.db.rollback_virtual_tag_change_set(result["changeSetId"], "Ada Admin", allow_partial=True)
        self.assertEqual((partial["restored"], partial["conflictCount"]), (1, 1))
        self.assertEqual(values(), {"Application": "ERP (edited later)"})

    def test_dry_run_reports_matched_resource_impact(self):
        document = {
            "format": CONFIG_FORMAT,
            "schemaVersion": 1,
            "rules": [
                {
                    "name": "US by region", "tagKey": "BusinessRegion", "tagValue": "US", "priority": 40,
                    "conditions": {"combinator": "and", "conditions": [{"field": "region", "operator": "equals", "value": "eastus"}], "groups": []},
                }
            ],
            "overrides": [
                {
                    "resourceId": "/subscriptions/sub-9/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/retired",
                    "tagKey": "BusinessRegion", "tagValue": "EU", "source": "manual", "note": "",
                }
            ],
        }
        dry = self.db.virtual_tag_config_dry_run(json.dumps(document).encode("utf-8"), fmt="json", mode="merge")
        self.assertTrue(dry["valid"], dry["errors"])
        impact = dry["impact"]
        self.assertTrue(impact["inventoryAvailable"])
        self.assertEqual(impact["inventoryResources"], 3)
        # vm-web01 gains US. HCEAOS004 keeps its EU rule value and the storage
        # account keeps its imported override: precedence is respected.
        self.assertEqual(impact["resourcesChanged"], 1)
        self.assertEqual(impact["overridesOutsideInventory"], 1)
        # No cost rows are seeded: the changed resource's cost is unknown,
        # so it is counted as missing, not added as $0.
        self.assertEqual(impact["changedWithoutCost"], 1)
        self.assertEqual(impact["changedMonthlyCost"], 0.0)
        self.assertEqual(impact["byDimension"], [{"tagKey": "BusinessRegion", "resources": 1, "gained": 1, "lost": 0, "valueChanged": 0}])
        self.assertEqual(impact["sample"][0]["name"], "vm-web01")
        self.assertEqual(impact["sample"][0]["after"], {"value": "US", "source": "rule"})
        self.assertEqual(dry["diff"]["rules"]["added"][0]["matchedAfter"], 1)

    def test_override_editor_and_ordering(self):
        resource_id = RESOURCES[0]["resourceId"]
        saved = self.db.save_virtual_tag_override(
            {"resourceId": resource_id.upper(), "tagKey": "Application", "tagValue": "Finance", "source": "manual", "note": "confirmed"},
            "Ada Admin",
        )
        self.assertTrue(saved["applied"])
        page = self.db.virtual_tag_overrides_page(search="hceaos004")
        self.assertEqual(page["total"], 1)
        self.assertEqual((page["items"][0]["resourceName"], page["items"][0]["inInventory"]), ("HCEAOS004", True))
        self.assertEqual(self.db.effective_virtual_tags(resource_id)["Application"], {"value": "Finance", "source": "manual"})

        deleted = self.db.delete_virtual_tag_override(resource_id, "Application", "Ada Admin")
        self.assertEqual(self.db.effective_virtual_tags(resource_id)["Application"]["source"], "rule")
        with self.assertRaises(LookupError):
            self.db.delete_virtual_tag_override(resource_id, "Application", "Ada Admin")
        self.db.rollback_virtual_tag_change_set(deleted["changeSetId"], "Ada Admin")
        self.assertEqual(self.db.effective_virtual_tags(resource_id)["Application"]["value"], "Finance")

        region_rules = sorted(
            (rule for rule in self.db.virtual_tag_rules() if rule["tagKey"] == "BusinessRegion"),
            key=lambda rule: rule["priority"],
        )
        new_order = [region_rules[2]["ruleId"], region_rules[0]["ruleId"], region_rules[1]["ruleId"]]
        self.db.reorder_virtual_tag_rules("BusinessRegion", new_order, "Ada Admin")
        priorities = {rule["ruleId"]: rule["priority"] for rule in self.db.virtual_tag_rules()}
        self.assertEqual([priorities[rule_id] for rule_id in new_order], [5, 50, 60])
        with self.assertRaises(VirtualTagConfigError):
            self.db.reorder_virtual_tag_rules("BusinessRegion", new_order[:2], "Ada Admin")

        self.db.reorder_virtual_tag_dimensions(["BusinessRegion", "Application"], "Ada Admin")
        self.assertEqual(
            [item["key"] for item in self.db.virtual_tag_dimensions()], ["BusinessRegion", "Application"]
        )


class OverrideResourceIdCaseTests(unittest.TestCase):
    """Azure resource IDs are case-insensitive; rows written outside the API
    (the DC2A direct import) can be stored mixed-case."""

    MIXED = "/subscriptions/SUB-1/resourceGroups/Prod-ERP-RG/providers/Microsoft.Compute/virtualMachines/HCEAOS004"

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.db = FluxDatabase(Path(self.temp.name) / "case.duckdb")
        self.db.init()

    def tearDown(self):
        self.temp.cleanup()

    def insert_raw(self, resource_id, tag_key, value, source, day):
        from datetime import datetime, timezone

        with self.db.operational_connect() as db:
            db.execute(
                "INSERT INTO virtual_tag_overrides (resource_id, tag_key, tag_value, source, note, "
                "updated_by, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [resource_id, tag_key, value, source, "", "direct import", datetime(2026, 8, day, tzinfo=timezone.utc)],
            )

    def stored(self):
        with self.db.operational_connect(read_only=True) as db:
            return sorted(
                db.execute("SELECT resource_id, tag_key, tag_value, source FROM virtual_tag_overrides").fetchall()
            )

    def test_mixed_case_rows_match_case_insensitively(self):
        self.insert_raw(self.MIXED, "Application", "ERP", "imported", 4)
        lowered = self.MIXED.lower()
        self.assertEqual(
            [item["tagValue"] for item in self.db.virtual_tag_overrides_for([lowered])[lowered]], ["ERP"]
        )
        self.assertEqual(
            self.db.effective_virtual_tags(self.MIXED.upper())["Application"], {"value": "ERP", "source": "imported"}
        )
        self.assertEqual(self.db.effective_virtual_tags_for([self.MIXED])[lowered]["Application"]["value"], "ERP")

    def test_case_copies_resolve_by_precedence_then_recency(self):
        lowered = self.MIXED.lower()
        self.insert_raw(self.MIXED, "Application", "Imported copy", "imported", 9)
        self.insert_raw(lowered, "Application", "Manual copy", "manual", 1)
        self.insert_raw(self.MIXED, "BusinessRegion", "EU", "imported", 2)
        self.insert_raw(lowered, "BusinessRegion", "EMEA", "imported", 8)
        tags = self.db.effective_virtual_tags(self.MIXED)
        self.assertEqual(tags["Application"]["value"], "Manual copy")
        self.assertEqual(tags["BusinessRegion"]["value"], "EMEA")
        exported = self.db.virtual_tag_config_document(["overrides"])["overrides"]
        self.assertEqual(
            [(item["resourceId"], item["tagKey"], item["tagValue"]) for item in exported],
            [(lowered, "Application", "Manual copy"), (lowered, "BusinessRegion", "EMEA")],
        )

    def test_api_import_writes_lower_case_and_replaces_the_case_copy(self):
        lowered = self.MIXED.lower()
        self.insert_raw(self.MIXED, "Application", "ERP", "imported", 4)
        result = self.db.import_virtual_tag_overrides(
            [{"resourceId": self.MIXED, "tagKey": "Application", "tagValue": "Finance", "source": "manual"}],
            actor="tester",
        )
        self.assertEqual(result["previous"][0]["previousValue"], "ERP")
        self.assertEqual(self.stored(), [(lowered, "Application", "Finance", "manual")])
        restored = self.db.rollback_virtual_tag_overrides(
            [{**result["previous"][0], "expectedValue": "Finance"}], actor="tester"
        )
        self.assertEqual(restored, {"restored": 1, "skipped": 0, "conflicts": 0})
        self.assertEqual(self.stored(), [(lowered, "Application", "ERP", "imported")])

    def test_config_import_diff_and_writes_treat_ids_case_insensitively(self):
        lowered = self.MIXED.lower()
        self.insert_raw(self.MIXED, "Application", "ERP", "imported", 4)
        self.insert_raw(self.MIXED, "BusinessRegion", "EU", "imported", 4)

        def document(value):
            return json.dumps(
                {
                    "format": CONFIG_FORMAT,
                    "schemaVersion": 1,
                    "overrides": [
                        {"resourceId": self.MIXED.upper(), "tagKey": "Application", "tagValue": value, "source": "imported", "note": ""}
                    ],
                }
            ).encode("utf-8")

        same = self.db.virtual_tag_config_dry_run(document("ERP"), fmt="json", mode="merge")
        self.assertTrue(same["valid"], same["errors"])
        self.assertFalse(same["hasChanges"])
        self.assertEqual(same["summary"]["overrides"], {"added": 0, "changed": 0, "removed": 0, "unchanged": 1})

        changed = self.db.virtual_tag_config_dry_run(document("Finance"), fmt="json", mode="merge")
        self.assertEqual(changed["summary"]["overrides"], {"added": 0, "changed": 1, "removed": 0, "unchanged": 0})
        self.assertEqual(changed["diff"]["overrides"]["changed"][0]["fields"], ["tagValue"])
        _, applied = import_file(self.db, document("Finance"), "json")
        self.assertEqual(
            self.stored(),
            [(self.MIXED, "BusinessRegion", "EU", "imported"), (lowered, "Application", "Finance", "imported")],
        )

        _, replaced = import_file(self.db, document("Finance"), "json", mode="replace")
        self.assertEqual(replaced["summary"]["overrides"]["removed"], 1)
        self.assertEqual(self.stored(), [(lowered, "Application", "Finance", "imported")])
        self.db.rollback_virtual_tag_change_set(replaced["changeSetId"], "tester")
        self.db.rollback_virtual_tag_change_set(applied["changeSetId"], "tester")
        self.assertEqual(
            self.stored(),
            [(lowered, "Application", "ERP", "imported"), (lowered, "BusinessRegion", "EU", "imported")],
        )


class TransferRouteTests(unittest.TestCase):
    def setUp(self):
        from api.main import app, limiter

        self.app = app
        try:
            limiter.reset()
        except Exception:  # noqa: BLE001 - storage backends differ in reset support
            pass
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "routes.duckdb")
        self.database.init()
        seed(self.database)
        self.original_auth = app.state.auth
        self.client = TestClient(app, raise_server_exceptions=False)

    def tearDown(self):
        self.app.state.auth = self.original_auth
        self.temp.cleanup()

    def entra_headers(self, role: str) -> dict:
        self.app.state.auth = AuthService(
            Settings(
                auth_mode="entra", trust_easyauth_headers=True, entra_tenant_id="tenant-1",
                entra_admin_assignments=("flux.admin",), entra_reader_assignments=("flux.reader",),
            )
        )
        claims = {"claims": [{"typ": "roles", "val": role}, {"typ": "tid", "val": "tenant-1"}]}
        return {"x-ms-client-principal": base64.b64encode(json.dumps(claims).encode()).decode()}

    def test_every_route_requires_the_admin_role(self):
        headers = self.entra_headers("flux.reader")
        calls = [
            ("get", "/api/virtual-tags/config/export"),
            ("post", "/api/virtual-tags/config/import/dry-run?format=json"),
            ("post", "/api/virtual-tags/config/import/apply?format=json"),
            ("get", "/api/virtual-tags/config/change-sets"),
            ("post", "/api/virtual-tags/config/change-sets/any/rollback"),
            ("get", "/api/virtual-tags/overrides"),
            ("post", "/api/virtual-tags/overrides"),
            ("delete", "/api/virtual-tags/overrides?resourceId=a&tagKey=b"),
            ("post", "/api/virtual-tags/rules/reorder"),
            ("post", "/api/virtual-tags/dimensions/reorder"),
        ]
        with patch("api.main.database", self.database):
            before = snapshot(self.database)
            for method, url in calls:
                kwargs = {"headers": headers}
                if method == "post":
                    kwargs["content"] = b"{}"
                response = getattr(self.client, method)(url, **kwargs)
                self.assertEqual(response.status_code, 403, (method, url, response.text[:200]))
                self.assertIn("Flux.Admin", response.json()["detail"])
            self.assertEqual(snapshot(self.database), before)

    def test_admin_exports_dry_runs_applies_and_rolls_back_over_http(self):
        self.app.state.auth = AuthService(Settings(auth_mode="mock", allow_mock_auth=True))
        with patch("api.main.database", self.database):
            exported = self.client.get("/api/virtual-tags/config/export")
            self.assertEqual(exported.status_code, 200, exported.text[:300])
            self.assertIn("attachment", exported.headers["content-disposition"])
            workbook = self.client.get("/api/virtual-tags/config/export?format=xlsx")
            self.assertEqual(workbook.status_code, 200)
            self.assertIn("spreadsheetml", workbook.headers["content-type"])
            self.assertEqual(self.client.get("/api/virtual-tags/config/export?format=csv").status_code, 422)
            rules_csv = self.client.get("/api/virtual-tags/config/export?format=csv&section=rules")
            self.assertEqual(rules_csv.status_code, 200)
            self.assertTrue(rules_csv.content.startswith("﻿ruleId".encode("utf-8")))

            document = exported.json()
            next(rule for rule in document["rules"] if rule["name"] == "ERP servers")["tagValue"] = "ERP-HTTP"
            body = json.dumps(document).encode("utf-8")
            query = "mode=merge&fileName=virtual-tags.json"
            dry = self.client.post(f"/api/virtual-tags/config/import/dry-run?{query}", content=body)
            self.assertEqual(dry.status_code, 200, dry.text[:300])
            plan = dry.json()
            self.assertTrue(plan["valid"], plan["errors"])
            self.assertEqual(plan["summary"]["rules"]["changed"], 1)

            stale = self.client.post(
                f"/api/virtual-tags/config/import/apply?{query}&baseFingerprint=stale&planFingerprint={plan['planFingerprint']}",
                content=body,
            )
            self.assertEqual(stale.status_code, 409)
            applied = self.client.post(
                f"/api/virtual-tags/config/import/apply?{query}&baseFingerprint={plan['baseFingerprint']}&planFingerprint={plan['planFingerprint']}",
                content=body,
            )
            self.assertEqual(applied.status_code, 200, applied.text[:300])
            change_set_id = applied.json()["changeSetId"]
            history = self.client.get("/api/virtual-tags/config/change-sets").json()["changeSets"]
            self.assertEqual(history[0]["changeSetId"], change_set_id)
            self.assertTrue(history[0]["actor"])

            rolled = self.client.post(f"/api/virtual-tags/config/change-sets/{change_set_id}/rollback")
            self.assertEqual(rolled.status_code, 200, rolled.text[:300])
            self.assertEqual(rolled.json()["restored"], 1)
            self.assertEqual(self.client.post("/api/virtual-tags/config/change-sets/missing/rollback").status_code, 404)

            invalid = self.client.post(
                "/api/virtual-tags/config/import/apply?format=json&mode=merge&baseFingerprint=a&planFingerprint=b",
                content=b'{"schemaVersion": 9, "rules": []}',
            )
            self.assertEqual(invalid.status_code, 422)
            self.assertTrue(invalid.json()["detail"]["errors"])
            unsupported = self.client.post(
                "/api/virtual-tags/config/import/dry-run?fileName=notes.txt", content=b"hello"
            )
            self.assertEqual(unsupported.status_code, 415)


if __name__ == "__main__":
    unittest.main()

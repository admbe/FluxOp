"""SQL workloads: classifier, virtual-tag seed, report, export, catalog, routes.

Synthetic estate only: fictitious subscriptions, names and ids.
"""

import base64
from datetime import date, timedelta
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from api import sql_workloads as sqlw
from api.auth import AuthService
from api.azure import ARG_QUERY
from api.config import Settings
from api.database import FluxDatabase
from api.report_catalog import REPORT_CATALOG, validate_report_request
from api.sql_workload_export import SHEETS, build_sql_workload_workbook
from api.sql_workload_report import build_report
from api.sql_workload_seed import (
    EDITION_KEY,
    LICENCE_KEY,
    WORKLOAD_KEY,
    WORKLOAD_VALUE,
    build_seed_document,
    load_shipped_config,
    seed_sql_workload_tag,
)

SUB = "sub-1"
RG = "/subscriptions/sub-1/resourceGroups/data-rg/providers"
VM_SQL01 = f"{RG}/Microsoft.Compute/virtualMachines/vm-sql-01"
VM_HCEDB = f"{RG}/Microsoft.Compute/virtualMachines/HCEDB004"
VM_ERPDB = f"{RG}/Microsoft.Compute/virtualMachines/vm-erp-db"
VM_WEB = f"{RG}/Microsoft.Compute/virtualMachines/vm-web01"
REG_SQL01 = f"{RG}/Microsoft.SqlVirtualMachine/SqlVirtualMachines/vm-sql-01"
REG_HCEDB = f"{RG}/Microsoft.SqlVirtualMachine/SqlVirtualMachines/HCEDB004"
DISK_HCEDB = f"{RG}/Microsoft.Compute/disks/HCEDB004_OsDisk"
NIC_HCEDB = f"{RG}/Microsoft.Network/networkInterfaces/hcedb004-nic"
DISK_WEB = f"{RG}/Microsoft.Compute/disks/vm-web01_OsDisk"
SQL_SERVER = f"{RG}/Microsoft.Sql/servers/sqlsrv-prod"
SQL_DB = f"{SQL_SERVER}/databases/orders-db"
SQL_MI = f"{RG}/Microsoft.Sql/managedInstances/mi-prod"
ARC_HOST = f"{RG}/Microsoft.HybridCompute/machines/arc-host-01"
ARC_SQL = f"{RG}/Microsoft.AzureArcData/SqlServerInstances/arc-host-01_MSSQLSERVER"
ARC_DB_1 = f"{ARC_SQL}/databases/master"
ARC_DB_2 = f"{ARC_SQL}/databases/finance"
STORAGE = f"{RG}/Microsoft.Storage/storageAccounts/stgdata01"


def resource(resource_id: str, resource_type: str, *, raw: dict | None = None, tags: dict | None = None,
             managed_by: str = "", sku: str = "") -> dict:
    name = resource_id.rsplit("/", 1)[-1]
    raw_row = {"id": resource_id, "name": name, "resourceType": resource_type, "subscriptionId": SUB,
               "location": "westeurope", "managedBy": managed_by, "skuName": sku, "tags": tags or {}}
    raw_row.update(raw or {})
    return {
        "resourceId": resource_id,
        "name": name,
        "resourceType": resource_type,
        "subscriptionId": SUB,
        "subscriptionName": "Production",
        "resourceGroup": "data-rg",
        "region": "westeurope",
        "kind": "",
        "sku": sku,
        "provisioningState": "Succeeded",
        "managedBy": managed_by,
        "tags": tags or {},
        "raw": raw_row,
    }


def estate() -> list[dict]:
    vm = sqlw.VIRTUAL_MACHINE_TYPE
    return [
        # Name, registration (AHUB, Enterprise) and image all say SQL.
        resource(VM_SQL01, vm, sku="Standard_E8s_v5", tags={"AutoSchedule": "Weekdays-0700-1900"}, raw={
            "vmSize": "Standard_E8s_v5", "osType": "Windows", "licenseType": "Windows_Server",
            "powerState": "PowerState/running", "imagePublisher": "MicrosoftSQLServer",
            "imageOffer": "sql2022-ws2022", "imageSku": "enterprise-gen2"}),
        # No "sql" in the name, custom image: SQL only through the registration (PAYG, Standard).
        resource(VM_HCEDB, vm, sku="Standard_D4s_v5", raw={
            "vmSize": "Standard_D4s_v5", "osType": "Windows", "licenseType": "",
            "powerState": "PowerState/deallocated", "imagePublisher": "", "imageOffer": "", "imageSku": ""}),
        # No name, no registration: SQL through the marketplace image (Developer).
        resource(VM_ERPDB, vm, sku="Standard_B4ms", raw={
            "vmSize": "Standard_B4ms", "osType": "Windows", "licenseType": "Windows_Server",
            "powerState": "PowerState/running", "imagePublisher": "MicrosoftSQLServer",
            "imageOffer": "sql2019-ws2019", "imageSku": "sqldev-gen2"}),
        resource(VM_WEB, vm, sku="Standard_B2s", raw={
            "vmSize": "Standard_B2s", "osType": "Linux", "imagePublisher": "Canonical",
            "imageOffer": "ubuntu", "imageSku": "22_04-lts"}),
        resource(REG_SQL01, sqlw.SQL_VM_REGISTRATION_TYPE, raw={
            "sqlVmResourceId": VM_SQL01, "sqlLicenseType": "AHUB", "sqlImageSku": "Enterprise",
            "sqlImageOffer": "SQL2022-WS2022", "sqlManagementMode": "Full"}),
        # Registration link is case-insensitive: the VM id is stored differently cased.
        resource(REG_HCEDB, sqlw.SQL_VM_REGISTRATION_TYPE, raw={
            "sqlVmResourceId": VM_HCEDB.upper(), "sqlLicenseType": "PAYG", "sqlImageSku": "Standard",
            "sqlImageOffer": "SQL2019-WS2019"}),
        resource(DISK_HCEDB, sqlw.DISK_TYPE, managed_by=VM_HCEDB.lower(), sku="Premium_LRS"),
        resource(NIC_HCEDB, sqlw.NIC_TYPE, raw={"attachedVmId": VM_HCEDB}),
        resource(DISK_WEB, sqlw.DISK_TYPE, managed_by=VM_WEB, sku="Standard_LRS"),
        resource(SQL_SERVER, sqlw.AZURE_SQL_SERVER_TYPE),
        resource(SQL_DB, sqlw.AZURE_SQL_DATABASE_TYPE, sku="GP_Gen5_2", raw={
            "skuName": "GP_Gen5_2", "skuTier": "GeneralPurpose", "serviceObjective": "GP_Gen5_2", "sqlStatus": "Online"}),
        resource(SQL_MI, sqlw.AZURE_SQL_MANAGED_INSTANCE_TYPE, sku="GP_Gen5", raw={"skuName": "GP_Gen5", "skuTier": "GeneralPurpose"}),
        resource(ARC_HOST, "microsoft.hybridcompute/machines", raw={"arcStatus": "Connected"}),
        resource(ARC_SQL, sqlw.ARC_SQL_INSTANCE_TYPE, raw={
            "sqlEdition": "Standard", "sqlVersion": "SQL Server 2019", "licenseType": "Paid",
            "hostResourceId": ARC_HOST, "sqlInstanceName": "MSSQLSERVER", "sqlStatus": "Connected"}),
        resource(ARC_DB_1, sqlw.ARC_SQL_DATABASE_TYPE),
        resource(ARC_DB_2, sqlw.ARC_SQL_DATABASE_TYPE),
        resource(STORAGE, "microsoft.storage/storageaccounts"),
    ]


M2D = {VM_SQL01: 900.0, VM_HCEDB: 300.0, VM_ERPDB: 120.0, VM_WEB: 50.0, DISK_HCEDB: 40.0,
       SQL_DB: 250.0, SQL_MI: 1500.0, ARC_SQL: 0.0, STORAGE: 10.0}


def seed_database(database: FluxDatabase, *, today: date, with_last_month: bool = True) -> None:
    month_start = today.replace(day=1)
    database.store_snapshot(
        "sync-1",
        estate(),
        costs=[
            {"resourceId": rid, "subscriptionId": SUB, "amount": amount, "costType": "ActualCost",
             "currency": "USD", "periodStart": month_start.isoformat(), "periodEnd": today.isoformat()}
            for rid, amount in M2D.items()
        ],
        cost_scopes=[(SUB, "ActualCost")],
        intelligence=[
            {
                "findingId": f"sql_vm_ahb_eligibility_review:{REG_HCEDB.lower()}",
                "ruleId": "sql_vm_ahb_eligibility_review", "source": "flux_intelligence",
                "resourceId": REG_HCEDB, "relatedResourceId": VM_HCEDB, "subscriptionId": SUB,
                "subscriptionName": "Production", "resourceType": sqlw.SQL_VM_REGISTRATION_TYPE,
                "resourceGroup": "data-rg", "region": "westeurope", "category": "Rate optimization",
                "impact": "High", "confidence": "Review", "title": "SQL VM Azure Hybrid Benefit eligibility review",
                "reason": "Not AHUB.", "evidence": {}, "estimatedMonthlySavings": 210.0,
                "savingsCurrency": "USD", "ruleVersion": "v14",
            },
            {
                "findingId": f"unattached_disk:{DISK_WEB.lower()}", "ruleId": "unattached_disk",
                "source": "flux_intelligence", "resourceId": DISK_WEB, "relatedResourceId": "",
                "subscriptionId": SUB, "subscriptionName": "Production", "resourceType": sqlw.DISK_TYPE,
                "resourceGroup": "data-rg", "region": "westeurope", "category": "Cost", "impact": "Low",
                "confidence": "High", "title": "Unattached disk", "reason": "Unattached.", "evidence": {},
                "estimatedMonthlySavings": 5.0, "savingsCurrency": "USD", "ruleVersion": "v14",
            },
        ],
        intelligence_collected=True,
    )
    if with_last_month:
        last_end = month_start - timedelta(days=1)
        last_start = last_end.replace(day=1)
        records = []
        day = last_start
        while day <= last_end:
            records.append({"usageDate": day.isoformat(), "resourceId": VM_SQL01, "serviceName": "Virtual Machines",
                            "amount": 30.0, "currency": "USD"})
            records.append({"usageDate": day.isoformat(), "resourceId": SQL_DB, "serviceName": "SQL Database",
                            "amount": 8.0, "currency": "USD"})
            day += timedelta(days=1)
        database.store_daily_cost_scope("history-1", SUB, "ActualCost", records, start_date=last_start, end_date=last_end)


class ClassifierTests(unittest.TestCase):
    def setUp(self):
        self.rows = estate()
        self.classified = sqlw.classify_estate(self.rows)

    def kind(self, resource_id: str) -> str | None:
        item = self.classified.get(resource_id.lower())
        return item["kind"] if item else None

    def test_each_kind_is_recognised(self):
        self.assertEqual(self.kind(VM_SQL01), "sql_vm")
        self.assertEqual(self.kind(VM_HCEDB), "sql_vm")
        self.assertEqual(self.kind(VM_ERPDB), "sql_vm")
        self.assertIsNone(self.kind(VM_WEB))
        self.assertEqual(self.kind(REG_SQL01), "sql_vm_registration")
        self.assertEqual(self.kind(SQL_SERVER), "azure_sql_server")
        self.assertEqual(self.kind(SQL_DB), "azure_sql_database")
        self.assertEqual(self.kind(SQL_MI), "azure_sql_managed_instance")
        self.assertEqual(self.kind(ARC_SQL), "arc_sql_instance")
        self.assertEqual(self.kind(ARC_DB_1), "arc_sql_database")
        self.assertEqual(self.kind(DISK_HCEDB), "sql_vm_dependency")
        self.assertEqual(self.kind(NIC_HCEDB), "sql_vm_dependency")
        self.assertIsNone(self.kind(DISK_WEB))
        self.assertIsNone(self.kind(STORAGE))
        self.assertIsNone(self.kind(ARC_HOST))
        self.assertEqual(len(self.classified), 13)

    def test_vm_signals_edition_licence_version_and_image(self):
        sql01 = self.classified[VM_SQL01.lower()]
        self.assertEqual(sql01["signals"], ["registration", "image", "name"])
        self.assertEqual((sql01["edition"], sql01["licence"], sql01["version"]), ("Enterprise", "AHUB", "SQL 2022"))
        self.assertEqual(sql01["image"], "MicrosoftSQLServer/sql2022-ws2022/enterprise-gen2")
        self.assertEqual(sql01["osLicence"], "Windows_Server")
        self.assertTrue(sql01["ruleReachable"])
        hcedb = self.classified[VM_HCEDB.lower()]
        self.assertEqual(hcedb["signals"], ["registration"])
        self.assertEqual((hcedb["edition"], hcedb["licence"], hcedb["version"]), ("Standard", "PAYG", "SQL 2019"))
        self.assertFalse(hcedb["ruleReachable"])
        self.assertEqual(hcedb["registrationId"], REG_HCEDB)
        erp = self.classified[VM_ERPDB.lower()]
        self.assertEqual(erp["signals"], ["image"])
        self.assertEqual((erp["edition"], erp["licence"], erp["version"]), ("Developer", "NotSet", "SQL 2019"))

    def test_registration_link_is_case_insensitive_and_dependencies_follow_it(self):
        self.assertEqual(self.classified[REG_HCEDB.lower()]["sqlVmId"], VM_HCEDB.lower())
        self.assertEqual(self.classified[DISK_HCEDB.lower()]["sqlVmId"], VM_HCEDB.lower())
        self.assertEqual(self.classified[NIC_HCEDB.lower()]["sqlVmId"], VM_HCEDB.lower())

    def test_full_property_paths_and_raw_json_text_are_read_too(self):
        vm = {
            "resourceId": VM_ERPDB, "name": "vm-erp-db", "resourceType": sqlw.VIRTUAL_MACHINE_TYPE,
            "raw_json": json.dumps({"properties": {"storageProfile": {"imageReference": {
                "publisher": "microsoftsqlserver", "offer": "sql2017-ws2016", "sku": "standard"}}}}),
        }
        nic = {"resourceId": NIC_HCEDB, "name": "n", "resourceType": sqlw.NIC_TYPE,
               "raw": {"properties": {"virtualMachine": {"id": VM_ERPDB}}}}
        classified = sqlw.classify_estate([vm, nic])
        self.assertEqual(classified[VM_ERPDB.lower()]["edition"], "Standard")
        self.assertEqual(classified[VM_ERPDB.lower()]["version"], "SQL 2017")
        self.assertEqual(classified[NIC_HCEDB.lower()]["kind"], "sql_vm_dependency")
        # Without context a lone disk cannot be a dependency and a VM is judged by image and name.
        self.assertIsNone(sqlw.classify_resource(nic))
        self.assertEqual(sqlw.classify_resource(vm)["kind"], "sql_vm")

    def test_arc_and_azure_sql_fields(self):
        arc = self.classified[ARC_SQL.lower()]
        self.assertEqual((arc["edition"], arc["version"], arc["licence"]), ("Standard", "SQL Server 2019", "Paid"))
        self.assertEqual(arc["hostId"], ARC_HOST.lower())
        self.assertEqual(self.classified[ARC_DB_1.lower()]["instanceId"], ARC_SQL.lower())
        db = self.classified[SQL_DB.lower()]
        self.assertEqual((db["sku"], db["tier"], db["serverId"]), ("GP_Gen5_2", "GeneralPurpose", SQL_SERVER.lower()))

    def test_normalisers_and_constants(self):
        self.assertEqual(sqlw.normalize_licence("ahub"), "AHUB")
        self.assertEqual(sqlw.normalize_licence(""), "NotSet")
        self.assertEqual(sqlw.normalize_licence("HADR"), "HADR")
        self.assertEqual(sqlw.normalize_edition("sqldev-gen2"), "Developer")
        self.assertEqual(sqlw.normalize_edition("Express"), "Express")
        self.assertEqual(sqlw.normalize_edition("web-gen2"), "Web")
        self.assertEqual(sqlw.normalize_edition(""), "Unknown")
        self.assertEqual(sqlw.sql_version_from("SQL2022-WS2022"), "SQL 2022")
        self.assertTrue(sqlw.name_matches_sql("PRODSQL01"))
        self.assertFalse(sqlw.name_matches_sql("vm-web01"))
        self.assertTrue(sqlw.is_sql_resource_type("Microsoft.Sql/servers/elasticPools"))
        self.assertEqual(sqlw.SQL_NAME_PATTERN, "*sql*")
        self.assertEqual(sqlw.SQL_IMAGE_PUBLISHER, "microsoftsqlserver")

    def test_arg_query_projects_the_fields_the_classifier_reads(self):
        projection = ARG_QUERY.split("| project", 1)[1].split("| order by", 1)[0]
        for field in ("imagePublisher", "imageOffer", "imageSku", "sqlVmResourceId", "sqlLicenseType",
                      "sqlImageSku", "sqlImageOffer", "attachedVmId", "sqlEdition", "sqlVersion",
                      "hostResourceId", "skuTier"):
            self.assertIn(field, projection)
        self.assertIn("sqlVmResourceId = tostring(properties.virtualMachineResourceId)", ARG_QUERY)
        self.assertIn("attachedVmId = tostring(properties.virtualMachine.id)", ARG_QUERY)


class ShippedConfigTests(unittest.TestCase):
    def test_shipped_config_matches_the_classifier_where_rules_can(self):
        from api.virtual_tags import effective_tags, validate_rule

        config = load_shipped_config()
        self.assertEqual({item["key"] for item in config["dimensions"]}, {WORKLOAD_KEY, EDITION_KEY, LICENCE_KEY})
        rules = config["rules"]
        self.assertEqual([validate_rule(rule) for rule in rules], [[] for _ in rules])
        self.assertTrue(all(rule["ruleId"] for rule in rules), "fixed ruleIds keep re-imports idempotent")
        classified = sqlw.classify_estate(estate())
        for row in estate():
            resolved = effective_tags(row, rules, [], date.today()).get(WORKLOAD_KEY)
            tagged = bool(resolved and resolved["value"] == WORKLOAD_VALUE)
            classification = classified.get(row["resourceId"].lower())
            expected = bool(classification) and sqlw.rule_reachable(row, classification)
            self.assertEqual(tagged, expected, row["resourceId"])

    def test_seed_document_adds_overrides_only_for_what_rules_miss(self):
        rows = estate()
        document, counts = build_seed_document(rows, sqlw.classify_estate(rows))
        workload = {item["resourceId"] for item in document["overrides"] if item["tagKey"] == WORKLOAD_KEY}
        self.assertEqual(workload, {VM_HCEDB.lower(), VM_ERPDB.lower(), DISK_HCEDB.lower(), NIC_HCEDB.lower()})
        editions = {item["resourceId"]: item["tagValue"] for item in document["overrides"] if item["tagKey"] == EDITION_KEY}
        self.assertEqual(editions[VM_SQL01.lower()], "Enterprise")
        self.assertEqual(editions[ARC_SQL.lower()], "Standard")
        licences = {item["resourceId"]: item["tagValue"] for item in document["overrides"] if item["tagKey"] == LICENCE_KEY}
        self.assertEqual(licences[VM_HCEDB.lower()], "PAYG")
        self.assertTrue(all(item["source"] == "imported" for item in document["overrides"]))
        self.assertEqual(counts["sqlVms"], {"total": 3, "byRule": 1, "byOverride": 2,
                                            "signals": {"registration": 2, "image": 2, "name": 1}})
        self.assertEqual(counts["overrides"]["workload"], 4)
        self.assertEqual(counts["ruleCovered"] + counts["overrideCovered"], counts["total"])


class DatabaseCase(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "sql.duckdb")
        self.database.init()
        self.today = date(2026, 9, 16)
        seed_database(self.database, today=self.today)

    def tearDown(self):
        self.temp.cleanup()

    def config_state(self) -> dict:
        document = self.database.virtual_tag_config_document()
        return {
            "rules": sorted((r["ruleId"], r["version"], r["status"]) for r in document["rules"]),
            "dimensions": sorted((d["key"], d["version"]) for d in document["dimensions"]),
            "overrides": sorted((o["resourceId"], o["tagKey"], o["tagValue"], o["source"]) for o in document["overrides"]),
        }


class SeedTests(DatabaseCase):
    def test_dry_run_writes_nothing_and_apply_is_idempotent(self):
        before = self.config_state()
        dry = seed_sql_workload_tag(self.database, actor="admin", apply=False)
        self.assertTrue(dry["dryRun"]["valid"], dry["dryRun"]["errors"])
        self.assertTrue(dry["dryRun"]["hasChanges"])
        self.assertFalse(dry["applied"])
        self.assertEqual(dry["classified"]["total"], 13)
        self.assertEqual(dry["dryRun"]["summary"]["rules"]["added"], 2)
        self.assertEqual(dry["dryRun"]["summary"]["dimensions"]["added"], 3)
        self.assertEqual(self.config_state(), before)

        applied = seed_sql_workload_tag(self.database, actor="admin", apply=True)
        self.assertTrue(applied["applied"])
        self.assertIsNotNone(applied["changeSetId"])
        state = self.config_state()
        self.assertEqual({key for key, _ in state["dimensions"]}, {WORKLOAD_KEY, EDITION_KEY, LICENCE_KEY})
        self.assertEqual(len(state["rules"]), 2)
        self.assertIn((VM_HCEDB.lower(), WORKLOAD_KEY, WORKLOAD_VALUE, "imported"), state["overrides"])
        self.assertIn((DISK_HCEDB.lower(), WORKLOAD_KEY, WORKLOAD_VALUE, "imported"), state["overrides"])
        self.assertNotIn((VM_SQL01.lower(), WORKLOAD_KEY, WORKLOAD_VALUE, "imported"), state["overrides"])
        change_sets = self.database.virtual_tag_change_sets(10)
        self.assertEqual(change_sets[0]["changeSetId"], applied["changeSetId"])
        self.assertEqual(change_sets[0]["actor"], "admin")

        again = seed_sql_workload_tag(self.database, actor="admin", apply=True)
        self.assertFalse(again["dryRun"]["hasChanges"])
        self.assertFalse(again["applied"])
        self.assertIsNone(again["changeSetId"])
        self.assertEqual(self.config_state(), state)
        self.assertEqual(len(self.database.virtual_tag_change_sets(10)), 1)

    def test_effective_tags_after_seed_and_manual_override_wins(self):
        seed_sql_workload_tag(self.database, actor="admin", apply=True)
        effective = self.database.effective_virtual_tags_for([VM_SQL01, VM_HCEDB, DISK_HCEDB, SQL_DB, VM_WEB, ARC_SQL])
        self.assertEqual(effective[VM_SQL01.lower()][WORKLOAD_KEY]["source"], "rule")
        self.assertEqual(effective[VM_HCEDB.lower()][WORKLOAD_KEY]["source"], "imported")
        self.assertEqual(effective[DISK_HCEDB.lower()][WORKLOAD_KEY]["value"], WORKLOAD_VALUE)
        self.assertEqual(effective[SQL_DB.lower()][WORKLOAD_KEY]["source"], "rule")
        self.assertEqual(effective[ARC_SQL.lower()][EDITION_KEY]["value"], "Standard")
        self.assertEqual(effective[VM_HCEDB.lower()][LICENCE_KEY]["value"], "PAYG")
        self.assertNotIn(WORKLOAD_KEY, effective[VM_WEB.lower()])
        self.database.save_virtual_tag_override(
            {"resourceId": VM_HCEDB, "tagKey": WORKLOAD_KEY, "tagValue": "ERP", "source": "manual", "note": "owner says ERP"},
            "owner",
        )
        again = seed_sql_workload_tag(self.database, actor="admin", apply=True)
        self.assertEqual(again["classified"]["overrides"]["manualKept"], 1)
        effective = self.database.effective_virtual_tags_for([VM_HCEDB])
        self.assertEqual(effective[VM_HCEDB.lower()][WORKLOAD_KEY], {"value": "ERP", "source": "manual"})


class ReportTests(DatabaseCase):
    def setUp(self):
        super().setUp()
        self.database.rightsizing_recommendations = lambda **_: {
            "items": [{"resourceId": VM_SQL01, "status": "candidate", "currentSku": "Standard_E8s_v5",
                       "targetSku": "Standard_E4s_v5", "estimatedMonthlySaving": 180.0, "currency": "USD"}],
            "total": 1,
        }
        self.database.vm_power_day_rows = lambda start, end, resource_id=None: [
            {"resourceId": VM_SQL01.lower(), "onHours": 12.0, "coverageHours": 24.0, "autoSchedule": "Weekdays-0700-1900"}
            for _ in range(7)
        ]

    def test_hand_tagged_vm_counts_as_sql_with_its_disks(self):
        """A person's workload = SQL tag is a classification signal.

        SQL Server installed inside the guest with no registration, no SQL
        image and no "sql" in the name is invisible to Azure, so the tag is
        the only evidence there is. Six such servers were tagged from the SQL
        Savings Master workbook on 2026-09-19 and none of them reached this
        page before.
        """
        before = build_report(self.database, today=self.today)
        self.assertNotIn(VM_WEB.lower(), {item["resourceId"].lower() for item in before["vms"]})

        self.database.save_virtual_tag_override(
            {"resourceId": VM_WEB, "tagKey": "workload", "tagValue": "SQL", "source": "manual"},
            "tester",
        )
        after = build_report(self.database, today=self.today)
        web = [item for item in after["vms"] if item["resourceId"].lower() == VM_WEB.lower()]
        self.assertEqual(len(web), 1, "the tagged VM must classify as a SQL VM")
        self.assertIn("tag", web[0]["signals"])
        self.assertEqual(after["counts"]["vmSignals"]["tag"], 1)
        self.assertEqual(after["counts"]["sqlVms"], before["counts"]["sqlVms"] + 1)
        # Its disk follows as a dependency, like any other SQL VM's.
        self.assertEqual(after["counts"]["dependencies"], before["counts"]["dependencies"] + 1)
        # A seed-written (imported) override must not feed the classifier back
        # into itself: only a person's own tag counts.
        self.database.save_virtual_tag_override(
            {"resourceId": STORAGE, "tagKey": "workload", "tagValue": "SQL", "source": "imported"},
            "seed",
        )
        self.assertNotIn(
            STORAGE.lower(),
            {key.lower() for key in build_report(self.database, today=self.today)["counts"]},
        )

    def test_last_month_reports_the_known_total_with_unknowns_counted(self):
        """One unknown resource must not hide the whole month.

        Until 2026-09-19 the total was None when any single resource had no
        figure: three of 159 did, so a $25k August total read "n/a" while
        month to date (a different helper) silently ignored the same gaps.
        """
        report = build_report(self.database, today=self.today)
        known = sum(
            item["actualLastMonthCost"]
            for item in report["vms"] + report["azureSql"] + report["arcSql"] + report["registrations"]
            if item["actualLastMonthCost"] is not None
        )
        self.assertEqual(report["cost"]["actualLastMonthCost"], round(known, 2))
        self.assertGreater(report["cost"]["actualLastMonthCost"], 0)
        self.assertEqual(
            report["cost"]["lastMonthCostUnknownResources"],
            sum(
                1
                for item in report["vms"] + report["azureSql"] + report["arcSql"] + report["registrations"]
                if item["actualLastMonthCost"] is None
            ),
        )

    def test_report_counts_costs_licence_and_joins(self):
        report = build_report(self.database, today=self.today)
        self.assertEqual(report["counts"], {
            "sqlVms": 3, "sqlVmRegistrations": 2, "azureSqlServers": 1, "azureSqlDatabases": 1,
            "azureSqlManagedInstances": 1, "arcSqlInstances": 1, "arcSqlDatabases": 2, "dependencies": 2,
            "total": 13,
            "vmSignals": {"registration": 2, "image": 2, "name": 1, "tag": 0, "ruleReachable": 1, "seedOnly": 2},
        })
        self.assertEqual(report["currency"], "USD")
        cost = report["cost"]
        self.assertEqual(cost["actualM2DCost"], 900.0 + 300.0 + 120.0 + 250.0 + 1500.0)
        self.assertEqual(cost["byKind"], {"sqlVms": 1320.0, "azureSql": 1750.0, "arcSql": 0.0})
        self.assertEqual(cost["dependenciesM2DCost"], 40.0)
        # The whole footprint: SQL resources plus their attached disks/NICs.
        self.assertEqual(cost["allInM2DCost"], cost["actualM2DCost"] + 40.0)
        # Registrations carry no cost of their own, so they count as unknown
        # in both windows; the totals ignore them rather than going None.
        items = report["vms"] + report["azureSql"] + report["arcSql"] + report["registrations"]
        self.assertEqual(cost["m2dCostUnknownResources"], sum(1 for item in items if item["actualM2DCost"] is None))
        self.assertEqual(
            cost["lastMonthCostUnknownResources"],
            sum(1 for item in items if item["actualLastMonthCost"] is None),
        )
        self.assertEqual(cost["mtdPeriodStart"], "2026-09-01")
        last_days = 31
        self.assertEqual(cost["actualLastMonthCost"], 30.0 * last_days + 8.0 * last_days)
        self.assertEqual(cost["lastMonthStart"], "2026-08-01")
        self.assertEqual(report["licence"]["mix"], {"AHUB": 1, "PAYG": 1, "DR": 0, "NotSet": 1})
        self.assertEqual(report["licence"]["windowsAhb"], {"enabled": 2, "notEnabled": 1})
        self.assertEqual(report["editions"], {"Developer": 1, "Enterprise": 1, "Standard": 1})
        charges = report["licence"]["sqlLicenceCharges"]["monthToDate"]
        self.assertEqual(charges["total"], 0.0)
        self.assertEqual(report["licence"]["sqlLicenceCharges"]["meterCategory"], "virtual machines licenses")

        vms = {item["name"]: item for item in report["vms"]}
        sql01 = vms["vm-sql-01"]
        self.assertEqual(sql01["actualM2DCost"], 900.0)
        self.assertEqual(sql01["actualLastMonthCost"], 30.0 * last_days)
        self.assertEqual(sql01["actualMonthlyCostRunRate"], round(900.0 * 30 / 16, 2))
        self.assertEqual(sql01["powerState"], "running")
        self.assertEqual(sql01["rightsizing"]["targetSku"], "Standard_E4s_v5")
        self.assertEqual(sql01["autoSchedule"], "Weekdays-0700-1900")
        self.assertEqual(sql01["onHours7d"], {"days": 7, "onHours": 84.0, "coverageHours": 168.0})
        hcedb = vms["HCEDB004"]
        self.assertEqual(hcedb["powerState"], "deallocated")
        self.assertEqual(hcedb["dependencies"], 2)
        self.assertEqual(hcedb["actualLastMonthCost"], 0.0)
        self.assertIsNone(hcedb["rightsizing"])
        self.assertIsNone(hcedb["onHours7d"])

        azure = {item["name"]: item for item in report["azureSql"]}
        self.assertEqual(azure["orders-db"]["serverName"], "sqlsrv-prod")
        self.assertEqual((azure["orders-db"]["sku"], azure["orders-db"]["tier"]), ("GP_Gen5_2", "GeneralPurpose"))
        self.assertEqual(azure["sqlsrv-prod"]["databases"], 1)
        arc = report["arcSql"][0]
        self.assertEqual((arc["hostName"], arc["databases"], arc["licence"]), ("arc-host-01", 2, "Paid"))

        titles = [item["title"] for item in report["opportunities"]]
        self.assertEqual(titles, ["SQL VM Azure Hybrid Benefit eligibility review"])
        self.assertEqual(report["opportunitySummary"]["open"], 1)
        self.assertEqual(report["opportunitySummary"]["estimatedMonthlySavings"], 210.0)
        self.assertEqual(report["virtualTag"]["configured"], False)
        self.assertEqual(report["virtualTag"]["taggedCount"], 0)
        self.assertEqual(report["virtualTag"]["untaggedCount"], 13)
        self.assertTrue(any("Disk-tiering" in line for line in report["limitations"]))

    def test_virtual_tag_status_after_seed(self):
        seed_sql_workload_tag(self.database, actor="admin", apply=True)
        report = build_report(self.database, today=self.today)
        self.assertTrue(report["virtualTag"]["configured"])
        self.assertEqual(report["virtualTag"]["taggedCount"], 13)
        self.assertEqual(report["virtualTag"]["untaggedCount"], 0)
        self.assertEqual(report["virtualTag"]["bySource"], {"rule": 9, "imported": 4})

    def test_export_sheets(self):
        report = build_report(self.database, today=self.today)
        book = load_workbook(BytesIO(build_sql_workload_workbook(report)))
        self.assertEqual(book.sheetnames, list(SHEETS))
        self.assertEqual(SHEETS, ("Summary", "SQL VMs", "Azure SQL", "Arc SQL", "Opportunities", "Posture", "Utilization", "Protection", "Guest Signals", "Method"))
        self.assertEqual(report["posture"]["status"], "not_collected")
        self.assertEqual(book["Posture"]["A2"].value, "SQL posture")
        summary = {row[0].value: row[1].value for row in book["Summary"].iter_rows() if row[0].value}
        self.assertEqual(summary["SQL virtual machines"], 3)
        self.assertEqual(summary["Total SQL resources"], 13)
        self.assertEqual(summary["Monthly run rate (projection)"], report["cost"]["actualMonthlyCostRunRate"])
        vms = book["SQL VMs"]
        headers = [cell.value for cell in vms[5]]
        self.assertEqual(headers[:2], ["VM", "Size"])
        names = {row[0].value for row in vms.iter_rows(min_row=6) if row[0].value}
        self.assertEqual(names, {"vm-sql-01", "HCEDB004", "vm-erp-db"})
        self.assertEqual([c.value for c in book["Opportunities"][6]][0], "SQL VM Azure Hybrid Benefit eligibility review")
        self.assertEqual(book["Method"]["A5"].value, "Method version")

    def test_catalog_lists_the_report(self):
        entry = next(item for item in REPORT_CATALOG["reports"] if item["id"] == "sql-workloads")
        self.assertEqual(entry["endpoint"], "/api/reports/sql-workloads")
        approved = validate_report_request({"reportId": "sql-workloads", "measures": ["actualM2DCost"], "dimensions": ["licence"]})
        self.assertEqual(approved["status"], "approved")
        from api.intelligence_assistant import TOOL_DEFINITIONS

        self.assertIn("get_sql_workloads", {tool["function"]["name"] for tool in TOOL_DEFINITIONS})


class RouteTests(DatabaseCase):
    def setUp(self):
        super().setUp()
        from api.main import app, limiter

        self.app = app
        try:
            limiter.reset()
        except Exception:  # noqa: BLE001
            pass
        self.original_auth = app.state.auth
        self.client = TestClient(app, raise_server_exceptions=False)

    def tearDown(self):
        self.app.state.auth = self.original_auth
        super().tearDown()

    def entra_headers(self, role: str) -> dict:
        self.app.state.auth = AuthService(
            Settings(
                auth_mode="entra", trust_easyauth_headers=True, entra_tenant_id="tenant-1",
                entra_admin_assignments=("flux.admin",), entra_reader_assignments=("flux.reader",),
            )
        )
        claims = {"claims": [{"typ": "roles", "val": role}, {"typ": "tid", "val": "tenant-1"}]}
        return {"x-ms-client-principal": base64.b64encode(json.dumps(claims).encode()).decode()}

    def test_reader_reads_and_exports_but_cannot_seed(self):
        headers = self.entra_headers("flux.reader")
        with patch("api.main.database", self.database):
            report = self.client.get("/api/reports/sql-workloads", headers=headers)
            self.assertEqual(report.status_code, 200, report.text[:300])
            self.assertEqual(report.json()["counts"]["sqlVms"], 3)
            export = self.client.get("/api/reports/sql-workloads/export", headers=headers)
            self.assertEqual(export.status_code, 200)
            self.assertIn("spreadsheetml", export.headers["content-type"])
            self.assertIn("flux-sql-workloads-", export.headers["content-disposition"])
            self.assertEqual(load_workbook(BytesIO(export.content)).sheetnames, list(SHEETS))
            seed = self.client.post("/api/admin/virtual-tags/seed/sql-workload?apply=true", headers=headers)
            self.assertEqual(seed.status_code, 403)
            self.assertIn("Flux.Admin", seed.json()["detail"])
            self.assertEqual(self.database.virtual_tag_rules(), [])

    def test_admin_dry_runs_then_applies(self):
        self.app.state.auth = AuthService(Settings(auth_mode="mock", allow_mock_auth=True))
        with patch("api.main.database", self.database):
            dry = self.client.post("/api/admin/virtual-tags/seed/sql-workload")
            self.assertEqual(dry.status_code, 200, dry.text[:300])
            self.assertTrue(dry.json()["dryRun"]["hasChanges"])
            self.assertFalse(dry.json()["applied"])
            self.assertEqual(self.database.virtual_tag_rules(), [])
            applied = self.client.post("/api/admin/virtual-tags/seed/sql-workload?apply=true")
            self.assertEqual(applied.status_code, 200, applied.text[:300])
            self.assertTrue(applied.json()["applied"])
            self.assertEqual(len(self.database.virtual_tag_rules()), 2)
            report = self.client.get("/api/reports/sql-workloads")
            self.assertTrue(report.json()["virtualTag"]["configured"])


if __name__ == "__main__":
    unittest.main()


class SeedSettingHookTests(unittest.TestCase):
    """FLUX_SQL_WORKLOAD_SEED runs the seed after a synchronization, fail-soft."""

    def test_disabled_setting_does_nothing(self):
        from types import SimpleNamespace
        import logging
        from api.synchronization import maybe_seed_sql_workload_tag

        result = maybe_seed_sql_workload_tag(object(), SimpleNamespace(sql_workload_seed_enabled=False), logging.getLogger("t"))
        self.assertIsNone(result)

    def test_enabled_setting_applies_and_survives_failure(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        import logging
        from api import synchronization

        calls = []

        def fake_seed(database, *, actor, apply):
            calls.append((actor, apply))
            return {"classified": {"sqlVms": 3}, "dryRun": {"hasChanges": True}, "changeSetId": "cs-1"}

        with patch("api.sql_workload_seed.seed_sql_workload_tag", fake_seed):
            result = synchronization.maybe_seed_sql_workload_tag(
                object(), SimpleNamespace(sql_workload_seed_enabled=True), logging.getLogger("t")
            )
        self.assertEqual(calls, [(synchronization.SQL_WORKLOAD_SEED_ACTOR, True)])
        self.assertEqual(result["changeSetId"], "cs-1")

        def failing_seed(database, *, actor, apply):
            raise RuntimeError("store unavailable")

        with patch("api.sql_workload_seed.seed_sql_workload_tag", failing_seed):
            with self.assertLogs("t", level="WARNING") as logs:
                result = synchronization.maybe_seed_sql_workload_tag(
                    object(), SimpleNamespace(sql_workload_seed_enabled=True), logging.getLogger("t")
                )
        self.assertIsNone(result)
        self.assertIn("seed failed", logs.output[0])

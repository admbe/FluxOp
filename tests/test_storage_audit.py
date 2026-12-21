"""Dormant storage audit: classification, name matching, store and routes.

Synthetic estate only: fictitious subscriptions, accounts, disks and vaults.
The cases are the ones the real audit got wrong before it was written
(docs/DORMANT-STORAGE.md).
"""

from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from api import storage_audit as audit
from api import storage_audit_collector as collector
from api import storage_audit_store as store
from api.database import FluxDatabase

UTC = timezone.utc
NOW = datetime(2026, 9, 20, 6, 0, tzinfo=UTC)
GIB = 1024 ** 3
SUB = "00000000-0000-4000-8000-0000000000d1"
ACCOUNT = f"/subscriptions/{SUB}/resourcegroups/vdi/providers/microsoft.storage/storageaccounts/stdiagexample"


class ClassifyAccountTests(unittest.TestCase):
    def test_capacity_in_tables_is_found_when_blobs_are_empty(self):
        """The case that started this: 13 TiB of WAD tables, blob capacity 0.

        An audit that only reads BlobCapacity calls this account empty and
        moves on; it cost $919 per 30 days.
        """
        verdict = audit.classify_account({
            "sku": "Standard_LRS",
            "blobBytes": 0.0,
            "tableBytes": 13072 * GIB,
            "queueBytes": 0.0,
            "fileBytes": None,
            "transactions": 0.0,
            "transactionDays": 14,
            "references": [],
            "containerNames": ["WADMetricsPT1HP10DV2S20210701", "WADPerformanceCountersTable"],
        })
        self.assertEqual(verdict.status, audit.DORMANT)
        self.assertIn("13,072 GiB in table storage", verdict.evidence[0])
        self.assertIn("zero transactions in 14 days", "; ".join(verdict.evidence))
        self.assertIn("Windows Azure Diagnostics", "; ".join(verdict.evidence))
        self.assertIn("export first", verdict.action)

    def test_premium_account_with_no_account_scope_transactions_is_not_dormant(self):
        """Premium accounts report transactions per service, not per account.

        The busiest FSLogix share in the estate read zero at account scope
        (2026-09-20). Calling that dormant would have proposed deleting 78
        users' profiles.
        """
        verdict = audit.classify_account({
            "sku": "Premium_LRS",
            "blobBytes": 0.0,
            "tableBytes": 0.0,
            "queueBytes": None,
            "fileBytes": 6877 * GIB,
            "transactions": 0.0,
            "transactionDays": 14,
            "references": [],
        })
        self.assertEqual(verdict.status, audit.SUSPECT)
        self.assertIn("not measurable at account scope", verdict.as_dict()["missingEvidence"])

    def test_a_referenced_account_is_live_however_quiet(self):
        verdict = audit.classify_account({
            "sku": "Standard_LRS", "blobBytes": 1.0, "tableBytes": 0.0, "queueBytes": 0.0, "fileBytes": 0.0,
            "transactions": 0.0, "transactionDays": 14, "references": ["vm-a", "vm-b"],
        })
        self.assertEqual(verdict.status, audit.LIVE)
        self.assertIn("referenced by 2", "; ".join(verdict.evidence))

    def test_busy_account_is_live(self):
        verdict = audit.classify_account({
            "sku": "Standard_LRS", "blobBytes": 5 * GIB, "tableBytes": 0.0, "queueBytes": 0.0, "fileBytes": 0.0,
            "transactions": 306175.0, "transactionDays": 14, "references": [],
        })
        self.assertEqual(verdict.status, audit.LIVE)

    def test_no_evidence_at_all_is_suspect_not_dormant(self):
        verdict = audit.classify_account({"sku": "Standard_LRS", "transactionDays": 0})
        self.assertEqual(verdict.status, audit.SUSPECT)
        self.assertIn("no capacity metric", verdict.as_dict()["missingEvidence"])


class ClassifyDiskTests(unittest.TestCase):
    def test_seed_disk_with_a_living_source_is_live(self):
        verdict = audit.classify_disk({
            "name": "asrseeddisk-hd_sqldw-hd_sqldw-1c52cd80", "managedBy": "",
            "sizeBytes": 1229 * GIB, "sourceVm": "hd-sqldw01",
        })
        self.assertEqual(verdict.status, audit.LIVE)
        self.assertIn("Site Recovery seed disk for hd-sqldw01", "; ".join(verdict.evidence))

    def test_seed_disk_whose_source_is_gone_is_dormant_but_says_to_check_asr(self):
        verdict = audit.classify_disk({
            "name": "asrseeddisk-BowExch1-BowExch1-7acd9c6c", "managedBy": "",
            "sizeBytes": 1229 * GIB, "sourceVm": "",
        })
        self.assertEqual(verdict.status, audit.DORMANT)
        self.assertIn("Check Site Recovery", verdict.action)

    def test_plain_unattached_disk_is_dormant(self):
        verdict = audit.classify_disk({"name": "DR-23-0_OsDisk_1_ceb", "managedBy": "", "sizeBytes": 128 * GIB})
        self.assertEqual(verdict.status, audit.DORMANT)


class ClassifyVaultAndWorkspaceTests(unittest.TestCase):
    def test_empty_vault_is_dormant(self):
        self.assertEqual(audit.classify_vault({"items": 0}).status, audit.DORMANT)

    def test_vault_whose_items_are_all_stale_is_suspect(self):
        verdict = audit.classify_vault({"items": 13, "staleItems": 13})
        self.assertEqual(verdict.status, audit.SUSPECT)
        self.assertIn("13 protected items last backed up", "; ".join(verdict.evidence))

    def test_workspace_with_no_ingestion_and_long_retention(self):
        verdict = audit.classify_workspace({"ingestedBytes": 0.0, "windowDays": 30, "retentionDays": 90})
        self.assertEqual(verdict.status, audit.DORMANT)
        self.assertIn("retention to 31 days", verdict.action)


class VaultItemCountTests(unittest.TestCase):
    """Every vault was reported dormant because item counts were never read
    (prod-backup-westus3-rsv, 420 protected items, 2026-09-23)."""

    def test_unmeasured_vault_is_suspect_not_dormant(self):
        verdict = audit.classify_vault({"items": None})
        self.assertEqual(verdict.status, audit.SUSPECT)
        self.assertIn("protected item count", verdict.missing)

    def _vault(self):
        return {
            "id": "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.RecoveryServices/vaults/v1",
            "name": "v1", "subscriptionId": "s1", "resourceGroup": "rg", "location": "westus3", "sku": "Standard",
        }

    def test_findings_use_counted_items_and_unmeasured_is_never_dormant(self):
        from api import storage_audit_collector as collector

        vault_id = self._vault()["id"].lower()
        inventory = {"vaults": [self._vault()]}
        counted = collector.build_findings(inventory, {}, vault_items={vault_id: {"items": 420, "stale": 3}})
        self.assertEqual(counted[0]["status"], audit.LIVE)
        empty = collector.build_findings(inventory, {}, vault_items={})
        self.assertEqual(empty[0]["status"], audit.DORMANT)
        unmeasured = collector.build_findings(inventory, {}, vault_items=None)
        self.assertEqual(unmeasured[0]["status"], audit.SUSPECT)

    def test_vault_item_query_failure_is_recorded_and_returns_none(self):
        from api import storage_audit_collector as collector

        class FailingGraph:
            def query(self, ids, query):
                raise RuntimeError("HTTP 403")

        collection = collector.Collection()
        self.assertIsNone(collector.vault_item_counts(FailingGraph(), ["s1"], collection))
        self.assertTrue(any("vault items" in error for error in collection.errors))

    def test_vault_item_rows_are_keyed_by_lower_case_vault_id(self):
        from api import storage_audit_collector as collector

        class Graph:
            def query(self, ids, query):
                assert "protecteditems" in query
                return [{"vaultId": "/SUBSCRIPTIONS/S1/x/vaults/V1", "items": 5, "stale": 1}]

        counts = collector.vault_item_counts(Graph(), ["s1"], collector.Collection())
        self.assertEqual(counts["/subscriptions/s1/x/vaults/v1"]["items"], 5)
        self.assertEqual(counts["/subscriptions/s1/x/vaults/v1"]["stale"], 1)

    def test_site_recovery_vault_replicating_machines_is_live(self):
        """prod-asr-eastus-rsv replicates 38 VMs and was reported dormant."""

        class Graph:
            def query(self, ids, query):
                if "replicationprotecteditems" in query:
                    return [{"vaultId": "/subscriptions/s1/x/vaults/asr", "replicated": 38, "unhealthy": 2}]
                return []

        counts = collector.vault_item_counts(Graph(), ["s1"], collector.Collection())
        self.assertEqual(counts["/subscriptions/s1/x/vaults/asr"], {"items": 0, "stale": 0, "replicated": 38, "unhealthy": 2})
        verdict = audit.classify_vault({"name": "asr", "items": 0, "replicated": 38, "unhealthyReplicated": 2})
        self.assertEqual(verdict.status, audit.LIVE)
        self.assertIn("2 replications not healthy", verdict.evidence)

    def test_vault_with_all_protection_stopped_says_so(self):
        verdict = audit.classify_vault({"name": "dev", "items": 61, "staleItems": 61, "stoppedItems": 61})
        self.assertEqual(verdict.status, audit.SUSPECT)
        self.assertIn("protection stopped", verdict.evidence[0])

    def test_empty_azure_migrate_vault_is_suspect_not_dormant(self):
        for name in ("prod-migrate-westus3-proj-MigrateVault-1702622519", "AZ-MIG-ASPIRE5002vault", "bowazm1005325vault"):
            self.assertEqual(audit.classify_vault({"name": name, "items": 0}).status, audit.SUSPECT, name)
        self.assertEqual(audit.classify_vault({"name": "vault-lyyo556t", "items": 0}).status, audit.DORMANT)


class SnapshotAndRestorePointTests(unittest.TestCase):
    NOW = datetime(2026, 9, 26, tzinfo=timezone.utc)
    DISK = "/subscriptions/s1/resourcegroups/rg/providers/microsoft.compute/disks/app01_osdisk"
    GONE = "/subscriptions/s1/resourcegroups/rg/providers/microsoft.compute/disks/retired01_osdisk"
    VM = "/subscriptions/s1/resourcegroups/rg/providers/microsoft.compute/virtualmachines/app01"

    def snapshot(self, **overrides):
        row = {"name": "snap", "resourceGroup": "rg", "tags": {}, "sizeBytes": 128 * audit.GIB,
               "ageDays": 200, "sourceId": self.GONE, "sourceExists": False}
        row.update(overrides)
        return audit.classify_snapshot(row)

    def test_old_snapshot_of_a_deleted_disk_is_dormant(self):
        verdict = self.snapshot()
        self.assertEqual(verdict.status, audit.DORMANT)
        self.assertIn("retired01_osdisk no longer exists", "; ".join(verdict.evidence))

    def test_old_snapshot_of_a_live_disk_is_suspect_not_dormant(self):
        self.assertEqual(self.snapshot(sourceId=self.DISK, sourceExists=True).status, audit.SUSPECT)
        self.assertEqual(self.snapshot(sourceId=self.DISK, sourceExists=True, ageDays=45).status, audit.LIVE)

    def test_recent_or_backup_managed_snapshots_are_live(self):
        self.assertEqual(self.snapshot(ageDays=3).status, audit.LIVE)
        self.assertEqual(self.snapshot(resourceGroup="AzureBackupRG_westus3_1").status, audit.LIVE)
        self.assertEqual(self.snapshot(tags={"CreatedBy": "Azure Backup"}).status, audit.LIVE)

    def test_missing_evidence_is_suspect_never_dormant(self):
        self.assertEqual(self.snapshot(sourceExists=None).status, audit.SUSPECT)
        self.assertEqual(self.snapshot(ageDays=None).status, audit.SUSPECT)
        self.assertEqual(self.snapshot(sourceId="", sourceExists=None).status, audit.SUSPECT)

    def test_restore_point_collections(self):
        classify = audit.classify_restore_point_collection
        self.assertEqual(classify({"sourceId": self.VM, "sourceExists": True}).status, audit.LIVE)
        self.assertEqual(classify({"name": "rpc-manual", "sourceId": self.VM, "sourceExists": False}).status, audit.DORMANT)
        # Azure Backup data retained after "stop protection" may be wanted.
        backup = classify({"name": "AzureBackup_app01_123", "resourceGroup": "AzureBackupRG_westus3_1",
                           "sourceId": self.VM, "sourceExists": False})
        self.assertEqual(backup.status, audit.SUSPECT)
        self.assertEqual(classify({"sourceId": self.VM, "sourceExists": None}).status, audit.SUSPECT)

    def test_findings_join_sources_and_an_unread_disk_list_is_never_dormant(self):
        inventory = {
            "vms": [{"name": "app01", "id": self.VM}],
            "diskIds": [{"id": self.DISK}],
            "snapshots": [
                {"id": "/s/snap-live", "name": "snap-live", "resourceGroup": "rg", "sizeGiB": 64,
                 "created": "2026-01-01T00:00:00Z", "sourceId": self.DISK},
                {"id": "/s/snap-orphan", "name": "snap-orphan", "resourceGroup": "rg", "sizeGiB": 64,
                 "created": "2026-01-01T00:00:00Z", "sourceId": self.GONE},
            ],
            "restorePointCollections": [
                {"id": "/s/rpc-gone", "name": "rpc-gone", "resourceGroup": "rg",
                 "sourceId": self.VM.replace("app01", "retired01")},
            ],
        }
        rows = {row["name"]: row for row in collector.build_findings(inventory, {}, costs={"/s/snap-orphan": 12.5}, now=self.NOW)}
        self.assertEqual(rows["snap-live"]["status"], audit.SUSPECT)  # 268 days old, disk still exists
        self.assertEqual(rows["snap-orphan"]["status"], audit.DORMANT)
        self.assertEqual(rows["snap-orphan"]["resourceType"], collector.SNAPSHOT_TYPE)
        self.assertEqual(rows["snap-orphan"]["cost30"], 12.5)
        self.assertEqual(rows["snap-orphan"]["sizeBytes"], 64 * audit.GIB)
        self.assertEqual(round(rows["snap-orphan"]["detail"]["ageDays"]), 268)
        self.assertEqual(rows["rpc-gone"]["status"], audit.DORMANT)
        self.assertEqual(rows["rpc-gone"]["resourceType"], collector.RESTORE_POINT_COLLECTION_TYPE)

        unread = collector.build_findings({**inventory, "diskIds": None, "vms": None}, {}, now=self.NOW)
        self.assertTrue(all(row["status"] != audit.DORMANT for row in unread
                            if row["resourceType"] in (collector.SNAPSHOT_TYPE, collector.RESTORE_POINT_COLLECTION_TYPE)))

    def test_a_failed_source_query_reads_as_unknown(self):
        class PartlyFailingGraph:
            def query(self, ids, query):
                if "project id = tolower(id)" in query:
                    raise RuntimeError("HTTP 429")
                return []

        collection = collector.Collection()
        inventory = collector.collect_inventory(PartlyFailingGraph(), ["s1"], collection)
        self.assertIsNone(inventory["diskIds"])
        self.assertEqual(inventory["snapshots"], [])
        self.assertTrue(any("diskIds" in error for error in collection.errors))


class NameMatchingTests(unittest.TestCase):
    def test_seed_disk_names_resolve_to_their_vm(self):
        """Azure truncates to 8 characters and swaps hyphens for underscores.

        Matching literally reported 337 orphans where there were 18.
        """
        cases = {
            "asrseeddisk-hd_sqldw-hd_sqldw-1c52cd80-bbd3": "hd-sqldw01",
            "asrseeddisk-bowbisql-bowbisql-bae036ca": "BowBISQL01",
            "EXEXCDRADB-OSdisk-00-ASRReplica": "exexcdradb",
        }
        vms = ["hd-sqldw01", "BowBISQL01", "exexcdradb", "unrelated-vm"]
        for disk, expected in cases.items():
            token = collector.source_vm_token(disk)
            self.assertEqual(collector.match_source_vm(token, vms), expected, disk)

    def test_a_disk_with_no_matching_vm_finds_nothing(self):
        token = collector.source_vm_token("asrseeddisk-BowExch1-BowExch1-7acd9c6c")
        self.assertEqual(collector.match_source_vm(token, ["hd-sqldw01"]), "")

    def test_boot_diagnostics_uri_maps_to_its_account(self):
        refs = collector.boot_diagnostics_references([
            {"name": "vm-a", "bootDiagnostics": "https://stdiagexample.blob.core.windows.net/"},
            {"name": "vm-b", "bootDiagnostics": ""},
        ])
        self.assertEqual(refs["stdiagexample"], ["vm-a"])


class StoreAndRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.tmp.name) / "flux.duckdb")
        self.database.init()

    def tearDown(self):
        self.tmp.cleanup()

    def _seed_run(self):
        store.start_run(self.database, run_id="run-1", started_at=NOW, subscriptions=2)
        store.store_findings(self.database, run_id="run-1", collected_at=NOW, findings=[
            {"resourceId": ACCOUNT, "name": "stdiagexample", "resourceType": collector.STORAGE_TYPE,
             "subscriptionId": SUB, "subscriptionName": "prod", "resourceGroup": "vdi", "region": "westus",
             "sku": "Standard_LRS", "createdAt": None, "sizeBytes": 13072 * GIB, "detail": {"tableBytes": 13072 * GIB},
             "status": audit.DORMANT, "evidence": "13,072 GiB in table storage; zero transactions in 14 days",
             "missingEvidence": "", "action": "Propose deletion", "cost30": 577.38, "currency": "USD"},
            {"resourceId": ACCOUNT + "-live", "name": "busy", "resourceType": collector.STORAGE_TYPE,
             "subscriptionId": SUB, "subscriptionName": "prod", "resourceGroup": "vdi", "region": "westus",
             "sku": "Standard_LRS", "createdAt": None, "sizeBytes": GIB, "detail": {},
             "status": audit.LIVE, "evidence": "306,175 transactions in 14 days", "missingEvidence": "",
             "action": "Keep.", "cost30": 12.0, "currency": "USD"},
        ])
        store.finish_run(self.database, run_id="run-1", completed_at=NOW, status="succeeded",
                         message="2 resources classified", resources=2, dormant=1, suspect=0, dormant_cost=577.38)

    def test_run_and_findings_round_trip(self):
        self._seed_run()
        run = store.latest_run(self.database)
        self.assertEqual(run["runId"], "run-1")
        self.assertEqual(run["dormant"], 1)
        rows = store.findings(self.database, "run-1")
        self.assertEqual([item["name"] for item in rows], ["stdiagexample", "busy"])
        self.assertEqual(store.findings(self.database, "run-1", status=audit.DORMANT)[0]["cost30"], 577.38)

    def test_summary_annualizes_the_dormant_cost(self):
        summary = audit.summarize([
            {"status": audit.DORMANT, "resourceType": collector.STORAGE_TYPE, "cost30": 577.38},
            {"status": audit.LIVE, "resourceType": collector.STORAGE_TYPE, "cost30": 12.0},
        ])
        self.assertEqual(summary["dormantCost30d"], 577.38)
        self.assertEqual(summary["dormantCostAnnualized"], round(577.38 * 365 / 30, 2))
        self.assertEqual(summary["byStatus"][audit.DORMANT]["count"], 1)

    def test_reader_route_and_export(self):
        from io import BytesIO

        from fastapi.testclient import TestClient
        from openpyxl import load_workbook

        from api.auth import AuthService
        from api.config import Settings
        from api.main import app

        self._seed_run()
        app.state.auth = AuthService(Settings(auth_mode="mock", allow_mock_auth=True))
        client = TestClient(app, raise_server_exceptions=False)
        with patch("api.main.database", self.database):
            payload = client.get("/api/reports/storage-audit").json()
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(payload["run"]["dormant"], 1)
            self.assertEqual(len(payload["findings"]), 2)
            self.assertEqual(payload["findings"][0]["costAnnualized"], round(577.38 * 365 / 30, 2))

            only = client.get("/api/reports/storage-audit?status=dormant").json()
            self.assertEqual([item["name"] for item in only["findings"]], ["stdiagexample"])

            csv_response = client.get("/api/reports/storage-audit/export?status=dormant")
            self.assertEqual(csv_response.status_code, 200)
            self.assertIn("stdiagexample", csv_response.text)
            self.assertIn("flux-storage-audit.csv", csv_response.headers["content-disposition"])

            xlsx = client.get("/api/reports/storage-audit/export&format=xlsx".replace("&", "?", 1))
            self.assertEqual(xlsx.status_code, 200)
            book = load_workbook(BytesIO(xlsx.content))
            self.assertEqual(book["Data"].cell(row=1, column=1).value, "name")

    def test_report_says_so_before_the_first_run(self):
        from fastapi.testclient import TestClient

        from api.auth import AuthService
        from api.config import Settings
        from api.main import app

        app.state.auth = AuthService(Settings(auth_mode="mock", allow_mock_auth=True))
        client = TestClient(app, raise_server_exceptions=False)
        with patch("api.main.database", self.database):
            payload = client.get("/api/reports/storage-audit").json()
        self.assertEqual(payload["status"], "not_collected")
        self.assertIn("storage-audit", payload["message"])


if __name__ == "__main__":
    unittest.main()

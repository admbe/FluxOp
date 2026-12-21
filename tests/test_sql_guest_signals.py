"""SQL guest signals: ERRORLOG classification, host assembly, KQL shapes."""

import unittest
from datetime import datetime, timezone

from api import sql_guest_signals as guest
from api import sql_posture as posture
from api.disk_tiering_collector import ResourceGraphClient
from api.sql_posture_collector import ArmClient, PostureConfig, collect_extended
from tests.test_sql_posture import Credential, FakeAzure, SQL_DB, SQL_SERVER, SUB, VM_SQL01


class ErrorlogTests(unittest.TestCase):
    def test_io_stall(self):
        self.assertEqual(
            guest.classify_errorlog_message("SQL Server has encountered 2 occurrence(s) of I/O requests taking longer than 15 seconds"),
            "io_stall",
        )

    def test_deadlock(self):
        self.assertEqual(guest.classify_errorlog_message("Transaction was deadlocked on lock resources with another process and has been chosen as the deadlock victim"), "deadlock")

    def test_login_storm(self):
        self.assertEqual(guest.classify_errorlog_message("Login failed for user 'sa'. Reason: password did not match"), "login_storm")

    def test_backup_failure(self):
        self.assertEqual(guest.classify_errorlog_message("BACKUP failed to complete the command BACKUP DATABASE [erp]"), "backup_failure")

    def test_corruption(self):
        self.assertEqual(guest.classify_errorlog_message("DBCC CHECKDB found 2 consistency errors in database 'erp'"), "corruption")

    def test_noise_is_none(self):
        self.assertIsNone(guest.classify_errorlog_message("SQL Server is starting up"))
        self.assertIsNone(guest.classify_errorlog_message(""))

    def test_verdicts(self):
        rows = (
            [{"Host": "vm1", "RawMessage": "deadlock victim"} for _ in range(5)]
            + [{"Host": "vm2", "RawMessage": "I/O requests taking longer than 15 seconds"} for _ in range(3)]
            + [{"Host": "vm3", "RawMessage": "SQL Server is starting up"}]
        )
        result = guest.summarize_errorlog(rows)
        self.assertEqual(result["vm1"]["verdict"], "review")
        self.assertEqual(result["vm2"]["verdict"], "sick")
        self.assertEqual(result["vm3"]["verdict"], "quiet")


class HostAssemblyTests(unittest.TestCase):
    def test_missing_evidence_is_unavailable(self):
        now = datetime.now(timezone.utc)
        signals = guest.build_host_signals(
            ["/subscriptions/s/resourceGroups/r/providers/Microsoft.Compute/virtualMachines/VM1"],
            counter_rows=[], heartbeats={}, oom_hosts={}, errorlog={}, now=now,
        )
        self.assertEqual(len(signals), 1)
        item = signals[0]
        self.assertEqual(item["guestCounters"]["status"], "unavailable")
        self.assertEqual(item["heartbeat"]["status"], "silent")
        self.assertFalse(item["oom"]["vetoDownsize"])
        self.assertEqual(item["errorlog"]["status"], "unavailable")

    def test_oom_sets_veto(self):
        now = datetime.now(timezone.utc)
        host = "/vm/sql1"
        signals = guest.build_host_signals(
            [host],
            counter_rows=[{"Host": host, "Samples": 100, "Counters": ["User Connections"], "LastSeen": "x"}],
            heartbeats={host: "2026-09-01T00:00:00Z"},
            oom_hosts={host: {"OomHits": 2, "LastOom": "2026-09-01T00:00:00Z"}},
            errorlog={},
            now=now,
        )
        item = signals[0]
        self.assertTrue(item["oom"]["vetoDownsize"])
        self.assertEqual(item["guestCounters"]["status"], "covered")
        self.assertEqual(item["heartbeat"]["status"], "reporting")


class PostureExtensionTests(unittest.TestCase):
    def test_payg_flags_review(self):
        self.assertEqual(
            posture.evaluate_license_registration({"licenseType": "PAYG"}),
            [posture.FLAG_LICENSE_PAYG_REVIEW],
        )
        self.assertEqual(posture.evaluate_license_registration({"licenseType": "AHUB"}), [])
        self.assertEqual(
            posture.evaluate_license_registration({"properties": {"licenseType": "PAYG"}}),
            [posture.FLAG_LICENSE_PAYG_REVIEW],
        )

    def test_vm_disk_caching(self):
        findings = posture.evaluate_vm_disks(
            "/vm/sql1", "ReadWrite",
            [{"name": "data1", "lun": "0", "caching": "None"}, {"name": "data2", "lun": "1", "caching": "ReadOnly"}],
        )
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["flag"], posture.FLAG_DISK_CACHE_DATA)
        self.assertEqual(
            posture.evaluate_vm_disks("/vm/sql1", "None", []),
            [
                {
                    "vmId": "/vm/sql1", "disk": "os", "setting": "None",
                    "expected": "ReadWrite", "flag": posture.FLAG_DISK_CACHE_OS,
                }
            ],
        )

    def test_extended_absent_is_quiet(self):
        record = {"databases": [], "defenderState": None, "vaScansEnabled": None,
                  "failoverGroups": [], "productionLike": True}
        self.assertEqual(posture.evaluate_server_extended(record), [])

    def test_tde_and_defender_flag(self):
        record = {
            "databases": [
                {"name": "orders", "tdeStatus": "Disabled", "pitrDays": 20,
                 "longTermRetention": "P1Y", "zoneRedundant": False},
                {"name": "master", "tdeStatus": "Enabled", "pitrDays": 30,
                 "longTermRetention": None, "zoneRedundant": False},
            ],
            "defenderState": "Disabled",
            "vaScansEnabled": False,
            "failoverGroups": [],
            "productionLike": False,
        }
        flags = posture.evaluate_server_extended(record)
        self.assertIn(posture.FLAG_TDE_OFF, flags)
        self.assertIn(posture.FLAG_DEFENDER_OFF, flags)
        self.assertIn(posture.FLAG_VA_SCANS_OFF, flags)
        self.assertNotIn(posture.FLAG_BACKUP_PITR_SHORT, flags)
        self.assertNotIn(posture.FLAG_BACKUP_NO_LTR, flags)
        self.assertNotIn(posture.FLAG_HA_NO_DR, flags)

    def test_backup_and_ha_flag(self):
        record = {
            "databases": [{"name": "erp", "tdeStatus": "Enabled", "pitrDays": 3,
                           "longTermRetention": None, "zoneRedundant": False}],
            "defenderState": "Enabled",
            "vaScansEnabled": True,
            "failoverGroups": [],
            "productionLike": True,
        }
        flags = posture.evaluate_server_extended(record)
        self.assertIn(posture.FLAG_BACKUP_PITR_SHORT, flags)
        self.assertIn(posture.FLAG_BACKUP_NO_LTR, flags)
        self.assertIn(posture.FLAG_HA_NO_DR, flags)


class ExtendedCollectionTests(unittest.TestCase):
    def _clients(self, fake):
        return (
            ResourceGraphClient(Credential(), transport=fake),
            ArmClient(Credential(), transport=fake),
        )

    def test_empty_estate_succeeds_with_zero_rows(self):
        fake = FakeAzure()
        arg, arm = self._clients(fake)
        collection = collect_extended(
            arg, arm, [SUB], [SQL_SERVER], [VM_SQL01], config=PostureConfig()
        )
        self.assertEqual(collection.summary()["errors"], 0)
        self.assertEqual(collection.databases_by_server, {})

    def test_staged_license_tde_and_caching(self):
        reg_id = f"/subscriptions/{SUB}/resourceGroups/db-rg/providers/Microsoft.SqlVirtualMachine/sqlVirtualMachines/vm-sql-01"
        fake = FakeAzure(
            arg_extended=[
                {
                    "id": reg_id, "name": "vm-sql-01", "subscriptionId": SUB,
                    "licenseType": "PAYG", "sqlManagement": "Full",
                    "sqlVmResourceId": VM_SQL01,
                }
            ],
            arm_extended={
                (SQL_SERVER.lower(), "databases"): [
                    {"id": SQL_DB, "name": "orders-db",
                     "properties": {"earliestRestoreDate": "2026-09-10T00:00:00Z"}},
                ],
                (SQL_SERVER.lower(), "transparentdataencryption"): [],
                (SQL_SERVER.lower(), "securityalertpolicies"): [
                    {"name": "Default", "properties": {"state": "Disabled"}}
                ],
                (SQL_SERVER.lower(), "vulnerabilityassessments"): [
                    {"name": "Default", "properties": {"recurringScans": {"isEnabled": False}}}
                ],
                (SQL_SERVER.lower(), "failovergroups"): [],
            },
            vm_model={"properties": {"storageProfile": {
                "osDisk": {"caching": "ReadWrite"},
                "dataDisks": [{"name": "data1", "lun": 0, "caching": "None"}],
            }}},
        )
        arg, arm = self._clients(fake)
        collection = collect_extended(
            arg, arm, [SUB], [SQL_SERVER], [VM_SQL01], config=PostureConfig()
        )
        summary = collection.summary()
        self.assertEqual(summary["errors"], 0)
        self.assertEqual(len(collection.registrations), 1)
        self.assertEqual(
            posture.evaluate_license_registration(collection.registrations[0]),
            [posture.FLAG_LICENSE_PAYG_REVIEW],
        )
        dbs = collection.databases_by_server.get(SQL_SERVER.lower(), [])
        self.assertEqual(len(dbs), 1)
        protection = posture.database_protection(dbs[0])
        self.assertIsNotNone(protection["pitrDays"])
        self.assertGreaterEqual(protection["pitrDays"], 0)
        self.assertEqual(
            posture.defender_state(collection.defender_by_server.get(SQL_SERVER.lower())),
            "Disabled",
        )
        self.assertFalse(posture.va_scans_enabled(collection.va_by_server.get(SQL_SERVER.lower())))
        self.assertEqual(len(collection.vm_disk_findings), 1)
        self.assertEqual(collection.vm_disk_findings[0]["flag"], posture.FLAG_DISK_CACHE_DATA)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import json
import unittest

from api.knowledge.adapters.common import ExtractContext
from api.knowledge.adapters.sql import extract as extract_sql
from api.knowledge.identity import entity_id, normalize_arm_id
from api.knowledge.models import CONFIDENCE_EXACT, CONFIDENCE_RULE


SUB = "d338c41c-e62b-4742-a3fc-134b099c68a3"
RG = f"/subscriptions/{SUB}/resourceGroups/prod-internal-westus3-rg"
VM = f"{RG}/providers/Microsoft.Compute/virtualMachines/AZWAppSQL100"
OTHER_VM = f"{RG}/providers/Microsoft.Compute/virtualMachines/AZWAppSQL100-old"
DISK_0 = f"{RG}/providers/Microsoft.Compute/disks/azwappsql100_datadisk_0"
DISK_ORPHAN = f"{RG}/providers/Microsoft.Compute/disks/azwappsql100_datadisk_9"
NIC = f"{RG}/providers/Microsoft.Network/networkInterfaces/azwappsql100398"
REG = f"{RG}/providers/Microsoft.SqlVirtualMachine/SqlVirtualMachines/AZWAppSQL100"
PLAIN_VM = f"{RG}/providers/Microsoft.Compute/virtualMachines/webfront01"
NAME_ONLY_VM = f"{RG}/providers/Microsoft.Compute/virtualMachines/reportsql02"


def row(resource_id: str, resource_type: str, *, name: str = "", managed_by: str = "", raw: dict | None = None) -> dict:
    return {
        "resourceId": resource_id,
        "name": name or resource_id.rsplit("/", 1)[-1],
        "resourceType": resource_type,
        "subscriptionId": SUB,
        "subscriptionName": "Prod",
        "resourceGroup": "prod-internal-westus3-rg",
        "region": "westus3",
        "sku": "",
        "managedBy": managed_by,
        "tags": {},
        "raw_json": json.dumps(raw or {}),
    }


FIXTURE_ROWS = [
    row(VM, "microsoft.compute/virtualmachines", raw={"properties": {"storageProfile": {"imageReference": {"publisher": "MicrosoftSQLServer", "offer": "sql2019-ws2022", "sku": "standard"}}}}),
    row(OTHER_VM, "microsoft.compute/virtualmachines"),
    row(PLAIN_VM, "microsoft.compute/virtualmachines"),
    row(NAME_ONLY_VM, "microsoft.compute/virtualmachines"),
    # Disk attached by managedBy, with the VM id in a different case.
    row(DISK_0, "microsoft.compute/disks", managed_by=VM.upper()),
    # Disk named after the VM but attached to nothing: must not become an edge.
    row(DISK_ORPHAN, "microsoft.compute/disks"),
    row(NIC, "microsoft.network/networkinterfaces", raw={"properties": {"virtualMachine": {"id": VM}}}),
    row(REG, "microsoft.sqlvirtualmachine/sqlvirtualmachines", raw={"properties": {"virtualMachineResourceId": VM, "sqlImageOffer": "SQL2019-WS2022", "sqlImageSku": "Standard"}}),
]


class _NoTagsDatabase:
    def hand_tagged_resource_ids(self, key: str, value: str) -> set[str]:
        return set()


def _by_predicate(result, predicate):
    return [item for item in result.assertions if item.predicate == predicate]


def _eid(resource_id: str) -> str:
    return entity_id("t", "azure", normalize_arm_id(resource_id))


class SqlAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.context = ExtractContext(tenant_id="t", source_version="publication:1")
        self.result = extract_sql(_NoTagsDatabase(), self.context, rows=FIXTURE_ROWS)

    def test_attachments_come_from_arm_fields_only(self) -> None:
        attached = _by_predicate(self.result, "ATTACHED_TO")
        subjects = {item.subject_id: item for item in attached}
        self.assertIn(_eid(DISK_0), subjects)
        self.assertIn(_eid(NIC), subjects)
        self.assertNotIn(_eid(DISK_ORPHAN), subjects, "a disk named like the VM but unattached must not be linked")
        self.assertEqual(subjects[_eid(DISK_0)].object_id, _eid(VM))
        self.assertEqual(subjects[_eid(NIC)].object_id, _eid(VM))
        for item in attached:
            self.assertEqual(item.confidence_level, CONFIDENCE_EXACT)
            self.assertTrue(item.evidence_refs)
        self.assertIn("managedBy", subjects[_eid(DISK_0)].source_record)
        self.assertIn("properties.virtualMachine.id", subjects[_eid(NIC)].source_record)

    def test_registration_edge(self) -> None:
        registers = _by_predicate(self.result, "REGISTERS")
        self.assertEqual(len(registers), 1)
        self.assertEqual(registers[0].subject_id, _eid(REG))
        self.assertEqual(registers[0].object_id, _eid(VM))
        self.assertEqual(registers[0].confidence_level, CONFIDENCE_EXACT)

    def test_classification_keeps_classifier_signals(self) -> None:
        classified = {item.subject_id: item for item in _by_predicate(self.result, "CLASSIFIED_AS")}
        self.assertIn(_eid(VM), classified)
        self.assertIn(_eid(OTHER_VM), classified, "name contains sql")
        self.assertIn(_eid(NAME_ONLY_VM), classified)
        self.assertNotIn(_eid(PLAIN_VM), classified)
        strong = classified[_eid(VM)]
        self.assertEqual(strong.value, "workload=SQL")
        self.assertEqual(strong.confidence_level, CONFIDENCE_EXACT)
        self.assertIn("signal:registration", strong.confidence_reasons)
        self.assertIn("signal:image", strong.confidence_reasons)
        self.assertIn("signal:name", strong.confidence_reasons)
        weak = classified[_eid(NAME_ONLY_VM)]
        self.assertEqual(weak.confidence_level, CONFIDENCE_RULE)
        self.assertEqual(weak.confidence_reasons, ["signal:name"])

    def test_scopes_and_containment(self) -> None:
        types = {entity.entity_type for entity in self.result.entities}
        self.assertIn("scope", types)
        contains = _by_predicate(self.result, "CONTAINS")
        rg_id = _eid(RG)
        sub_id = _eid(f"/subscriptions/{SUB}")
        self.assertTrue(any(item.subject_id == rg_id and item.object_id == _eid(VM) for item in contains))
        self.assertTrue(any(item.subject_id == sub_id and item.object_id == rg_id for item in contains))

    def test_assertion_ids_are_stable_across_runs(self) -> None:
        again = extract_sql(_NoTagsDatabase(), ExtractContext(tenant_id="t", source_version="publication:2"), rows=FIXTURE_ROWS)
        self.assertEqual(
            sorted(item.assertion_id for item in self.result.assertions),
            sorted(item.assertion_id for item in again.assertions),
        )
        self.assertTrue(again.complete)

    def test_empty_inventory_is_not_a_complete_run(self) -> None:
        empty = extract_sql(_NoTagsDatabase(), ExtractContext(tenant_id="t", source_version="p"), rows=[])
        self.assertFalse(empty.complete)
        self.assertEqual(empty.assertions, [])


class _TagLookupFailsDatabase:
    def hand_tagged_resource_ids(self, key: str, value: str) -> set[str]:
        raise RuntimeError("virtual tag store offline")


class SqlAdapterTagFailureTests(unittest.TestCase):
    def test_failed_hand_tag_lookup_is_not_a_complete_run(self) -> None:
        result = extract_sql(_TagLookupFailsDatabase(), ExtractContext(tenant_id="t", source_version="p"), rows=FIXTURE_ROWS)
        self.assertFalse(result.complete, "a tag-only SQL VM would otherwise lose its CLASSIFIED_AS edge")
        self.assertTrue(any("hand-tagged" in warning for warning in result.warnings))
        self.assertTrue(_by_predicate(result, "CLASSIFIED_AS"), "the classifier still asserts what it can see")


class AvdAdapterProfileSourceTests(unittest.TestCase):
    """A failed or partial profile-shares read must not close profile claims."""

    POOL = "/subscriptions/s1/resourcegroups/vdi/providers/microsoft.desktopvirtualization/hostpools/a"
    ACCOUNT = "/subscriptions/s1/resourcegroups/vdi/providers/microsoft.storage/storageaccounts/fslogixa"

    def _extract(self, profile_shares):
        from unittest.mock import patch

        from api import avd
        from api.knowledge.adapters import avd as avd_adapter

        inventory = {avd.KIND_HOST_POOL: [{"resourceId": self.POOL, "name": "a"}], avd.KIND_SESSION_HOST: []}
        patches = [
            patch.object(avd_adapter.store, "latest_inventory_run", return_value={"runId": "r", "status": "succeeded"}),
            patch.object(avd_adapter.store, "load_inventory", return_value=inventory),
            patch.object(avd_adapter.avd_estate, "_tag_values", return_value={}),
        ]
        if isinstance(profile_shares, Exception):
            patches.append(patch.object(avd_adapter.store, "load_profile_shares", side_effect=profile_shares))
        else:
            patches.append(patch.object(avd_adapter.store, "load_profile_shares", return_value=profile_shares))
        for item in patches:
            item.start()
        try:
            return avd_adapter.extract(object(), ExtractContext(tenant_id="t", source_version="p")), avd_adapter
        finally:
            for item in patches:
                item.stop()

    def _share(self):
        return {"accountId": self.ACCOUNT, "accountName": "fslogixa", "shareName": "profiles", "location": "westus3",
                "resourceGroup": "vdi", "subscriptionId": "s1", "provisionedGib": 100, "usedGib": 10, "tags": {}}

    def test_read_failure_drops_profile_source(self) -> None:
        result, adapter = self._extract(RuntimeError("duckdb locked"))
        self.assertTrue(result.complete, "inventory claims can still close")
        self.assertNotIn(adapter.SOURCE_PROFILE, result.authoritative_systems())
        self.assertIn(adapter.SOURCE_INVENTORY, result.authoritative_systems())

    def test_no_share_run_drops_profile_source(self) -> None:
        result, adapter = self._extract(([], None))
        self.assertNotIn(adapter.SOURCE_PROFILE, result.authoritative_systems())

    def test_partial_share_run_is_incomplete(self) -> None:
        result, adapter = self._extract(([self._share()], {"runId": "s", "status": "partial"}))
        self.assertFalse(result.complete)

    def test_succeeded_share_run_stays_authoritative(self) -> None:
        result, adapter = self._extract(([self._share()], {"runId": "s", "status": "succeeded"}))
        self.assertTrue(result.complete)
        self.assertIn(adapter.SOURCE_PROFILE, result.authoritative_systems())


if __name__ == "__main__":
    unittest.main()

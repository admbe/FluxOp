from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

import duckdb

from api.knowledge.adapters.common import ExtractContext
from api.knowledge.authorization import Scope
from api.knowledge.identity import entity_id, normalize_arm_id
from api.knowledge.models import AdapterResult
from api.knowledge.service import KnowledgeService, NotFound
from api.knowledge.store import KnowledgeStore

TENANT = "t"
S1 = "/subscriptions/s1"
S2 = "/subscriptions/s2"
VM = f"{S1}/resourceGroups/rg1/providers/Microsoft.Compute/virtualMachines/vm1"
DISK = f"{S1}/resourceGroups/rg1/providers/Microsoft.Compute/disks/vm1-os"
FOREIGN_DISK = f"{S2}/resourceGroups/rg2/providers/Microsoft.Compute/disks/shared"
FOREIGN_VM = f"{S2}/resourceGroups/rg2/providers/Microsoft.Compute/virtualMachines/vm9"


def _eid(resource_id: str) -> str:
    return entity_id(TENANT, "azure", normalize_arm_id(resource_id))


class _CostDatabase:
    """Just enough of FluxDatabase for the VM cost path: a costs_current table."""

    def __init__(self) -> None:
        self.connection = duckdb.connect(":memory:")
        self.connection.execute(
            "CREATE TABLE costs_current (resource_id VARCHAR, cost_type VARCHAR, currency VARCHAR, amount DOUBLE, period_start DATE, period_end DATE)"
        )
        self.connection.executemany(
            "INSERT INTO costs_current VALUES (?, ?, ?, ?, ?, ?)",
            [
                (VM.upper(), "ActualCost", "USD", 100.0, "2026-09-01", "2026-09-18"),
                (VM.upper(), "AmortizedCost", "USD", 90.0, "2026-09-01", "2026-09-18"),
                (DISK, "ActualCost", "USD", 10.0, "2026-09-01", "2026-09-18"),
                (DISK, "AmortizedCost", "USD", 10.0, "2026-09-01", "2026-09-18"),
                (FOREIGN_DISK, "ActualCost", "USD", 999.0, "2026-09-01", "2026-09-18"),
            ],
        )

    class _Conn:
        def __init__(self, connection):
            self.connection = connection

        def __enter__(self):
            return self.connection

        def __exit__(self, *args):
            return False

    def connect(self, read_only: bool = False):
        return self._Conn(self.connection)


def _fixture() -> AdapterResult:
    context = ExtractContext(tenant_id=TENANT, source_version="p1")
    result = AdapterResult(adapter="fixture", adapter_version="1", source_version="p1")
    vm = context.resource_entity(VM, name="vm1", resource_type="microsoft.compute/virtualmachines")
    disk = context.resource_entity(DISK, name="vm1-os", resource_type="microsoft.compute/disks")
    foreign_disk = context.resource_entity(FOREIGN_DISK, name="shared", resource_type="microsoft.compute/disks")
    context.resource_entity(FOREIGN_VM, name="vm9", resource_type="microsoft.compute/virtualmachines")
    assert vm and disk and foreign_disk
    evidence = context.evidence("resources_current", f"resource_id={disk.normalized_id}", summary={"resourceType": "disk"})
    result.assertions.extend(context.contains(vm, source_system="resources_current", evidence_ids=[evidence]))
    result.assertions.append(
        context.assert_edge(disk.entity_id, "ATTACHED_TO", vm.entity_id, source_system="resources_current", source_record=f"{DISK}#managedBy", method_version="fixture@1", evidence_ids=[evidence])
    )
    # A disk in another subscription attached to vm1: visible only when s2 is in scope.
    result.assertions.append(
        context.assert_edge(foreign_disk.entity_id, "ATTACHED_TO", vm.entity_id, source_system="resources_current", source_record=f"{FOREIGN_DISK}#managedBy", method_version="fixture@1", evidence_ids=[evidence])
    )
    result.assertions.append(
        context.assert_edge(vm.entity_id, "CLASSIFIED_AS", "", value="workload=SQL", source_system="resources_current", source_record=VM, method_version="sql_workloads.classify_vm@v1", confidence_reasons=["signal:name"], evidence_ids=[evidence])
    )
    result.entities = context.entities()
    result.evidence = context.evidence_refs()
    return result


class KnowledgeServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = KnowledgeStore(database_url="", duckdb_path=Path(self.temp.name) / "k.duckdb", pool_size=1)
        self.store.init()
        self.store.apply(TENANT, [_fixture()], publication_id="p1")
        self.service = KnowledgeService(self.store, _CostDatabase(), tenant_id=TENANT)
        self.all = Scope(TENANT, None)
        self.s1_only = Scope(TENANT, frozenset({"s1"}))
        self.none = Scope(TENANT, frozenset())

    def tearDown(self) -> None:
        self.store.close()
        self.temp.cleanup()

    def test_resolve_by_arm_id_any_case(self) -> None:
        view = self.service.get_entity(VM.upper(), self.all)
        self.assertEqual(view["entity"]["entityId"], _eid(VM))
        self.assertEqual(view["classifications"][0]["value"], "workload=SQL")
        self.assertEqual(view["relationshipCounts"], {"outgoing": 0, "incoming": 3})

    def test_neighbors_have_provenance_and_readable_labels(self) -> None:
        view = self.service.get_neighbors(VM, self.all, predicates=["ATTACHED_TO"])
        self.assertEqual(view["total"], 2)
        edge = next(item for item in view["edges"] if item["other"]["displayName"] == "vm1-os")
        self.assertEqual(edge["direction"], "in")
        self.assertEqual(edge["label"], "has attached")
        self.assertEqual(edge["readable"], "vm1-os is attached to vm1")
        self.assertEqual(edge["confidenceLevel"], "exact")
        self.assertEqual(edge["sourceRecord"], f"{DISK}#managedBy")
        self.assertTrue(edge["evidenceRefs"])
        self.assertIn("dependencies", view["coverage"])

    def test_scope_hides_foreign_neighbors_and_counts_them(self) -> None:
        view = self.service.get_neighbors(VM, self.s1_only, predicates=["ATTACHED_TO"])
        self.assertEqual([item["other"]["displayName"] for item in view["edges"]], ["vm1-os"])
        self.assertEqual(view["hiddenByScope"], 1)

    def test_out_of_scope_root_is_not_found_not_forbidden(self) -> None:
        with self.assertRaises(NotFound):
            self.service.get_entity(FOREIGN_VM, self.s1_only)
        with self.assertRaises(NotFound):
            self.service.get_entity(VM, self.none)

    def test_search_filters_by_scope(self) -> None:
        self.assertEqual({item["displayName"] for item in self.service.search_entities("vm", self.all)["items"]}, {"vm1", "vm1-os", "vm9"})
        self.assertEqual({item["displayName"] for item in self.service.search_entities("vm", self.s1_only)["items"]}, {"vm1", "vm1-os"})

    def test_explain_relationship_returns_history_and_evidence(self) -> None:
        edge = self.service.get_neighbors(DISK, self.all, predicates=["ATTACHED_TO"])["edges"][0]
        explanation = self.service.explain_relationship(edge["assertionId"], self.all)
        self.assertEqual(explanation["readable"], "vm1-os is attached to vm1")
        self.assertEqual(len(explanation["history"]), 1)
        self.assertEqual(explanation["evidence"][0]["sourceSystem"], "resources_current")
        self.assertEqual(explanation["assertion"]["methodVersion"], "fixture@1")
        with self.assertRaises(NotFound):
            self.service.explain_relationship(edge["assertionId"], self.none)

    def test_vm_cost_sums_once_per_canonical_id_and_respects_scope(self) -> None:
        view = self.service.get_cost_context(VM, self.all)
        by_type = {item["costType"]: item["amount"] for item in view["cost"]["byType"]}
        self.assertEqual(by_type, {"ActualCost": 1109.0, "AmortizedCost": 100.0})
        self.assertEqual(view["coverage"]["financial"], "complete")
        self.assertEqual(view["self"]["amounts"], {"ActualCost": 100.0, "AmortizedCost": 90.0})
        included = {item["entity"]["displayName"]: item["amounts"] for item in view["included"]}
        self.assertEqual(included["vm1-os"], {"ActualCost": 10.0, "AmortizedCost": 10.0})
        self.assertEqual(included["shared"], {"ActualCost": 999.0})
        self.assertFalse(view["cost"]["mixedCurrency"])
        scoped = self.service.get_cost_context(VM, self.s1_only)
        scoped_by_type = {item["costType"]: item["amount"] for item in scoped["cost"]["byType"]}
        self.assertEqual(scoped_by_type, {"ActualCost": 110.0, "AmortizedCost": 100.0})
        self.assertEqual(scoped["hiddenByScope"], 1)

    def test_status_reports_generation(self) -> None:
        status = self.service.status()
        self.assertEqual(status["backend"], "duckdb")
        self.assertEqual(status["publication"], "p1")
        self.assertEqual(status["counts"]["activeAssertions"], 5)


if __name__ == "__main__":
    unittest.main()

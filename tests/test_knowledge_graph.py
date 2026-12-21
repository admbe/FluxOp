"""Workstream 3: bounded graph views, saved views, assistant tools."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from api.knowledge.adapters.common import ExtractContext
from api.knowledge.authorization import Scope
from api.knowledge.graph import GraphViewSpec, InvalidView, MAX_EDGES, MAX_NODES, build_graph_view
from api.knowledge.identity import entity_id, normalize_arm_id
from api.knowledge.models import AdapterResult
from api.knowledge.service import Conflict, Forbidden, KnowledgeService, NotFound
from api.knowledge.store import KnowledgeStore

TENANT = "t"
SUB = "/subscriptions/s1"
HUB = f"{SUB}/resourceGroups/shared/providers/Microsoft.Storage/storageAccounts/hub"
POOL = f"{SUB}/resourceGroups/vdi/providers/Microsoft.DesktopVirtualization/hostPools/pool"
FOREIGN_POOL = "/subscriptions/s2/resourceGroups/vdi/providers/Microsoft.DesktopVirtualization/hostPools/foreign"


def _vm(i: int, sub: str = SUB) -> str:
    return f"{sub}/resourceGroups/rg{i % 3}/providers/Microsoft.Compute/virtualMachines/vm{i}"


def _eid(resource_id: str) -> str:
    return entity_id(TENANT, "azure", normalize_arm_id(resource_id))


def _estate(n_vms: int = 150) -> AdapterResult:
    """One pool with n VMs, each with a disk; every VM uses one hub; a cycle
    between two VMs' disks; one foreign-subscription pool a VM belongs to."""
    context = ExtractContext(tenant_id=TENANT, source_version="p")
    result = AdapterResult(adapter="f", adapter_version="1", source_version="p")
    pool = context.resource_entity(POOL, name="pool", resource_type="microsoft.desktopvirtualization/hostpools")
    hub = context.resource_entity(HUB, name="hub", resource_type="microsoft.storage/storageaccounts")
    foreign = context.resource_entity(FOREIGN_POOL, name="foreign", resource_type="microsoft.desktopvirtualization/hostpools")
    disks = []
    for i in range(n_vms):
        vm = context.resource_entity(_vm(i), name=f"vm{i}", resource_type="microsoft.compute/virtualmachines")
        disk = context.resource_entity(_vm(i).replace("virtualMachines", "disks").replace(f"vm{i}", f"vm{i}-os"), name=f"vm{i}-os", resource_type="microsoft.compute/disks")
        disks.append(disk)
        ev = context.evidence("resources_current", f"resource_id={vm.normalized_id}")
        result.assertions.extend(context.contains(vm, source_system="resources_current", evidence_ids=[ev]))
        result.assertions.append(context.assert_edge(disk.entity_id, "ATTACHED_TO", vm.entity_id, source_system="resources_current", source_record="managedBy", method_version="f@1", evidence_ids=[ev]))
        target = foreign if i == 0 else pool
        result.assertions.append(context.assert_edge(vm.entity_id, "MEMBER_OF", target.entity_id, source_system="avd_inventory", source_record="register", method_version="f@1", evidence_ids=[ev]))
        result.assertions.append(context.assert_edge(vm.entity_id, "USES", hub.entity_id, source_system="x", source_record="x", method_version="f@1", evidence_ids=[ev]))
        if i % 10 == 0:
            result.assertions.append(context.assert_edge(vm.entity_id, "CLASSIFIED_AS", "", value="workload=SQL", source_system="resources_current", source_record="x", method_version="f@1", evidence_ids=[ev], assertion_kind="inferred"))
    result.entities = context.entities()
    result.evidence = context.evidence_refs()
    return result


class GraphViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temp = tempfile.TemporaryDirectory()
        cls.store = KnowledgeStore(database_url="", duckdb_path=Path(cls.temp.name) / "k.duckdb", pool_size=1)
        cls.store.init()
        cls.store.apply(TENANT, [_estate()], publication_id="p")
        cls.service = KnowledgeService(cls.store, None, tenant_id=TENANT, cache_ttl_seconds=0)
        cls.all = Scope(TENANT, None, actor="me@example.com")
        cls.s1 = Scope(TENANT, frozenset({"s1"}), actor="me@example.com")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.store.close()
        cls.temp.cleanup()

    def test_spec_validation(self) -> None:
        for bad in (
            {}, {"roots": []}, {"roots": ["x"] * 11}, {"roots": ["x"], "mode": "flow"}, {"roots": ["x"], "predicates": ["FLOWS_TO"]},
            {"roots": ["x"], "direction": "sideways"}, {"roots": ["x"], "depth": 5}, {"roots": ["x"], "depth": 0},
            {"roots": ["x"], "limit": {"nodes": 1000}}, {"roots": ["x"], "time": {"knownAt": "yesterday"}},
            {"roots": ["x"], "filters": {"entityTypes": "vm"}},
        ):
            with self.assertRaises(InvalidView, msg=str(bad)):
                GraphViewSpec.parse(bad)
        spec = GraphViewSpec.parse({"roots": [POOL], "mode": "dependencies"})
        self.assertEqual(spec.direction, "in")
        self.assertIn("MEMBER_OF", spec.predicates)
        self.assertEqual(spec.depth, 2)
        self.assertEqual(spec.effective()["limit"], {"nodes": MAX_NODES, "edges": MAX_EDGES})

    def test_neighborhood_is_bounded_and_grouped(self) -> None:
        view = self.service.build_view({"roots": [POOL], "mode": "dependencies", "depth": 2}, self.all)
        self.assertLessEqual(view["counts"]["nodes"], MAX_NODES)
        self.assertLessEqual(view["counts"]["edges"], MAX_EDGES)
        self.assertTrue(view["truncated"])
        self.assertIn("nodes", view["truncatedBy"])
        self.assertFalse(view["complete"])
        grouped = {group["entityType"]: group["count"] for group in view["groups"]}
        self.assertGreater(sum(grouped.values()), 0, "overflow is folded into groups, never silently dropped")
        self.assertEqual(view["roots"], [_eid(POOL)])
        self.assertEqual(view["nodes"][0]["entityId"], _eid(POOL))
        self.assertTrue(all(node["depth"] <= 2 for node in view["nodes"]))
        self.assertIn("viewHash", view)
        self.assertEqual(view["legend"]["confidence"], "evidence class on each edge, never a probability")

    def test_small_neighborhood_is_complete_and_deterministic(self) -> None:
        payload = {"roots": [_vm(5)], "mode": "neighborhood", "depth": 1}
        first = self.service.build_view(payload, self.all)
        second = self.service.build_view(payload, self.all)
        self.assertTrue(first["complete"])
        self.assertEqual([n["entityId"] for n in first["nodes"]], [n["entityId"] for n in second["nodes"]])
        self.assertEqual(first["viewHash"], second["viewHash"])
        names = {n["displayName"] for n in first["nodes"]}
        self.assertEqual(names, {"vm5", "vm5-os", "pool", "hub"})
        edge_kinds = {e["predicate"] for e in first["edges"]}
        self.assertEqual(edge_kinds, {"ATTACHED_TO", "MEMBER_OF", "USES"})
        sql = next(n for n in first["nodes"] if n["displayName"] == "vm5")
        self.assertEqual(sql["classifications"], [])
        with_class = self.service.build_view({"roots": [_vm(10)], "depth": 1}, self.all)
        self.assertEqual(next(n for n in with_class["nodes"] if n["displayName"] == "vm10")["classifications"][0]["value"], "workload=SQL")

    def test_hub_fan_out_is_capped_not_expanded(self) -> None:
        view = self.service.build_view({"roots": [HUB], "mode": "neighborhood", "depth": 1, "limit": {"nodes": 20, "edges": 20}}, self.all)
        self.assertEqual(view["counts"]["nodes"], 20)
        self.assertLessEqual(view["counts"]["edges"], 20)
        self.assertTrue(view["truncated"])

    def test_forbidden_intermediate_is_neither_shown_nor_traversed(self) -> None:
        view = self.service.build_view({"roots": [_vm(0)], "mode": "neighborhood", "depth": 2}, self.s1)
        ids = {n["entityId"] for n in view["nodes"]}
        self.assertNotIn(_eid(FOREIGN_POOL), ids)
        self.assertEqual(view["counts"]["hiddenByScope"], 1)
        with self.assertRaises(NotFound):
            self.service.build_view({"roots": [FOREIGN_POOL]}, self.s1)

    def test_entity_type_filter(self) -> None:
        view = self.service.build_view({"roots": [_vm(3)], "depth": 1, "filters": {"entityTypes": ["disk"]}}, self.all)
        self.assertEqual({n["entityType"] for n in view["nodes"]}, {"vm", "disk"})

    def test_cycle_does_not_loop(self) -> None:
        # Add a cycle disk->vm->disk via USES both ways and expand deeply.
        context = ExtractContext(tenant_id=TENANT, source_version="p2")
        extra = AdapterResult(adapter="cycle", adapter_version="1", source_version="p2")
        a = context.resource_entity(_vm(1), name="vm1", resource_type="microsoft.compute/virtualmachines")
        b = context.resource_entity(_vm(2), name="vm2", resource_type="microsoft.compute/virtualmachines")
        extra.assertions.append(context.assert_edge(a.entity_id, "USES", b.entity_id, source_system="cycle", source_record="x", method_version="f@1"))
        extra.assertions.append(context.assert_edge(b.entity_id, "USES", a.entity_id, source_system="cycle", source_record="x", method_version="f@1"))
        extra.entities = context.entities()
        self.store.apply(TENANT, [extra], publication_id="p2")
        view = self.service.build_view({"roots": [_vm(1)], "predicates": ["USES"], "direction": "out", "depth": 4}, self.all)
        self.assertEqual({n["displayName"] for n in view["nodes"]}, {"vm1", "vm2", "hub"})
        self.assertTrue(view["complete"])


class SavedViewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = KnowledgeStore(database_url="", duckdb_path=Path(self.temp.name) / "k.duckdb", pool_size=1)
        self.store.init()
        self.store.apply(TENANT, [_estate(5)], publication_id="p")
        self.service = KnowledgeService(self.store, None, tenant_id=TENANT, cache_ttl_seconds=0)
        self.me = Scope(TENANT, None, actor="me@example.com")
        self.other = Scope(TENANT, None, actor="other@example.com")

    def tearDown(self) -> None:
        self.store.close()
        self.temp.cleanup()

    def test_save_list_update_share_delete(self) -> None:
        saved = self.service.save_view(self.me, name="Pool membership", spec={"roots": [POOL], "mode": "dependencies"}, notes="why")
        self.assertEqual(saved["version"], 1)
        self.assertEqual(saved["spec"]["direction"], "in", "the stored spec is the effective one")
        self.assertEqual([v["name"] for v in self.service.saved_views(self.me)["items"]], ["Pool membership"])
        self.assertEqual(self.service.saved_views(self.other)["items"], [], "private by default")
        with self.assertRaises(Forbidden):
            self.service.save_view(self.other, name="x", spec=saved["spec"], view_id=saved["viewId"])
        with self.assertRaises(Conflict):
            self.service.save_view(self.me, name="x", spec=saved["spec"], view_id=saved["viewId"], expected_version=7)
        updated = self.service.save_view(self.me, name="Pool membership (shared)", spec=saved["spec"], view_id=saved["viewId"], expected_version=1, shared=True)
        self.assertEqual(updated["version"], 2)
        self.assertEqual([v["name"] for v in self.service.saved_views(self.other)["items"]], ["Pool membership (shared)"])
        self.assertEqual(self.service.get_view(saved["viewId"], self.other)["view"]["viewId"], saved["viewId"])
        with self.assertRaises(Forbidden):
            self.service.delete_view(saved["viewId"], self.other)
        self.assertEqual(self.service.delete_view(saved["viewId"], self.me)["deleted"], saved["viewId"])
        with self.assertRaises(NotFound):
            self.service.get_view(saved["viewId"], self.me)

    def test_invalid_or_invisible_spec_is_refused(self) -> None:
        with self.assertRaises(InvalidView):
            self.service.save_view(self.me, name="x", spec={"roots": [POOL], "depth": 9})
        with self.assertRaises(NotFound):
            self.service.save_view(Scope(TENANT, frozenset({"s2"}), actor="me"), name="x", spec={"roots": [POOL]})
        with self.assertRaises(ValueError):
            self.service.save_view(self.me, name="  ", spec={"roots": [POOL]})


class AssistantToolTests(unittest.TestCase):
    """The assistant's knowledge tools go through the same service and scope."""

    def setUp(self) -> None:
        from api import knowledge_routes
        from api.config import Settings
        from api.intelligence_assistant import GovernedToolExecutor, KNOWLEDGE_TOOL_NAMES, knowledge_tool_definitions

        self.temp = tempfile.TemporaryDirectory()
        self.settings = Settings(knowledge_enabled=True, knowledge_database_url="", knowledge_duckdb_path=Path(self.temp.name) / "k.duckdb")
        knowledge_routes.reset_service()
        self.patches = [patch("api.main.settings", self.settings), patch("api.main.database", None)]
        for item in self.patches:
            item.start()
        store = knowledge_routes.service().store
        store.apply("default", [_estate_for("default")], publication_id="p")
        self.executor = GovernedToolExecutor(database=None, settings=self.settings)
        self.names = KNOWLEDGE_TOOL_NAMES
        self.definitions = knowledge_tool_definitions
        self.reader = {"permissions": {"canRead": True, "canManageIntegrations": False}, "user": {"email": "r@example.com"}}

    def tearDown(self) -> None:
        from api import knowledge_routes

        for item in self.patches:
            item.stop()
        knowledge_routes.reset_service()
        self.temp.cleanup()

    def test_tools_are_offered_only_when_enabled(self) -> None:
        with patch("api.config.settings", self.settings):
            self.assertEqual({d["function"]["name"] for d in self.definitions()}, self.names)
        with patch("api.config.settings", type(self.settings)(knowledge_enabled=False)):
            self.assertEqual(self.definitions(), [])

    def test_tool_answers_match_the_service_and_are_not_cached(self) -> None:
        result, cached = self.executor.execute_with_metadata("get_entity_neighbors", {"entityId": POOL, "predicates": ["member_of"]}, self.reader)
        self.assertFalse(cached)
        self.assertEqual(result["total"], 4)
        again, cached = self.executor.execute_with_metadata("get_entity_neighbors", {"entityId": POOL, "predicates": ["member_of"]}, self.reader)
        self.assertFalse(cached, "knowledge tools never use the name+arguments cache")
        explained, _ = self.executor.execute_with_metadata("explain_relationship", {"assertionId": result["edges"][0]["assertionId"]}, self.reader)
        self.assertIn("readable", explained)
        view, _ = self.executor.execute_with_metadata("build_graph_view", {"roots": [POOL], "mode": "dependencies"}, self.reader)
        self.assertEqual(view["uiIntent"]["kind"], "preview_view")
        self.assertEqual(view["uiIntent"]["spec"]["roots"], [POOL])
        missing, _ = self.executor.execute_with_metadata("get_entity", {"entityId": "/subscriptions/nope/resourceGroups/x/providers/Microsoft.Compute/virtualMachines/nope"}, self.reader)
        self.assertIn("error", missing)
        bad, _ = self.executor.execute_with_metadata("build_graph_view", {"roots": [POOL], "mode": "flow"}, self.reader)
        self.assertIn("error", bad)

    def test_scope_comes_from_the_session_not_the_arguments(self) -> None:
        no_read = {"permissions": {"canRead": False}, "user": {"email": "x"}}
        result, _ = self.executor.execute_with_metadata("get_entity", {"entityId": POOL, "scope": "all"}, no_read)
        self.assertIn("error", result)


def _estate_for(tenant: str) -> AdapterResult:
    global TENANT
    saved = TENANT
    TENANT = tenant
    try:
        return _estate(5)
    finally:
        TENANT = saved


if __name__ == "__main__":
    unittest.main()

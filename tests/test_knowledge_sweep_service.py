"""Regression tests for the knowledge-service defect sweep: scope on pool cost
and unattributed AVD spend, prerequisite safety, review ordering and
override reversal, graph-view bounds, materialize exit codes, route bounds.
DuckDB always; PostgreSQL too when FLUX_TEST_POSTGRES_URL is set."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from api.knowledge import graph as graph_module
from api.knowledge import service as service_module
from api.knowledge.adapters.common import ExtractContext
from api.knowledge.authorization import Scope
from api.knowledge.identity import entity_id, normalize_arm_id
from api.knowledge.models import AdapterResult
from api.knowledge.service import Conflict, KnowledgeService, NotFound
from api.knowledge.store import KnowledgeStore

POSTGRES_URL = os.getenv("FLUX_TEST_POSTGRES_URL", "").strip()
TENANT = "t"
POOL = "/subscriptions/s1/resourceGroups/vdi/providers/Microsoft.DesktopVirtualization/hostPools/pool"
HOST_S1 = "/subscriptions/s1/resourceGroups/vdi/providers/Microsoft.Compute/virtualMachines/host1"
HOST_S2 = "/subscriptions/s2/resourceGroups/vdi/providers/Microsoft.Compute/virtualMachines/host2"
HOST_GHOST = "/subscriptions/s1/resourceGroups/vdi/providers/Microsoft.Compute/virtualMachines/ghost"
PROFILES_S1 = "/subscriptions/s1/resourceGroups/vdi/providers/Microsoft.Storage/storageAccounts/profiles1"
PROFILES_S2 = "/subscriptions/s2/resourceGroups/vdi/providers/Microsoft.Storage/storageAccounts/profiles2"
NIC_S1 = "/subscriptions/s1/resourceGroups/vdi/providers/Microsoft.Network/networkInterfaces/nic1"
NIC_S2 = "/subscriptions/s2/resourceGroups/vdi/providers/Microsoft.Network/networkInterfaces/nic2"
GONE_S1 = "/subscriptions/s1/resourceGroups/vdi/providers/Microsoft.Network/publicIPAddresses/gone1"
GONE_S2 = "/subscriptions/s2/resourceGroups/vdi/providers/Microsoft.Network/publicIPAddresses/gone2"
VM1 = "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.Compute/virtualMachines/vm1"
VM2 = "/subscriptions/s2/resourceGroups/rg2/providers/Microsoft.Compute/virtualMachines/vm2"


def _eid(resource_id: str) -> str:
    return entity_id(TENANT, "azure", normalize_arm_id(resource_id))


def _estate(version: str = "p") -> AdapterResult:
    context = ExtractContext(tenant_id=TENANT, source_version=version)
    result = AdapterResult(adapter="fixture", adapter_version="1", source_version=version)
    pool = context.resource_entity(POOL, name="pool", resource_type="microsoft.desktopvirtualization/hostpools")
    for host in (HOST_S1, HOST_S2):
        vm = context.resource_entity(host, name=host.rsplit("/", 1)[1], resource_type="microsoft.compute/virtualmachines")
        result.assertions.append(context.assert_edge(vm.entity_id, "MEMBER_OF", pool.entity_id, source_system="avd_inventory", source_record="register", method_version="f@1"))
    # A registered host the store has no entity for: an unresolved stub.
    result.assertions.append(context.assert_edge(_eid(HOST_GHOST), "MEMBER_OF", pool.entity_id, source_system="avd_inventory", source_record="register", method_version="f@1"))
    for account in (PROFILES_S1, PROFILES_S2):
        storage = context.resource_entity(account, name=account.rsplit("/", 1)[1], resource_type="microsoft.storage/storageaccounts")
        result.assertions.append(context.assert_edge(pool.entity_id, "USES", storage.entity_id, source_system="avd_profile", source_record="tag", method_version="f@1"))
    for nic in (NIC_S1, NIC_S2):
        context.resource_entity(nic, name=nic.rsplit("/", 1)[1], resource_type="microsoft.network/networkinterfaces")
    for vm_id, name in ((VM1, "vm1"), (VM2, "vm2")):
        vm = context.resource_entity(vm_id, name=name, resource_type="microsoft.compute/virtualmachines")
        result.assertions.append(context.assert_edge(vm.entity_id, "CLASSIFIED_AS", "", value="workload=SQL", source_system="resources_current", source_record=vm_id, method_version="sql@1", assertion_kind="inferred"))
    result.entities = context.entities()
    return result


class _TagDatabase:
    """The three virtual-tag service calls the review path uses, with the real
    table's shape: one row per (resource, key), manual beats imported."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict] = {}
        self.clock = 0

    def _tick(self) -> str:
        self.clock += 1
        return f"2026-09-23T00:00:{self.clock:02d}+00:00"

    def set(self, resource_id: str, key: str, value: str, source: str, note: str = "") -> None:
        self.rows[(resource_id.lower(), key)] = {"tagKey": key, "tagValue": value, "source": source, "note": note, "updatedBy": "x", "updatedAt": self._tick()}

    def virtual_tag_overrides_for(self, resource_ids):
        out: dict[str, list] = {}
        for (rid, _), row in self.rows.items():
            if rid in {item.lower() for item in resource_ids}:
                out.setdefault(rid, []).append(dict(row))
        return out

    def import_virtual_tag_overrides(self, overrides, actor):
        for item in overrides:
            self.set(item["resourceId"], item["tagKey"], item["tagValue"], item.get("source") or "imported", item.get("note") or "")
        return {"applied": len(overrides), "previous": []}

    def rollback_virtual_tag_overrides(self, previous, actor):
        restored = conflicts = 0
        for item in previous:
            key = (item["resourceId"].lower(), item["tagKey"])
            current = self.rows.get(key)
            if item.get("expectedValue") is not None and (current is None or current["tagValue"] != item["expectedValue"]):
                conflicts += 1
                continue
            if item.get("previousValue") is None:
                self.rows.pop(key, None)
            elif current is not None:
                self.set(item["resourceId"], item["tagKey"], item["previousValue"], item.get("previousSource") or "imported", "Restored by governed virtual-tag rollback")
            restored += 1
        return {"restored": restored, "skipped": 0, "conflicts": conflicts}


class SweepDuckDBTests(unittest.TestCase):
    def make_store(self) -> KnowledgeStore:
        return KnowledgeStore(database_url="", duckdb_path=Path(self.temp.name) / "k.duckdb", pool_size=2)

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = self.make_store()
        self.store.init()
        self.store.apply(TENANT, [_estate()], publication_id="p1")
        self.tags = _TagDatabase()
        self.service = KnowledgeService(self.store, self.tags, tenant_id=TENANT, cache_ttl_seconds=0)
        self.all = Scope(TENANT, None, actor="admin@example.com")
        self.s1 = Scope(TENANT, frozenset({"s1"}), actor="admin@example.com")

    def tearDown(self) -> None:
        self.store.close()
        self.temp.cleanup()

    # --- defect 1: pool cost ---------------------------------------------------

    def _cost_detail(self, database, filters):
        pool = normalize_arm_id(POOL)
        payload = {"status": "ok", "currency": "USD", "limitations": [],
                   "hostPools": [{"id": pool, "amortizedCost": 900.0, "actualCost": 880.0, "storageCost": 100.0, "monthlyCost": 910.0}]}
        detail = {"startDay": "2026-08-24", "endDay": "2026-09-22",
                  "vmPool": {normalize_arm_id(HOST_S1): pool, normalize_arm_id(HOST_S2): pool}}
        return payload, detail

    def test_pool_cost_hides_out_of_scope_members_and_storage(self) -> None:
        with patch.object(service_module.avd_cost, "build_cost_detail", self._cost_detail):
            narrow = self.service.get_cost_context(POOL, self.s1)
            wide = self.service.get_cost_context(POOL, self.all)
        listed = [item["entity"]["entityId"] for item in narrow["members"]["items"]]
        self.assertNotIn(_eid(HOST_S2), listed)
        self.assertIn(_eid(HOST_S1), listed)
        self.assertEqual([item["entity"]["entityId"] for item in narrow["profileStorage"]], [_eid(PROFILES_S1)])
        self.assertEqual(narrow["hiddenByScope"], 2)
        self.assertEqual(narrow["members"]["registered"], 1)
        self.assertFalse(narrow["cost"]["scopeFiltered"])
        self.assertIn("not filtered by your access", narrow["cost"]["scopeNote"])
        self.assertTrue(any("outside your scope" in warning for warning in narrow["warnings"]))
        # The hidden host is registered, so it must not be reported as unregistered.
        self.assertFalse(any("not in the session host register" in warning for warning in narrow["warnings"]))
        self.assertEqual(wide["hiddenByScope"], 0)
        self.assertEqual(len(wide["members"]["items"]), 3)

    def test_pool_cost_unresolved_stub_has_display_name(self) -> None:
        with patch.object(service_module.avd_cost, "build_cost_detail", self._cost_detail):
            view = self.service.get_cost_context(POOL, self.all)
        ghost = next(item["entity"] for item in view["members"]["items"] if item["entity"]["entityId"] == _eid(HOST_GHOST))
        self.assertEqual(ghost["displayName"], _eid(HOST_GHOST))
        self.assertTrue(ghost["unresolved"])

    # --- defect 2: unattributed spend --------------------------------------------

    @staticmethod
    def _estate_payload(database, filters):
        rows = [
            {"resourceId": NIC_S1, "name": "nic1", "resourceType": "microsoft.network/networkinterfaces", "bucket": "network", "cost": 10.0, "monthlyCost": 10.5},
            {"resourceId": NIC_S2, "name": "nic2", "resourceType": "microsoft.network/networkinterfaces", "bucket": "network", "cost": 20.0, "monthlyCost": 21.0},
            {"resourceId": GONE_S1, "name": "gone1", "resourceType": "microsoft.network/publicipaddresses", "bucket": "network", "cost": 1.0, "monthlyCost": 1.5},
            {"resourceId": GONE_S2, "name": "gone2", "resourceType": "microsoft.network/publicipaddresses", "bucket": "network", "cost": 40.0, "monthlyCost": 42.0},
            {"resourceId": "not-an-arm-id", "name": "odd", "resourceType": "", "bucket": "other", "cost": 5.0, "monthlyCost": 5.0},
        ]
        return {
            "status": "ok", "window": {"days": 30}, "currency": "USD", "limitations": [],
            "summary": {"shared": {"window": 76.0, "monthly": 80.0, "annual": 960.0}, "pools": {"window": 900.0, "monthly": 910.0, "annual": 1.0},
                        "total": {"window": 976.0, "monthly": 990.0, "annual": 2.0}, "hostsUnregistered": 3},
            "shared": rows, "sharedTotal": len(rows), "profileStorage": [],
        }

    def test_unattributed_scope_filters_absent_resources_and_totals(self) -> None:
        with patch.object(service_module.avd_estate, "build_estate", self._estate_payload):
            narrow = self.service.get_avd_unattributed(self.s1)
            wide = self.service.get_avd_unattributed(self.all)
        self.assertEqual(sorted(item["name"] for item in narrow["items"]), ["gone1", "nic1"])
        self.assertEqual(narrow["summary"]["hiddenByScope"], 3)
        self.assertEqual(narrow["summary"]["shared"], 11.0)
        self.assertEqual(narrow["summary"]["monthly"]["shared"], 12.0)
        self.assertIsNone(narrow["summary"]["pools"])
        self.assertIsNone(narrow["summary"]["total"])
        self.assertIsNone(narrow["summary"]["hostsUnregistered"])
        self.assertEqual(narrow["summary"]["sharedResources"], 2)
        self.assertTrue(narrow["summary"]["scopeFiltered"])
        self.assertEqual(sum(bucket["cost"] for bucket in narrow["byBucket"]), 11.0)
        # Unrestricted: estate figures, as plain window amounts.
        self.assertEqual(len(wide["items"]), 5)
        self.assertEqual((wide["summary"]["shared"], wide["summary"]["pools"], wide["summary"]["total"]), (76.0, 900.0, 976.0))
        self.assertEqual(wide["summary"]["monthly"]["shared"], 80.0)
        self.assertFalse(wide["summary"]["scopeFiltered"])

    def test_unattributed_not_collected_still_has_summary_and_buckets(self) -> None:
        with patch.object(service_module.avd_estate, "build_estate", lambda db, f: {"status": "not_collected", "message": "No AVD inventory."}):
            view = self.service.get_avd_unattributed(self.all)
        self.assertEqual(view["byBucket"], [])
        self.assertEqual(view["items"], [])
        for key in ("shared", "pools", "total", "listed", "sharedResources", "hiddenByScope"):
            self.assertIn(key, view["summary"])
        self.assertEqual(view["coverage"]["financial"], "not_collected")
        self.assertEqual(view["warnings"], ["No AVD inventory."])

    # --- defect 3: prerequisites ----------------------------------------------------

    def _recommendations(self, names: list[str], version: str = "r") -> dict[str, str]:
        context = ExtractContext(tenant_id=TENANT, source_version=version)
        ids = {name: context.custom_entity("recommendation", f"opportunity:{name}", name).entity_id for name in names}
        result = AdapterResult(adapter="recs", adapter_version="1", source_version=version, complete=False)
        result.entities = context.entities()
        self.store.apply(TENANT, [result], publication_id=version)
        return ids

    def test_prerequisite_refused_while_a_rollback_is_pinned(self) -> None:
        ids = self._recommendations(["a", "b"])
        first = self.store.generations(TENANT, limit=10)[-1].generation_id
        self.service.rollback(first, self.all)
        self.assertIsNotNone(self.store.known_at_for_active(TENANT))
        # Entities are not generation-scoped, so both still resolve.
        with self.assertRaises(Conflict) as raised:
            self.service.add_prerequisite(self.all, recommendation=ids["a"], requires=ids["b"], rationale="x")
        self.assertIn("rollback", str(raised.exception))
        self.assertEqual(self.store.active_generation(TENANT).generation_id, first, "the rollback stays in force")

    def test_cycle_check_pages_past_the_first_page(self) -> None:
        names = ["a", "b"] + [f"x{i}" for i in range(6)]
        ids = self._recommendations(names)
        # b requires every x and a; a must not be first in object order so a
        # one-row page would miss it.
        targets = [ids[f"x{i}"] for i in range(6)]
        if ids["a"] < min(targets):
            self.skipTest("fixture ids sorted a first; paging is not exercised")
        for target in [*targets, ids["a"]]:
            self.service.add_prerequisite(self.all, recommendation=ids["b"], requires=target, rationale="seq")
        with patch.object(service_module, "MAX_LIMIT", 1):
            with self.assertRaises(Conflict) as raised:
                self.service.add_prerequisite(self.all, recommendation=ids["a"], requires=ids["b"], rationale="would loop")
        self.assertIn("cycle", str(raised.exception))

    # --- defect 4: reviews ----------------------------------------------------------

    def _classification(self, resource_id: str = VM1) -> dict:
        return self.service.get_entity(resource_id, self.all)["classifications"][0]

    def test_out_of_scope_review_with_stale_version_is_not_found(self) -> None:
        item = self._classification(VM2)
        with self.assertRaises(NotFound):
            self.service.record_review(self.s1, assertion_id=item["assertionId"], decision="confirmed", rationale="x", expected_version=item["version"] + 5)

    def test_confirmation_states_that_the_override_does_not_expire(self) -> None:
        item = self._classification()
        result = self.service.record_review(self.all, assertion_id=item["assertionId"], decision="confirmed", rationale="ok", expected_version=item["version"], expires_in_days=30)
        self.assertEqual(result["review"]["applied"], "override_written")
        self.assertFalse(result["override"]["expires"])
        self.assertIn("do not expire", result["override"]["note"])

    def test_rejection_after_confirmation_restores_the_prior_override(self) -> None:
        resource = normalize_arm_id(VM1)
        self.tags.set(resource, "workload", "Web", "imported", "dc2a import")
        item = self._classification()
        self.service.record_review(self.all, assertion_id=item["assertionId"], decision="confirmed", rationale="ok", expected_version=item["version"])
        self.assertEqual(self.tags.rows[(resource, "workload")]["tagValue"], "SQL")
        result = self.service.record_review(self.all, assertion_id=item["assertionId"], decision="rejected", rationale="wrong after all", expected_version=item["version"])
        self.assertEqual(result["review"]["applied"], "override_reverted")
        self.assertEqual((self.tags.rows[(resource, "workload")]["tagValue"], self.tags.rows[(resource, "workload")]["source"]), ("Web", "imported"))
        self.assertEqual(self.store.latest_review(TENANT, _eid(VM1), "workload").applied, "override_reverted")

    def test_rejection_after_confirmation_removes_an_override_that_had_no_prior(self) -> None:
        item = self._classification()
        self.service.record_review(self.all, assertion_id=item["assertionId"], decision="confirmed", rationale="ok", expected_version=item["version"])
        result = self.service.record_review(self.all, assertion_id=item["assertionId"], decision="rejected", rationale="no", expected_version=item["version"])
        self.assertEqual(result["review"]["applied"], "override_reverted")
        self.assertNotIn((normalize_arm_id(VM1), "workload"), self.tags.rows)

    def test_rejection_leaves_an_override_a_person_changed_since(self) -> None:
        resource = normalize_arm_id(VM1)
        item = self._classification()
        self.service.record_review(self.all, assertion_id=item["assertionId"], decision="confirmed", rationale="ok", expected_version=item["version"])
        self.tags.set(resource, "workload", "SQL", "manual", "set by hand")
        result = self.service.record_review(self.all, assertion_id=item["assertionId"], decision="rejected", rationale="no", expected_version=item["version"])
        self.assertTrue(result["review"]["applied"].startswith("override_kept:"))
        self.assertEqual(self.tags.rows[(resource, "workload")]["note"], "set by hand")

    def test_rejection_without_confirmation_is_not_applicable(self) -> None:
        item = self._classification()
        result = self.service.record_review(self.all, assertion_id=item["assertionId"], decision="rejected", rationale="no", expected_version=item["version"])
        self.assertEqual(result["review"]["applied"], "not_applicable")


@unittest.skipUnless(POSTGRES_URL, "FLUX_TEST_POSTGRES_URL not set")
class SweepPostgresTests(SweepDuckDBTests):
    def make_store(self) -> KnowledgeStore:
        store = KnowledgeStore(database_url=POSTGRES_URL, duckdb_path=Path(self.temp.name) / "unused.duckdb", pool_size=2)
        store.init()
        with store.connect() as db:
            for table in ("kg_reconciliation", "kg_review", "kg_outbox", "kg_active_generation", "kg_generation", "kg_assertion_version", "kg_evidence_ref", "kg_entity_alias", "kg_entity"):
                db.execute(f"DELETE FROM {table}")
        return store


# --- defect 5: graph bounds -------------------------------------------------------

def _hub_estate(n: int) -> AdapterResult:
    context = ExtractContext(tenant_id=TENANT, source_version="g")
    result = AdapterResult(adapter="g", adapter_version="1", source_version="g")
    hub = context.resource_entity(PROFILES_S1, name="hub", resource_type="microsoft.storage/storageaccounts")
    for i in range(n):
        vm_id = f"/subscriptions/s1/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/v{i}"
        vm = context.resource_entity(vm_id, name=f"v{i}", resource_type="microsoft.compute/virtualmachines")
        result.assertions.append(context.assert_edge(vm.entity_id, "USES", hub.entity_id, source_system="x", source_record="x", method_version="f@1"))
        result.assertions.append(context.assert_edge(vm.entity_id, "CLASSIFIED_AS", "", value="workload=SQL", source_system="x", source_record="x", method_version="f@1", assertion_kind="inferred"))
    result.entities = context.entities()
    return result


class GraphBoundsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temp = tempfile.TemporaryDirectory()
        cls.store = KnowledgeStore(database_url="", duckdb_path=Path(cls.temp.name) / "g.duckdb", pool_size=1)
        cls.store.init()
        cls.store.apply(TENANT, [_hub_estate(12)], publication_id="g")
        cls.service = KnowledgeService(cls.store, None, tenant_id=TENANT, cache_ttl_seconds=0)
        cls.all = Scope(TENANT, None)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.store.close()
        cls.temp.cleanup()

    def test_visited_never_exceeds_the_bound(self) -> None:
        with patch.object(graph_module, "MAX_VISITED", 5):
            view = self.service.build_view({"roots": [PROFILES_S1], "mode": "neighborhood", "depth": 2}, self.all)
        self.assertLessEqual(view["counts"]["visited"], 5)
        self.assertIn("visited", view["truncatedBy"])
        self.assertFalse(view["complete"])

    def test_deadline_is_checked_in_the_classification_pass(self) -> None:
        clock = {"now": 0.0}
        real_neighbors = self.store.neighbors

        def neighbors(*args, **kwargs):
            if kwargs.get("predicates") == ["CLASSIFIED_AS"]:
                clock["now"] += 10.0  # the first decoration call blows the budget
            return real_neighbors(*args, **kwargs)

        class _Clock:
            @staticmethod
            def monotonic() -> float:
                return clock["now"]

        with patch.object(self.store, "neighbors", neighbors), patch.object(graph_module, "time", _Clock):
            view = self.service.build_view({"roots": [PROFILES_S1], "mode": "neighborhood", "depth": 1}, self.all)
        self.assertIn("deadline", view["truncatedBy"])
        self.assertFalse(view["complete"])
        decorated = [node for node in view["nodes"] if node["classifications"]]
        self.assertLessEqual(len(decorated), 1, "decoration stops once the deadline passes")


# --- defect 6: materialize exit code ------------------------------------------------

class MaterializeExitCodeTests(unittest.TestCase):
    def test_exit_codes(self) -> None:
        from api.jobs import EXIT_PARTIAL, _knowledge_materialize_exit_code

        self.assertEqual(_knowledge_materialize_exit_code([{"adapter": "sql", "complete": True}, {"adapter": "avd", "complete": True}]), 0)
        self.assertEqual(_knowledge_materialize_exit_code([{"adapter": "sql", "complete": True}, {"adapter": "avd", "complete": False}]), EXIT_PARTIAL)
        self.assertEqual(_knowledge_materialize_exit_code([{"adapter": "sql", "complete": False}, {"adapter": "avd", "complete": False}]), 1)
        self.assertEqual(_knowledge_materialize_exit_code([]), 1)


# --- defect 7: route bounds -----------------------------------------------------------

class RouteBoundsTests(unittest.TestCase):
    def test_predicates_and_view_id_are_bounded(self) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from api import knowledge_routes
        from api.auth import require_reader

        app = FastAPI()
        app.include_router(knowledge_routes.router)
        app.dependency_overrides[require_reader] = lambda: {"permissions": {"canRead": True}, "user": {"email": "x"}}
        client = TestClient(app)
        response = client.get("/api/knowledge/neighbors", params={"id": VM1, "predicates": "A" * 501})
        self.assertEqual(response.status_code, 422)
        response = client.get("/api/knowledge/neighbors", params={"id": VM1, "offset": 10_000_000})
        self.assertEqual(response.status_code, 422)
        response = client.get("/api/knowledge/views/" + "v" * 65)
        self.assertEqual(response.status_code, 422)


if __name__ == "__main__":
    unittest.main()

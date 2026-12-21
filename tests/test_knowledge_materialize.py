"""End to end: real FluxDatabase fixtures -> adapters -> store -> service -> routes.

Reuses the AVD cost test seed so the reconciliation check compares the
knowledge service's pool cost with build_cost on identical data.
"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from api.avd_cost import build_cost
from api.avd_report import AvdFilters
from api.database import FluxDatabase
from api.knowledge.authorization import Scope
from api.knowledge.materialize import materialize
from api.knowledge.service import KnowledgeService
from api.knowledge.store import KnowledgeStore
from tests.test_avd_cost import DISK1, NIC1, NOW, POOL, SUB, VM1, VM2, seed

TENANT = "t"


class MaterializeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = TemporaryDirectory()
        cls.database = FluxDatabase(Path(cls.tmp.name) / "flux.duckdb")
        cls.database.init()
        seed(cls.database)
        cls.store = KnowledgeStore(database_url="", duckdb_path=Path(cls.tmp.name) / "knowledge.duckdb", pool_size=1)
        cls.store.init()
        cls.generation = materialize(cls.database, cls.store, tenant_id=TENANT)
        cls.service = KnowledgeService(cls.store, cls.database, tenant_id=TENANT)
        cls.scope = Scope(TENANT, None)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.store.close()
        cls.tmp.cleanup()

    def test_generation_is_active_with_both_adapters(self) -> None:
        self.assertEqual(self.generation.state, "active")
        adapters = {item["adapter"]: item for item in self.generation.manifest["adapters"]}
        self.assertEqual(set(adapters), {"sql", "avd", "recommendations", "flows"})
        self.assertTrue(adapters["sql"]["complete"])
        self.assertTrue(adapters["avd"]["complete"])
        self.assertTrue(self.generation.publication_id.startswith("direct:"))

    def test_membership_comes_from_the_register(self) -> None:
        view = self.service.get_neighbors(POOL, self.scope, predicates=["MEMBER_OF"])
        members = {edge["other"]["displayName"]: edge for edge in view["edges"]}
        self.assertEqual(set(members), {"h-1", "h-2"})
        self.assertEqual(members["h-1"]["confidenceLevel"], "exact")
        self.assertEqual(members["h-1"]["sourceSystem"], "avd_inventory")
        self.assertIn("session host register", members["h-1"]["confidenceReasons"][0])

    def test_attachments_come_from_arm_fields(self) -> None:
        view = self.service.get_neighbors(VM1, self.scope, predicates=["ATTACHED_TO"])
        attached = {edge["other"]["displayName"]: edge for edge in view["edges"]}
        self.assertEqual(set(attached), {"h-1-os", "h-1-nic"})
        self.assertIn("managedBy", attached["h-1-os"]["sourceRecord"])
        self.assertIn("virtualMachine.id", attached["h-1-nic"]["sourceRecord"])
        explanation = self.service.explain_relationship(attached["h-1-os"]["assertionId"], self.scope)
        self.assertEqual(explanation["evidence"][0]["sourceSystem"], "resources_current")
        self.assertEqual(explanation["readable"], "h-1-os is attached to h-1")

    def test_pool_cost_reconciles_with_the_avd_cost_service(self) -> None:
        expected = build_cost(self.database, AvdFilters.parse(days=3, now=NOW, host_pools=[POOL]))
        pool_row = next(row for row in expected["hostPools"] if row["id"] == POOL)
        view = self.service.get_cost_context(POOL, self.scope, days=3)
        self.assertIsNotNone(view["cost"])
        self.assertAlmostEqual(view["cost"]["amortized"], pool_row["amortizedCost"], places=2)
        self.assertAlmostEqual(view["cost"]["actual"], pool_row["actualCost"], places=2)
        self.assertAlmostEqual(view["cost"]["storage"], pool_row["storageCost"], places=2)
        self.assertEqual(view["cost"]["currency"], expected["currency"])
        self.assertEqual(view["members"]["registered"], 2)
        self.assertEqual(view["members"]["priced"], 2)
        self.assertEqual(view["coverage"]["financial"], "complete")

    def test_vm_cost_uses_attached_assets(self) -> None:
        view = self.service.get_cost_context(VM1, self.scope)
        names = {item["entity"]["displayName"] for item in view["included"]}
        self.assertEqual(names, {"h-1-os", "h-1-nic"})
        # The AVD seed writes daily_cost_history, not costs_current, so amounts are unavailable, not zero.
        self.assertEqual(view["coverage"]["financial"], "none")
        self.assertEqual(view["cost"]["byType"], [])

    def test_rerun_is_idempotent(self) -> None:
        before = self.store.counts(TENANT)
        again = materialize(self.database, self.store, tenant_id=TENANT)
        after = self.store.counts(TENANT)
        self.assertEqual(before["activeAssertions"], after["activeAssertions"])
        self.assertEqual(before["assertionVersions"], after["assertionVersions"])
        self.assertEqual(self.store.active_generation(TENANT).generation_id, again.generation_id)


class RouteTests(unittest.TestCase):
    def test_routes_serve_the_service_behind_reader_auth(self) -> None:
        from fastapi.testclient import TestClient

        from api import knowledge_routes
        from api.auth import AuthService
        from api.config import Settings
        from api.main import app

        with TemporaryDirectory() as tmp:
            database = FluxDatabase(Path(tmp) / "flux.duckdb")
            database.init()
            seed(database)
            settings = Settings(auth_mode="mock", allow_mock_auth=True, knowledge_enabled=True, knowledge_database_url="", knowledge_duckdb_path=Path(tmp) / "knowledge.duckdb")
            app.state.auth = AuthService(settings)
            if not any(getattr(route, "path", "") == "/api/knowledge/status" for route in app.routes):
                # api.main includes the router ahead of its /api catch-all when
                # the flag is on; the flag is off at import time here, so put
                # the routes in front by hand.
                for index, route in enumerate(knowledge_routes.router.routes):
                    app.router.routes.insert(index, route)
            knowledge_routes.reset_service()
            client = TestClient(app, raise_server_exceptions=False)
            with patch("api.main.database", database), patch("api.main.settings", settings):
                store = knowledge_routes.service().store
                materialize(database, store, tenant_id=knowledge_routes.tenant_id(settings))
                status = client.get("/api/knowledge/status")
                self.assertEqual(status.status_code, 200, status.text)
                self.assertGreater(status.json()["counts"]["activeAssertions"], 0)
                entity = client.get("/api/knowledge/entity", params={"id": VM1})
                self.assertEqual(entity.status_code, 200, entity.text)
                self.assertEqual(entity.json()["entity"]["entityType"], "vm")
                neighbors = client.get("/api/knowledge/neighbors", params={"id": VM1, "predicates": "attached_to,member_of"})
                self.assertEqual(neighbors.status_code, 200, neighbors.text)
                labels = {edge["readable"] for edge in neighbors.json()["edges"]}
                self.assertIn("h-1 is a member of pool-a", labels)
                self.assertIn("h-1-os is attached to h-1", labels)
                assertion_id = neighbors.json()["edges"][0]["assertionId"]
                explained = client.get("/api/knowledge/assertion", params={"id": assertion_id})
                self.assertEqual(explained.status_code, 200, explained.text)
                self.assertTrue(explained.json()["evidence"])
                cost = client.get("/api/knowledge/cost", params={"id": POOL, "days": 3})
                self.assertEqual(cost.status_code, 200, cost.text)
                self.assertEqual(cost.json()["members"]["registered"], 2)
                missing = client.get("/api/knowledge/entity", params={"id": f"/subscriptions/{SUB}/resourceGroups/vdi/providers/Microsoft.Compute/virtualMachines/nope"})
                self.assertEqual(missing.status_code, 404)
                self.assertEqual(client.get("/api/knowledge/neighbors", params={"id": VM2, "direction": "sideways"}).status_code, 422)
            knowledge_routes.reset_service()


if __name__ == "__main__":
    unittest.main()

"""Workstream 4: recommendations, decisions, prerequisites, unattributed AVD spend, answer actions."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from api.knowledge.adapters.common import ExtractContext
from api.knowledge.adapters.recommendations import extract as extract_recommendations
from api.knowledge.authorization import Scope
from api.knowledge.service import Conflict, KnowledgeService, NotFound
from api.knowledge.store import KnowledgeStore
from api.intelligence_assistant import knowledge_actions

TENANT = "t"
SUB = "/subscriptions/s1"
VM1 = f"{SUB}/resourceGroups/rg1/providers/Microsoft.Compute/virtualMachines/vm1"
VM2 = f"{SUB}/resourceGroups/rg1/providers/Microsoft.Compute/virtualMachines/vm2"
DISK_ORPHAN = f"{SUB}/resourceGroups/vdi/providers/Microsoft.Compute/disks/orphan"


class _Database:
    """Governed reads the adapter and service depend on, with fixture data."""

    def opportunities(self, **kwargs):
        return {
            "items": [
                {"id": "advisor:abc", "title": "Right-size vm1", "kind": "rightsize", "source": "azure_advisor", "category": "Cost", "family": "vm",
                 "impact": "Medium", "confidence": "high", "lifecycleStatus": "open", "estimatedMonthlySavings": 120.0, "savingsCurrency": "USD",
                 "reason": "Low CPU", "resourceId": VM1, "resourceName": "vm1", "resourceType": "microsoft.compute/virtualmachines",
                 "acknowledgement": {"status": "planned", "updatedBy": "ann@example.com", "updatedAt": "2026-09-01T00:00:00Z", "note": "in Q4 board", "recordedOpportunityId": "advisor:abc", "planBoardName": "Q4"},
                 "planPlacement": "Q4"},
                {"id": "rule:idle-disk:orphan", "title": "Delete unattached disk", "kind": "unattached_disk", "source": "inventory_rule", "category": "Cost", "family": "disk",
                 "impact": "Low", "confidence": "high", "lifecycleStatus": "open", "estimatedMonthlySavings": 4.0, "savingsCurrency": "USD",
                 "reason": "No managedBy", "resourceId": DISK_ORPHAN, "resourceName": "orphan", "resourceType": "microsoft.compute/disks",
                 "acknowledgement": None, "planPlacement": None},
            ],
            "total": 2,
        }

    def rightsizing_plan_board(self, board_id: str = ""):
        return {
            "boardId": "board-1",
            "vms": [{"vmKey": VM2.lower(), "name": "vm2", "sku": "Standard_D4s_v5", "estimatedMonthlyCost": 300.0}],
            "assignments": {VM2.lower(): {"decision": "Keep on demand", "bucketKey": "__review__", "note": "peak season", "updatedBy": "bob@example.com", "updatedAt": "2026-09-10T00:00:00Z", "refMonthlySavings": 0.0, "economicsStatus": "ok"}},
        }

    def remediation_status(self):
        return [{"resourceId": DISK_ORPHAN, "signalKind": "unattached_disk", "status": "exported", "taskNumber": "TASK0001", "updatedAt": "2026-09-12T00:00:00Z"}]


def _estate_rows():
    """Attachments so the unattributed reasons have something to look at."""
    context = ExtractContext(tenant_id=TENANT, source_version="p")
    from api.knowledge.models import AdapterResult

    result = AdapterResult(adapter="f", adapter_version="1", source_version="p")
    vm = context.resource_entity(VM1, name="vm1", resource_type="microsoft.compute/virtualmachines")
    disk = context.resource_entity(VM1.replace("virtualMachines/vm1", "disks/vm1-os"), name="vm1-os", resource_type="microsoft.compute/disks")
    context.resource_entity(DISK_ORPHAN, name="orphan", resource_type="microsoft.compute/disks")
    result.assertions.append(context.assert_edge(disk.entity_id, "ATTACHED_TO", vm.entity_id, source_system="resources_current", source_record="managedBy", method_version="f@1"))
    result.entities = context.entities()
    return result


class RecommendationAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = KnowledgeStore(database_url="", duckdb_path=Path(self.temp.name) / "k.duckdb", pool_size=1)
        self.store.init()
        self.database = _Database()
        self.result = extract_recommendations(self.database, ExtractContext(tenant_id=TENANT, source_version="p"))
        self.store.apply(TENANT, [_estate_rows(), self.result], publication_id="p")
        self.service = KnowledgeService(self.store, self.database, tenant_id=TENANT, cache_ttl_seconds=0)
        self.admin = Scope(TENANT, None, actor="admin@example.com")

    def tearDown(self) -> None:
        self.store.close()
        self.temp.cleanup()

    def test_recommendations_target_resources_and_decisions_are_separate_entities(self) -> None:
        types = {e.entity_type for e in self.result.entities}
        self.assertIn("recommendation", types)
        self.assertIn("decision", types)
        predicates = {a.predicate for a in self.result.assertions}
        self.assertEqual(predicates, {"TARGETS", "DECIDES"})
        self.assertTrue(self.result.complete)
        context = self.service.get_recommendation_context("opportunity:advisor:abc", self.admin)
        self.assertEqual(context["targets"][0]["entity"]["displayName"], "vm1")
        self.assertEqual(context["decisions"][0]["entity"]["properties"]["status"], "planned")
        self.assertEqual(context["decisions"][0]["confidenceLevel"], "reviewed")
        self.assertEqual(context["axes"], {"decision": "planned", "execution": "not_scheduled"})
        self.assertEqual(context["recommendation"]["properties"]["planPlacement"], "Q4")

    def test_execution_axis_is_separate_from_decision(self) -> None:
        context = self.service.get_recommendation_context("opportunity:rule:idle-disk:orphan", self.admin)
        self.assertEqual(context["decisions"], [], "a ServiceNow task is not a decision")
        self.assertEqual(context["execution"]["status"], "exported")
        self.assertEqual(context["execution"]["taskNumber"], "TASK0001")
        self.assertEqual(context["axes"], {"decision": "none", "execution": "exported"})

    def test_board_decision_becomes_a_decision_entity(self) -> None:
        context = self.service.get_recommendation_context(f"rightsizing:{VM2.lower()}", self.admin)
        self.assertEqual(context["decisions"][0]["entity"]["properties"]["status"], "Keep on demand")
        self.assertEqual(context["decisions"][0]["entity"]["properties"]["actor"], "bob@example.com")
        self.assertEqual(context["targets"][0]["entity"]["displayName"], "vm2")

    def test_resource_lists_recommendations_targeting_it(self) -> None:
        context = self.service.get_recommendation_context(VM1, self.admin)
        self.assertEqual([r["displayName"] for r in context["recommendations"]], ["Right-size vm1"])

    def test_rerun_refreshes_current_state_without_new_versions(self) -> None:
        before = self.store.counts(TENANT)
        again = extract_recommendations(self.database, ExtractContext(tenant_id=TENANT, source_version="p2"))
        self.store.apply(TENANT, [again], publication_id="p2")
        self.assertEqual(self.store.counts(TENANT)["assertionVersions"], before["assertionVersions"])

    def test_prerequisites_are_declared_and_cycles_refused(self) -> None:
        a = "opportunity:advisor:abc"
        b = "opportunity:rule:idle-disk:orphan"
        c = f"rightsizing:{VM2.lower()}"
        self.service.add_prerequisite(self.admin, recommendation=a, requires=b, rationale="disk cleanup before resize")
        self.service.add_prerequisite(self.admin, recommendation=b, requires=c, rationale="board first")
        with self.assertRaises(Conflict):
            self.service.add_prerequisite(self.admin, recommendation=c, requires=a, rationale="would loop")
        with self.assertRaises(Conflict):
            self.service.add_prerequisite(self.admin, recommendation=a, requires=a, rationale="self")
        with self.assertRaises(ValueError):
            self.service.add_prerequisite(self.admin, recommendation=a, requires=VM1, rationale="not a recommendation")
        context = self.service.get_recommendation_context(a, self.admin)
        self.assertEqual([r["entity"]["canonicalId"] for r in context["requires"]], [b])
        self.assertEqual(context["requires"][0]["reasons"], ["disk cleanup before resize"])
        self.assertEqual([r["entity"]["canonicalId"] for r in self.service.get_recommendation_context(b, self.admin)["requiredBy"]], [a])
        # Declaring a prerequisite is a partial run: nothing else closed.
        self.assertEqual(self.service.get_recommendation_context(a, self.admin)["targets"][0]["entity"]["displayName"], "vm1")

    def test_unattributed_reasons(self) -> None:
        orphan = self.store.get_entity(TENANT, [e.entity_id for e in _estate_rows().entities if e.display_name == "orphan"][0])
        reason, remedy = self.service._unattributed_reason(orphan, "otherStorage", "microsoft.compute/disks")
        self.assertIn("not attached to any VM", reason)
        self.assertIn("orphan", remedy)
        vm1_disk = self.store.get_entity(TENANT, [e.entity_id for e in _estate_rows().entities if e.display_name == "vm1-os"][0])
        reason, _ = self.service._unattributed_reason(vm1_disk, "otherStorage", "microsoft.compute/disks")
        self.assertIn("not a registered session host", reason)
        reason, remedy = self.service._unattributed_reason(None, "network", "microsoft.network/virtualnetworks")
        self.assertIn("not in the current inventory", reason)
        reason, remedy = self.service._unattributed_reason(self.store.get_entity(TENANT, orphan.entity_id), "network", "x") if False else self.service._unattributed_reason(
            type(orphan)(tenant_id=TENANT, entity_id="x", entity_type="resource", display_name="nsg", canonical_id="x", normalized_id="x"), "network", "microsoft.network/networksecuritygroups")
        self.assertIn("allocation policy", remedy)

    def test_scope_hides_foreign_recommendations(self) -> None:
        with self.assertRaises(NotFound):
            self.service.get_recommendation_context("opportunity:advisor:abc", Scope(TENANT, frozenset({"s9"}), actor="x"))


class AnswerActionTests(unittest.TestCase):
    def test_actions_are_built_from_validated_outputs_only(self) -> None:
        outputs = [
            {"uiIntent": {"kind": "preview_view", "spec": {"roots": [VM1], "mode": "dependencies", "depth": 3}}, "spec": {"explanation": "Pool deps"}},
            {"error": "not found"},
            {"entity": {"canonicalId": VM1, "displayName": "vm1"}},
            {"recommendation": {"canonicalId": "opportunity:advisor:abc"}},
            {"items": []},
        ]
        names = ["build_graph_view", "get_entity", "get_entity_neighbors", "get_recommendation_context", "get_avd_unattributed_spend"]
        actions = knowledge_actions(names, outputs)
        hrefs = [a["href"] for a in actions]
        self.assertEqual(len(actions), 4)
        self.assertTrue(hrefs[0].startswith("#/knowledge?id=%2Fsubscriptions") and "view=graph&purpose=dependencies&depth=3" in hrefs[0])
        self.assertEqual(actions[0]["description"], "Pool deps")
        self.assertIn("#/knowledge?id=opportunity%3Aadvisor%3Aabc", hrefs)
        self.assertIn("#/knowledge?report=avd-unattributed", hrefs)
        self.assertEqual(knowledge_actions(["build_graph_view"], [{"error": "bad"}]), [])


class RecommendationSourceFailureTests(unittest.TestCase):
    """A source that could not be read must not close its earlier claims."""

    def _extract(self, database):
        return extract_recommendations(database, ExtractContext(tenant_id=TENANT, source_version="p"))

    def test_board_failure_drops_board_source(self) -> None:
        from api.knowledge.adapters import recommendations as rec

        class _BoardFails(_Database):
            def rightsizing_plan_board(self, board_id: str = ""):
                raise RuntimeError("board store offline")

        result = self._extract(_BoardFails())
        self.assertNotIn(rec.SOURCE_BOARD, result.authoritative_systems())
        self.assertIn(rec.SOURCE_OPPORTUNITIES, result.authoritative_systems())
        self.assertTrue(result.complete)

    def test_missing_opportunities_read_closes_nothing(self) -> None:
        from api.knowledge.adapters import recommendations as rec

        class _NoOpportunities:
            rightsizing_plan_board = _Database.rightsizing_plan_board
            remediation_status = _Database.remediation_status

        result = self._extract(_NoOpportunities())
        systems = result.authoritative_systems()
        self.assertNotIn(rec.SOURCE_OPPORTUNITIES, systems)
        self.assertNotIn(rec.SOURCE_ACKNOWLEDGEMENTS, systems)
        self.assertFalse(result.complete)

    def test_missing_board_read_is_not_an_empty_board(self) -> None:
        from api.knowledge.adapters import recommendations as rec

        class _NoBoard:
            opportunities = _Database.opportunities
            remediation_status = _Database.remediation_status

        result = self._extract(_NoBoard())
        self.assertNotIn(rec.SOURCE_BOARD, result.authoritative_systems())

    def test_remediation_failure_drops_remediation_source(self) -> None:
        from api.knowledge.adapters import recommendations as rec

        class _RemediationFails(_Database):
            def remediation_status(self):
                raise RuntimeError("servicenow export table missing")

        result = self._extract(_RemediationFails())
        self.assertNotIn(rec.SOURCE_REMEDIATION, result.authoritative_systems())
        self.assertIn(rec.SOURCE_BOARD, result.authoritative_systems())

    def test_savings_counted_flag_is_carried_for_deduplication(self) -> None:
        class _CommitmentAlternative(_Database):
            def opportunities(self, **kwargs):
                listing = _Database.opportunities(self, **kwargs)
                listing["items"][0] = {**listing["items"][0], "savingsCounted": False, "savingsOverlapNote": "alternative to a reservation already counted"}
                return listing

        result = self._extract(_CommitmentAlternative())
        recommendations = {e.canonical_id: e.properties for e in result.entities if e.entity_type == "recommendation"}
        excluded = next(props for key, props in recommendations.items() if "advisor:abc" in key)
        counted = next(props for key, props in recommendations.items() if "idle-disk" in key)
        self.assertIs(excluded["savingsCounted"], False)
        self.assertEqual(excluded["savingsOverlapNote"], "alternative to a reservation already counted")
        self.assertIs(counted["savingsCounted"], True, "absent means counted")
        self.assertEqual(counted["savingsOverlapNote"], "")

    def test_board_failure_keeps_board_edges_in_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = KnowledgeStore(database_url="", duckdb_path=Path(tmp) / "k.duckdb", pool_size=1)
            store.init()
            try:
                store.apply(TENANT, [self._extract(_Database())], publication_id="p1")

                class _BoardFails(_Database):
                    def rightsizing_plan_board(self, board_id: str = ""):
                        raise RuntimeError("offline")

                store.apply(TENANT, [self._extract(_BoardFails())], publication_id="p2")
                with store.connect() as db:
                    db.execute("SELECT count(*) FROM kg_assertion_version WHERE tenant_id = ? AND source_system = 'rightsizing_plan_assignments' AND recorded_to IS NULL", [TENANT])
                    open_board = db.fetchone()[0]
                self.assertEqual(open_board, 2, "TARGETS and DECIDES from the board stay open")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()

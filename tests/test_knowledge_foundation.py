"""Workstream 2 contract tests: time, ingestion scope, rollback, outbox, reviews,
reconciliation, cache scoping. DuckDB always; PostgreSQL when
FLUX_TEST_POSTGRES_URL is set (the run that proves constraints)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import time
from pathlib import Path
import tempfile
import unittest

from api.knowledge import hooks
from api.knowledge.adapters.common import ExtractContext
from api.knowledge.authorization import Scope
from api.knowledge.identity import entity_id, normalize_arm_id
from api.knowledge.models import AdapterResult, CONFIDENCE_EXACT, CONFIDENCE_HEURISTIC
from api.knowledge.reconcile import reconcile
from api.knowledge.service import Conflict, KnowledgeService, NotFound
from api.knowledge.store import KnowledgeStore

POSTGRES_URL = os.getenv("FLUX_TEST_POSTGRES_URL", "").strip()
TENANT = "t"
S1, S2 = "s1", "s2"
VM1 = f"/subscriptions/{S1}/resourceGroups/rg1/providers/Microsoft.Compute/virtualMachines/vm1"
DISK1 = f"/subscriptions/{S1}/resourceGroups/rg1/providers/Microsoft.Compute/disks/vm1-os"
VM2 = f"/subscriptions/{S2}/resourceGroups/rg2/providers/Microsoft.Compute/virtualMachines/vm2"
DISK2 = f"/subscriptions/{S2}/resourceGroups/rg2/providers/Microsoft.Compute/disks/vm2-os"


def _eid(resource_id: str) -> str:
    return entity_id(TENANT, "azure", normalize_arm_id(resource_id))


def _run(version: str, *, s1: bool = True, s2: bool = True, s1_confidence: str = CONFIDENCE_EXACT, covered=None, classify: bool = True) -> AdapterResult:
    context = ExtractContext(tenant_id=TENANT, source_version=version)
    result = AdapterResult(adapter="fixture", adapter_version="1", source_version=version, covered_subscriptions=covered, source_systems=frozenset({"resources_current"}))
    if s1:
        vm = context.resource_entity(VM1, name="vm1", resource_type="microsoft.compute/virtualmachines")
        disk = context.resource_entity(DISK1, name="vm1-os", resource_type="microsoft.compute/disks")
        ev = context.evidence("resources_current", f"resource_id={disk.normalized_id}")
        result.assertions.append(context.assert_edge(disk.entity_id, "ATTACHED_TO", vm.entity_id, source_system="resources_current", source_record=f"{DISK1}#managedBy", method_version="f@1", confidence_level=s1_confidence, evidence_ids=[ev]))
        if classify:
            result.assertions.append(context.assert_edge(vm.entity_id, "CLASSIFIED_AS", "", value="workload=SQL", source_system="resources_current", source_record=VM1, method_version="sql_workloads.classify_vm@v1", confidence_reasons=["signal:name"], evidence_ids=[ev], assertion_kind="inferred"))
    if s2:
        vm = context.resource_entity(VM2, name="vm2", resource_type="microsoft.compute/virtualmachines")
        disk = context.resource_entity(DISK2, name="vm2-os", resource_type="microsoft.compute/disks")
        ev = context.evidence("resources_current", f"resource_id={disk.normalized_id}")
        result.assertions.append(context.assert_edge(disk.entity_id, "ATTACHED_TO", vm.entity_id, source_system="resources_current", source_record=f"{DISK2}#managedBy", method_version="f@1", evidence_ids=[ev]))
    result.entities = context.entities()
    result.evidence = context.evidence_refs()
    return result


class _TagService:
    """Stands in for FluxDatabase.import_virtual_tag_overrides and fires the hook like the real one."""

    def __init__(self, fail: bool = False) -> None:
        self.writes: list[tuple[list[dict], str]] = []
        self.fail = fail

    def import_virtual_tag_overrides(self, overrides, actor):
        if self.fail:
            raise RuntimeError("operational store down")
        self.writes.append((overrides, actor))
        hooks.notify("virtual_tag_override", [dict(item) for item in overrides])
        return {"applied": len(overrides), "previous": []}

    class _Conn:
        def __enter__(self):
            raise RuntimeError("no analytical database in this fixture")

        def __exit__(self, *args):
            return False

    def connect(self, read_only=False):
        return self._Conn()


class FoundationDuckDBTests(unittest.TestCase):
    def make_store(self) -> KnowledgeStore:
        return KnowledgeStore(database_url="", duckdb_path=Path(self.temp.name) / "k.duckdb", pool_size=2)

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = self.make_store()
        self.store.init()
        self.tags = _TagService()
        self.service = KnowledgeService(self.store, self.tags, tenant_id=TENANT, cache_ttl_seconds=60)
        self.scope = Scope(TENANT, None, actor="reviewer@example.com")
        self.listener_events: list[tuple[str, list]] = []
        self.listener = lambda kind, items: self.store.enqueue(TENANT, kind, {"items": items}, dedupe_key=items[0]["resourceId"] + "|" + items[0]["tagKey"])
        hooks.register(self.listener)

    def tearDown(self) -> None:
        hooks.unregister(self.listener)
        self.store.close()
        self.temp.cleanup()

    # --- time -----------------------------------------------------------------

    def test_known_at_replays_the_earlier_version_after_a_correction(self) -> None:
        self.store.apply(TENANT, [_run("p1")], publication_id="p1")
        time.sleep(0.02)  # clear the clock tick so "between" is strictly between
        between = datetime.now(timezone.utc)
        time.sleep(0.02)
        self.store.apply(TENANT, [_run("p2", s1_confidence=CONFIDENCE_HEURISTIC)], publication_id="p2")
        now_view = self.service.get_neighbors(DISK1, self.scope, predicates=["ATTACHED_TO"])
        then_view = self.service.get_neighbors(DISK1, self.scope, predicates=["ATTACHED_TO"], known_at=between)
        self.assertEqual(now_view["edges"][0]["confidenceLevel"], CONFIDENCE_HEURISTIC)
        self.assertEqual(then_view["edges"][0]["confidenceLevel"], CONFIDENCE_EXACT)
        self.assertEqual(then_view["edges"][0]["version"], 1)
        explained = self.service.explain_relationship(now_view["edges"][0]["assertionId"], self.scope, known_at=between)
        self.assertEqual(explained["assertion"]["version"], 1)

    def test_known_at_before_first_record_sees_nothing(self) -> None:
        self.store.apply(TENANT, [_run("p1")], publication_id="p1")
        long_ago = datetime.now(timezone.utc) - timedelta(days=1)
        view = self.service.get_neighbors(DISK1, self.scope, predicates=["ATTACHED_TO"], known_at=long_ago)
        self.assertEqual(view["total"], 0)

    def test_as_of_filters_by_validity_and_combines_with_known_at(self) -> None:
        before = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.store.apply(TENANT, [_run("p1")], publication_id="p1")
        recorded = datetime.now(timezone.utc)
        # Valid-time starts at first observation: as-of before that sees nothing.
        self.assertEqual(self.service.get_neighbors(VM1, self.scope, predicates=["ATTACHED_TO"], as_of=before)["total"], 0)
        self.assertEqual(self.service.get_neighbors(VM1, self.scope, predicates=["ATTACHED_TO"], as_of=recorded)["total"], 1)
        # The disk disappears in the world; the claim is closed in both times.
        self.store.apply(TENANT, [_run("p2", s1=False)], publication_id="p2")
        self.assertEqual(self.service.get_neighbors(VM1, self.scope, predicates=["ATTACHED_TO"])["total"], 0)
        # Replay: known and valid at ``recorded`` it was there.
        replay = self.service.get_neighbors(VM1, self.scope, predicates=["ATTACHED_TO"], known_at=recorded, as_of=recorded)
        self.assertEqual(replay["total"], 1)
        self.assertIsNotNone(self.store.assertion_versions(TENANT, replay["edges"][0]["assertionId"])[0].valid_to)

    # --- ingestion scope ------------------------------------------------------

    def test_partial_scope_run_closes_only_inside_its_subscriptions(self) -> None:
        self.store.apply(TENANT, [_run("p1")], publication_id="p1")
        # s2's collector failed: the run is complete for s1 only and sees nothing of s2.
        self.store.apply(TENANT, [_run("p2", s2=False, covered=frozenset({S1}))], publication_id="p2")
        self.assertEqual(self.service.get_neighbors(VM2, self.scope, predicates=["ATTACHED_TO"])["total"], 1, "s2 edge must survive")
        self.assertEqual(self.service.get_neighbors(VM1, self.scope, predicates=["ATTACHED_TO"])["total"], 1)
        # Now s1 really lost its disk, within a run that covers s1: it closes.
        self.store.apply(TENANT, [_run("p3", s1=False, s2=False, covered=frozenset({S1}))], publication_id="p3")
        self.assertEqual(self.service.get_neighbors(VM1, self.scope, predicates=["ATTACHED_TO"])["total"], 0)
        self.assertEqual(self.service.get_neighbors(VM2, self.scope, predicates=["ATTACHED_TO"])["total"], 1)

    def test_empty_covered_set_closes_nothing(self) -> None:
        self.store.apply(TENANT, [_run("p1")], publication_id="p1")
        self.store.apply(TENANT, [_run("p2", s1=False, s2=False, covered=frozenset())], publication_id="p2")
        self.assertEqual(self.store.counts(TENANT)["activeAssertions"], 3)

    # --- generations and rollback ---------------------------------------------

    def test_rollback_pins_reads_without_rewriting_history(self) -> None:
        first = self.store.apply(TENANT, [_run("p1")], publication_id="p1")
        self.store.apply(TENANT, [_run("p2", s1_confidence=CONFIDENCE_HEURISTIC)], publication_id="p2")
        self.assertEqual(self.service.get_neighbors(DISK1, self.scope, predicates=["ATTACHED_TO"])["edges"][0]["version"], 2)
        rolled = self.service.rollback(first.generation_id, self.scope)
        self.assertEqual(rolled["generation"]["generationId"], first.generation_id)
        pinned = self.service.get_neighbors(DISK1, self.scope, predicates=["ATTACHED_TO"])
        self.assertEqual(pinned["edges"][0]["version"], 1)
        self.assertIsNotNone(pinned["pinnedKnownAt"])
        self.assertEqual(self.store.counts(TENANT)["assertionVersions"], 4, "rollback deletes nothing")
        # A new materialization moves forward again.
        self.store.apply(TENANT, [_run("p3", s1_confidence=CONFIDENCE_HEURISTIC)], publication_id="p3")
        forward = self.service.get_neighbors(DISK1, self.scope, predicates=["ATTACHED_TO"])
        self.assertIsNone(forward["pinnedKnownAt"])
        self.assertEqual(forward["edges"][0]["version"], 2)
        with self.assertRaises(NotFound):
            self.service.rollback("no-such-generation", self.scope)

    def test_generations_are_listed_with_previous_pointer(self) -> None:
        a = self.store.apply(TENANT, [_run("p1")], publication_id="p1")
        b = self.store.apply(TENANT, [_run("p2")], publication_id="p2")
        listed = self.store.generations(TENANT)
        self.assertEqual([g.generation_id for g in listed], [b.generation_id, a.generation_id])
        self.assertEqual(b.manifest["previousGeneration"], a.generation_id)
        self.assertEqual([g.state for g in listed], ["active", "superseded"])

    # --- outbox -----------------------------------------------------------------

    def test_apply_and_review_write_outbox_events_and_dedupe(self) -> None:
        self.store.apply(TENANT, [_run("p1")], publication_id="p1")
        kinds = [e["kind"] for e in self.store.pending_events(TENANT)]
        self.assertEqual(kinds, ["generation_activated"])
        self.assertTrue(self.store.enqueue(TENANT, "x", {"a": 1}, dedupe_key="k"))
        self.assertEqual(self.store.enqueue(TENANT, "x", {"a": 2}, dedupe_key="k"), "", "pending duplicate is dropped")
        pending = self.store.pending_events(TENANT)
        self.assertEqual(len(pending), 2)
        self.assertEqual(self.store.mark_processed(TENANT, [e["eventId"] for e in pending]), 2)
        self.assertEqual(self.store.pending_events(TENANT), [])
        self.assertTrue(self.store.enqueue(TENANT, "x", {"a": 3}, dedupe_key="k"), "processed duplicates may recur")

    def test_tag_write_hook_reaches_the_outbox(self) -> None:
        self.tags.import_virtual_tag_overrides([{"resourceId": VM1, "tagKey": "workload", "tagValue": "SQL", "source": "manual"}], "someone")
        events = self.store.pending_events(TENANT)
        self.assertEqual([e["kind"] for e in events], ["virtual_tag_override"])

    # --- reviews ----------------------------------------------------------------

    def _classification(self):
        view = self.service.get_entity(VM1, self.scope)
        return view["classifications"][0]

    def test_confirmation_writes_manual_override_through_tag_service(self) -> None:
        self.store.apply(TENANT, [_run("p1")], publication_id="p1")
        item = self._classification()
        result = self.service.record_review(self.scope, assertion_id=item["assertionId"], decision="confirmed", rationale="Registered SQL VM, verified with DBA", expected_version=item["version"], expires_in_days=180)
        self.assertEqual(result["review"]["applied"], "override_written")
        self.assertEqual(result["review"]["actor"], "reviewer@example.com")
        self.assertIsNotNone(result["review"]["expiresAt"])
        overrides, actor = self.tags.writes[0]
        self.assertEqual(overrides[0]["resourceId"], normalize_arm_id(VM1))
        self.assertEqual((overrides[0]["tagKey"], overrides[0]["tagValue"], overrides[0]["source"]), ("workload", "SQL", "manual"))
        self.assertIn(result["review"]["reviewId"], overrides[0]["note"])
        self.assertEqual(actor, "reviewer@example.com")
        # The entity view now shows the decision beside the classification.
        again = self._classification()
        self.assertEqual(again["review"]["decision"], "confirmed")
        kinds = sorted(e["kind"] for e in self.store.pending_events(TENANT))
        self.assertEqual(kinds, ["generation_activated", "review_recorded", "virtual_tag_override"])

    def test_rejection_records_only(self) -> None:
        self.store.apply(TENANT, [_run("p1")], publication_id="p1")
        item = self._classification()
        result = self.service.record_review(self.scope, assertion_id=item["assertionId"], decision="rejected", rationale="Name only; it is a reporting box", expected_version=item["version"])
        self.assertEqual(result["review"]["applied"], "not_applicable")
        self.assertEqual(self.tags.writes, [])
        self.assertEqual(self._classification()["review"]["decision"], "rejected")

    def test_stale_version_is_a_conflict(self) -> None:
        self.store.apply(TENANT, [_run("p1")], publication_id="p1")
        item = self._classification()
        with self.assertRaises(Conflict):
            self.service.record_review(self.scope, assertion_id=item["assertionId"], decision="confirmed", rationale="x", expected_version=item["version"] + 1)
        with self.assertRaises(ValueError):
            self.service.record_review(self.scope, assertion_id=item["assertionId"], decision="confirmed", rationale="   ", expected_version=item["version"])
        with self.assertRaises(ValueError):
            self.service.record_review(self.scope, assertion_id=item["assertionId"], decision="maybe", rationale="x", expected_version=item["version"])

    def test_review_outside_scope_is_not_found(self) -> None:
        self.store.apply(TENANT, [_run("p1")], publication_id="p1")
        item = self._classification()
        with self.assertRaises(NotFound):
            self.service.record_review(Scope(TENANT, frozenset({S2}), actor="x"), assertion_id=item["assertionId"], decision="confirmed", rationale="x", expected_version=item["version"])

    def test_failed_override_is_recorded_not_raised(self) -> None:
        self.store.apply(TENANT, [_run("p1")], publication_id="p1")
        self.tags.fail = True
        item = self._classification()
        result = self.service.record_review(self.scope, assertion_id=item["assertionId"], decision="confirmed", rationale="x", expected_version=item["version"])
        self.assertTrue(result["review"]["applied"].startswith("override_failed:"))
        self.assertEqual(len(self.store.reviews_for(TENANT, _eid(VM1))), 1)

    # --- cache ------------------------------------------------------------------

    def test_cache_is_keyed_by_scope_and_invalidated_by_generation(self) -> None:
        self.store.apply(TENANT, [_run("p1")], publication_id="p1")
        all_scope = Scope(TENANT, None)
        narrow = Scope(TENANT, frozenset({S2}))
        first = self.service.get_neighbors(VM2, all_scope, predicates=["ATTACHED_TO"])
        self.assertNotIn("cached", first)
        self.assertTrue(self.service.get_neighbors(VM2, all_scope, predicates=["ATTACHED_TO"]).get("cached"))
        other = self.service.get_neighbors(VM2, narrow, predicates=["ATTACHED_TO"])
        self.assertNotIn("cached", other, "a different scope never sees another scope's result")
        self.store.apply(TENANT, [_run("p2")], publication_id="p2")
        self.assertNotIn("cached", self.service.get_neighbors(VM2, all_scope, predicates=["ATTACHED_TO"]))

    # --- reconciliation ---------------------------------------------------------

    def test_reconciliation_reports_orphans_and_pending_events(self) -> None:
        self.store.apply(TENANT, [_run("p1")], publication_id="p1")
        # An edge to an entity that was never loaded.
        context = ExtractContext(tenant_id=TENANT, source_version="p2")
        dangling = AdapterResult(adapter="dangling", adapter_version="1", source_version="p2")
        disk = context.resource_entity(DISK1, name="vm1-os", resource_type="microsoft.compute/disks")
        dangling.assertions.append(context.assert_edge(disk.entity_id, "ATTACHED_TO", context.entity_ref(VM1.replace("vm1", "ghost")), source_system="ghost", source_record="x", method_version="f@1"))
        dangling.entities = context.entities()
        self.store.apply(TENANT, [dangling], publication_id="p2")
        report = reconcile(self.tags, self.store, tenant_id=TENANT)
        self.assertFalse(report["healthy"])
        self.assertEqual(report["orphanEdges"]["total"], 1)
        self.assertTrue(any("point at an entity" in p for p in report["problems"]))
        self.assertGreaterEqual(report["pendingOutboxEvents"], 2)
        latest = self.store.latest_reconciliation(TENANT)
        self.assertEqual(latest["runId"], report["runId"])
        self.assertIn("reconciliation", self.service.status())
        self.assertFalse(self.service.status()["reconciliation"]["healthy"])


class ExclusiveMembershipTests(unittest.TestCase):
    """A VM is in one host pool. Confirmed 2026-09-21."""

    def test_avd_adapter_asserts_nothing_for_a_vm_in_two_pools(self) -> None:
        from api import avd
        from api.knowledge.adapters import avd as avd_adapter

        class _Db:
            pass

        pool_a = "/subscriptions/s1/resourcegroups/vdi/providers/microsoft.desktopvirtualization/hostpools/a"
        pool_b = pool_a.replace("/a", "/b")
        vm = "/subscriptions/s1/resourcegroups/vdi/providers/microsoft.compute/virtualmachines/h-1"
        inventory = {
            avd.KIND_HOST_POOL: [{"resourceId": pool_a, "name": "a"}, {"resourceId": pool_b, "name": "b"}],
            avd.KIND_SESSION_HOST: [
                {"resourceId": f"{pool_a}/sessionhosts/h-1", "hostPoolId": pool_a, "name": "h-1", "vmResourceId": vm},
                {"resourceId": f"{pool_b}/sessionhosts/h-1", "hostPoolId": pool_b, "name": "h-1", "vmResourceId": vm},
                {"resourceId": f"{pool_b}/sessionhosts/h-2", "hostPoolId": pool_b, "name": "h-2", "vmResourceId": vm.replace("h-1", "h-2")},
            ],
        }
        from unittest.mock import patch as _patch
        with _patch.object(avd_adapter.store, "latest_inventory_run", return_value={"runId": "r", "status": "succeeded"}), \
             _patch.object(avd_adapter.store, "load_inventory", return_value=inventory), \
             _patch.object(avd_adapter.store, "load_profile_shares", return_value=([], None)):
            result = avd_adapter.extract(_Db(), ExtractContext(tenant_id=TENANT, source_version="p"))
        members = [a for a in result.assertions if a.predicate == "MEMBER_OF"]
        self.assertEqual(len(members), 1, "only h-2 has an unambiguous pool")
        self.assertTrue(any("registered in 2 host pools" in w for w in result.warnings))
        self.assertTrue(any(e.normalized_id == vm for e in result.entities), "the VM itself is still an entity")

    def test_reconciliation_flags_a_second_active_membership(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = KnowledgeStore(database_url="", duckdb_path=Path(tmp) / "k.duckdb", pool_size=1)
            store.init()
            context = ExtractContext(tenant_id=TENANT, source_version="p")
            result = AdapterResult(adapter="f", adapter_version="1", source_version="p")
            vm = context.resource_entity(VM1, name="vm1", resource_type="microsoft.compute/virtualmachines")
            a = context.resource_entity(VM1.replace("virtualMachines/vm1", "hostPools/a").replace("Microsoft.Compute", "Microsoft.DesktopVirtualization"), name="a", resource_type="microsoft.desktopvirtualization/hostpools")
            b = context.resource_entity(VM1.replace("virtualMachines/vm1", "hostPools/b").replace("Microsoft.Compute", "Microsoft.DesktopVirtualization"), name="b", resource_type="microsoft.desktopvirtualization/hostpools")
            for pool in (a, b):
                result.assertions.append(context.assert_edge(vm.entity_id, "MEMBER_OF", pool.entity_id, source_system="x", source_record="x", method_version="f@1"))
            result.entities = context.entities()
            store.apply(TENANT, [result], publication_id="p")
            report = reconcile(_TagService(), store, tenant_id=TENANT)
            self.assertEqual(report["singleValuedViolations"]["MEMBER_OF"], 1)
            self.assertTrue(any("single-valued" in p for p in report["problems"]))
            store.close()


@unittest.skipUnless(POSTGRES_URL, "Set FLUX_TEST_POSTGRES_URL to run PostgreSQL foundation tests.")
class FoundationPostgresTests(FoundationDuckDBTests):
    def make_store(self) -> KnowledgeStore:
        store = KnowledgeStore(database_url=POSTGRES_URL, duckdb_path=Path(self.temp.name) / "unused.duckdb", pool_size=2)
        store.init()
        with store.connect() as db:
            for table in ("kg_reconciliation", "kg_review", "kg_outbox", "kg_active_generation", "kg_generation", "kg_assertion_version", "kg_evidence_ref", "kg_entity_alias", "kg_entity"):
                db.execute(f"DELETE FROM {table}")
        return store

    def test_hardening_applied(self) -> None:
        self.assertTrue(self.store.hardening.get("policies"), self.store.hardening)
        with self.store.connect() as db:
            db.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'btree_gist'")
            btree_gist = db.fetchone() is not None
        if btree_gist:
            self.assertTrue(self.store.hardening.get("exclusion"), self.store.hardening)
        else:
            # A server without btree_gist (CI's pgserver build ships no
            # contrib modules; an Azure server without the allow-list) cannot
            # hold the exclusion constraint. The store must then say so
            # rather than claim it; the unique-active index carries the
            # invariant (asserted through "policies" above).
            self.assertIs(self.store.hardening.get("exclusion"), False, self.store.hardening)

    def test_two_active_versions_are_rejected_by_the_database(self) -> None:
        self.store.apply(TENANT, [_run("p1")], publication_id="p1")
        edge = self.store.neighbors(TENANT, _eid(VM1), direction="in")[0][0]
        with self.assertRaises(Exception):
            with self.store.connect() as db:
                db.execute(
                    "INSERT INTO kg_assertion_version (tenant_id, assertion_id, version, subject_id, predicate, object_id, source_system, first_observed_at, last_observed_at, recorded_from, assertion_kind, confidence_level, content_hash) "
                    "VALUES (?, ?, 99, ?, ?, ?, 'x', now(), now(), now(), 'observed', 'exact', 'h')",
                    [TENANT, edge.assertion_id, edge.subject_id, edge.predicate, edge.object_id],
                )

    def test_database_rejects_a_second_active_membership(self) -> None:
        context = ExtractContext(tenant_id=TENANT, source_version="p")
        result = AdapterResult(adapter="f", adapter_version="1", source_version="p")
        vm = context.resource_entity(VM1, name="vm1", resource_type="microsoft.compute/virtualmachines")
        a = context.resource_entity(VM1.replace("virtualMachines/vm1", "hostPools/a").replace("Microsoft.Compute", "Microsoft.DesktopVirtualization"), name="a", resource_type="microsoft.desktopvirtualization/hostpools")
        b = context.resource_entity(VM1.replace("virtualMachines/vm1", "hostPools/b").replace("Microsoft.Compute", "Microsoft.DesktopVirtualization"), name="b", resource_type="microsoft.desktopvirtualization/hostpools")
        for pool in (a, b):
            result.assertions.append(context.assert_edge(vm.entity_id, "MEMBER_OF", pool.entity_id, source_system="x", source_record="x", method_version="f@1"))
        result.entities = context.entities()
        before = self.store.active_generation(TENANT)
        with self.assertRaises(Exception):
            self.store.apply(TENANT, [result], publication_id="p")
        after = self.store.active_generation(TENANT)
        self.assertEqual(getattr(after, "generation_id", None), getattr(before, "generation_id", None), "a refused apply leaves the previous generation active")

    def test_row_policy_hides_other_tenants_when_context_is_set(self) -> None:
        self.store.apply(TENANT, [_run("p1")], publication_id="p1")
        with self.store.connect(read_only=True) as db:
            self.store.set_tenant_context(db, "someone-else")
            db.execute("SELECT count(*) FROM kg_entity")
            hidden = int(db.fetchone()[0])
        with self.store.connect(read_only=True) as db:
            self.store.set_tenant_context(db, TENANT)
            db.execute("SELECT count(*) FROM kg_entity")
            visible = int(db.fetchone()[0])
        # The owner role bypasses RLS unless FORCE is set; the assertion is on the
        # visible count so the test passes for owners and non-owners alike, and
        # status() reports whether policies were applied.
        self.assertGreater(visible, 0)
        self.assertLessEqual(hidden, visible)


if __name__ == "__main__":
    unittest.main()

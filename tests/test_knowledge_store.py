"""Knowledge store contract tests.

Run on the DuckDB fallback always, and on real PostgreSQL when
FLUX_TEST_POSTGRES_URL is set (docker-compose.test.yml provides one). The
PostgreSQL run is the one that counts for transaction and constraint
behaviour; the DuckDB run keeps the suite honest without infrastructure.
"""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

from api.knowledge.adapters.common import ExtractContext
from api.knowledge.identity import entity_id, normalize_arm_id
from api.knowledge.models import AdapterResult, CONFIDENCE_EXACT, CONFIDENCE_HEURISTIC
from api.knowledge.store import MIGRATION_VERSION, KnowledgeStore

POSTGRES_URL = os.getenv("FLUX_TEST_POSTGRES_URL", "").strip()
TENANT = "test-tenant"

RG = "/subscriptions/s1/resourceGroups/rg1"
VM = f"{RG}/providers/Microsoft.Compute/virtualMachines/vm1"
VM2 = f"{RG}/providers/Microsoft.Compute/virtualMachines/vm2"
DISK = f"{RG}/providers/Microsoft.Compute/disks/vm1-os"
NIC = f"{RG}/providers/Microsoft.Network/networkInterfaces/vm1-nic"


def _eid(resource_id: str) -> str:
    return entity_id(TENANT, "azure", normalize_arm_id(resource_id))


def _result(version: str, *, attach_disk_to: str = VM, include_nic: bool = True, complete: bool = True, confidence: str = CONFIDENCE_EXACT) -> AdapterResult:
    context = ExtractContext(tenant_id=TENANT, source_version=version)
    result = AdapterResult(adapter="fixture", adapter_version="1", source_version=version, complete=complete)
    vm = context.resource_entity(VM, name="vm1", resource_type="microsoft.compute/virtualmachines")
    context.resource_entity(VM2, name="vm2", resource_type="microsoft.compute/virtualmachines")
    disk = context.resource_entity(DISK, name="vm1-os", resource_type="microsoft.compute/disks")
    assert vm and disk
    evidence = context.evidence("resources_current", f"resource_id={disk.normalized_id}")
    result.assertions.extend(context.contains(vm, source_system="resources_current", evidence_ids=[evidence]))
    result.assertions.append(
        context.assert_edge(
            disk.entity_id, "ATTACHED_TO", context.entity_ref(attach_disk_to),
            source_system="resources_current", source_record=f"{DISK}#managedBy",
            method_version="fixture@1", confidence_level=confidence, evidence_ids=[evidence],
        )
    )
    if include_nic:
        nic = context.resource_entity(NIC, name="vm1-nic", resource_type="microsoft.network/networkinterfaces")
        assert nic
        result.assertions.append(
            context.assert_edge(
                nic.entity_id, "ATTACHED_TO", vm.entity_id,
                source_system="resources_current", source_record=f"{NIC}#properties.virtualMachine.id",
                method_version="fixture@1", evidence_ids=[evidence],
            )
        )
    result.entities = context.entities()
    result.evidence = context.evidence_refs()
    return result


class KnowledgeStoreDuckDBTests(unittest.TestCase):
    backend = "duckdb"

    def make_store(self) -> KnowledgeStore:
        return KnowledgeStore(database_url="", duckdb_path=Path(self.temp.name) / "knowledge.duckdb", pool_size=2)

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = self.make_store()
        self.store.init()

    def tearDown(self) -> None:
        self.store.close()
        self.temp.cleanup()

    def test_init_is_idempotent_and_records_version(self) -> None:
        self.store.init()
        with self.store.connect(read_only=True) as db:
            db.execute("SELECT count(*) FROM schema_migrations WHERE version = ?", [MIGRATION_VERSION])
            self.assertEqual(db.fetchone()[0], 1, "the current version is recorded exactly once; earlier versions may remain")

    def test_apply_creates_generation_and_entities(self) -> None:
        generation = self.store.apply(TENANT, [_result("p1")], publication_id="p1")
        self.assertEqual(generation.state, "active")
        active = self.store.active_generation(TENANT)
        assert active is not None
        self.assertEqual(active.generation_id, generation.generation_id)
        counts = self.store.counts(TENANT)
        self.assertEqual(counts["entities"], 6)  # sub, rg, vm1, vm2, disk, nic
        self.assertEqual(counts["activeAssertions"], 4)  # 2 contains + 2 attached
        self.assertEqual(self.store.resolve_alias(TENANT, "azure", normalize_arm_id(VM.upper())), _eid(VM))

    def test_identical_rerun_adds_no_versions(self) -> None:
        self.store.apply(TENANT, [_result("p1")], publication_id="p1")
        self.store.apply(TENANT, [_result("p2")], publication_id="p2")
        counts = self.store.counts(TENANT)
        self.assertEqual(counts["activeAssertions"], 4)
        self.assertEqual(counts["assertionVersions"], 4)
        edges, _ = self.store.neighbors(TENANT, _eid(VM), predicates=["ATTACHED_TO"], direction="in")
        self.assertTrue(all(edge.source_version == "p2" for edge in edges))

    def test_changed_claim_closes_old_version_and_opens_new(self) -> None:
        self.store.apply(TENANT, [_result("p1")], publication_id="p1")
        self.store.apply(TENANT, [_result("p2", confidence=CONFIDENCE_HEURISTIC)], publication_id="p2")
        edges, _ = self.store.neighbors(TENANT, _eid(DISK), predicates=["ATTACHED_TO"], direction="out")
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0].version, 2)
        self.assertEqual(edges[0].confidence_level, CONFIDENCE_HEURISTIC)
        history = self.store.assertion_versions(TENANT, edges[0].assertion_id)
        self.assertEqual([item.version for item in history], [2, 1])
        self.assertIsNotNone(history[1].recorded_to)
        self.assertIsNone(history[0].recorded_to)

    def test_retarget_is_a_new_assertion_and_old_one_closes(self) -> None:
        self.store.apply(TENANT, [_result("p1")], publication_id="p1")
        self.store.apply(TENANT, [_result("p2", attach_disk_to=VM2)], publication_id="p2")
        to_vm1, _ = self.store.neighbors(TENANT, _eid(VM), predicates=["ATTACHED_TO"], direction="in")
        to_vm2, _ = self.store.neighbors(TENANT, _eid(VM2), predicates=["ATTACHED_TO"], direction="in")
        self.assertEqual({edge.subject_id for edge in to_vm1}, {_eid(NIC)})
        self.assertEqual({edge.subject_id for edge in to_vm2}, {_eid(DISK)})

    def test_partial_run_closes_nothing(self) -> None:
        self.store.apply(TENANT, [_result("p1")], publication_id="p1")
        self.store.apply(TENANT, [_result("p2", include_nic=False, complete=False)], publication_id="p2")
        edges, total = self.store.neighbors(TENANT, _eid(VM), predicates=["ATTACHED_TO"], direction="in")
        self.assertEqual(total, 2, "a partial run must not delete the NIC edge it did not see")

    def test_complete_run_closes_missing_edges(self) -> None:
        self.store.apply(TENANT, [_result("p1")], publication_id="p1")
        self.store.apply(TENANT, [_result("p2", include_nic=False)], publication_id="p2")
        edges, total = self.store.neighbors(TENANT, _eid(VM), predicates=["ATTACHED_TO"], direction="in")
        self.assertEqual(total, 1)
        self.assertEqual(edges[0].subject_id, _eid(DISK))
        self.assertEqual(self.store.counts(TENANT)["assertionVersions"], 4, "closed versions are retained")

    def test_neighbors_paginate_deterministically(self) -> None:
        self.store.apply(TENANT, [_result("p1")], publication_id="p1")
        first, total = self.store.neighbors(TENANT, _eid(VM), direction="both", limit=1, offset=0)
        second, _ = self.store.neighbors(TENANT, _eid(VM), direction="both", limit=1, offset=1)
        self.assertEqual(total, 3)  # contains(in) + 2 attached(in)
        self.assertNotEqual(first[0].assertion_id, second[0].assertion_id)

    def test_search_and_evidence(self) -> None:
        self.store.apply(TENANT, [_result("p1")], publication_id="p1")
        found = self.store.search_entities(TENANT, "VM1", entity_type="vm")
        self.assertEqual([item.display_name for item in found], ["vm1"])
        edges, _ = self.store.neighbors(TENANT, _eid(DISK), predicates=["ATTACHED_TO"], direction="out")
        evidence = self.store.get_evidence(TENANT, edges[0].evidence_refs)
        self.assertEqual(len(evidence), 1)
        self.assertEqual(next(iter(evidence.values())).source_system, "resources_current")

    def test_tenants_do_not_see_each_other(self) -> None:
        self.store.apply(TENANT, [_result("p1")], publication_id="p1")
        self.assertIsNone(self.store.get_entity("other-tenant", _eid(VM)))
        self.assertEqual(self.store.search_entities("other-tenant", "vm"), [])
        self.assertEqual(self.store.neighbors("other-tenant", _eid(VM))[1], 0)

    # --- sweep 2026-09-23 ---------------------------------------------------

    def test_claim_seen_again_after_closing_continues_its_history(self) -> None:
        """Prod failed with a duplicate (assertion_id, version=1) when an edge
        closed by a complete run was observed again."""
        self.store.apply(TENANT, [_result("p1")], publication_id="p1")
        self.store.apply(TENANT, [_result("p2", include_nic=False)], publication_id="p2")
        self.store.apply(TENANT, [_result("p3")], publication_id="p3")
        edges, _ = self.store.neighbors(TENANT, _eid(NIC), predicates=["ATTACHED_TO"], direction="out")
        self.assertEqual(len(edges), 1)
        history = self.store.assertion_versions(TENANT, edges[0].assertion_id)
        self.assertEqual([item.version for item in history], [2, 1])
        self.assertIsNotNone(history[1].recorded_to)
        self.assertIsNone(history[0].recorded_to)
        self.assertLessEqual(history[1].recorded_to, history[0].recorded_from)

    def _membership(self, version: str, pool_name: str) -> AdapterResult:
        context = ExtractContext(tenant_id=TENANT, source_version=version)
        result = AdapterResult(adapter="avd-fixture", adapter_version="1", source_version=version, complete=False)
        vm = context.resource_entity(VM, name="vm1", resource_type="microsoft.compute/virtualmachines")
        pool = context.resource_entity(
            f"{RG}/providers/Microsoft.DesktopVirtualization/hostPools/{pool_name}", name=pool_name,
            resource_type="microsoft.desktopvirtualization/hostpools",
        )
        assert vm and pool
        result.assertions.append(
            context.assert_edge(
                vm.entity_id, "MEMBER_OF", pool.entity_id, source_system="avd_inventory",
                source_record=f"{VM}#hostPool", method_version="fixture@1",
            )
        )
        result.entities = context.entities()
        return result

    def test_vm_moving_host_pool_supersedes_its_membership(self) -> None:
        """A single-valued MEMBER_OF must close before its successor is
        inserted, or the PostgreSQL one-pool index rejects the generation."""
        self.store.apply(TENANT, [self._membership("p1", "pool-a")], publication_id="p1")
        self.store.apply(TENANT, [self._membership("p2", "pool-b")], publication_id="p2")
        edges, total = self.store.neighbors(TENANT, _eid(VM), predicates=["MEMBER_OF"], direction="out")
        self.assertEqual(total, 1)
        self.assertTrue(edges[0].object_id.endswith("") and edges[0].source_version == "p2")
        self.store.apply(TENANT, [self._membership("p3", "pool-a")], publication_id="p3")
        edges, total = self.store.neighbors(TENANT, _eid(VM), predicates=["MEMBER_OF"], direction="out")
        self.assertEqual(total, 1, "moving back reopens pool-a at the next version")
        self.assertEqual(edges[0].version, 2)

    def test_thin_adapter_record_does_not_blank_a_rich_one(self) -> None:
        import dataclasses

        rich = _result("p1")
        context = ExtractContext(tenant_id=TENANT, source_version="p1")
        thin_vm = context.resource_entity(VM, name="", resource_type="microsoft.compute/virtualmachines")
        assert thin_vm
        thin = AdapterResult(adapter="thin", adapter_version="1", source_version="p1", complete=False)
        thin.entities = [dataclasses.replace(thin_vm, display_name=VM.lower(), region="", properties={})]
        for entity in rich.entities:
            if entity.entity_id == thin_vm.entity_id:
                rich.entities[rich.entities.index(entity)] = dataclasses.replace(entity, region="westus3", properties={"sku": "D4s"})
        self.store.apply(TENANT, [rich, thin], publication_id="p1")
        stored = self.store.get_entity(TENANT, _eid(VM))
        assert stored is not None
        self.assertEqual(stored.display_name, "vm1")
        self.assertEqual(stored.region, "westus3")
        self.assertEqual(stored.properties.get("sku"), "D4s")
        # A later thin-only apply keeps the stored values too.
        self.store.apply(TENANT, [thin], publication_id="p2")
        stored = self.store.get_entity(TENANT, _eid(VM))
        assert stored is not None
        self.assertEqual(stored.region, "westus3")
        self.assertEqual(stored.properties.get("sku"), "D4s")

    def test_failed_apply_leaves_the_previous_generation(self) -> None:
        self.store.apply(TENANT, [_result("p1")], publication_id="p1")
        before = self.store.active_generation(TENANT)
        assert before is not None
        broken = _result("p2", confidence=CONFIDENCE_HEURISTIC)
        broken.assertions[-1].assertion_id = None  # type: ignore[assignment]  # NOT NULL violation after earlier writes
        with self.assertRaises(Exception):
            self.store.apply(TENANT, [broken], publication_id="p2")
        after = self.store.active_generation(TENANT)
        assert after is not None
        self.assertEqual(after.generation_id, before.generation_id)
        self.assertEqual(self.store.counts(TENANT)["assertionVersions"], 4, "no half-written versions survive")
        self.assertEqual(self.store.counts(TENANT)["activeAssertions"], 4)
        self.assertEqual([g.state for g in self.store.generations(TENANT)], ["active"])

    def test_stale_check_ignores_declared_review_claims(self) -> None:
        from datetime import datetime, timedelta, timezone

        self.store.apply(TENANT, [_result("p1")], publication_id="p1")
        context = ExtractContext(tenant_id=TENANT, source_version="review")
        review = AdapterResult(adapter="review", adapter_version="1", source_version="review", complete=False)
        review.assertions.append(
            context.assert_edge(_eid(VM), "REQUIRES", _eid(VM2), source_system="review", source_record="prereq", method_version="review@1")
        )
        self.store.apply(TENANT, [review], publication_id="review")
        later = datetime.now(timezone.utc) + timedelta(days=30)
        self.assertEqual(self.store.stale_assertions(TENANT, later), 4)


@unittest.skipUnless(POSTGRES_URL, "Set FLUX_TEST_POSTGRES_URL to run PostgreSQL knowledge store tests.")
class KnowledgeStorePostgresTests(KnowledgeStoreDuckDBTests):
    backend = "postgres"

    def make_store(self) -> KnowledgeStore:
        store = KnowledgeStore(database_url=POSTGRES_URL, duckdb_path=Path(self.temp.name) / "unused.duckdb", pool_size=2)
        store.init()
        with store.connect() as db:
            for table in ("kg_active_generation", "kg_generation", "kg_assertion_version", "kg_evidence_ref", "kg_entity_alias", "kg_entity"):
                db.execute(f"DELETE FROM {table}")
        return store

    def test_generation_switch_is_transactional(self) -> None:
        self.store.apply(TENANT, [_result("p1")], publication_id="p1")
        before = self.store.active_generation(TENANT)
        assert before is not None
        broken = _result("p2")
        broken.assertions[0].predicate = "X" * 2000  # exceeds nothing in PG varchar, so force a real failure instead:
        broken.assertions[0].assertion_id = None  # type: ignore[assignment]  # NOT NULL violation
        with self.assertRaises(Exception):
            self.store.apply(TENANT, [broken], publication_id="p2")
        after = self.store.active_generation(TENANT)
        assert after is not None
        self.assertEqual(after.generation_id, before.generation_id, "a failed apply leaves the previous generation active")
        self.assertEqual(self.store.counts(TENANT)["activeAssertions"], 4)


if __name__ == "__main__":
    unittest.main()


class BackendPathTests(unittest.TestCase):
    def test_postgres_backend_never_touches_the_duckdb_path(self) -> None:
        # A path that cannot be created: the PostgreSQL backend must not try.
        impossible = Path("Z:/no/such/drive/knowledge.duckdb") if os.name == "nt" else Path("/proc/no/such/dir/knowledge.duckdb")
        store = KnowledgeStore(database_url="postgresql://x@127.0.0.1:1/x?sslmode=disable", duckdb_path=impossible, pool_size=1)
        self.assertEqual(store.backend, "postgres")
        self.assertFalse(impossible.parent.exists())


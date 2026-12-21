"""Synthetic load for the knowledge store: sizing scenarios from the spec (§12).

Builds N entities and ~8N assertions with realistic skew (a few shared hubs
with very high in-degree), applies them as one generation, then measures
p50/p95 for entity lookup, one-hop expansion at ordinary and hub nodes, and a
daily-change re-apply at 1%. Fixtures, not estate estimates.

    python scripts/knowledge_loadtest.py --url postgresql://flux@127.0.0.1:55432/flux_load?sslmode=disable --entities 10000
"""
from __future__ import annotations

import argparse
import random
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.knowledge.adapters.common import ExtractContext  # noqa: E402
from api.knowledge.models import AdapterResult, CONFIDENCE_HEURISTIC  # noqa: E402
from api.knowledge.store import KnowledgeStore  # noqa: E402

TENANT = "load"


def build(n_entities: int, seed: int, *, change_fraction: float = 0.0, hub_count: int = 3) -> AdapterResult:
    rng = random.Random(seed)
    context = ExtractContext(tenant_id=TENANT, source_version=f"load:{seed}")
    result = AdapterResult(adapter="load", adapter_version="1", source_version=context.source_version)
    subs = [f"{i:08x}-0000-4000-8000-000000000000" for i in range(20)]
    vms = []
    hubs = []
    for i in range(hub_count):
        hub = context.resource_entity(f"/subscriptions/{subs[0]}/resourceGroups/shared/providers/Microsoft.Storage/storageAccounts/hub{i}", name=f"hub{i}", resource_type="microsoft.storage/storageaccounts")
        hubs.append(hub)
    n_vm = max(1, n_entities // 4)
    for i in range(n_vm):
        sub = subs[i % len(subs)]
        rg = f"rg{i % 200}"
        vm = context.resource_entity(f"/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Compute/virtualMachines/vm{i}", name=f"vm{i}", resource_type="microsoft.compute/virtualmachines")
        vms.append(vm)
        ev = context.evidence("resources_current", f"resource_id={vm.normalized_id}")
        result.assertions.extend(context.contains(vm, source_system="resources_current", evidence_ids=[ev]))
        for d in range(2):
            disk = context.resource_entity(f"/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Compute/disks/vm{i}-d{d}", name=f"vm{i}-d{d}", resource_type="microsoft.compute/disks")
            conf = CONFIDENCE_HEURISTIC if (change_fraction and rng.random() < change_fraction) else "exact"
            result.assertions.append(context.assert_edge(disk.entity_id, "ATTACHED_TO", vm.entity_id, source_system="resources_current", source_record=f"{disk.canonical_id}#managedBy", method_version="load@1", confidence_level=conf, evidence_ids=[ev]))
            result.assertions.extend(context.contains(disk, source_system="resources_current", evidence_ids=[ev]))
        nic = context.resource_entity(f"/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Network/networkInterfaces/vm{i}-nic", name=f"vm{i}-nic", resource_type="microsoft.network/networkinterfaces")
        result.assertions.append(context.assert_edge(nic.entity_id, "ATTACHED_TO", vm.entity_id, source_system="resources_current", source_record=f"{nic.canonical_id}#properties.virtualMachine.id", method_version="load@1", evidence_ids=[ev]))
        result.assertions.extend(context.contains(nic, source_system="resources_current", evidence_ids=[ev]))
        # Every VM uses one hub: the hub's in-degree is n_vm.
        result.assertions.append(context.assert_edge(vm.entity_id, "USES", hubs[i % hub_count].entity_id, source_system="load", source_record="hub", method_version="load@1", evidence_ids=[ev]))
        if i % 7 == 0:
            result.assertions.append(context.assert_edge(vm.entity_id, "CLASSIFIED_AS", "", value="workload=SQL", source_system="resources_current", source_record=vm.canonical_id, method_version="load@1", evidence_ids=[ev], assertion_kind="inferred"))
    result.entities = context.entities()
    result.evidence = context.evidence_refs()
    return result, vms, hubs


def timed(fn, n: int) -> tuple[float, float]:
    samples = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t) * 1000)
    samples.sort()
    return statistics.median(samples), samples[int(len(samples) * 0.95) - 1]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--entities", type=int, default=10_000)
    parser.add_argument("--queries", type=int, default=200)
    args = parser.parse_args()
    store = KnowledgeStore(database_url=args.url, duckdb_path=Path("data/loadtest-unused.duckdb"), pool_size=4)
    store.init()
    with store.connect() as db:
        for table in ("kg_reconciliation", "kg_review", "kg_outbox", "kg_active_generation", "kg_generation", "kg_assertion_version", "kg_evidence_ref", "kg_entity_alias", "kg_entity"):
            db.execute(f"DELETE FROM {table} WHERE tenant_id = ?", [TENANT])

    result, vms, hubs = build(args.entities, seed=1)
    t = time.perf_counter()
    gen = store.apply(TENANT, [result], publication_id="load:1")
    apply_s = time.perf_counter() - t
    print(f"entities={gen.entity_count} assertions={gen.assertion_count} apply={apply_s:.1f}s")

    rng = random.Random(7)
    sample = [rng.choice(vms) for _ in range(args.queries)]
    p50, p95 = timed(lambda: store.get_entity(TENANT, rng.choice(sample).entity_id), args.queries)
    print(f"entity lookup      p50={p50:.1f}ms p95={p95:.1f}ms")
    p50, p95 = timed(lambda: store.neighbors(TENANT, rng.choice(sample).entity_id, direction="both", limit=100), args.queries)
    print(f"one-hop (vm)       p50={p50:.1f}ms p95={p95:.1f}ms")
    p50, p95 = timed(lambda: store.neighbors(TENANT, hubs[0].entity_id, direction="in", limit=100, offset=rng.randint(0, 1000)), max(20, args.queries // 5))
    print(f"one-hop (hub, in-degree {len(vms) // len(hubs)}) p50={p50:.1f}ms p95={p95:.1f}ms")
    p50, p95 = timed(lambda: store.search_entities(TENANT, f"vm{rng.randint(0, len(vms) - 1)}", limit=25), max(20, args.queries // 5))
    print(f"search (LIKE)      p50={p50:.1f}ms p95={p95:.1f}ms")

    changed, _, _ = build(args.entities, seed=1, change_fraction=0.01)
    t = time.perf_counter()
    gen2 = store.apply(TENANT, [changed], publication_id="load:2")
    print(f"re-apply 1% change  {time.perf_counter() - t:.1f}s; versions now {store.counts(TENANT)['assertionVersions']}")
    with store.connect(read_only=True) as db:
        if db.backend == "postgres":
            db.execute("SELECT pg_size_pretty(pg_total_relation_size('knowledge.kg_assertion_version')), pg_size_pretty(pg_total_relation_size('knowledge.kg_entity'))")
            print("sizes assertions/entities:", db.fetchone())
    store.close()


if __name__ == "__main__":
    main()

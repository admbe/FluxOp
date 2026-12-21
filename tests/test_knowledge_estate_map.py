"""Estate-map API (docs/ESTATE-MAP.md §2): shape, folding, money, flags,
scope, limits, caching and the route.

The knowledge store runs on DuckDB always and on PostgreSQL when
FLUX_TEST_POSTGRES_URL is set; the analytical side is a small in-memory
DuckDB with just the tables the map reads.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import duckdb

from api import storage_audit_store
from api.knowledge import estate_map as estate_map_module
from api.knowledge.adapters.common import ExtractContext
from api.knowledge.authorization import Scope
from api.knowledge.estate_map import AVD_PENDING_WARNING, EstateMap
from api.knowledge.identity import entity_id, normalize_arm_id
from api.knowledge.models import AdapterResult
from api.knowledge.service import KnowledgeService
from api.knowledge.store import KnowledgeStore

POSTGRES_URL = os.getenv("FLUX_TEST_POSTGRES_URL", "").strip()
TENANT = "t"
RG1 = "/subscriptions/s1/resourceGroups/rg1/providers"
RG2 = "/subscriptions/s2/resourceGroups/rg2/providers"
VM1 = f"{RG1}/Microsoft.Compute/virtualMachines/vm1"
VM2 = f"{RG1}/Microsoft.Compute/virtualMachines/host1"
VM3 = f"{RG2}/Microsoft.Compute/virtualMachines/idle"
VM4 = f"{RG2}/Microsoft.Compute/virtualMachines/app"
DISK1 = f"{RG1}/Microsoft.Compute/disks/vm1-os"
DISK2 = f"{RG1}/Microsoft.Compute/disks/vm1-data"
NIC1 = f"{RG1}/Microsoft.Network/networkInterfaces/vm1-nic"
POOL = f"{RG1}/Microsoft.DesktopVirtualization/hostPools/pool1"
SA = f"{RG1}/Microsoft.Storage/storageAccounts/profiles1"
END_DAY = date(2026, 9, 20)

NODE_KEYS = {
    "id", "label", "kind", "canonicalId", "subscriptionId", "subscriptionName", "resourceGroup", "region", "env",
    "workload", "hostPool", "monthlyCost", "attached", "recommendations", "status", "flags", "traffic",
}
EDGE_KEYS = {"id", "source", "target", "kind", "flows", "bytes", "ports", "lastSeen"}


def _eid(resource_id: str) -> str:
    return entity_id(TENANT, "azure", normalize_arm_id(resource_id))


def _external_id(group: str) -> str:
    return entity_id(TENANT, "flux", f"external:{group}")


def _results(*, flows_complete: bool = True, flows: dict[tuple[str, str], int] | None = None) -> list[AdapterResult]:
    """An estate in three adapter runs: inventory, AVD, recommendations and flows."""
    context = ExtractContext(tenant_id=TENANT, source_version="publication:7")
    inventory = AdapterResult(adapter="sql", adapter_version="1", source_version="publication:7")
    vm1 = context.resource_entity(VM1, name="vm1", resource_type="microsoft.compute/virtualmachines", region="westus3", subscription_name="prod-core")
    vm2 = context.resource_entity(VM2, name="host1", resource_type="microsoft.compute/virtualmachines", region="westus3")
    vm3 = context.resource_entity(VM3, name="idle", resource_type="microsoft.compute/virtualmachines", region="eastus")
    vm4 = context.resource_entity(VM4, name="app", resource_type="microsoft.compute/virtualmachines", region="eastus", subscription_name="dev-lab")
    evidence = context.evidence("resources_current", "fixture")
    for part in (DISK1, DISK2, NIC1):
        kind = "microsoft.network/networkinterfaces" if "networkInterfaces" in part else "microsoft.compute/disks"
        entity = context.resource_entity(part, name=part.rsplit("/", 1)[-1], resource_type=kind)
        inventory.assertions.append(context.assert_edge(entity.entity_id, "ATTACHED_TO", vm1.entity_id, source_system="resources_current",
                                                        source_record=part, method_version="f@1", evidence_ids=[evidence]))
    inventory.assertions.append(context.assert_edge(vm1.entity_id, "CLASSIFIED_AS", "", value="workload=SQL", source_system="resources_current",
                                                    source_record=VM1, method_version="f@1", evidence_ids=[evidence]))

    avd = AdapterResult(adapter="avd", adapter_version="1", source_version="publication:7")
    pool = context.resource_entity(POOL, name="pool1", resource_type="microsoft.desktopvirtualization/hostpools", region="westus3")
    account = context.resource_entity(SA, name="profiles1", resource_type="microsoft.storage/storageaccounts", region="westus3")
    avd.assertions.append(context.assert_edge(vm2.entity_id, "MEMBER_OF", pool.entity_id, source_system="avd_inventory", source_record=VM2, method_version="f@1"))
    avd.assertions.append(context.assert_edge(pool.entity_id, "USES", account.entity_id, source_system="avd_profile_shares", source_record=SA, method_version="f@1"))

    recs = AdapterResult(adapter="recommendations", adapter_version="1", source_version="publication:7")
    for key, props in {
        "opportunity:a": {"lifecycleStatus": "open", "savingsCounted": True, "estimatedMonthlySavings": 40.5},
        "opportunity:b": {"lifecycleStatus": "open", "savingsCounted": False, "estimatedMonthlySavings": 100.0},
        "opportunity:c": {"lifecycleStatus": "dismissed", "savingsCounted": True, "estimatedMonthlySavings": 7.0},
        "rightsizing:vm1": {"refMonthlySavings": 55.0},
    }.items():
        rec = context.custom_entity("recommendation", key, key, subscription_id="s1", properties=props)
        recs.assertions.append(context.assert_edge(rec.entity_id, "TARGETS", vm1.entity_id, source_system="opportunities", source_record=key, method_version="f@1"))

    flow = AdapterResult(adapter="flows", adapter_version="1", source_version="publication:7", complete=flows_complete)
    internet = context.custom_entity("external", "external:internet", "Internet", properties={"group": "internet"})
    ends = {"vm1": vm1, "host1": vm2, "app": vm4, "internet": internet}
    for (src, dst), count in (flows if flows is not None else {("vm1", "host1"): 100, ("vm1", "app"): 5, ("host1", "internet"): 50}).items():
        ref = context.evidence("vnet_flows", f"workspace=w&src={src}&dst={dst}", summary={
            "flows": count, "bytes": count * 10, "ports": ["TCP/443", "TCP/445"], "firstSeen": "2026-08-26T00:00:00Z",
            "lastSeen": "2026-09-25T00:00:00Z", "days": 30, "direction": "out",
        })
        flow.assertions.append(context.assert_edge(ends[src].entity_id, "TALKS_TO", ends[dst].entity_id, source_system="vnet_flows",
                                                   source_record=f"{src}|{dst}", method_version="ntanetanalytics@v1", evidence_ids=[ref]))
    assert vm3 is not None
    for result in (inventory, avd, recs, flow):
        result.entities = context.entities()
        result.evidence = context.evidence_refs()
    return [inventory, avd, recs, flow]


class _Analytics:
    """The analytical tables the map reads, in memory."""

    def __init__(self) -> None:
        self.connection = duckdb.connect(":memory:")
        c = self.connection
        c.execute("CREATE TABLE resources_current (resource_id VARCHAR, resource_type VARCHAR, subscription_id VARCHAR, subscription_name VARCHAR, region VARCHAR, tags_json JSON, raw_json JSON)")
        rows = [
            (VM1, "Microsoft.Compute/virtualMachines", "s1", "prod-core", "westus3", {"Environment": "Staging"}, {"powerState": "PowerState/running"}),
            (VM2, "Microsoft.Compute/virtualMachines", "s1", "prod-core", "westus3", {}, {"powerState": "PowerState/running"}),
            (VM3, "Microsoft.Compute/virtualMachines", "s2", "dev-lab", "eastus", {}, {"powerState": "PowerState/deallocated"}),
            (POOL, "Microsoft.DesktopVirtualization/hostPools", "s1", "prod-core", "westus3", {"env": "Shared"}, {}),
            (SA, "Microsoft.Storage/storageAccounts", "s1", "prod-core", "westus3", {}, {}),
        ]
        c.executemany("INSERT INTO resources_current VALUES (?, ?, ?, ?, ?, ?, ?)", [(*row[:5], json.dumps(row[5]), json.dumps(row[6])) for row in rows])
        c.execute("CREATE TABLE daily_cost_history (usage_date DATE, cost_type VARCHAR, subscription_id VARCHAR, resource_id VARCHAR, amount DOUBLE, currency VARCHAR)")
        cost_rows = []
        for offset in range(40):
            day = END_DAY - timedelta(days=offset)
            cost_rows += [
                (day, "AmortizedCost", "s1", VM1.upper(), 10.0, "USD"),
                (day, "AmortizedCost", "s1", DISK1, 1.0, "USD"),
                (day, "ActualCost", "s1", VM1, 99.0, "USD"),
                (day, "AmortizedCost", "s2", VM4, 2.0, "USD"),
            ]
        c.executemany("INSERT INTO daily_cost_history VALUES (?, ?, ?, ?, ?, ?)", cost_rows)
        c.execute("CREATE TABLE costs_current (cost_type VARCHAR, period_end DATE)")
        c.execute("INSERT INTO costs_current VALUES ('ActualCost', ?)", [END_DAY])
        storage_audit_store.ensure_schema(c)
        now = datetime(2026, 9, 24, tzinfo=timezone.utc)
        c.execute("INSERT INTO storage_audit_runs VALUES ('r1', ?, ?, 'succeeded', '', 2, 1, 1, 0, 1.0, 'USD')", [now, now])
        c.execute(
            "INSERT INTO storage_audit_findings VALUES ('r1', ?, ?, 'profiles1', 'microsoft.storage/storageaccounts', 's1', 'prod-core', 'rg1', 'westus3', '', NULL, NULL, '{}', 'dormant', "
            "'all 3 protected items have protection stopped; retained recovery points still bill', '', '', 1.0, 'USD')",
            [now, SA.lower()],
        )

    class _Conn:
        def __init__(self, connection):
            self.cursor = connection.cursor()

        def __enter__(self):
            return self.cursor

        def __exit__(self, *args):
            self.cursor.close()
            return False

    def connect(self, read_only: bool = False):
        return self._Conn(self.connection)


class EstateMapDuckDBTests(unittest.TestCase):
    def make_store(self) -> KnowledgeStore:
        return KnowledgeStore(database_url="", duckdb_path=Path(self.temp.name) / "k.duckdb", pool_size=1)

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = self.make_store()
        self.store.init()
        self.store.apply(TENANT, _results(), publication_id="publication:7")
        self.analytics = _Analytics()
        self.unattributed = {normalize_arm_id(VM3)}
        self.map = self._map()

    def _map(self, **kwargs) -> EstateMap:
        kwargs.setdefault("unattributed", lambda database: (set(self.unattributed), []))
        kwargs.setdefault("avd_wait_seconds", 5.0)
        return EstateMap(self.store, self.analytics, tenant_id=TENANT, **kwargs)

    def tearDown(self) -> None:
        self.store.close()
        self.temp.cleanup()

    def nodes(self, payload) -> dict[str, dict]:
        return {node["id"]: node for node in payload["nodes"]}

    def test_shape_follows_the_contract(self) -> None:
        payload = self.map.get(Scope(TENANT, None))
        self.assertEqual(set(payload), {"generationId", "publicationId", "builtAt", "window", "nodes", "edges", "facets", "totals", "truncated", "limits", "warnings"})
        self.assertEqual(payload["publicationId"], "publication:7")
        self.assertEqual(payload["generationId"], self.store.active_generation(TENANT).generation_id)
        self.assertTrue(payload["builtAt"].endswith("Z"))
        self.assertEqual(payload["window"], {"flowDays": 30, "costDays": 30})
        self.assertEqual(payload["limits"], {"maxNodes": 3000, "maxEdges": 15000})
        self.assertEqual(payload["truncated"], {"nodes": False, "edges": False, "droppedEdges": 0, "minFlowsApplied": 0})
        self.assertEqual(set(payload["facets"]), {"subscriptions", "resourceGroups", "regions", "envs", "kinds", "workloads"})
        for node in payload["nodes"]:
            self.assertEqual(set(node), NODE_KEYS)
        for edge in payload["edges"]:
            self.assertEqual(set(edge), EDGE_KEYS)
        kinds = sorted(node["kind"] for node in payload["nodes"])
        self.assertEqual(kinds, ["external", "host_pool", "storage_account", "vm", "vm", "vm", "vm"])
        self.assertEqual(payload["totals"], {"nodes": 7, "edges": 5, "hiddenByScope": 0})
        talks = next(edge for edge in payload["edges"] if edge["source"] == _eid(VM1) and edge["target"] == _eid(VM2))
        self.assertEqual((talks["kind"], talks["flows"], talks["bytes"], talks["ports"], talks["lastSeen"]),
                         ("talks_to", 100, 1000, ["TCP/443", "TCP/445"], "2026-09-25T00:00:00Z"))
        member = next(edge for edge in payload["edges"] if edge["kind"] == "member_of")
        self.assertEqual((member["source"], member["target"], member["flows"]), (_eid(VM2), _eid(POOL), None))
        self.assertEqual(sorted(edge["kind"] for edge in payload["edges"]), ["member_of", "talks_to", "talks_to", "talks_to", "uses"])
        subs = {item["id"]: item for item in payload["facets"]["subscriptions"]}
        self.assertEqual(subs["s1"], {"id": "s1", "name": "prod-core", "count": 4})
        self.assertEqual(subs["s2"]["name"], "dev-lab")
        json.dumps(payload)

    def test_disks_and_nics_fold_into_their_vm_with_their_cost(self) -> None:
        nodes = self.nodes(self.map.get(Scope(TENANT, None)))
        self.assertNotIn(_eid(DISK1), nodes)
        self.assertNotIn(_eid(NIC1), nodes)
        vm1 = nodes[_eid(VM1)]
        self.assertEqual(vm1["attached"], {"disks": 2, "nics": 1})
        self.assertEqual(nodes[_eid(VM3)]["attached"], {"disks": 0, "nics": 0})
        # 30 billed days of (10 VM + 1 disk) amortized, scaled to a month; ActualCost ignored.
        self.assertAlmostEqual(vm1["monthlyCost"], round(30 * 11.0 * (365 / 12) / 30, 2))
        self.assertAlmostEqual(nodes[_eid(VM4)]["monthlyCost"], round(30 * 2.0 * (365 / 12) / 30, 2))
        self.assertIsNone(nodes[_eid(VM3)]["monthlyCost"], "no cost rows means unknown, not zero")

    def test_recommendations_count_open_items_and_sum_counted_savings(self) -> None:
        nodes = self.nodes(self.map.get(Scope(TENANT, None)))
        self.assertEqual(nodes[_eid(VM1)]["recommendations"], {"open": 2, "monthlySavings": 40.5})
        self.assertEqual(nodes[_eid(VM3)]["recommendations"], {"open": 0, "monthlySavings": 0.0})
        self.assertNotIn("recommendation", {node["kind"] for node in nodes.values()})

    def test_placement_env_workload_status_and_flags(self) -> None:
        nodes = self.nodes(self.map.get(Scope(TENANT, None)))
        vm1, vm2, vm3, vm4 = (nodes[_eid(item)] for item in (VM1, VM2, VM3, VM4))
        self.assertEqual((vm1["env"], vm1["workload"], vm1["hostPool"]), ("staging", "SQL", None))
        self.assertEqual((vm2["env"], vm2["workload"], vm2["hostPool"]), ("prod", "AVD", _eid(POOL)))
        self.assertEqual(nodes[_eid(POOL)]["env"], "shared")
        self.assertEqual(vm3["env"], "dev")
        self.assertEqual(vm4["subscriptionName"], "dev-lab", "VM not in inventory takes the name from the subscription scope")
        self.assertEqual(vm4["status"], "")
        self.assertEqual(sorted(vm3["flags"]), ["noTraffic", "powerOff", "unattributed"])
        self.assertEqual(vm1["flags"], [])
        account = nodes[_eid(SA)]
        self.assertEqual((account["status"], account["flags"]), ("dormant", ["protectionStopped"]))
        external = nodes[_external_id("internet")]
        self.assertEqual((external["kind"], external["subscriptionId"], external["monthlyCost"]), ("external", "", None))
        self.assertEqual(vm1["traffic"], {"flows": 105, "peers": 2})
        self.assertEqual(vm2["traffic"], {"flows": 150, "peers": 2})
        payload = self.map.get(Scope(TENANT, None))
        self.assertTrue(any("not in the current inventory" in item for item in payload["warnings"]))

    def test_no_traffic_needs_a_complete_flow_source(self) -> None:
        self.store.apply(TENANT, _results(flows_complete=False), publication_id="publication:8")
        payload = self.map.get(Scope(TENANT, None))
        self.assertFalse(any("noTraffic" in node["flags"] for node in payload["nodes"]))
        self.assertTrue(any("flow source was not complete" in item for item in payload["warnings"]))

    def test_scope_drops_nodes_and_their_edges_and_counts_them(self) -> None:
        payload = self.map.get(Scope(TENANT, frozenset({"s1"})))
        nodes = self.nodes(payload)
        self.assertNotIn(_eid(VM3), nodes)
        self.assertNotIn(_eid(VM4), nodes)
        self.assertIn(_external_id("internet"), nodes, "external groups are always visible")
        self.assertEqual(payload["totals"]["hiddenByScope"], 2)
        ends = {(edge["source"], edge["target"]) for edge in payload["edges"]}
        self.assertNotIn((_eid(VM1), _eid(VM4)), ends)
        self.assertIn((_eid(VM2), _external_id("internet")), ends)
        self.assertEqual(nodes[_eid(VM1)]["traffic"], {"flows": 100, "peers": 1}, "traffic counts visible peers only")
        self.assertEqual([item["id"] for item in payload["facets"]["subscriptions"]], ["s1"])
        # An out-of-scope external edge disappears with its VM.
        s2 = self.map.get(Scope(TENANT, frozenset({"s2"})))
        self.assertEqual([edge for edge in s2["edges"] if _external_id("internet") in (edge["source"], edge["target"])], [])
        self.assertEqual(self.map.get(Scope(TENANT, frozenset()))["totals"], {"nodes": 1, "edges": 0, "hiddenByScope": 6})
        self.assertEqual(self.map.builds, 1, "scope is applied per request on one build")

    def test_edge_limit_drops_weakest_traffic_and_keeps_membership(self) -> None:
        with patch.object(estate_map_module, "MAX_EDGES", 3):
            payload = self.map.get(Scope(TENANT, None))
        kinds = sorted(edge["kind"] for edge in payload["edges"])
        self.assertEqual(kinds, ["member_of", "talks_to", "uses"])
        self.assertEqual(next(edge for edge in payload["edges"] if edge["kind"] == "talks_to")["flows"], 100)
        self.assertEqual(payload["truncated"], {"nodes": False, "edges": True, "droppedEdges": 2, "minFlowsApplied": 100})
        self.assertEqual(payload["totals"]["edges"], 5)
        self.assertEqual(payload["nodes"][0]["kind"], "vm")  # nodes are untouched by the edge limit
        with patch.object(estate_map_module, "MAX_EDGES", 1):
            payload = self.map.get(Scope(TENANT, None))
        self.assertEqual(sorted(edge["kind"] for edge in payload["edges"]), ["member_of", "uses"], "membership is never dropped")
        self.assertEqual(payload["truncated"]["droppedEdges"], 3)

    def test_node_limit_keeps_connected_and_costly_nodes(self) -> None:
        with patch.object(estate_map_module, "MAX_NODES", 5):
            payload = self.map.get(Scope(TENANT, None))
        ids = {node["id"] for node in payload["nodes"]}
        self.assertEqual(len(ids), 5)
        self.assertTrue(payload["truncated"]["nodes"])
        self.assertNotIn(_eid(VM3), ids, "the isolated, unpriced VM goes first")
        self.assertTrue(all(edge["source"] in ids and edge["target"] in ids for edge in payload["edges"]))

    def test_cache_hits_and_rebuilds_when_the_generation_changes(self) -> None:
        first = self.map.get(Scope(TENANT, None))
        second = self.map.get(Scope(TENANT, frozenset({"s1"})))
        self.assertEqual(self.map.builds, 1)
        self.assertEqual(first["builtAt"], second["builtAt"])
        self.store.apply(TENANT, _results(flows={("vm1", "host1"): 7}), publication_id="publication:9")
        third = self.map.get(Scope(TENANT, None))
        self.assertEqual(self.map.builds, 2)
        self.assertEqual(third["publicationId"], "publication:9")
        self.assertEqual(third["generationId"], self.store.active_generation(TENANT).generation_id)
        self.assertEqual([edge["flows"] for edge in third["edges"] if edge["kind"] == "talks_to"], [7])
        self.store.apply(TENANT, _results(), publication_id="publication:10")
        self.map.get(Scope(TENANT, None))
        self.assertLessEqual(len(self.map._cache), 2)

    def test_unattributed_flag_arrives_on_a_later_load_when_slow(self) -> None:
        release = threading.Event()

        def slow(database):
            release.wait(5)
            return {normalize_arm_id(VM3)}, []

        estate = self._map(unattributed=slow, avd_wait_seconds=0.01)
        first = estate.get(Scope(TENANT, None))
        self.assertIn(AVD_PENDING_WARNING, first["warnings"])
        self.assertNotIn("unattributed", self.nodes(first)[_eid(VM3)]["flags"])
        release.set()
        estate._avd_jobs["direct"].done.wait(5)
        later = estate.get(Scope(TENANT, None))
        self.assertIn("unattributed", self.nodes(later)[_eid(VM3)]["flags"])
        self.assertNotIn(AVD_PENDING_WARNING, later["warnings"])
        self.assertEqual(estate.builds, 1)

    def test_a_failing_avd_source_leaves_a_warning_not_an_error(self) -> None:
        def broken(database):
            raise RuntimeError("no avd tables")

        payload = self._map(unattributed=broken).get(Scope(TENANT, None))
        self.assertFalse(any("unattributed" in node["flags"] for node in payload["nodes"]))
        self.assertTrue(any("AVD attribution unavailable" in item for item in payload["warnings"]))

    def test_empty_store_answers_with_an_empty_map(self) -> None:
        empty = EstateMap(self.store, self.analytics, tenant_id="nobody", unattributed=None)
        payload = empty.get(Scope("nobody", None))
        self.assertEqual((payload["nodes"], payload["edges"], payload["generationId"]), ([], [], None))
        self.assertTrue(payload["warnings"])

    def test_service_and_route_serve_the_same_scoped_map(self) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from api import knowledge_routes
        from api.auth import AuthService, require_reader
        from api.config import Settings

        service = KnowledgeService(self.store, self.analytics, tenant_id=TENANT)
        service._estate_map = self._map()
        direct = service.get_estate_map(Scope(TENANT, frozenset({"s1"})))
        self.assertEqual(direct["totals"]["hiddenByScope"], 2)

        app = FastAPI()
        app.include_router(knowledge_routes.router)
        previous = knowledge_routes._service
        knowledge_routes._service = service
        try:
            app.state.auth = AuthService(Settings(auth_mode="entra", trust_easyauth_headers=True, entra_tenant_id=""))
            client = TestClient(app)
            self.assertEqual(client.get("/api/knowledge/estate-map").status_code, 401)
            app.dependency_overrides[require_reader] = lambda: {
                "authenticated": True, "permissions": {"canRead": True}, "user": {"email": "r@example.com"}, "allowedSubscriptions": ["S1"],
            }
            response = client.get("/api/knowledge/estate-map")
            self.assertEqual(response.status_code, 200, response.text[:300])
            body = response.json()
            self.assertEqual(body["totals"], direct["totals"])
            self.assertEqual(sorted(node["id"] for node in body["nodes"]), sorted(node["id"] for node in direct["nodes"]))
            # Several MB on a real estate: gzipped when the client accepts it.
            self.assertEqual(response.headers.get("content-encoding"), "gzip")
            plain = client.get("/api/knowledge/estate-map", headers={"Accept-Encoding": "identity"})
            self.assertIsNone(plain.headers.get("content-encoding"))
            self.assertEqual(plain.json()["totals"], direct["totals"])
            app.dependency_overrides[require_reader] = lambda: {"authenticated": True, "permissions": {"canRead": True}, "user": {"email": "r@example.com"}}
            self.assertEqual(client.get("/api/knowledge/estate-map").json()["totals"]["hiddenByScope"], 0)
        finally:
            knowledge_routes._service = previous


class StoreBulkReadTests(unittest.TestCase):
    """The read-only bulk methods the map is built from."""

    def make_store(self) -> KnowledgeStore:
        return KnowledgeStore(database_url="", duckdb_path=Path(self.temp.name) / "k.duckdb", pool_size=1)

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = self.make_store()
        self.store.init()
        self.store.apply(TENANT, _results(), publication_id="publication:7")

    def tearDown(self) -> None:
        self.store.close()
        self.temp.cleanup()

    def test_entities_by_type(self) -> None:
        vms = self.store.entities_by_type(TENANT, ["vm"])
        self.assertEqual(sorted(item.display_name for item in vms), ["app", "host1", "idle", "vm1"])
        lean = self.store.entities_by_type(TENANT, ["recommendation"], with_properties=False)
        self.assertTrue(lean and all(item.properties == {} for item in lean))
        rich = self.store.entities_by_type(TENANT, ["recommendation"])
        self.assertTrue(any(item.properties.get("savingsCounted") is False for item in rich))
        self.assertEqual(self.store.entities_by_type(TENANT, []), [])

    def test_edge_rows_and_evidence_summaries(self) -> None:
        rows = self.store.edge_rows(TENANT, ["TALKS_TO"])
        self.assertEqual(len(rows), 3)
        assertion_id, subject, predicate, obj, value, refs = next(row for row in rows if row[1] == _eid(VM1) and row[3] == _eid(VM2))
        self.assertEqual((predicate, value, len(refs)), ("TALKS_TO", "", 1))
        summaries = self.store.evidence_summaries(TENANT, refs)
        self.assertEqual(summaries[refs[0]]["flows"], 100)
        # A newer generation that no longer sees a pair closes it; the pin still reads it.
        self.store.apply(TENANT, _results(flows={("vm1", "host1"): 1}), publication_id="publication:8")
        self.assertEqual(len(self.store.edge_rows(TENANT, ["TALKS_TO"])), 1)
        pinned = self.store.generations(TENANT)[0].created_at - timedelta(microseconds=1)
        self.assertEqual(len(self.store.edge_rows(TENANT, ["TALKS_TO"], known_at=pinned)), 3)
        self.assertEqual(self.store.evidence_summaries(TENANT, []), {})


def _clean_postgres(store: KnowledgeStore) -> None:
    with store.connect() as db:
        for table in ("kg_reconciliation", "kg_review", "kg_outbox", "kg_active_generation", "kg_generation", "kg_assertion_version", "kg_evidence_ref", "kg_entity_alias", "kg_entity"):
            db.execute(f"DELETE FROM {table}")


@unittest.skipUnless(POSTGRES_URL, "Set FLUX_TEST_POSTGRES_URL to run PostgreSQL estate-map tests.")
class EstateMapPostgresTests(EstateMapDuckDBTests):
    def make_store(self) -> KnowledgeStore:
        store = KnowledgeStore(database_url=POSTGRES_URL, duckdb_path=Path(self.temp.name) / "unused.duckdb", pool_size=2)
        store.init()
        _clean_postgres(store)
        return store


@unittest.skipUnless(POSTGRES_URL, "Set FLUX_TEST_POSTGRES_URL to run PostgreSQL estate-map tests.")
class StoreBulkReadPostgresTests(StoreBulkReadTests):
    def make_store(self) -> KnowledgeStore:
        store = KnowledgeStore(database_url=POSTGRES_URL, duckdb_path=Path(self.temp.name) / "unused.duckdb", pool_size=2)
        store.init()
        _clean_postgres(store)
        return store


if __name__ == "__main__":
    unittest.main()

"""VNet flow-log adapter (docs/ESTATE-MAP.md §1). No network: the Log
Analytics client is a fake that returns a canned query response."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from api.knowledge import materialize as materialize_module
from api.knowledge.adapters import flows
from api.knowledge.adapters.common import ExtractContext
from api.knowledge.identity import entity_id, normalize_arm_id
from api.knowledge.models import PREDICATES, predicate_allows
from api.knowledge.store import KnowledgeStore

TENANT = "t"
WORKSPACE = "ws-1"
SUB = "9C6B6F9D-3EE5-4C5C-AE25-A17027F58B7C"


def _vm(rg: str, name: str, sub: str = SUB) -> str:
    return f"/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Compute/virtualMachines/{name}".lower()


VM_A = _vm("rg-avd", "vm-a")
VM_B = _vm("rg-avd", "vm-b")
VM_C = _vm("rg-sql", "vm-c")


def _row(src: str, dst: str, flows: int, *, direction: str = "out", bytes_: int = 1000, ports: list | None = None) -> list:
    ports = ports if ports is not None else [{"port": "TCP/445", "flows": flows}]
    return [src, dst, direction, flows, bytes_, "2026-08-26T00:00:00Z", "2026-09-25T00:00:00Z", json.dumps(ports)]


def _payload(rows: list[list], *, error: dict | None = None) -> dict:
    payload = {
        "tables": [{
            "name": "PrimaryResult",
            "columns": [{"name": name, "type": "string"} for name in flows._COLUMNS],
            "rows": rows,
        }]
    }
    if error:
        payload["error"] = error
    return payload


def _standard_rows(scale: int = 1) -> list[list]:
    return [
        _row(VM_A, VM_B, 100 * scale, ports=[
            {"port": "TCP/3389", "flows": 5}, {"port": "TCP/445", "flows": 60 * scale}, {"port": "TCP/135", "flows": 30},
            {"port": "UDP/53", "flows": 5}, {"port": "TCP/80", "flows": 2}, {"port": "TCP/443", "flows": 1},
        ]),
        _row(VM_B, VM_A, 7 * scale),
        _row(VM_A, "external:internet", 50 * scale, direction="both"),
        _row(VM_C, "external:private-unknown", 20 * scale, direction="in"),
        _row(VM_B, "external:azure-services", 3 * scale),
    ]


class FakeClient:
    def __init__(self, payload: dict | None = None, error: Exception | None = None) -> None:
        self.payload = payload
        self.error = error
        self.queries: list[str] = []

    def query(self, kql: str) -> dict:
        self.queries.append(kql)
        if self.error:
            raise self.error
        return self.payload or {}


def _extract(client: FakeClient | None, *, workspace: str = WORKSPACE, min_flows: int = 1, version: str = "p1"):
    context = ExtractContext(tenant_id=TENANT, source_version=version)
    return flows.extract(None, context, workspace_id=workspace, days=30, min_flows=min_flows, client=client)


def _eid(resource_id: str) -> str:
    return entity_id(TENANT, "azure", normalize_arm_id(resource_id))


class ParsingTests(unittest.TestCase):
    def test_response_becomes_entities_assertions_and_evidence(self) -> None:
        client = FakeClient(_payload(_standard_rows()))
        result = _extract(client)
        self.assertTrue(result.complete)
        self.assertEqual(result.source_systems, frozenset({"vnet_flows"}))
        self.assertEqual((result.adapter, result.adapter_version), ("flows", "1"))
        self.assertEqual(len(client.queries), 1)
        self.assertIn("NTANetAnalytics", client.queries[0])
        self.assertIn("let lookback = 30d;", client.queries[0])

        vms = {entity.display_name: entity for entity in result.entities if entity.entity_type == "vm"}
        self.assertEqual(set(vms), {"vm-a", "vm-b", "vm-c"})
        self.assertEqual(vms["vm-a"].entity_id, _eid(VM_A))
        self.assertEqual(vms["vm-a"].properties["resourceType"], "microsoft.compute/virtualmachines")
        self.assertEqual(vms["vm-c"].resource_group, "rg-sql")

        self.assertEqual(len(result.assertions), 5)
        by_record = {assertion.source_record: assertion for assertion in result.assertions}
        edge = by_record[f"{VM_A}|{VM_B}"]
        self.assertEqual((edge.subject_id, edge.predicate, edge.object_id), (_eid(VM_A), "TALKS_TO", _eid(VM_B)))
        self.assertEqual(edge.source_system, "vnet_flows")
        self.assertEqual(edge.method_version, "ntanetanalytics@v1")
        self.assertEqual(edge.value, "")
        self.assertEqual(len(edge.evidence_refs), 1)
        self.assertIn(f"{VM_B}|{VM_A}", by_record, "a pair seen both ways is two edges")

        evidence = {item.evidence_id: item for item in result.evidence}[edge.evidence_refs[0]]
        self.assertEqual(evidence.source_system, "vnet_flows")
        self.assertEqual(evidence.locator, f"workspace={WORKSPACE}&src={VM_A}&dst={VM_B}")
        self.assertEqual(
            evidence.summary,
            {"flows": 100, "bytes": 1000, "ports": ["TCP/445", "TCP/135", "TCP/3389", "UDP/53", "TCP/80"],
             "firstSeen": "2026-08-26T00:00:00Z", "lastSeen": "2026-09-25T00:00:00Z", "days": 30, "direction": "out"},
        )
        for assertion in result.assertions:
            self.assertTrue(predicate_allows(assertion.predicate, "vm", "vm") or predicate_allows(assertion.predicate, "vm", "external"))

    def test_external_groups_are_flux_entities(self) -> None:
        result = _extract(FakeClient(_payload(_standard_rows())))
        external = {entity.normalized_id: entity for entity in result.entities if entity.entity_type == "external"}
        self.assertEqual(set(external), {"external:internet", "external:private-unknown", "external:azure-services"})
        internet = external["external:internet"]
        self.assertEqual(internet.provider, "flux")
        self.assertEqual(internet.properties, {"group": "internet"})
        self.assertEqual(internet.display_name, "Internet")
        self.assertEqual(internet.entity_id, entity_id(TENANT, "flux", "external:internet"))
        by_record = {assertion.source_record: assertion for assertion in result.assertions}
        edge = by_record[f"{VM_C}|external:private-unknown"]
        self.assertEqual((edge.subject_id, edge.object_id), (_eid(VM_C), external["external:private-unknown"].entity_id))
        summaries = {item.locator: item.summary for item in result.evidence}
        self.assertEqual(summaries[f"workspace={WORKSPACE}&src={VM_C}&dst=external:private-unknown"]["direction"], "in")
        self.assertEqual(summaries[f"workspace={WORKSPACE}&src={VM_A}&dst=external:internet"]["direction"], "both")

    def test_unrecognised_rows_are_skipped_with_a_warning(self) -> None:
        rows = [_row(VM_A, VM_B, 5), _row("rg/vm", VM_B, 5), _row(VM_A, "external:mars", 5), _row(VM_A, VM_A, 5)]
        result = _extract(FakeClient(_payload(rows)))
        self.assertEqual(len(result.assertions), 1)
        self.assertTrue(result.complete)
        self.assertTrue(any("unrecognised" in warning for warning in result.warnings))
        self.assertTrue(any("itself" in warning for warning in result.warnings))

    def test_min_flows_filter(self) -> None:
        client = FakeClient(_payload(_standard_rows()))
        result = _extract(client, min_flows=10)
        records = {assertion.source_record for assertion in result.assertions}
        self.assertEqual(records, {f"{VM_A}|{VM_B}", f"{VM_A}|external:internet", f"{VM_C}|external:private-unknown"})
        self.assertIn("let minFlows = 10;", client.queries[0])
        self.assertTrue(result.complete)


class ArmIdTests(unittest.TestCase):
    def test_query_builds_contract_arm_ids(self) -> None:
        kql = flows.flow_query(30, 1)
        self.assertIn("strcat('/subscriptions/', SrcSubscription, '/resourceGroups/', tostring(split(SrcVm, '/')[0])", kql)
        self.assertIn("'/providers/Microsoft.Compute/virtualMachines/', tostring(split(DestVm, '/')[1])", kql)
        self.assertIn("tolower(", kql)
        for flow_type, group in (("ExternalPublic", "internet"), ("AzurePublic", "azure-services"),
                                 ("UnknownPrivate", "private-unknown"), ("MaliciousFlow", "malicious")):
            self.assertIn(f"FlowType == '{flow_type}', '{group}'", kql)
        self.assertIn(f"take {flows.MAX_ROWS + 1}", kql)
        with self.assertRaises(ValueError):
            flows.flow_query(0, 1)

    def test_mixed_case_ids_are_lowered(self) -> None:
        upper = f"/subscriptions/{SUB}/resourceGroups/RG-AVD/providers/Microsoft.Compute/virtualMachines/VM-A"
        result = _extract(FakeClient(_payload([_row(upper, VM_B, 5)])))
        self.assertEqual(result.assertions[0].subject_id, _eid(VM_A))
        self.assertTrue(result.assertions[0].source_record.startswith(VM_A + "|"))


class IncompleteTests(unittest.TestCase):
    def test_unset_workspace_is_incomplete_and_never_queries(self) -> None:
        client = FakeClient(_payload(_standard_rows()))
        result = _extract(client, workspace="")
        self.assertFalse(result.complete)
        self.assertEqual(result.source_systems, frozenset())
        self.assertEqual(result.authoritative_systems(), set())
        self.assertEqual(client.queries, [])
        self.assertTrue(result.warnings)

    def test_query_failure_is_incomplete(self) -> None:
        result = _extract(FakeClient(error=RuntimeError("HTTP 403: forbidden")))
        self.assertFalse(result.complete)
        self.assertEqual(result.assertions, [])
        self.assertNotIn("vnet_flows", result.source_systems)
        self.assertIn("403", result.warnings[0])

    def test_partial_error_is_incomplete(self) -> None:
        error = {"code": "PartialError", "message": "There were some errors when processing your query.",
                 "details": [{"code": "EngineError", "message": "Query result set exceeded limits"}]}
        result = _extract(FakeClient(_payload(_standard_rows(), error=error)))
        self.assertFalse(result.complete)
        self.assertNotIn("vnet_flows", result.source_systems)
        self.assertEqual(len(result.assertions), 5, "what was seen is still asserted, nothing is closed")
        self.assertIn("PartialError", result.warnings[0])

    def test_row_cap_is_incomplete(self) -> None:
        with patch.object(flows, "MAX_ROWS", 2):
            result = _extract(FakeClient(_payload(_standard_rows())))
        self.assertFalse(result.complete)
        self.assertEqual(len(result.assertions), 2)
        self.assertTrue(any("cap" in warning for warning in result.warnings))

    def test_client_factory_failure_is_incomplete(self) -> None:
        def broken(database, workspace):  # noqa: ANN001
            raise flows.FlowSourceUnavailable("the Azure integration is disabled")

        with patch.object(flows, "client_factory", broken):
            context = ExtractContext(tenant_id=TENANT, source_version="p1")
            result = flows.extract(None, context, workspace_id=WORKSPACE, days=30, min_flows=1)
        self.assertFalse(result.complete)
        self.assertIn("disabled", result.warnings[0])

    def test_disabled_integration_via_default_factory(self) -> None:
        class Database:
            def integration(self) -> dict:
                return {"enabled": False, "authMode": "managed_identity"}

        context = ExtractContext(tenant_id=TENANT, source_version="p1")
        result = flows.extract(Database(), context, workspace_id=WORKSPACE, days=30, min_flows=1)
        self.assertFalse(result.complete)
        self.assertIn("integration is disabled", result.warnings[0])

    def test_settings_default_to_empty_workspace(self) -> None:
        from api.config import Settings

        with patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("FLUX_KNOWLEDGE_FLOW_WORKSPACE_ID", None)
            os.environ.pop("FLUX_KNOWLEDGE_FLOW_DAYS", None)
            os.environ.pop("FLUX_KNOWLEDGE_FLOW_MIN_FLOWS", None)
            settings = Settings()
        self.assertEqual(settings.knowledge_flow_workspace_id, "")
        self.assertEqual(settings.knowledge_flow_days, 30)
        self.assertEqual(settings.knowledge_flow_min_flows, 1)


class StoreStabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = KnowledgeStore(database_url="", duckdb_path=Path(self.temp.name) / "knowledge.duckdb", pool_size=2)
        self.store.init()

    def tearDown(self) -> None:
        self.store.close()
        self.temp.cleanup()

    def _apply(self, result, version: str) -> None:  # noqa: ANN001
        self.store.apply(TENANT, [result], publication_id=version)

    def test_changed_numbers_add_no_versions_but_refresh_evidence(self) -> None:
        first = _extract(FakeClient(_payload(_standard_rows(1))), version="p1")
        second = _extract(FakeClient(_payload(_standard_rows(3))), version="p2")
        self.assertEqual([a.assertion_id for a in first.assertions], [a.assertion_id for a in second.assertions])
        from api.knowledge.store import content_hash

        self.assertEqual([content_hash(a) for a in first.assertions], [content_hash(a) for a in second.assertions])

        self._apply(first, "p1")
        before = self.store.counts(TENANT)
        self._apply(second, "p2")
        after = self.store.counts(TENANT)
        self.assertEqual(before["assertionVersions"], 5)
        self.assertEqual(after["assertionVersions"], before["assertionVersions"])
        self.assertEqual(after["activeAssertions"], 5)

        edges, _ = self.store.neighbors(TENANT, _eid(VM_A), predicates=["TALKS_TO"], direction="out")
        edge = next(item for item in edges if item.object_id == _eid(VM_B))
        self.assertEqual(edge.version, 1)
        evidence = self.store.get_evidence(TENANT, edge.evidence_refs)
        summary = next(iter(evidence.values())).summary
        self.assertEqual(summary["flows"], 300)
        self.assertEqual(summary["ports"][0], "TCP/445")

    def test_failed_or_unset_runs_close_nothing(self) -> None:
        self._apply(_extract(FakeClient(_payload(_standard_rows()))), "p1")
        self._apply(_extract(FakeClient(error=RuntimeError("timeout")), version="p2"), "p2")
        self._apply(_extract(FakeClient(), workspace="", version="p3"), "p3")
        partial = _extract(FakeClient(_payload(_standard_rows()[:1], error={"code": "PartialError"})), version="p4")
        self._apply(partial, "p4")
        self.assertEqual(self.store.counts(TENANT)["activeAssertions"], 5)
        edges, total = self.store.neighbors(TENANT, _eid(VM_A), predicates=["TALKS_TO"], direction="out")
        self.assertEqual(total, 2)

    def test_complete_run_closes_pairs_no_longer_seen(self) -> None:
        self._apply(_extract(FakeClient(_payload(_standard_rows()))), "p1")
        self._apply(_extract(FakeClient(_payload(_standard_rows()[:2])), version="p2"), "p2")
        self.assertEqual(self.store.counts(TENANT)["activeAssertions"], 2)


class RegistryTests(unittest.TestCase):
    def test_registered_in_materialize(self) -> None:
        self.assertIs(materialize_module.ADAPTERS["flows"], flows.extract)

    def test_talks_to_predicate(self) -> None:
        spec = PREDICATES["TALKS_TO"]
        self.assertEqual((spec.label, spec.reverse_label), ("sends traffic to", "receives traffic from"))
        self.assertEqual(spec.subject_types, frozenset({"vm"}))
        self.assertEqual(spec.object_types, frozenset({"vm", "external"}))
        self.assertFalse(spec.single_valued)


if __name__ == "__main__":
    unittest.main()


class FlowCountingTests(unittest.TestCase):
    def test_vm_to_vm_flows_are_not_counted_from_both_nics(self):
        """Sender and receiver NICs both log a flow; summing both doubled it."""
        from api.knowledge.adapters.flows import flow_query

        query = flow_query(30, 1)
        self.assertIn("max_of(InFlows, OutFlows)", query)
        self.assertNotIn("sum(tolong(AllowedInFlows) + tolong(AllowedOutFlows))", query)

"""Ask Flux over the estate map payload (api/knowledge/estate_map_query.py)."""
from __future__ import annotations

import unittest

from api.knowledge.estate_map_query import map_href, query_estate_map

SUB_PROD = "11111111-1111-4111-8111-111111111111"
SUB_DEV = "22222222-2222-4222-8222-222222222222"


def _node(node_id, label, kind="vm", sub=SUB_PROD, rg="rg-a", cost=10.0, recs=0, savings=0.0, flags=(), status="", flows=0, env="prod", workload=""):
    return {
        "id": node_id, "label": label, "kind": kind, "canonicalId": f"/subscriptions/{sub}/resourcegroups/{rg}/x/{label}",
        "subscriptionId": sub, "subscriptionName": "prod-sub" if sub == SUB_PROD else "dev-sub", "resourceGroup": rg,
        "region": "westus3", "env": env, "workload": workload, "monthlyCost": cost,
        "recommendations": {"open": recs, "monthlySavings": savings}, "status": status, "flags": list(flags),
        "traffic": {"flows": flows, "peers": 0},
    }


PAYLOAD = {
    "generationId": "g1",
    "window": {"flowDays": 30, "costDays": 30},
    "facets": {"subscriptions": [{"id": SUB_PROD, "name": "prod-sub", "count": 3}, {"id": SUB_DEV, "name": "dev-sub", "count": 1}]},
    "nodes": [
        _node("a", "sql-01", cost=500.0, recs=2, savings=40.0, flows=900, workload="SQL"),
        _node("b", "app-01", cost=120.0, flows=300),
        _node("c", "idle-01", cost=80.0, flags=("noTraffic",)),
        _node("d", "dev-01", sub=SUB_DEV, rg="rg-dev", cost=30.0, env="dev"),
        _node("x", "Internet", kind="external", sub="", rg="", cost=None, env=""),
    ],
    "edges": [
        {"id": "e1", "source": "b", "target": "a", "kind": "talks_to", "flows": 900, "bytes": 10_000, "ports": ["TCP/1433"], "lastSeen": "2026-09-25T00:00:00Z"},
        {"id": "e2", "source": "a", "target": "x", "kind": "talks_to", "flows": 5, "bytes": 100, "ports": ["TCP/443"], "lastSeen": "2026-09-24T00:00:00Z"},
    ],
    "warnings": [],
}


class QueryTests(unittest.TestCase):
    def test_slice_by_subscription_name_counts_and_costs(self):
        result = query_estate_map(PAYLOAD, {"subscription": "prod-sub", "kind": "vm"})
        self.assertEqual(result["counts"]["nodes"], 3)
        self.assertEqual(result["cost"]["monthly"], 700.0)
        self.assertEqual(result["cost"]["recommendationMonthlySavings"], 40.0)
        self.assertEqual(result["top"][0]["label"], "sql-01")
        self.assertIn(f"sub={SUB_PROD}", result["href"])
        self.assertIn("kind=vm", result["href"])

    def test_highlight_no_traffic(self):
        result = query_estate_map(PAYLOAD, {"highlight": "noTraffic"})
        self.assertEqual([item["label"] for item in result["top"]], ["idle-01"])
        self.assertIn("hl=noTraffic", result["href"])

    def test_peers_of_an_entity_by_label(self):
        result = query_estate_map(PAYLOAD, {"entity": "SQL-01"})
        peers = result["entity"]["peers"]
        self.assertEqual([(item["peer"], item["direction"]) for item in peers], [("app-01", "in"), ("Internet", "out")])
        self.assertIn("focus=a", result["entity"]["href"])

    def test_unknown_entity_is_a_clear_error(self):
        result = query_estate_map(PAYLOAD, {"entity": "nope"})
        self.assertIn("not on the estate map", result["entity"]["error"])

    def test_min_flows_filters_links_and_limit_is_bounded(self):
        result = query_estate_map(PAYLOAD, {"minFlows": 10, "limit": 500})
        self.assertEqual(result["counts"]["edges"], 1)
        self.assertLessEqual(len(result["top"]), 50)

    def test_href_ignores_unknown_highlight(self):
        self.assertEqual(map_href({"highlight": "bogus"}), "#/estate-map")


class AskFluxWiringTests(unittest.TestCase):
    def test_tool_is_offered_handled_and_linked(self):
        from api import intelligence_assistant as assistant

        names = {item["function"]["name"] for item in assistant.KNOWLEDGE_TOOL_DEFINITIONS}
        self.assertIn("get_estate_map", names)
        self.assertIn("get_estate_map", assistant.KNOWLEDGE_TOOL_NAMES)
        wrapped = {"ok": True, "data": query_estate_map(PAYLOAD, {"entity": "sql-01"})}
        actions = assistant.knowledge_actions(["get_estate_map"], [wrapped])
        self.assertEqual(len(actions), 1)
        self.assertTrue(actions[0]["href"].startswith("#/estate-map?"))
        self.assertIn("sql-01", actions[0]["label"])


if __name__ == "__main__":
    unittest.main()

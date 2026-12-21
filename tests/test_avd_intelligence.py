"""Virtual Desktop intelligence: error guidance, excess-capacity opportunities,
the Ask Flux tool and the semantic models, over a synthetic estate.

Synthetic estate only: fictitious subscriptions, host pools, hosts and users.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import duckdb

from api import avd
from api import avd_assessment as assessment
from api import avd_guidance as guidance
from api import avd_store as store
from api.avd_assistant import LIST_LIMIT, get_virtual_desktop, page_link
from api.avd_report import AvdFilters, build_errors
from api.database import FluxDatabase
from api.intelligence_assistant import TOOL_DEFINITIONS

from tests.test_avd_cost import NOW, POOL, POOL_GAP, seed

UTC = timezone.utc


class GuidanceTest(unittest.TestCase):
    def test_known_code(self):
        item = guidance.guide("PasswordExpired", "Client", False)
        self.assertEqual(item["category"], guidance.SIGN_IN)
        self.assertTrue(item["known"])
        self.assertIn("password", item["meaning"].lower())
        self.assertTrue(item["learnMore"].startswith("https://learn.microsoft.com/"))

    def test_unknown_codes_fall_back_by_source_service_and_name(self):
        self.assertEqual(guidance.guide("ERROR_FILE_NOT_FOUND", "FSLogix")["category"], guidance.PROFILE)
        self.assertEqual(guidance.guide("SomethingNew", "RDBroker", True)["category"], guidance.SERVICE)
        self.assertEqual(guidance.guide("MultipathSomethingElse", "Client")["category"], guidance.NETWORK)
        self.assertEqual(guidance.guide("AccountSomething", "Client")["category"], guidance.SIGN_IN)
        other = guidance.guide("Zebra", "Client")
        self.assertEqual(other["category"], guidance.OTHER)
        self.assertFalse(other["known"])

    def test_sql_case_matches_python(self):
        case = guidance.category_case_sql("c", "s", "e")
        samples = [(code, "Client", False) for code in guidance.GUIDANCE] + [
            ("ERROR_FILE_NOT_FOUND", "FSLogix", False),
            ("SomethingNew", "RDBroker", True),
            ("MultipathSomethingElse", "Client", False),
            ("Zebra", "Client", False),
        ]
        db = duckdb.connect()
        for code, source, service in samples:
            with self.subTest(code=code):
                got = db.execute(f"SELECT {case} FROM (SELECT ? AS c, ? AS s, ? AS e)", [code, source, service]).fetchone()[0]
                self.assertEqual(got, guidance.guide(code, source, service)["category"])

    def test_category_summary(self):
        rows = [
            {"count": 6, "users": 3, "guidance": guidance.guide("ClientNetworkLost")},
            {"count": 2, "users": 2, "guidance": guidance.guide("PasswordExpired")},
            {"count": 2, "users": 1, "guidance": guidance.guide("ShortpathNetworkDrop")},
        ]
        summary = guidance.category_summary(rows)
        self.assertEqual([item["category"] for item in summary], [guidance.NETWORK, guidance.SIGN_IN])
        self.assertEqual(summary[0]["errors"], 8)
        self.assertEqual(summary[0]["share"], 80.0)
        self.assertEqual(summary[0]["codes"], 2)


def cost_payload(**pool):
    row = {
        "id": POOL, "name": "pool-a", "hostPoolType": "Pooled", "sessionHosts": 2, "scalingPlan": "",
        "capacityMeasured": True, "hostHoursOn": 48, "excessHostHours": 38, "excessShare": 79.2,
        "amortizedCost": 153.0, "actualCost": 168.3, "billedComputeCost": 158.4, "excessBilledComputeCost": 125.4,
    }
    row.update(pool)
    return {"currency": "USD", "window": {"start": "2026-09-14", "end": "2026-09-16", "days": 3}, "hostPools": [row]}


class AssessPoolsTest(unittest.TestCase):
    inventory = {avd.KIND_HOST_POOL: [{"resourceId": POOL, "name": "pool-a", "subscriptionId": "sub", "resourceGroup": "vdi", "location": "westus3"}]}

    def test_pool_without_a_scaling_plan_is_a_medium_opportunity(self):
        record = assessment.assess_pools(cost_payload(), self.inventory)[0]
        self.assertTrue(record["opportunityEligible"])
        self.assertEqual(record["confidence"], "Medium")
        # 125.4 billed over 3 days, scaled to a month (no capacityDays: the window).
        self.assertEqual(record["monthlySavings"], round(125.4 * (365 / 12) / 3, 2))
        self.assertEqual(record["subscriptionId"], "sub")
        self.assertIn("No scaling plan", record["reason"])
        self.assertIn("79% of host-hours", record["title"])

    def test_scaling_plan_pool_is_a_review(self):
        record = assessment.assess_pools(cost_payload(scalingPlan="plan-a"), self.inventory)[0]
        self.assertEqual(record["confidence"], "Review")
        self.assertIn("plan-a", record["reason"])

    def test_reserved_hosts_bill_nothing_so_no_opportunity(self):
        record = assessment.assess_pools(cost_payload(billedComputeCost=0.0, excessBilledComputeCost=0.0), self.inventory)[0]
        self.assertEqual(record["monthlySavings"], 0.0)
        self.assertFalse(record["opportunityEligible"])

    def test_unmeasured_or_uncosted_pools_are_not_opportunities(self):
        for override in ({"capacityMeasured": False}, {"excessBilledComputeCost": None}):
            with self.subTest(override=override):
                self.assertFalse(assessment.assess_pools(cost_payload(**override), self.inventory)[0]["opportunityEligible"])

    def test_personal_pool_advice(self):
        record = assessment.assess_pools(cost_payload(hostPoolType="Personal"), self.inventory)[0]
        self.assertIn("Start VM on Connect", record["reason"])


class EstateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        cls.database = FluxDatabase(Path(cls.tmp.name) / "flux.duckdb")
        cls.database.init()
        # Fourteen days of cost history: the assessment window.
        seed(cls.database, days=14)
        errors = [
            {"workspaceId": "law", "occurredAt": NOW - timedelta(hours=hours), "correlationId": f"e{hours}",
             "sourceResourceId": POOL, "hostPoolId": POOL, "userName": user, "activityType": "Connection",
             "source": source, "code": "0", "codeSymbolic": code, "message": "synthetic", "serviceError": False,
             "operation": ""}
            for hours, user, source, code in (
                (1, "ann@example.test", "Client", "ClientNetworkLost"),
                (2, "bob@example.test", "Client", "ClientNetworkLost"),
                (3, "ann@example.test", "RDStack", "PasswordExpired"),
                (4, "bob@example.test", "FSLogix", "ERROR_SHARING_VIOLATION"),
            )
        ]
        store.replace_stream_window(
            cls.database, stream=avd.STREAM_ERRORS, workspace_id="law", window_start=NOW - timedelta(days=5),
            window_end=NOW, records=errors, run_id="r", collected_at=NOW,
        )

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_errors_carry_guidance_and_categories(self):
        data = build_errors(self.database, AvdFilters.parse(days=7, now=NOW))
        by_code = {row["codeSymbolic"]: row for row in data["byCode"]}
        self.assertEqual(by_code["ClientNetworkLost"]["guidance"]["category"], guidance.NETWORK)
        self.assertEqual(by_code["ERROR_SHARING_VIOLATION"]["guidance"]["category"], guidance.PROFILE)
        categories = {item["category"]: item for item in data["byCategory"]}
        self.assertEqual(categories[guidance.NETWORK]["errors"], 2)
        self.assertEqual(categories[guidance.NETWORK]["share"], 50.0)

    def test_assessment_publishes_an_opportunity_and_a_valuation(self):
        result = assessment.assess(self.database, now=NOW)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["valuations"], 1)
        opportunities = self.database.opportunities(kind="flux_avd_excess_capacity", limit=50)
        self.assertEqual([item["resourceId"] for item in opportunities["items"]], [POOL])
        item = opportunities["items"][0]
        self.assertEqual(item["kind"], "avd_excess_capacity")
        self.assertEqual(item["resourceType"], "microsoft.desktopvirtualization/hostpools")
        self.assertGreater(item["estimatedMonthlySavings"], 0)
        self.assertEqual(item["monthlyGrossSavings"], item["estimatedMonthlySavings"])
        # pool-gap is unmeasured and uncovered: assessed, never an opportunity.
        with self.database.connect(read_only=True) as db:
            rows = dict(db.execute("SELECT host_pool_id, opportunity_eligible FROM avd_pool_assessments_current").fetchall())
        self.assertEqual(rows, {POOL: True, POOL_GAP: False})
        # Due once a day: a second call within the interval does nothing.
        self.assertEqual(assessment.assess_if_due(self.database, now=NOW + timedelta(hours=2))["status"], "not_due")

    def test_tool_views_and_pool_names(self):
        overview = get_virtual_desktop(self.database, {"view": "overview", "days": 7, "hostPools": ["POOL-A"]})
        self.assertEqual(overview["filters"]["hostPools"], [POOL])
        self.assertTrue(overview["page"].startswith("#/avd?tab=overview&days=7&hostPools="))
        missing = get_virtual_desktop(self.database, {"view": "overview", "hostPools": ["nope"]})
        self.assertEqual(missing["status"], "unknown_host_pool")
        self.assertIn("pool-a", missing["hostPools"])
        errors = get_virtual_desktop(self.database, {"view": "errors", "days": 7})
        self.assertIn("byCategory", errors)
        user = get_virtual_desktop(self.database, {"view": "user", "user": "ann@example.test", "days": 7})
        self.assertIn("user=ann%40example.test", user["page"])
        with self.assertRaises(ValueError):
            get_virtual_desktop(self.database, {"view": "user"})

    def test_tool_is_registered(self):
        names = [definition["function"]["name"] for definition in TOOL_DEFINITIONS]
        self.assertIn("get_virtual_desktop", names)

    def test_semantic_views_select(self):
        with self.database.connect(read_only=True) as db:
            rows = dict(db.execute("SELECT error_category, count(*) FROM semantic_avd_errors GROUP BY 1").fetchall())
            self.assertEqual(rows, {"network": 2, "sign_in": 1, "profile": 1})
            name = db.execute("SELECT DISTINCT host_pool_name FROM semantic_avd_connections").fetchall()
            self.assertEqual(name, [("pool-a",)])
            on = db.execute("SELECT count(*) FILTER (WHERE was_on) FROM semantic_avd_host_hours").fetchone()[0]
            self.assertEqual(on, 48)


class BoundTest(unittest.TestCase):
    def test_lists_are_cut_and_recorded(self):
        from api.avd_assistant import _bound

        truncated = []
        value = _bound({"rows": list(range(100)), "trend": list(range(100))}, "", truncated)
        self.assertEqual(len(value["rows"]), LIST_LIMIT)
        self.assertEqual(value["trend"][-1], 99)
        self.assertEqual({item["field"] for item in truncated}, {"rows", "trend"})

    def test_page_link_only_offers_page_day_options(self):
        self.assertEqual(page_link("cost", 5, []), "#/avd?tab=cost")
        self.assertEqual(page_link("session_hosts", 30, []), "#/avd?tab=hosts&days=30")


if __name__ == "__main__":
    unittest.main()

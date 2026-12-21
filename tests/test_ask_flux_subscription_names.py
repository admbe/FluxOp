"""Ask Flux resolves a subscription name to its id before a tool runs.

The regression (2026-10-01): asked "how much has the dev-platops sub been
costing?", the model passed subscriptionId "dev-platops". cost_report filters
on the Azure subscription id, so it matched nothing and Ask Flux reported a
total of 0 with "0 of 30 subscription-days ingested" -- for a subscription
(label "dev-platops-sub") whose cost rows had been collected that morning.
"""
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from api.config import Settings
from api.database import FluxDatabase
from api.intelligence_assistant import GovernedToolExecutor
from tests.test_ask_flux_answer_first import (
    ScriptedProvider,
    ask,
    make_assistant,
    reply,
    tool_call,
    turn,
)

PLATOPS = "11111111-1111-1111-1111-111111111111"
PLATFORM = "22222222-2222-2222-2222-222222222222"
PLATFORM_DR = "33333333-3333-3333-3333-333333333333"
UNCONFIGURED = "44444444-4444-4444-4444-444444444444"


class AskFluxSubscriptionNameTests(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.folder.name) / "flux.duckdb")
        self.database.init()
        with self.database.operational_connect() as db:
            db.execute(
                "UPDATE azure_integration SET subscriptions_json = ? WHERE id = 'azure'",
                [json.dumps([
                    {"subscriptionId": PLATOPS.upper(), "label": "dev-platops-sub"},
                    {"subscriptionId": PLATFORM, "label": "prod-platform"},
                    {"subscriptionId": PLATFORM_DR, "label": "prod-platform-dr"},
                ])],
            )
        observed = datetime.now(timezone.utc)
        with self.database.connect() as db:
            for offset in range(30):
                db.execute(
                    """
                    INSERT INTO daily_cost_history VALUES (
                        'seed', ?, ?, 'ActualCost', ?, '/id/res-1',
                        'Compute', 100.0, 'USD', 'test'
                    )
                    """,
                    [observed, date(2026, 9, 1) + timedelta(days=offset), PLATOPS],
                )
            db.commit()
        self.tools = GovernedToolExecutor(self.database, Settings())

    def tearDown(self):
        self.folder.cleanup()

    def test_the_reported_question_now_finds_the_spend(self):
        result = self.tools.execute(
            "get_cost_summary",
            {
                "costType": "ActualCost",
                "startDate": "2026-09-01",
                "endDate": "2026-09-30",
                "subscriptionId": "dev-platops",
            },
        )
        self.assertEqual(result["summary"]["totalCost"], 3000.0)

    def test_resolution_order(self):
        resolve = self.tools._resolve_subscription
        # An exact name wins over a longer name it prefixes.
        self.assertEqual(resolve("PROD-PLATFORM"), PLATFORM)
        # A unique prefix, then a unique substring.
        self.assertEqual(resolve("dev-plat"), PLATOPS)
        self.assertEqual(resolve("platform-dr"), PLATFORM_DR)

    def test_ambiguous_and_unknown_names_are_errors_not_zero(self):
        with self.assertRaisesRegex(ValueError, "prod-platform, prod-platform-dr"):
            self.tools._resolve_subscription("prod-plat")
        with self.assertRaisesRegex(ValueError, "No subscription .* 'finance'"):
            self.tools.execute(
                "get_cost_summary", {"subscriptionId": "finance"}
            )

    def test_inventory_names_resolve_without_a_configured_scope(self):
        self.database.seed_demo()
        self.assertEqual(
            self.tools._resolve_subscription("platform production"),
            "00000000-0000-0000-0000-000000000001",
        )

    def _inventory_row(self, subscription_id, azure_name):
        with self.database.connect() as db:
            columns = [row[0] for row in db.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'resources_current' ORDER BY ordinal_position"
            ).fetchall()]
            values = dict.fromkeys(columns)
            values.update(
                resource_id=f"/subscriptions/{subscription_id}/rg/vm-1",
                subscription_id=subscription_id,
                subscription_name=azure_name,
            )
            db.execute(
                f"INSERT INTO resources_current ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' * len(columns))})",
                [values[column] for column in columns],
            )
            db.commit()

    def _configure(self, scopes):
        with self.database.operational_connect() as db:
            db.execute(
                "UPDATE azure_integration SET subscriptions_json = ? WHERE id = 'azure'",
                [json.dumps(scopes)],
            )

    def test_a_label_never_hides_the_azure_name(self):
        # PLATOPS is "dev-platops" in Azure but labelled "PlatOps Dev"; a
        # second scope's label starts with "dev-platops". Matching only the
        # label sent "dev-platops" to the sandbox by prefix.
        self._configure([
            {"subscriptionId": PLATOPS, "label": "PlatOps Dev"},
            {"subscriptionId": PLATFORM, "label": "dev-platops-sandbox"},
        ])
        self._inventory_row(PLATOPS, "dev-platops")
        resolve = self.tools._resolve_subscription
        self.assertEqual(resolve("dev-platops"), PLATOPS)
        self.assertEqual(resolve("platops dev"), PLATOPS)
        self.assertEqual(resolve("dev-platops-sandbox"), PLATFORM)

    def test_ids_pass_through_unchanged_without_reading_the_list(self):
        with mock.patch.object(
            self.tools, "_subscriptions", side_effect=AssertionError("read")
        ):
            for value in (UNCONFIGURED, PLATOPS.upper()):
                args = {"subscriptionId": value}
                self.assertIs(self.tools.resolve_arguments("get_cost_summary", args), args)
            # An unknown id still runs the tool instead of raising.
            result = self.tools.execute(
                "get_cost_summary",
                {"startDate": "2026-09-01", "endDate": "2026-09-30",
                 "subscriptionId": UNCONFIGURED},
            )
        self.assertEqual(result["summary"]["totalCost"], 0)

    def test_an_unreadable_list_passes_the_value_through(self):
        with mock.patch.object(
            self.tools, "_subscriptions", side_effect=RuntimeError("IO Error: lock")
        ):
            result = self.tools.execute(
                "get_cost_summary",
                {"startDate": "2026-09-01", "endDate": "2026-09-30",
                 "subscriptionId": "dev-platops"},
            )
        self.assertIn("summary", result)

    def test_unapproved_tools_are_refused_before_any_resolution(self):
        with mock.patch.object(
            self.tools, "_subscriptions", side_effect=AssertionError("read")
        ):
            with self.assertRaisesRegex(ValueError, "not approved"):
                self.tools.execute("run_anything", {"subscriptionId": "dev-platops"})
            args = {"subscriptionId": "dev-platops"}
            self.assertIs(self.tools.resolve_arguments("run_anything", args), args)

    def test_evidence_links_carry_the_resolved_id(self):
        provider = ScriptedProvider([
            turn(tool_calls=[tool_call(
                "search_inventory", {"subscriptionId": "dev-platops"}
            )]),
            turn(reply(
                "dev-platops has no resources in inventory.",
                facts=["Inventory returned 0 resources."],
                sources=("search_inventory",),
            )),
        ])
        assistant = make_assistant(provider)
        assistant.tools = self.tools
        with mock.patch(
            "api.intelligence_assistant.urlopen",
            side_effect=AssertionError("no network"),
        ):
            result = ask(assistant, "What runs in the dev-platops sub?")
        hrefs = [
            action.get("href", "")
            for action in result["actions"]
            if "subscriptionId" in action.get("href", "")
        ]
        self.assertEqual(len(hrefs), 1, result["actions"])
        self.assertIn(f"subscriptionId={PLATOPS}", hrefs[0])
        self.assertNotIn("dev-platops", hrefs[0])


if __name__ == "__main__":
    unittest.main()

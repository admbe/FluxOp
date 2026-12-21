"""Offline evaluation harness logic (scripts/ask_flux_eval.py).

The harness runs the real Ask Flux orchestration, but every model here is a
fake and urlopen is patched to fail, so no test can reach a model endpoint.
"""

from datetime import date
import io
import json
import unittest
from unittest.mock import Mock, patch

from api.intelligence_assistant import (
    WRITE_TOOL_NAMES,
    IntelligenceProviderError,
    ProviderResult,
)
from scripts import ask_flux_eval as harness


FIRST_TOOL = {
    "plan-review": "get_rightsizing_plan",
    "savings-to-effort": "search_opportunities",
    "idle-vms-by-region": "get_rightsizing_recommendations",
    "top-anomalies-this-month": "get_cost_anomalies",
    "named-vm-rightsizing": "search_inventory",
    "six-named-servers": "get_fleet_telemetry",
}

SCOPE_ASK = json.dumps({
    "summary": "I need a confirmed scope before calling search_opportunities.",
    "blocks": [{
        "type": "markdown",
        "content": (
            "Can you confirm whether you want this across the entire estate "
            "or a specific subscription?"
        ),
    }],
    "facts": [],
    "interpretations": [],
    "limitations": [],
    "sources": [],
    "followUps": [],
})


def usage(completion=200, reasoning=50):
    return {
        "prompt_tokens": 3000,
        "cached_prompt_tokens": 1000,
        "completion_tokens": completion,
        "reasoning_tokens": reasoning,
    }


def reply(content="", tool_name=None, finish_reason="stop", arguments=None):
    message = {"role": "assistant", "content": content}
    if tool_name:
        message["tool_calls"] = [{
            "id": "call-1",
            "type": "function",
            "function": {"name": tool_name, "arguments": json.dumps(arguments or {})},
        }]
    return ProviderResult(message=message, usage=usage(), finish_reason=finish_reason)


def answer_json(tool_name=None, visual=True, limitations=()):
    blocks = [{"type": "markdown", "content": "Assumed scope: the whole estate."}]
    if visual:
        blocks.append({
            "type": "markdown",
            "content": "| Resource | Savings |\n|---|---|\n| vm-a | 10 |\n| vm-b | 5 |",
        })
        blocks.append({
            "type": "chart",
            "title": "Savings",
            "chartType": "bar",
            "xKey": "name",
            "yKeys": ["value"],
            "data": [{"name": "vm-a", "value": 10}, {"name": "vm-b", "value": 5}],
        })
    return json.dumps({
        "summary": "Assumed scope: the whole estate.",
        "blocks": blocks,
        "facts": ["Synthetic records were returned."],
        "interpretations": [],
        "limitations": list(limitations),
        "sources": (
            [{"tool": tool_name, "description": "Synthetic"}] if tool_name else []
        ),
        "followUps": ["Can you narrow this to one region?"],
    })


class WellBehavedModel:
    """Calls a relevant tool on the first turn, then answers from it."""

    def __init__(self, visual=True):
        self.visual = visual

    def complete(self, *, model, messages, tools, user_id):
        question = next(
            item["content"] for item in reversed(messages) if item["role"] == "user"
        )
        case = next(case for case in harness.CASES if case.question == question)
        tool_name = FIRST_TOOL.get(case.id)
        if tool_name and not any(item.get("role") == "tool" for item in messages):
            result = reply(tool_name=tool_name, finish_reason="tool_calls")
            result.usage.update(completion_tokens=120, reasoning_tokens=90)
            return result
        return reply(answer_json(tool_name, visual=self.visual and bool(tool_name)))


class ScriptedModel:
    def __init__(self, turns):
        self.turns = list(turns)

    def complete(self, *, model, messages, tools, user_id):
        if not self.turns:
            raise AssertionError("unexpected extra model call")
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        return turn


def case(case_id):
    return next(item for item in harness.CASES if item.id == case_id)


def run(model, case_id, today=date(2026, 9, 12)):
    settings = harness.build_settings(
        base_url="https://gateway.example.invalid/v1",
        api_key="test-only",
        model="eval-model",
    )
    assistant, recorder, tools = harness.build_harness(settings, model, today=today)
    return harness.run_case(assistant, recorder, tools, case(case_id))


class HarnessTestCase(unittest.TestCase):
    def setUp(self):
        patcher = patch(
            "api.intelligence_assistant.urlopen",
            side_effect=AssertionError("the harness tests never call a model endpoint"),
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class CaseAndFixtureTests(HarnessTestCase):
    def test_cases_cover_the_requested_questions(self):
        self.assertEqual(
            {item.id for item in harness.CASES},
            {
                "plan-review",
                "savings-to-effort",
                "idle-vms-by-region",
                "top-anomalies-this-month",
                "named-vm-rightsizing",
                "six-named-servers",
                "capabilities",
            },
        )
        budgets = {"six-named-servers": 3, "plan-review": 12}
        for item in harness.CASES:
            with self.subTest(case=item.id):
                self.assertEqual(item.data_question, item.id != "capabilities")
                self.assertTrue(item.relevant_tools <= harness.DECLARED_TOOL_NAMES)
                self.assertEqual(bool(item.relevant_tools), item.data_question)
                self.assertEqual(item.max_tool_calls, budgets.get(item.id))
        review = case("plan-review")
        self.assertIn(harness.PLAN_REVIEW_BOARD_NAME, review.question)
        self.assertIn("never per VM", review.question)
        self.assertEqual(review.context["promptSource"], "suggested")
        named = case("six-named-servers")
        self.assertEqual(len(harness.NAMED_SERVERS), 6)
        for name in harness.NAMED_SERVERS:
            self.assertIn(name, named.question)
        self.assertTrue({vm[0] for vm in harness._VMS} >= set(harness.NAMED_SERVERS))

    def test_synthetic_fleet_tool_resolves_names_and_reports_unmatched(self):
        tools = harness.SyntheticToolExecutor(today=date(2026, 9, 12))
        data, _ = tools.execute_with_metadata("get_fleet_telemetry", {
            "names": [
                harness.NAMED_SERVERS[0].lower(),
                f"{harness.NAMED_SERVERS[1]}.eval.local",
                "AZWEVALNOPE999",
            ],
        })
        self.assertEqual(
            [item["name"] for item in data["items"]],
            [harness.NAMED_SERVERS[0], harness.NAMED_SERVERS[1]],
        )
        self.assertEqual(data["unmatched"], ["azwevalnope999"])
        self.assertIn("never estimate", data["limitations"][0])
        item = data["items"][0]
        for key in (
            "cpuP95", "memoryP95", "diskTotalIopsP95", "powerState", "actualM2DCost",
            "actualLastMonthCost", "actualMonthlyCostRunRate", "mtdActualCost",
            "actualMonthlyCost", "rightsizingStatus", "rightsizingTargetSku", "computerName",
        ):
            self.assertIn(key, item)
        self.assertEqual(item["rightsizingTargetSku"], "Standard_D2s_v5")
        # A comma-separated string is accepted the way the real executor accepts it.
        joined, _ = tools.execute_with_metadata(
            "get_fleet_telemetry", {"names": ", ".join(harness.NAMED_SERVERS)},
        )
        self.assertEqual(joined["returned"], 6)
        self.assertEqual(joined["unmatched"], [])

    def test_synthetic_commitment_estimate_prices_planned_skus(self):
        tools = harness.SyntheticToolExecutor(today=date(2026, 9, 12))
        data, _ = tools.execute_with_metadata("get_vm_commitment_estimate", {
            "items": [
                {"sku": "Standard_D2s_v5", "region": "westus3", "quantity": 2},
                {"sku": "Standard_Z1", "region": "westus3"},
            ],
        })
        self.assertEqual(data["returned"], 1)
        self.assertEqual(data["items"][0]["threeYearTotal"]["ri3Year"], 1682.0)
        self.assertEqual(data["unpriced"][0]["sku"], "Standard_Z1")
        with self.assertRaisesRegex(ValueError, "items is required"):
            tools.execute_with_metadata("get_vm_commitment_estimate", {})

    def test_synthetic_tools_serve_every_read_tool_and_keep_the_gates(self):
        tools = harness.SyntheticToolExecutor(today=date(2026, 9, 12))
        vm_id = harness._resource_id(harness.SYNTHETIC_VM_NAME)
        read_tools = sorted(harness.DECLARED_TOOL_NAMES - WRITE_TOOL_NAMES)
        for name in read_tools:
            with self.subTest(tool=name):
                arguments = {
                    "get_rightsizing_dossier": {"resourceId": vm_id},
                    "get_resource_telemetry": {"resourceId": vm_id},
                    "search_documentation": {"query": "cost"},
                    "get_vm_commitment_estimate": {
                        "items": [{"sku": "Standard_D2s_v5", "region": "westus3"}]
                    },
                }.get(name, {})
                data, cache_hit = tools.execute_with_metadata(name, arguments)
                self.assertFalse(cache_hit)
                self.assertEqual(data["lineage"], harness.SYNTHETIC_LINEAGE)
                json.dumps(data)
        self.assertEqual(len(tools.outputs), len(read_tools))
        with self.assertRaisesRegex(ValueError, "Arbitrary SQL"):
            tools.execute_with_metadata("search_inventory", {"SQL": "select 1"})
        with self.assertRaisesRegex(ValueError, "not approved"):
            tools.execute_with_metadata("run_sql", {})
        with self.assertRaises(PermissionError):
            tools.execute_with_metadata("create_rightsizing_board", {"name": "x"})
        with self.assertRaisesRegex(ValueError, "exact Azure resource ID"):
            tools.execute_with_metadata("get_rightsizing_dossier", {"resourceId": "vm"})

    def test_anomaly_dates_stay_inside_the_current_month(self):
        tools = harness.SyntheticToolExecutor(today=date(2026, 9, 2))
        data, _ = tools.execute_with_metadata("get_cost_anomalies", {})
        self.assertTrue(all(item["usageDate"] >= "2026-09-01" for item in data["items"]))

    def test_visual_helpers(self):
        counts = harness.count_visual_blocks({"blocks": [
            {"type": "markdown", "content": "| a | b |\n|---|---|\n| 1 | 2 |\n\n| c |\n| :---: |\n| 3 |"},
            {"type": "chart", "data": [{"x": 1}]},
            {"type": "chart", "data": []},
            {"type": "mermaid", "content": "flowchart LR\n A --> B"},
            {"type": "markdown", "content": "Plain prose with a - dash --- and | pipe."},
        ]})
        self.assertEqual(counts, {"charts": 1, "tables": 2, "mermaid": 1})
        supports = harness.tool_data_supports_visual
        self.assertTrue(supports([{"items": [{"name": "a", "cost": 1}, {"name": "b", "cost": 2}]}]))
        self.assertTrue(supports([{"dailyCost": {"topServices": [{"cost": 1.5}, {"cost": 2}]}}]))
        self.assertFalse(supports([{"items": [{"name": "a"}, {"name": "b"}]}]))
        self.assertFalse(supports([{"items": [{"ok": True}, {"ok": False}]}]))
        self.assertFalse(supports([{"assessment": {"cpuP95": 3.0}}]))
        self.assertFalse(supports([]))


class RunCaseTests(HarnessTestCase):
    def test_well_behaved_model_passes_every_case(self):
        model = WellBehavedModel()
        for item in harness.CASES:
            with self.subTest(case=item.id):
                result = run(model, item.id)
                self.assertTrue(result["passed"], result)
                self.assertFalse(result["answerFirstRetry"])
                if item.data_question:
                    self.assertTrue(result["checks"]["firstTurnTool"])
                    self.assertEqual(result["modelCalls"], 2)
                    self.assertEqual(result["toolCallCount"], 1)
                    self.assertEqual(result["usage"]["promptTokens"], 6000)
                    self.assertEqual(result["usage"]["completionTokens"], 320)
                    self.assertEqual(result["usage"]["reasoningTokens"], 140)
                else:
                    self.assertIsNone(result["checks"]["firstTurnTool"])
                    self.assertIsNone(result["checks"]["visualEvidence"])

    def test_tool_data_decides_whether_a_visual_is_expected(self):
        anomalies = run(WellBehavedModel(), "top-anomalies-this-month")
        self.assertTrue(anomalies["visualSupported"])
        self.assertTrue(anomalies["checks"]["visualEvidence"])
        self.assertEqual(anomalies["blocks"], {"charts": 1, "tables": 1, "mermaid": 0})
        # Inventory records carry no comparable numbers.
        named_vm = run(WellBehavedModel(), "named-vm-rightsizing")
        self.assertFalse(named_vm["visualSupported"])
        self.assertIsNone(named_vm["checks"]["visualEvidence"])

    def test_thin_answer_fails_the_visual_check(self):
        result = run(WellBehavedModel(visual=False), "top-anomalies-this-month")
        self.assertFalse(result["passed"])
        self.assertFalse(result["checks"]["visualEvidence"])
        self.assertEqual(result["blocks"], {"charts": 0, "tables": 0, "mermaid": 0})
        for name in ("firstTurnTool", "noClarificationQuestion", "contract", "notFlagged"):
            self.assertTrue(result["checks"][name], name)

    def test_scope_asking_model_fails_the_first_turn_and_scope_checks(self):
        result = run(ScriptedModel([reply(SCOPE_ASK), reply(SCOPE_ASK)]), "savings-to-effort")
        self.assertFalse(result["passed"])
        self.assertFalse(result["checks"]["firstTurnTool"])
        self.assertFalse(result["checks"]["noClarificationQuestion"])
        self.assertTrue(result["answerFirstRetry"])
        self.assertEqual(result["modelCalls"], 2)
        self.assertEqual(result["firstTurnTools"], [])

    def test_guard_recovery_still_reports_the_first_turn_regression(self):
        result = run(
            ScriptedModel([
                reply(SCOPE_ASK),
                reply(tool_name="search_opportunities", finish_reason="tool_calls"),
                reply(answer_json("search_opportunities")),
            ]),
            "savings-to-effort",
        )
        self.assertTrue(result["answerFirstRetry"])
        self.assertFalse(result["checks"]["firstTurnTool"])
        self.assertTrue(result["checks"]["noClarificationQuestion"])
        self.assertTrue(result["checks"]["visualEvidence"])
        self.assertEqual(result["toolCallCount"], 1)
        self.assertFalse(result["passed"])

    def test_flagged_answer_fails_the_not_flagged_check(self):
        result = run(
            ScriptedModel([
                reply(tool_name="search_opportunities", finish_reason="tool_calls"),
                reply(answer_json(
                    "search_opportunities",
                    limitations=[
                        "Review flag: Resizing VMs is a write operation outside the read-only boundary.",
                    ],
                )),
            ]),
            "savings-to-effort",
        )
        self.assertFalse(result["checks"]["notFlagged"])
        self.assertFalse(result["passed"])

    def test_provider_error_is_reported_not_raised(self):
        result = run(
            ScriptedModel([IntelligenceProviderError("HTTP 400.", "provider_http_400")]),
            "savings-to-effort",
        )
        self.assertFalse(result["passed"])
        self.assertTrue(result["error"].startswith("IntelligenceProviderError"))
        self.assertFalse(result["checks"]["contract"])

    def test_six_named_servers_pass_within_three_governed_calls(self):
        # The intended shape: one fleet call with every name, one commitment
        # estimate for the planned SKUs, then the answer.
        fleet_args = {"names": list(harness.NAMED_SERVERS)}
        estimate_args = {"items": [
            {"sku": "Standard_D2s_v5", "region": "westus3", "label": harness.NAMED_SERVERS[0]},
            {"sku": "Standard_D4s_v5", "region": "westus3", "label": harness.NAMED_SERVERS[1]},
        ]}
        result = run(
            ScriptedModel([
                reply(tool_name="get_fleet_telemetry", finish_reason="tool_calls", arguments=fleet_args),
                reply(tool_name="get_vm_commitment_estimate", finish_reason="tool_calls", arguments=estimate_args),
                reply(answer_json("get_fleet_telemetry")),
            ]),
            "six-named-servers",
        )
        self.assertTrue(result["passed"], result)
        self.assertTrue(result["checks"]["toolBudget"])
        self.assertTrue(result["checks"]["firstTurnTool"])
        self.assertTrue(result["visualSupported"])
        self.assertEqual(result["toolCallCount"], 2)
        self.assertEqual(result["maxToolCalls"], 3)
        self.assertEqual(result["error"], "")

    def test_per_server_lookups_exhaust_the_budget_but_the_answer_survives(self):
        # The production pattern: search_inventory then get_resource_telemetry
        # per server, twelve calls for six names. Until 2026-09-17 the
        # thirteenth call ended the analysis with tool_limit and no answer;
        # now the budget forces a final answer from the evidence gathered.
        # The case still fails its own 3-call budget check.
        turns = []
        for name in harness.NAMED_SERVERS:
            turns.append(reply(tool_name="search_inventory", finish_reason="tool_calls", arguments={"search": name}))
            turns.append(reply(
                tool_name="get_resource_telemetry", finish_reason="tool_calls",
                arguments={"resourceId": harness._resource_id(name)},
            ))
        turns.append(reply(tool_name="get_rightsizing_recommendations", finish_reason="tool_calls"))
        turns.append(reply(answer_json("get_fleet_telemetry")))
        result = run(ScriptedModel(turns), "six-named-servers")
        self.assertFalse(result["passed"])
        self.assertFalse(result["checks"]["toolBudget"])
        self.assertEqual(result["error"], "")
        self.assertEqual(result["errorCode"], "")
        self.assertTrue(result["toolBudgetExhausted"])
        self.assertTrue(result["checks"]["contract"])
        self.assertEqual(result["toolCallCount"], 12)
        self.assertIn("tool budget exhausted", harness.format_table([result]))

    def test_plan_review_dossier_per_vm_is_cut_at_the_budget_and_still_answers(self):
        # The production plan review of 2026-09-17: one dossier per member
        # until the budget is gone. The forced final answer keeps the case
        # inside its 12-call budget with a structured answer and no tool_limit.
        tools = harness.SyntheticToolExecutor(today=date(2026, 9, 12))
        plan, _ = tools.execute_with_metadata("get_rightsizing_plan", {})
        members = [member for bucket in plan["buckets"] for member in bucket["members"]]
        turns = [reply(tool_name="get_rightsizing_plan", finish_reason="tool_calls")]
        for member in members[:12]:
            turns.append(reply(
                tool_name="get_rightsizing_dossier", finish_reason="tool_calls",
                arguments={"resourceId": member["resourceId"]},
            ))
        turns.append(reply(answer_json("get_rightsizing_plan")))
        result = run(ScriptedModel(turns), "plan-review")
        self.assertTrue(result["passed"], result)
        self.assertTrue(result["checks"]["toolBudget"])
        self.assertTrue(result["checks"]["contract"])
        self.assertTrue(result["checks"]["firstTurnTool"])
        self.assertEqual(result["errorCode"], "")
        self.assertTrue(result["toolBudgetExhausted"])
        self.assertEqual(result["toolCallCount"], 12)
        self.assertEqual(result["maxToolCalls"], 12)
        self.assertEqual(result["modelCalls"], 14)
        self.assertEqual(result["responseMode"], "structured")

    def test_plan_review_within_budget_passes_without_exhaustion(self):
        tools = harness.SyntheticToolExecutor(today=date(2026, 9, 12))
        plan, _ = tools.execute_with_metadata("get_rightsizing_plan", {})
        contested = plan["buckets"][0]["members"][:3]
        turns = [
            reply(tool_name="get_rightsizing_plan", finish_reason="tool_calls"),
            reply(
                tool_name="get_fleet_telemetry", finish_reason="tool_calls",
                arguments={"names": [member["name"] for member in contested]},
            ),
            *[
                reply(
                    tool_name="get_rightsizing_dossier", finish_reason="tool_calls",
                    arguments={"resourceId": member["resourceId"]},
                )
                for member in contested
            ],
            reply(answer_json("get_rightsizing_plan")),
        ]
        result = run(ScriptedModel(turns), "plan-review")
        self.assertTrue(result["passed"], result)
        self.assertFalse(result["toolBudgetExhausted"])
        self.assertEqual(result["toolCallCount"], 5)
        self.assertEqual(result["modelCalls"], 6)

    def test_synthetic_plan_tool_carries_sixty_members_with_review_fields(self):
        tools = harness.SyntheticToolExecutor(today=date(2026, 9, 12))
        plan, _ = tools.execute_with_metadata("get_rightsizing_plan", {})
        self.assertEqual(plan["planSummary"]["totalVms"], 60)
        self.assertEqual(len(plan["buckets"]), 3)
        self.assertEqual(
            sum(bucket["memberCount"] for bucket in plan["buckets"])
            + plan["pools"]["__unassigned__"] + plan["pools"]["__nodata__"],
            60,
        )
        self.assertFalse(plan["truncated"])
        member = plan["buckets"][0]["members"][0]
        for key in (
            "name", "resourceId", "sku", "region", "cpuP95", "memoryP95",
            "evidenceWindowDays", "coveragePercent", "rightsizingStatus",
            "recommendationAction", "recommendationTargetSku", "governedMonthlySaving",
            "commitmentCovered", "decision", "note",
        ):
            self.assertIn(key, member)
        self.assertEqual(plan["unassignedMembers"]["totalMembers"], 12)
        self.assertEqual(plan["unassignedMembers"]["returned"], 12)
        # Plan members resolve by name in the fleet tool and by id in the
        # dossier; an unnamed fleet read still serves the eleven-VM estate.
        fleet, _ = tools.execute_with_metadata("get_fleet_telemetry", {"names": [member["name"]]})
        self.assertEqual([item["name"] for item in fleet["items"]], [member["name"]])
        dossier, _ = tools.execute_with_metadata(
            "get_rightsizing_dossier", {"resourceId": member["resourceId"]},
        )
        self.assertEqual(dossier["name"], member["name"])
        self.assertEqual(tools.execute_with_metadata("get_fleet_telemetry", {})[0]["returned"], 11)

    def test_an_answer_over_budget_fails_only_the_tool_budget_check(self):
        turns = [
            reply(tool_name="get_fleet_telemetry", finish_reason="tool_calls", arguments={"names": list(harness.NAMED_SERVERS)}),
            reply(tool_name="get_rightsizing_recommendations", finish_reason="tool_calls"),
            reply(tool_name="get_vm_commitment_estimate", finish_reason="tool_calls", arguments={"items": [{"sku": "Standard_D2s_v5", "region": "westus3"}]}),
            reply(tool_name="get_commitment_inventory", finish_reason="tool_calls"),
            reply(answer_json("get_fleet_telemetry")),
        ]
        result = run(ScriptedModel(turns), "six-named-servers")
        self.assertFalse(result["passed"])
        self.assertFalse(result["checks"]["toolBudget"])
        self.assertEqual(result["toolCallCount"], 4)
        for name in ("firstTurnTool", "noClarificationQuestion", "contract", "notFlagged", "visualEvidence"):
            self.assertTrue(result["checks"][name], name)
        self.assertIsNone(run(WellBehavedModel(), "savings-to-effort")["checks"]["toolBudget"])


class OutputAndEntryPointTests(HarnessTestCase):
    ENVIRONMENT = {
        "FLUX_OPENROUTER_BASE_URL": "https://gateway.example.invalid/v1",
        "FLUX_OPENROUTER_API_KEY": "test-only-key",
        "FLUX_EVAL_MODEL": "eval-model",
    }

    def test_table_lists_checks_blocks_and_token_totals(self):
        passing = run(WellBehavedModel(), "top-anomalies-this-month")
        failing = run(WellBehavedModel(visual=False), "idle-vms-by-region")
        table = harness.format_table(
            [passing, failing],
            model="eval-model",
            max_output_tokens=8192,
            reasoning_effort="low",
        )
        self.assertIn("model eval-model", table)
        self.assertIn("reasoning effort low", table)
        self.assertIn("system prompt sha256", table)
        self.assertIn("Charts/tables/mermaid", table)
        self.assertIn("Tool budget", table)
        self.assertIn("top-anomalies-this-month", table)
        self.assertIn("1/1/0", table)
        self.assertIn("1/2 cases passed", table)
        named = run(WellBehavedModel(), "six-named-servers")
        self.assertIn("PASS (<= 3)", harness.format_table([named]))
        self.assertIn("prompt tokens 12,000 (cached 4,000)", table)
        self.assertIn("completion tokens 640 (reasoning 280)", table)
        self.assertIn("FAIL", table)

    def test_main_refuses_without_the_environment(self):
        factory = Mock()
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            code = harness.main([], environ={}, provider_factory=factory, out=io.StringIO())
        self.assertEqual(code, 2)
        factory.assert_not_called()
        for name in ("FLUX_OPENROUTER_BASE_URL", "FLUX_OPENROUTER_API_KEY", "FLUX_EVAL_MODEL"):
            self.assertIn(name, stderr.getvalue())

    def test_list_needs_no_environment(self):
        out = io.StringIO()
        self.assertEqual(harness.main(["--list"], environ={}, out=out), 0)
        for item in harness.CASES:
            self.assertIn(item.id, out.getvalue())

    def test_unknown_case_is_rejected(self):
        with patch("sys.stderr", new_callable=io.StringIO):
            code = harness.main(["--case", "nope"], environ=self.ENVIRONMENT, out=io.StringIO())
        self.assertEqual(code, 2)

    def test_main_runs_every_case_through_an_injected_provider(self):
        captured = []

        def factory(settings):
            captured.append(settings)
            return WellBehavedModel()

        out = io.StringIO()
        code = harness.main(
            ["--json"],
            environ={**self.ENVIRONMENT, "FLUX_AI_REASONING_EFFORT": "low"},
            provider_factory=factory,
            out=out,
        )
        output = out.getvalue()
        self.assertEqual(code, 0, output)
        self.assertIn("7/7 cases passed", output)
        self.assertIn('"visualEvidence"', output)
        self.assertNotIn("test-only-key", output)
        settings = captured[0]
        self.assertEqual(settings.intelligence_ai_provider, "openrouter")
        self.assertEqual(settings.openrouter_chat_model, "eval-model")
        self.assertEqual(settings.openrouter_benchmark_model, "eval-model")
        self.assertEqual(settings.intelligence_ai_max_output_tokens, 8192)
        self.assertEqual(settings.intelligence_ai_reasoning_effort, "low")
        self.assertEqual(settings.intelligence_ai_verbosity, "")

    def test_invalid_generation_env_values_are_neither_sent_nor_reported(self):
        captured = []
        out = io.StringIO()
        harness.main(
            ["--case", "capabilities"],
            environ={
                **self.ENVIRONMENT,
                "FLUX_AI_REASONING_EFFORT": "turbo",
                "FLUX_AI_VERBOSITY": "loud",
            },
            provider_factory=lambda settings: captured.append(settings) or WellBehavedModel(),
            out=out,
        )
        self.assertEqual(captured[0].intelligence_ai_reasoning_effort, "")
        self.assertEqual(captured[0].intelligence_ai_verbosity, "")
        self.assertNotIn("turbo", out.getvalue())
        self.assertNotIn("loud", out.getvalue())

    def test_main_returns_one_when_a_case_fails(self):
        code = harness.main(
            ["--case", "top-anomalies-this-month"],
            environ=self.ENVIRONMENT,
            provider_factory=lambda _: WellBehavedModel(visual=False),
            out=io.StringIO(),
        )
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()

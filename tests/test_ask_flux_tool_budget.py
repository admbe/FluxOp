"""Ask Flux governed tool budget: forced final answer, trailer, deep budget.

The production plan review of 2026-09-17 (a ~400-VM board in Deep analysis)
pulled one right-sizing dossier per VM until the 12-call budget was gone and
then lost the whole answer to ``tool_limit``. These tests pin the fix: the
budget now forces a final answer from the evidence gathered, every tool
result carries a budget trailer, and Deep analysis has its own budget.

Every model here is a scripted fake and every governed tool a stub, so
nothing reaches a model endpoint, DuckDB, or Azure.
"""

import json
import os
import unittest
from unittest.mock import patch

from api.config import Settings
from api.intelligence_assistant import (
    SYSTEM_PROMPT,
    TOOL_DEFINITIONS,
    IntelligenceAssistant,
    IntelligenceProviderError,
    ProviderResult,
)


SESSION = {"user": {"id": "user-1", "tenantId": "tenant-1"}}


def tool_call(name, call_id="call-1", arguments=None):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments or {})},
    }


def turn(content="", tool_calls=None, *, finish_reason="stop"):
    message = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return ProviderResult(
        message=message,
        usage={"prompt_tokens": 1000, "cached_prompt_tokens": 0, "completion_tokens": 120},
        finish_reason=finish_reason,
    )


def answer(limitations=("Not checked: the no-data pool.",)):
    summary = "Assumed scope: the primary board. Two placements disagree with telemetry."
    return json.dumps({
        "summary": summary,
        "blocks": [{"type": "markdown", "content": summary}],
        "facts": ["Two bucket members exceed 55% CPU p95."],
        "interpretations": [],
        "limitations": list(limitations),
        "sources": [{"tool": "get_rightsizing_plan", "description": "Governed result"}],
        "followUps": ["Can you review the eastus2 bucket only?"],
    })


class ScriptedProvider:
    def __init__(self, turns):
        self.turns = list(turns)
        self.requests = []

    def complete(self, *, model, messages, tools, user_id):
        self.requests.append({
            "messages": [dict(item) for item in messages],
            "tools": tools,
        })
        if not self.turns:
            raise AssertionError("unexpected extra model call")
        item = self.turns.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class StubDatabase:
    def __init__(self):
        self.usage = []

    def intelligence_usage_status(self, *_, **__):
        return {"estimatedCostUsd": 0.0}

    def record_intelligence_usage(self, **kwargs):
        self.usage.append(kwargs)

    def ai_intelligence_config(self):
        return {}


class StubTools:
    def __init__(self):
        self.calls = []

    def execute_with_metadata(self, name, arguments, session=None):
        self.calls.append(name)
        return {
            "items": [
                {"name": "vm-a", "region": "westus3", "cpuP95": 3.0},
                {"name": "vm-b", "region": "eastus2", "cpuP95": 61.0},
            ],
            "returned": 2,
        }, False


def make_assistant(provider, **overrides):
    values = {
        "intelligence_ai_enabled": True,
        "intelligence_ai_provider": "openrouter",
        "openrouter_api_key": "test-only",
        "intelligence_ai_max_tool_calls": 2,
        "intelligence_ai_max_tool_calls_deep": 4,
        "intelligence_ai_max_output_tokens": 8192,
        "intelligence_ai_stop_at_usd": 8,
        "intelligence_ai_tool_cache_seconds": 0,
        "intelligence_ai_transcript_retention_days": 0,
    }
    values.update(overrides)
    assistant = IntelligenceAssistant(StubDatabase(), Settings(**values))
    assistant.provider = provider
    assistant.tools = StubTools()
    return assistant


def ask(assistant, question="Review the purchase plan.", profile="fast"):
    return assistant.chat(
        messages=[{"role": "user", "content": question}],
        context={"page": "rightsizing", "promptSource": "suggested"},
        model_profile=profile,
        session=SESSION,
    )


def tool_messages(request):
    return [item for item in request["messages"] if item.get("role") == "tool"]


def dossier_calls(count, start=1):
    return [
        tool_call("get_rightsizing_dossier", call_id=f"call-{index}",
                  arguments={"resourceId": f"/subscriptions/s/vm-{index}"})
        for index in range(start, start + count)
    ]


class NoNetworkTestCase(unittest.TestCase):
    def setUp(self):
        patcher = patch(
            "api.intelligence_assistant.urlopen",
            side_effect=AssertionError("no network in tool budget tests"),
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class ForcedFinalAnswerTests(NoNetworkTestCase):
    def test_budget_exhaustion_forces_a_final_answer_instead_of_tool_limit(self):
        provider = ScriptedProvider([
            turn(tool_calls=[tool_call("get_rightsizing_plan")]),
            turn(tool_calls=dossier_calls(1, start=2)),
            # The third call would exceed the 2-call budget.
            turn(tool_calls=dossier_calls(1, start=3)),
            turn(answer()),
        ])
        assistant = make_assistant(provider)

        response = ask(assistant)

        performance = response["performance"]
        self.assertEqual(performance["toolCallCount"], 2)
        self.assertEqual(performance["maxToolCalls"], 2)
        self.assertTrue(performance["toolBudgetExhausted"])
        self.assertEqual(performance["modelCallCount"], 4)
        self.assertEqual(performance["responseMode"], "structured")
        self.assertIn("Not checked: the no-data pool.", response["limitations"])
        # The over-budget call was never executed.
        self.assertEqual(
            assistant.tools.calls,
            ["get_rightsizing_plan", "get_rightsizing_dossier"],
        )
        final = provider.requests[-1]
        self.assertEqual(final["tools"], [])
        system_notes = [
            item["content"] for item in final["messages"]
            if item.get("role") == "system"
        ]
        self.assertTrue(
            any(note.startswith("Tool budget exhausted") for note in system_notes)
        )
        self.assertIn("state what was not checked as a limitation", system_notes[-1])
        refused = json.loads(tool_messages(final)[-1]["content"])
        self.assertFalse(refused["ok"])
        self.assertIn("not executed", refused["error"])
        self.assertEqual(refused["toolBudget"], {"used": 2, "remaining": 0})
        self.assertEqual(assistant.database.usage[-1]["status"], "succeeded")

    def test_forced_answer_failure_falls_back_to_the_synthesized_evidence(self):
        provider = ScriptedProvider([
            turn(tool_calls=[tool_call("get_rightsizing_plan")]),
            turn(tool_calls=dossier_calls(1, start=2)),
            turn(tool_calls=dossier_calls(1, start=3)),
            IntelligenceProviderError("The service timed out.", "timeout"),
        ])
        assistant = make_assistant(provider)

        response = ask(assistant)

        performance = response["performance"]
        self.assertEqual(performance["responseMode"], "synthesized")
        self.assertTrue(performance["toolBudgetExhausted"])
        # Three tool turns plus the forced final call; no second no-tools
        # repair call after the forced one failed.
        self.assertEqual(performance["modelCallCount"], 4)
        self.assertEqual(len(provider.requests), 4)
        self.assertIn(
            "governed tool-call budget (2 calls) was reached",
            response["limitations"][0],
        )
        self.assertIn(
            "The final answer forced at the tool budget could not be completed.",
            response["limitations"],
        )
        self.assertEqual(response["followUps"], [])

    def test_single_batch_over_the_whole_budget_is_still_tool_limit(self):
        provider = ScriptedProvider([turn(tool_calls=dossier_calls(3))])
        assistant = make_assistant(provider)
        with self.assertRaises(IntelligenceProviderError) as raised:
            ask(assistant)
        self.assertEqual(raised.exception.code, "tool_limit")
        self.assertEqual(assistant.tools.calls, [])
        self.assertEqual(assistant.database.usage[-1]["error_code"], "tool_limit")

    def test_answering_at_exactly_the_budget_is_not_exhaustion(self):
        provider = ScriptedProvider([
            turn(tool_calls=[tool_call("get_rightsizing_plan")]),
            turn(tool_calls=[tool_call("get_fleet_telemetry", call_id="call-2")]),
            turn(answer()),
        ])
        response = ask(make_assistant(provider))
        self.assertEqual(response["performance"]["toolCallCount"], 2)
        self.assertFalse(response["performance"]["toolBudgetExhausted"])
        self.assertEqual(response["performance"]["modelCallCount"], 3)


class BudgetTrailerTests(NoNetworkTestCase):
    def test_every_tool_result_carries_used_and_remaining(self):
        provider = ScriptedProvider([
            turn(tool_calls=[tool_call("get_rightsizing_plan")]),
            turn(tool_calls=[tool_call("get_fleet_telemetry", call_id="call-2")]),
            turn(answer()),
        ])
        ask(make_assistant(provider, intelligence_ai_max_tool_calls=3))
        trailers = [
            json.loads(item["content"])["toolBudget"]
            for item in tool_messages(provider.requests[-1])
        ]
        self.assertEqual(
            trailers,
            [{"used": 1, "remaining": 2}, {"used": 2, "remaining": 1}],
        )
        first = json.loads(tool_messages(provider.requests[-1])[0]["content"])
        self.assertTrue(first["ok"])
        self.assertEqual(first["data"]["returned"], 2)

    def test_batched_calls_share_one_budget_count(self):
        provider = ScriptedProvider([
            turn(tool_calls=[
                tool_call("get_rightsizing_plan"),
                tool_call("get_fleet_telemetry", call_id="call-2"),
            ]),
            turn(answer()),
        ])
        ask(make_assistant(provider, intelligence_ai_max_tool_calls=3))
        trailers = [
            json.loads(item["content"])["toolBudget"]
            for item in tool_messages(provider.requests[-1])
        ]
        self.assertEqual(
            trailers,
            [{"used": 1, "remaining": 2}, {"used": 2, "remaining": 1}],
        )

    def test_system_prompt_and_plan_tool_explain_the_budget(self):
        self.assertIn("toolBudget trailer", SYSTEM_PROMPT)
        self.assertIn("Never call a dossier per VM", SYSTEM_PROMPT)
        self.assertIn("at most 3 get_rightsizing_dossier calls", SYSTEM_PROMPT)
        plan_tool = next(
            item["function"] for item in TOOL_DEFINITIONS
            if item["function"]["name"] == "get_rightsizing_plan"
        )
        self.assertIn("commitment coverage", plan_tool["description"])
        self.assertIn("unassigned lane", plan_tool["description"])
        self.assertEqual(
            plan_tool["parameters"]["properties"]["memberLimit"]["maximum"], 400
        )


class DeepBudgetTests(NoNetworkTestCase):
    def _four_calls_then_answer(self):
        return ScriptedProvider([
            turn(tool_calls=[tool_call("get_rightsizing_plan")]),
            turn(tool_calls=[tool_call("get_fleet_telemetry", call_id="call-2")]),
            turn(tool_calls=dossier_calls(1, start=3)),
            turn(tool_calls=dossier_calls(1, start=4)),
            turn(answer()),
        ])

    def test_deep_analysis_uses_its_own_larger_budget(self):
        provider = self._four_calls_then_answer()
        response = ask(make_assistant(provider), profile="benchmark")
        performance = response["performance"]
        self.assertEqual(performance["maxToolCalls"], 4)
        self.assertEqual(performance["toolCallCount"], 4)
        self.assertFalse(performance["toolBudgetExhausted"])
        self.assertEqual(performance["modelCallCount"], 5)

    def test_fast_profile_keeps_the_base_budget(self):
        provider = self._four_calls_then_answer()
        # The third call exceeds the fast budget of 2; the forced final
        # answer consumes the fourth scripted turn (a tool call, so no
        # usable answer) and the repair the fifth.
        response = ask(make_assistant(provider), profile="fast")
        performance = response["performance"]
        self.assertEqual(performance["maxToolCalls"], 2)
        self.assertEqual(performance["toolCallCount"], 2)
        self.assertTrue(performance["toolBudgetExhausted"])
        self.assertEqual(performance["responseMode"], "structured_repair")

    def test_settings_read_the_deep_budget_from_its_own_variable(self):
        with patch.dict(os.environ, {
            "FLUX_AI_MAX_TOOL_CALLS": "12",
            "FLUX_AI_MAX_TOOL_CALLS_DEEP": "30",
        }):
            settings = Settings()
        self.assertEqual(settings.intelligence_ai_max_tool_calls, 12)
        self.assertEqual(settings.intelligence_ai_max_tool_calls_deep, 30)
        environment = {
            key: value for key, value in os.environ.items()
            if key not in {"FLUX_AI_MAX_TOOL_CALLS", "FLUX_AI_MAX_TOOL_CALLS_DEEP"}
        }
        with patch.dict(os.environ, environment, clear=True):
            defaults = Settings()
        self.assertEqual(defaults.intelligence_ai_max_tool_calls, 12)
        self.assertEqual(defaults.intelligence_ai_max_tool_calls_deep, 24)


if __name__ == "__main__":
    unittest.main()

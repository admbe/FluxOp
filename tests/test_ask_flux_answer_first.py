"""Ask Flux answers first: clarification retry, prompt source, follow-ups, fallback.

Every model here is a scripted fake and every governed tool a stub, so these
tests never reach a model endpoint, DuckDB, or Azure. The reply strings are
paraphrased from intelligence_transcript_events (2026-09-12) and from a run of
the suggested-prompt catalog against the gateway with synthetic tools.
"""

import json
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from pydantic import ValidationError

from api.config import Settings
from api.intelligence_assistant import (
    ANSWER_FIRST_RETRY_PREFIX,
    SYSTEM_PROMPT,
    TOOL_DEFINITIONS,
    IntelligenceAssistant,
    ProviderResult,
    _extract_json,
    asks_user_to_clarify,
    follow_up_asks_user,
    reply_requests_clarification,
    validate_response,
)
from api.models import IntelligenceChatRequest, IntelligenceContext


ROOT = Path(__file__).resolve().parents[1]
SESSION = {"user": {"id": "user-1", "tenantId": "tenant-1"}}

# Production case 1: a follow-up chip, one tool call, then a presentation choice.
CASE_1_QUESTION = "Can you show fleet CPU and memory distribution by region?"
CASE_1_SUMMARY = (
    "I have fleet telemetry for 414 VMs (cpu evidence on 392); do you want "
    "region-level averages, region counts/binned distribution, or a per-VM "
    "scatter so I can show the request?"
)
CASE_1_FOLLOW_UP = (
    "Can you confirm which view you want: region-level averages, region-level "
    "binned distribution, or a per-VM scatter"
)
# Production case 2: a suggested prompt, one search, then a definition ask.
CASE_2_QUESTION = "Find non-production resources running on premium tiers."
CASE_2_FOLLOW_UPS = [
    "Can you define non-production as environment tag values, dev/test "
    "subscription names, or another rule?",
    "Can you check premium-tier spend using charge/SKU data for non-production scopes?",
]
# Catalog run: partial answers after tool calls that still asked the user.
CATALOG_PARTIAL_ANSWERS = [
    (
        "What can I save this quarter without taking downtime?",
        ["search_opportunities", "get_rightsizing_recommendations"],
        "Identified savings total 1,174.80 USD a month. Before I split them, "
        "please confirm what you mean by 'without taking downtime.'",
    ),
    (
        "Review the right-sizing purchase plan for placements that contradict telemetry.",
        ["get_rightsizing_plan", "get_rightsizing_recommendations"],
        "The plan has two buckets and five VMs. Can you provide that board name or bucketKey?",
    ),
    (
        "What is deployed in regions I do not normally use?",
        ["search_inventory"],
        "Resources are deployed in westus3, eastus2, and centralus; please "
        "provide normal regions to proceed.",
    ),
]
# Production case 5: follow-ups that are Flux's own questions to the user.
FLUX_VOICE_FOLLOW_UPS = [
    CASE_1_FOLLOW_UP,
    CASE_2_FOLLOW_UPS[0],
    "What Azure cost, telemetry, or FinOps question would you like to investigate next?",
    "Can you provide that board name or bucketKey?",
    "Please confirm what you mean by 'without taking downtime.'",
    "Please provide normal regions to proceed.",
]
# The canned follow-ups of the old fleet fallback (case 4).
OLD_FLEET_FOLLOW_UPS = [
    "Can you show fleet CPU and memory distribution by region?",
    "Can you list the highest-cost VMs with low utilization?",
]

FLEET = {
    "items": [
        {"name": "vm-a", "region": "westus3", "sku": "Standard_D4s_v5", "cpuAverage": 3.0,
         "memoryAverage": 40.0, "actualMonthlyCostRunRate": 120.5, "actualM2DCost": 48.2,
         "actualLastMonthCost": 118.0, "costCurrency": "USD"},
        {"name": "vm-b", "region": "eastus2", "sku": "Standard_E4s_v5", "cpuAverage": 5.0,
         "memoryAverage": 62.0, "actualMonthlyCostRunRate": 240.0, "actualM2DCost": 96.0,
         "actualLastMonthCost": None, "costCurrency": "USD"},
    ],
    "returned": 2,
    "matching": 2,
    "cpuEvidenceCount": 2,
    "truncated": False,
    "limitations": [],
}
EMPTY_FLEET = {
    "items": [], "returned": 0, "matching": 0, "cpuEvidenceCount": 0,
    "truncated": False, "limitations": [],
}
ANOMALIES = {
    "items": [
        {"scopeType": "service", "serviceName": "Virtual Machines", "currentAmount": 1840.25,
         "baselineMedian": 910.4, "reviewStatus": "new"},
        {"scopeType": "service", "serviceName": "Storage", "currentAmount": 312.0,
         "baselineMedian": 205.0, "reviewStatus": "investigating"},
    ],
    "total": 2,
    "summary": {"anomalyCount": 2, "warmingCount": 0, "totalIncrease": 1036.85, "currency": "USD"},
}
COST_CHANGE = {
    "dailyCost": {
        "summary": {"totalCost": 48210.55, "previousCost": 45102.10, "changePercent": 6.9, "currency": "USD"},
        "daily": [],
    },
    "focusCharges": {
        "summary": {"billedCost": 47120.40, "effectiveCost": 48210.55},
        "coverage": {"complete": True},
    },
    "contract": "Daily history supports trends. FOCUS supports charge drivers.",
}
POLICY = {
    "summary": {"evaluated": 396, "compliant": 365, "nonCompliant": 31, "compliancePercent": 92.2},
    "assignments": [{"assignmentName": "Require an owner tag", "nonCompliant": 24}],
    "resources": [],
}


def tool_call(name, arguments=None, call_id="call-1"):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments or {})},
    }


def turn(content="", tool_calls=None, *, finish_reason="stop", completion_tokens=120, reasoning_tokens=0):
    message = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return ProviderResult(
        message=message,
        usage={
            "prompt_tokens": 1000,
            "cached_prompt_tokens": 0,
            "completion_tokens": completion_tokens,
            "reasoning_tokens": reasoning_tokens,
        },
        finish_reason=finish_reason,
    )


def reply(summary, *, facts=(), follow_ups=(), sources=(), blocks=None, limitations=()):
    return json.dumps({
        "summary": summary,
        "blocks": blocks if blocks is not None else [{"type": "markdown", "content": summary}],
        "facts": list(facts),
        "interpretations": [],
        "limitations": list(limitations),
        "sources": [{"tool": name, "description": "Governed result"} for name in sources],
        "followUps": list(follow_ups),
    })


REGION_TABLE_ANSWER = reply(
    "Assumed view: region-level averages. westus3 averages 3% CPU and eastus2 5%.",
    facts=["Fleet telemetry returned 2 VMs."],
    follow_ups=["Can you show this per VM instead?"],
    sources=("get_fleet_telemetry",),
    blocks=[
        {"type": "markdown", "content": "| Region | CPU avg |\n|---|---|\n| westus3 | 3 |\n| eastus2 | 5 |"},
        {"type": "chart", "title": "CPU by region", "chartType": "bar", "xKey": "region",
         "yKeys": ["cpu"], "data": [{"region": "westus3", "cpu": 3}, {"region": "eastus2", "cpu": 5}]},
    ],
)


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
        return self.turns.pop(0)


class StubDatabase:
    def intelligence_usage_status(self, *_, **__):
        return {"estimatedCostUsd": 0.0}

    def record_intelligence_usage(self, **_):
        pass

    def ai_intelligence_config(self):
        return {}


class StubTools:
    """Serves a fixed governed result per tool name."""

    def __init__(self, results=None):
        self.results = results or {}
        self.calls = []

    def execute_with_metadata(self, name, arguments, session=None):
        self.calls.append(name)
        return self.results.get(name, FLEET), False


def make_assistant(provider, results=None, **overrides):
    values = {
        "intelligence_ai_enabled": True,
        "intelligence_ai_provider": "openrouter",
        "openrouter_api_key": "test-only",
        "intelligence_ai_max_tool_calls": 6,
        "intelligence_ai_max_output_tokens": 8192,
        "intelligence_ai_stop_at_usd": 8,
        "intelligence_ai_tool_cache_seconds": 0,
        "intelligence_ai_transcript_retention_days": 0,
    }
    values.update(overrides)
    assistant = IntelligenceAssistant(StubDatabase(), Settings(**values))
    assistant.provider = provider
    assistant.tools = StubTools(results)
    return assistant


def ask(assistant, question, *, source=None, context=None):
    context = dict(context or {"page": "intelligence", "filters": {}, "selectedResourceId": ""})
    if source:
        context["promptSource"] = source
    return assistant.chat(
        messages=[{"role": "user", "content": question}],
        context=context,
        model_profile="fast",
        session=SESSION,
    )


def retry_nudges(request):
    return [
        item for item in request["messages"]
        if item.get("role") == "system"
        and str(item.get("content") or "").startswith(ANSWER_FIRST_RETRY_PREFIX)
    ]


class NoNetworkTestCase(unittest.TestCase):
    def setUp(self):
        patcher = patch(
            "api.intelligence_assistant.urlopen",
            side_effect=AssertionError("no network in Ask Flux tests"),
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class ClarificationDetectionTests(unittest.TestCase):
    def test_production_and_catalog_asks_are_detected(self):
        for text in (
            CASE_1_SUMMARY,
            CASE_1_FOLLOW_UP,
            CASE_2_FOLLOW_UPS[0],
            *(answer for _, _, answer in CATALOG_PARTIAL_ANSWERS),
            "I need a scope before I retrieve opportunities.",
            "Which threshold should I use for idle CPU?",
        ):
            with self.subTest(text=text[:50]):
                self.assertTrue(asks_user_to_clarify(text))

    def test_answers_advice_and_requests_to_flux_are_not_asks(self):
        for text in (
            "Assumed scope: the whole estate (every connected subscription, region, and source).",
            "Can you break this down by region?",
            "Which region has the most idle VMs?",
            "Resizes need a restart, so confirm maintenance windows with the owners.",
            "Please review these candidates with the workload owners before resizing.",
            "Would you like me to break this down by subscription?",
            "We need more evidence before recommending a resize.",
            "Three VMs average under 5% CPU.",
            "",
        ):
            with self.subTest(text=text[:50]):
                self.assertFalse(asks_user_to_clarify(text))

    def test_a_definition_ask_in_a_follow_up_counts_for_the_reply(self):
        summary = "Nothing in inventory matched 'premium'."
        self.assertFalse(asks_user_to_clarify(summary))
        self.assertTrue(reply_requests_clarification(reply(summary, follow_ups=CASE_2_FOLLOW_UPS)))
        self.assertFalse(reply_requests_clarification(reply(summary, follow_ups=CASE_2_FOLLOW_UPS[1:])))


class AnswerFirstRetryTests(NoNetworkTestCase):
    def test_presentation_choice_after_a_tool_call_is_retried_into_an_answer(self):
        choice = reply(
            CASE_1_SUMMARY,
            facts=["Fleet telemetry returned 414 VMs."],
            follow_ups=[CASE_1_FOLLOW_UP],
            sources=("get_fleet_telemetry",),
        )
        provider = ScriptedProvider([
            turn(tool_calls=[tool_call("get_fleet_telemetry")]),
            turn(choice),
            turn(REGION_TABLE_ANSWER),
        ])
        response = ask(make_assistant(provider), CASE_1_QUESTION)

        self.assertEqual(len(provider.requests), 3)
        retry = provider.requests[2]
        nudges = retry_nudges(retry)
        self.assertEqual(len(nudges), 1)
        self.assertEqual(retry["messages"][-1]["content"], nudges[0]["content"])
        self.assertEqual(retry["messages"][-2], {"role": "assistant", "content": choice})
        self.assertIn("region-level", nudges[0]["content"])
        self.assertIn("chart block", nudges[0]["content"])
        self.assertIn("read-only", nudges[0]["content"])
        self.assertTrue(retry["tools"], "tool budget remains, so the retry still offers tools")
        self.assertTrue(response["performance"]["answerFirstRetry"])
        self.assertEqual(response["toolsUsed"], ["get_fleet_telemetry"])
        self.assertEqual(response["performance"]["toolCallCount"], 1)
        self.assertEqual(response["performance"]["modelCallCount"], 3)
        self.assertEqual(response["performance"]["responseMode"], "structured")
        self.assertTrue(response["summary"].startswith("Assumed view"))
        self.assertEqual(response["followUps"], ["Can you show this per VM instead?"])

    def test_definitional_follow_up_after_a_search_is_retried(self):
        provider = ScriptedProvider([
            turn(tool_calls=[tool_call("search_inventory", {"search": "premium"})]),
            turn(reply(
                "Nothing in inventory matched 'premium'.",
                facts=["search_inventory returned 0 resources."],
                follow_ups=CASE_2_FOLLOW_UPS,
                sources=("search_inventory",),
            )),
            turn(reply(
                "Assumed non-production means environment tags dev, test, or sandbox; two such disks use Premium SSD.",
                facts=["search_inventory returned 2 resources tagged dev."],
                follow_ups=["Can you use subscription names instead of tags?"],
                sources=("search_inventory",),
            )),
        ])
        response = ask(make_assistant(provider), CASE_2_QUESTION)

        self.assertEqual(len(provider.requests), 3)
        nudge = retry_nudges(provider.requests[2])[0]["content"]
        self.assertIn("environment or env tags", nudge)
        self.assertIn("virtual tag dimensions", nudge)
        self.assertTrue(response["performance"]["answerFirstRetry"])
        self.assertEqual(response["followUps"], ["Can you use subscription names instead of tags?"])

    def test_catalog_partial_answers_after_tool_calls_are_retried(self):
        for question, tools, partial in CATALOG_PARTIAL_ANSWERS:
            with self.subTest(question=question):
                provider = ScriptedProvider([
                    turn(tool_calls=[
                        tool_call(name, call_id=f"call-{index}")
                        for index, name in enumerate(tools)
                    ]),
                    turn(reply(partial, facts=["Governed results were returned."], sources=tools)),
                    turn(reply("Assumed a stated default and answered.", facts=["Governed results were returned."], sources=tools)),
                ])
                response = ask(make_assistant(provider), question)
                self.assertEqual(len(provider.requests), 3)
                self.assertEqual(len(retry_nudges(provider.requests[2])), 1)
                self.assertTrue(response["performance"]["answerFirstRetry"])
                self.assertEqual(response["performance"]["toolCallCount"], len(tools))
                self.assertEqual(response["summary"], "Assumed a stated default and answered.")

    def test_retry_after_the_tool_budget_is_spent_offers_no_tools(self):
        provider = ScriptedProvider([
            turn(tool_calls=[tool_call("get_fleet_telemetry")]),
            turn(reply(CASE_1_SUMMARY, sources=("get_fleet_telemetry",))),
            turn(REGION_TABLE_ANSWER),
        ])
        response = ask(make_assistant(provider, intelligence_ai_max_tool_calls=1), CASE_1_QUESTION)
        retry = provider.requests[2]
        self.assertEqual(retry["tools"], [])
        self.assertIn("budget is used up", retry_nudges(retry)[0]["content"])
        self.assertTrue(response["performance"]["answerFirstRetry"])
        self.assertEqual(response["performance"]["toolCallCount"], 1)

    def test_flux_offered_prompts_retry_on_any_question_back(self):
        unsure = reply("I found 2 idle VMs. Which one matters most to you?")
        self.assertFalse(asks_user_to_clarify("I found 2 idle VMs. Which one matters most to you?"))
        self.assertFalse(reply_requests_clarification(unsure))
        question = "Show VMs under 5% average CPU."

        typed = ScriptedProvider([turn(unsure)])
        self.assertFalse(ask(make_assistant(typed), question)["performance"]["answerFirstRetry"])
        self.assertEqual(len(typed.requests), 1)

        for source, wording in (
            ("suggested", "suggested question that Flux offered"),
            ("follow-up", "follow-up that Flux offered"),
        ):
            with self.subTest(source=source):
                provider = ScriptedProvider([
                    turn(unsure),
                    turn(reply("Two VMs average under 5% CPU.", facts=["Fleet telemetry returned 2 VMs."])),
                ])
                response = ask(make_assistant(provider), question, source=source)
                self.assertEqual(len(provider.requests), 2)
                self.assertIn(wording, retry_nudges(provider.requests[1])[0]["content"])
                self.assertTrue(response["performance"]["answerFirstRetry"])

    def test_suggested_non_data_prompt_is_answered_not_questioned(self):
        question = "What is FOCUS, and how does Flux use it?"
        choice = reply("Do you want the FOCUS specification or how Flux loads it?")
        typed = ScriptedProvider([turn(choice)])
        ask(make_assistant(typed), question)
        self.assertEqual(len(typed.requests), 1, "a typed capability-style question is not retried")

        suggested = ScriptedProvider([
            turn(choice),
            turn(reply("FOCUS is the FinOps cost data specification; Flux imports FOCUS exports.")),
        ])
        response = ask(make_assistant(suggested), question, source="suggested")
        self.assertEqual(len(suggested.requests), 2)
        self.assertTrue(response["performance"]["answerFirstRetry"])

    def test_answered_reply_with_a_permission_offer_is_not_retried(self):
        answered = reply(
            "Two VMs average under 5% CPU.",
            facts=["Fleet telemetry returned 2 VMs."],
            blocks=[{"type": "markdown", "content": (
                "Two VMs average under 5% CPU.\n\nWould you like me to break this down by subscription?"
            )}],
            follow_ups=["Can you show their monthly cost?"],
            sources=("get_fleet_telemetry",),
        )
        for source in ("typed", "suggested", "follow-up"):
            with self.subTest(source=source):
                provider = ScriptedProvider([
                    turn(tool_calls=[tool_call("get_fleet_telemetry")]),
                    turn(answered),
                ])
                response = ask(make_assistant(provider), "Which VMs average under 5% CPU?", source=source)
                self.assertEqual(len(provider.requests), 2)
                self.assertFalse(response["performance"]["answerFirstRetry"])

    def test_retry_happens_at_most_once_after_tool_calls(self):
        choice = reply(CASE_1_SUMMARY, follow_ups=[CASE_1_FOLLOW_UP], sources=("get_fleet_telemetry",))
        provider = ScriptedProvider([
            turn(tool_calls=[tool_call("get_fleet_telemetry")]),
            turn(choice),
            turn(choice),
        ])
        response = ask(make_assistant(provider), CASE_1_QUESTION, source="follow-up")

        self.assertEqual(len(provider.requests), 3)
        self.assertEqual(len(retry_nudges(provider.requests[2])), 1)
        self.assertTrue(response["performance"]["answerFirstRetry"])
        self.assertEqual(response["summary"], CASE_1_SUMMARY, "a second question is accepted")
        self.assertEqual(response["followUps"], [
            "Can you show region-level averages?",
            "Can you show region-level binned distribution?",
            "Can you show a per-VM scatter?",
        ])

    def test_board_name_confirmation_is_not_retried_from_any_source(self):
        confirmation = reply(
            "Can you confirm you want a new board named 'Aggressive downsize option'?"
        )
        for source in ("typed", "suggested", "follow-up"):
            with self.subTest(source=source):
                provider = ScriptedProvider([turn(confirmation)])
                response = ask(
                    make_assistant(provider),
                    "Create a right-sizing board named Aggressive downsize option.",
                    source=source,
                )
                self.assertEqual(len(provider.requests), 1)
                self.assertFalse(response["performance"]["answerFirstRetry"])

    def test_a_reply_proposing_a_new_board_is_not_retried(self):
        provider = ScriptedProvider([turn(reply(
            "I can create a new board named 'Aggressive downsize'. Can you confirm the name?"
        ))])
        ask(make_assistant(provider), "Plan an aggressive downsize of idle VMs.")
        self.assertEqual(len(provider.requests), 1)

    def test_unidentified_vm_is_not_retried_unless_one_is_selected(self):
        which = reply("Which VM do you mean? Nothing is selected.")
        question = "Can you show performance for this VM?"
        provider = ScriptedProvider([turn(which)])
        ask(make_assistant(provider), question, source="follow-up")
        self.assertEqual(len(provider.requests), 1)

        selected = ScriptedProvider([
            turn(which),
            turn(reply("vm-a averaged 3% CPU.", facts=["Telemetry returned vm-a."])),
        ])
        ask(
            make_assistant(selected),
            question,
            source="follow-up",
            context={"page": "inventory", "filters": {}, "selectedResourceId": "/subscriptions/s/vm-a"},
        )
        self.assertEqual(len(selected.requests), 2)

    def test_context_message_names_the_prompt_source(self):
        for source, expected in (
            (None, "Prompt source: typed by the user."),
            ("suggested", "Prompt source: suggested."),
            ("follow-up", "Prompt source: follow-up."),
        ):
            with self.subTest(source=source):
                provider = ScriptedProvider([turn(reply("Flux analyzes governed cost data."))])
                ask(make_assistant(provider), "What can you do?", source=source)
                context_message = provider.requests[0]["messages"][1]["content"]
                self.assertIn(expected, context_message)
                if source:
                    self.assertIn(f'"promptSource":"{source}"', context_message)
                    self.assertIn("never reply with a question", context_message)


class FollowUpHygieneTests(unittest.TestCase):
    def test_production_follow_ups_that_ask_the_user_are_removed(self):
        for text in FLUX_VOICE_FOLLOW_UPS:
            with self.subTest(text=text[:50]):
                self.assertTrue(follow_up_asks_user(text))
        answer = validate_response({
            "summary": "s",
            "blocks": [],
            "followUps": [*FLUX_VOICE_FOLLOW_UPS[1:], CASE_2_FOLLOW_UPS[1]],
        })
        self.assertEqual(answer["followUps"], [
            "Can you check premium-tier spend using charge/SKU data for non-production scopes?",
        ])

    def test_a_simple_view_choice_becomes_one_request_per_option(self):
        answer = validate_response({"summary": "s", "blocks": [], "followUps": [CASE_1_FOLLOW_UP]})
        self.assertEqual(answer["followUps"], [
            "Can you show region-level averages?",
            "Can you show region-level binned distribution?",
            "Can you show a per-VM scatter?",
        ])
        for item in answer["followUps"]:
            self.assertFalse(follow_up_asks_user(item))

    def test_requests_to_flux_are_kept(self):
        kept = [
            "Can you limit this to one subscription?",
            "Which subscriptions should I prioritize for right-sizing?",
            "Can you clarify how amortized cost is calculated?",
            "Can you confirm whether the Storage anomaly is resolved?",
            "What do you recommend for idle VMs?",
        ]
        for text in kept:
            with self.subTest(text=text):
                self.assertFalse(follow_up_asks_user(text))
        answer = validate_response({
            "summary": "s",
            "blocks": [],
            "followUps": [*kept, "Would you like me to examine the specific VMs in prod-sub?"],
        })
        self.assertEqual(answer["followUps"], [*kept, "Can you examine the specific VMs in prod-sub?"])

    def test_a_follow_up_never_repeats_the_question_or_another_follow_up(self):
        answer = validate_response(
            {
                "summary": "s",
                "blocks": [],
                "followUps": [
                    CASE_1_QUESTION,
                    "can you show fleet CPU and memory distribution by region",
                    "Can you list idle VMs?",
                    "Can you list idle VMs?",
                ],
            },
            question=CASE_1_QUESTION,
        )
        self.assertEqual(answer["followUps"], ["Can you list idle VMs?"])


class GovernedEvidenceFallbackTests(NoNetworkTestCase):
    def _unanswered(self, question, tool_name, result, *, repair=None):
        provider = ScriptedProvider([
            turn(tool_calls=[tool_call(tool_name)]),
            turn("", finish_reason="length", completion_tokens=8192, reasoning_tokens=8100),
            repair or turn("", finish_reason="length", completion_tokens=8192, reasoning_tokens=8100),
        ])
        response = ask(make_assistant(provider, {tool_name: result}), question)
        return provider, response

    def test_non_fleet_questions_never_get_the_fleet_summary(self):
        cases = (
            ("Which anomalies from the last 7 days are not yet marked resolved?", "get_cost_anomalies",
             ANOMALIES, ["2 records", "total increase 1,036.85 USD"]),
            ("What changed in amortized cost this month compared to last?", "investigate_cost_change",
             COST_CHANGE, ["daily cost: total cost 48,210.55 USD", "focus charges: billed cost 47,120.40"]),
            ("Which policy assignments have the most non-compliant resources?", "get_governance_posture",
             POLICY, ["non compliant 31", "compliance percent 92.2%"]),
        )
        for question, tool_name, result, expected in cases:
            with self.subTest(tool=tool_name):
                provider, response = self._unanswered(question, tool_name, result)
                dumped = json.dumps(response)
                self.assertNotIn("Fleet", dumped)
                self.assertNotIn("fleet", response["summary"])
                self.assertEqual(response["followUps"], [])
                self.assertEqual(response["performance"]["responseMode"], "synthesized")
                self.assertIn("synthesized_fallback", response["quality"]["flags"])
                self.assertEqual([item["tool"] for item in response["sources"]], [tool_name])
                for text in expected:
                    self.assertIn(text, response["summary"])
                self.assertIn("no answer text after 1 governed tool call", response["limitations"][0])
                self.assertIn("answer repair", response["limitations"][1])
                repair = provider.requests[2]
                self.assertEqual(repair["tools"], [])
                self.assertTrue(repair["messages"][-1]["content"].startswith("Answer repair:"))
                self.assertEqual(repair["messages"][-2]["role"], "tool")

    def test_fleet_question_with_zero_items_gets_no_fleet_summary(self):
        _, response = self._unanswered("Show VMs under 5% average CPU.", "get_fleet_telemetry", EMPTY_FLEET)
        self.assertIn("0 records", response["summary"])
        self.assertNotIn("Fleet evidence", json.dumps(response))
        self.assertNotIn("| Resource |", response["blocks"][0]["content"])
        self.assertEqual(response["followUps"], [])

    def test_fleet_question_lists_resources_without_canned_follow_ups(self):
        _, response = self._unanswered("Which VMs average under 5% CPU?", "get_fleet_telemetry", FLEET)
        self.assertIn("| vm-a | westus3 | Standard_D4s_v5 | 3.0% | 40.0% | 120.5 USD |", response["blocks"][0]["content"])
        self.assertEqual(response["followUps"], [])
        for canned in OLD_FLEET_FOLLOW_UPS:
            self.assertNotIn(canned, json.dumps(response))

    def test_a_successful_answer_repair_is_used(self):
        _, response = self._unanswered(
            "Which anomalies from the last 7 days are not yet marked resolved?",
            "get_cost_anomalies",
            ANOMALIES,
            repair=turn(reply(
                "Two anomalies are not marked resolved: Virtual Machines and Storage.",
                facts=["get_cost_anomalies returned 2 anomalies."],
                sources=("get_cost_anomalies",),
            )),
        )
        self.assertEqual(response["performance"]["responseMode"], "structured_repair")
        self.assertEqual(response["performance"]["modelCallCount"], 3)
        self.assertTrue(response["summary"].startswith("Two anomalies"))

    def test_readable_prose_is_kept_when_the_formatting_repair_fails(self):
        prose = "Two anomalies remain open: Virtual Machines and Storage."
        provider = ScriptedProvider([
            turn(tool_calls=[tool_call("get_cost_anomalies")]),
            turn(prose),
            turn("Still prose."),
        ])
        response = ask(make_assistant(provider, {"get_cost_anomalies": ANOMALIES}), "Which anomalies are open?")
        self.assertEqual(response["performance"]["responseMode"], "plain_text")
        self.assertEqual(response["summary"], prose)
        self.assertTrue(
            provider.requests[2]["messages"][-1]["content"].startswith("Formatting repair only")
        )

    def test_extract_json_never_invents_an_answer(self):
        self.assertEqual(_extract_json("")["_fluxResponseMode"], "plain_text")
        empty = _extract_json('{"summary": "", "blocks": []}')
        self.assertEqual(empty, {"summary": "", "blocks": []})


class PromptSourceContractTests(NoNetworkTestCase):
    def test_context_defaults_to_typed_and_accepts_the_camel_case_alias(self):
        self.assertEqual(IntelligenceContext().prompt_source, "typed")
        context = IntelligenceContext.model_validate({"page": "overview", "promptSource": "follow-up"})
        self.assertEqual(context.model_dump(by_alias=True)["promptSource"], "follow-up")
        request = IntelligenceChatRequest.model_validate({
            "messages": [{"role": "user", "content": "Which VMs are idle?"}],
            "context": {"promptSource": "suggested"},
        })
        self.assertEqual(request.context.prompt_source, "suggested")

    def test_unknown_prompt_source_is_rejected(self):
        with self.assertRaises(ValidationError):
            IntelligenceContext.model_validate({"promptSource": "injected"})

    def test_request_context_reaches_the_model(self):
        payload = IntelligenceChatRequest.model_validate({
            "messages": [{"role": "user", "content": "What can you do?"}],
            "context": {"page": "overview", "promptSource": "suggested"},
        })
        provider = ScriptedProvider([turn(reply("Flux analyzes governed cost data."))])
        make_assistant(provider).chat(
            messages=[item.model_dump() for item in payload.messages],
            context=payload.context.model_dump(by_alias=True),
            model_profile=payload.model_profile,
            session=SESSION,
        )
        context_message = provider.requests[0]["messages"][1]["content"]
        self.assertIn('"promptSource":"suggested"', context_message)
        self.assertIn("Prompt source: suggested.", context_message)

    def test_frontend_marks_suggestion_and_follow_up_clicks(self):
        experience = (ROOT / "frontend" / "src" / "components" / "IntelligenceExperience.tsx").read_text(encoding="utf-8")
        api = (ROOT / "frontend" / "src" / "api.ts").read_text(encoding="utf-8")
        self.assertIn('controller.ask(item, undefined, "suggested")', experience)
        self.assertIn('controller.ask(value, undefined, "follow-up")', experience)
        # The context still carries page, prompt source and the envelope's
        # grounding. Cost Analysis enriches its filters before the request.
        self.assertIn("const context = envelopeToAssistantContext(envelope);", experience)
        self.assertIn("{ page, promptSource: source, ...context }", experience)
        self.assertIn("if (value) context.filters[key] = value;", experience)
        self.assertEqual(api.count("promptSource?: IntelligencePromptSource;"), 2)


class SystemPromptAndToolTests(unittest.TestCase):
    def test_rules_keep_their_numbers(self):
        self.assertEqual(
            re.findall(r"(?m)^(\d+)\. ", SYSTEM_PROMPT),
            [str(number) for number in range(1, 24)],
        )

    def test_rule_6_has_defaults_and_rule_12_forbids_asking_back(self):
        prompt = " ".join(SYSTEM_PROMPT.split())
        self.assertIn("Interpretation defaults:", prompt)
        self.assertIn("a grouped Markdown table (for example by region) plus a chart block", prompt)
        self.assertIn('"regions I do not normally use": regions holding under 5% of resources and spend', prompt)
        self.assertIn("resizes need a restart", prompt)
        self.assertIn("the primary right-sizing board", prompt)
        self.assertIn(
            "never asks the user to confirm, define, choose, specify, or provide something",
            prompt,
        )
        self.assertIn("never repeats the question just asked", prompt)

    def test_board_creation_confirmation_is_intact(self):
        prompt = " ".join(SYSTEM_PROMPT.split())
        self.assertIn(
            "restate the exact proposed name back to them as plain text and wait "
            "for a clear yes in a later message",
            prompt,
        )
        self.assertIn("never call the tool in the same turn the idea is first raised", prompt)

    def test_tool_descriptions_steer_attribution_and_the_primary_board(self):
        descriptions = {
            item["function"]["name"]: item["function"]["description"] for item in TOOL_DEFINITIONS
        }
        self.assertIn("owner, team, application, cost-center", descriptions["get_virtual_tag_showback"])
        self.assertIn("primary board", descriptions["get_rightsizing_plan"])
        self.assertIn("native tags", descriptions["search_inventory"])


class PromptCatalogTests(unittest.TestCase):
    CATALOG = ROOT / "frontend" / "src" / "intelligencePrompts.ts"
    # Terms the governed tools do not define, or history they do not keep.
    UNDEFINED_TERMS = (
        r"regions I do not normally use", r"without taking downtime", r"non-production",
        r"production subscriptions", r"\bteams?\b", r"budget target", r"low-risk",
        r"steady-state", r"created (?:recently|in the last)", r"posture trends",
        r"unexplained variance", r"\bstale\b", r"run-rate", r"top 80%", r"\bverified\b",
        r"memory-constrained", r"special workload review", r"line up with a resource change",
    )

    def catalog(self):
        text = self.CATALOG.read_text(encoding="utf-8")
        body = text.split("export const PROMPT_CATALOG", 1)[1].split("\n];", 1)[0]
        return {
            match.group(1): re.findall(r'"([^"\n]+)"', match.group(2))
            for match in re.finditer(r'id:\s*"([^"]+)",\s*prompts:\s*\[(.*?)\]', body, re.S)
        }

    def test_catalog_keeps_its_categories_and_sizes(self):
        catalog = self.catalog()
        self.assertEqual(
            {category: len(prompts) for category, prompts in catalog.items()},
            {"cost": 9, "changes": 8, "anomalies": 8, "opportunities": 8,
             "rightsizing": 11, "inventory": 8, "governance": 8, "reporting": 10},
        )
        prompts = [prompt for items in catalog.values() for prompt in items]
        self.assertEqual(len(prompts), 70)
        self.assertEqual(len(set(prompts)), 70)

    def test_catalog_uses_no_undefined_terms(self):
        for prompt in (prompt for items in self.catalog().values() for prompt in items):
            for pattern in self.UNDEFINED_TERMS:
                with self.subTest(prompt=prompt, term=pattern):
                    self.assertIsNone(re.search(pattern, prompt, re.IGNORECASE))

    def test_catalog_prompts_read_as_requests_to_flux(self):
        for prompt in (prompt for items in self.catalog().values() for prompt in items):
            with self.subTest(prompt=prompt):
                self.assertFalse(asks_user_to_clarify(prompt))
                self.assertFalse(follow_up_asks_user(prompt))


if __name__ == "__main__":
    unittest.main()

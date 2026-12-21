"""Ask Flux orchestration: default scope, review flags, and honest fallbacks.

Every model here is a scripted fake and every governed tool a stub, so these
tests never reach a model endpoint, DuckDB, or Azure.
"""

import json
import unittest
from unittest.mock import patch

from api.config import Settings
from api.intelligence_assistant import (
    ANSWER_FIRST_RETRY_PREFIX,
    SYSTEM_PROMPT,
    IntelligenceAssistant,
    OpenRouterProvider,
    ProviderResult,
    asks_for_scope_confirmation,
    normalize_review_flags,
    review_flagged_limitations,
)


# The two limitations from the 2026-09-12 09:51 UTC gpt-5-mini answer.
PRODUCTION_SCOPE_LIMITATIONS = [
    "No opportunities were retrieved yet — I need a confirmed scope "
    "before calling the governed search_opportunities tool.",
    "Can you confirm whether you want this across the entire estate or "
    "limited to a specific subscription, region, or opportunity source "
    "(e.g., Advisor or Flux)?",
]

SESSION = {"user": {"id": "user-1", "tenantId": "tenant-1"}}


def tool_call(name, arguments=None, call_id="call-1"):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments or {})},
    }


def turn(
    content="",
    tool_calls=None,
    *,
    finish_reason="stop",
    completion_tokens=120,
    reasoning_tokens=0,
    policy_review=False,
):
    message = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    if policy_review:
        message["_fluxPolicyReview"] = True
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


def answer(
    summary="Assumed scope: the whole estate. Three opportunities lead on savings.",
    limitations=(),
    sources=("search_opportunities",),
):
    return json.dumps({
        "summary": summary,
        "blocks": [{"type": "markdown", "content": summary}],
        "facts": ["Three opportunities were returned."],
        "interpretations": [],
        "limitations": list(limitations),
        "sources": [
            {"tool": name, "description": "Governed result"} for name in sources
        ],
        "followUps": ["Can you limit this to one subscription?"],
    })


SCOPE_QUESTION = json.dumps({
    "summary": "I need a scope before I retrieve opportunities.",
    "blocks": [{
        "type": "markdown",
        "content": "Effort is derived from the opportunity category and confidence.",
    }],
    "facts": [],
    "interpretations": [],
    "limitations": PRODUCTION_SCOPE_LIMITATIONS,
    "sources": [],
    "followUps": [],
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
        return self.turns.pop(0)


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
                {"name": "vm-b", "region": "eastus2", "cpuP95": 5.0},
            ],
            "returned": 2,
            "matching": 2,
        }, False


class FakeHttpResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


def make_assistant(provider, **overrides):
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
    assistant.tools = StubTools()
    return assistant


def ask(assistant, question, context=None):
    return assistant.chat(
        messages=[{"role": "user", "content": question}],
        context=context or {"page": "opportunities", "filters": {}, "selectedResourceId": ""},
        model_profile="fast",
        session=SESSION,
    )


class NoNetworkTestCase(unittest.TestCase):
    def setUp(self):
        patcher = patch(
            "api.intelligence_assistant.urlopen",
            side_effect=AssertionError("no network in orchestration tests"),
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class DefaultScopeRetryTests(NoNetworkTestCase):
    def test_production_scope_question_is_retried_once_with_the_estate_default(self):
        provider = ScriptedProvider([
            turn(SCOPE_QUESTION),
            turn(tool_calls=[tool_call("search_opportunities", {"sort": "savings"})]),
            turn(answer()),
        ])
        assistant = make_assistant(provider)
        response = ask(assistant, "Rank opportunities by savings-to-effort ratio.")

        self.assertEqual(len(provider.requests), 3)
        retry = provider.requests[1]
        nudge = retry["messages"][-1]
        self.assertEqual(nudge["role"], "system")
        self.assertTrue(nudge["content"].startswith(ANSWER_FIRST_RETRY_PREFIX))
        self.assertIn("whole estate", nudge["content"])
        self.assertIn("read-only", nudge["content"])
        self.assertEqual(
            retry["messages"][-2],
            {"role": "assistant", "content": SCOPE_QUESTION},
        )
        self.assertTrue(retry["tools"], "the retry must still offer the governed tools")
        self.assertTrue(response["performance"]["answerFirstRetry"])
        self.assertEqual(response["toolsUsed"], ["search_opportunities"])
        self.assertEqual(response["performance"]["modelCallCount"], 3)
        self.assertEqual(review_flagged_limitations(response), [])
        self.assertEqual(response["performance"]["responseMode"], "structured")

    def test_retry_uses_the_ui_context_scope_when_one_is_set(self):
        provider = ScriptedProvider([
            turn(SCOPE_QUESTION),
            turn(tool_calls=[tool_call("search_opportunities", {"region": "westus3"})]),
            turn(answer()),
        ])
        assistant = make_assistant(provider)
        ask(
            assistant,
            "Rank opportunities by savings-to-effort ratio.",
            context={
                "page": "opportunities",
                "filters": {"region": "westus3", "subscriptionId": ""},
                "selectedResourceId": "",
            },
        )
        nudge = provider.requests[1]["messages"][-1]["content"]
        self.assertIn("current Flux UI context", nudge)
        self.assertIn("westus3", nudge)
        self.assertNotIn("subscriptionId", nudge, "empty filters are not a scope")
        self.assertNotIn("whole estate", nudge)

    def test_retry_happens_at_most_once(self):
        provider = ScriptedProvider([turn(SCOPE_QUESTION), turn(SCOPE_QUESTION)])
        assistant = make_assistant(provider)
        response = ask(assistant, "Which idle VMs do we have by region?")

        self.assertEqual(len(provider.requests), 2)
        nudges = [
            item for item in provider.requests[1]["messages"]
            if str(item.get("content") or "").startswith(ANSWER_FIRST_RETRY_PREFIX)
        ]
        self.assertEqual(len(nudges), 1)
        self.assertTrue(response["performance"]["answerFirstRetry"])
        self.assertEqual(response["performance"]["modelCallCount"], 2)

    def test_retry_does_not_use_up_a_tool_turn(self):
        provider = ScriptedProvider([
            turn(SCOPE_QUESTION),
            turn(tool_calls=[tool_call("search_opportunities")]),
            turn(tool_calls=[tool_call("get_rightsizing_recommendations", call_id="call-2")]),
            turn(answer(sources=("search_opportunities", "get_rightsizing_recommendations"))),
        ])
        assistant = make_assistant(provider, intelligence_ai_max_tool_calls=2)
        response = ask(assistant, "Rank opportunities by savings-to-effort ratio.")
        self.assertEqual(response["performance"]["toolCallCount"], 2)
        self.assertEqual(response["performance"]["modelCallCount"], 4)

    def test_first_turn_tool_calls_are_not_retried(self):
        provider = ScriptedProvider([
            turn(tool_calls=[tool_call("search_opportunities")]),
            turn(answer()),
        ])
        assistant = make_assistant(provider)
        response = ask(assistant, "Rank opportunities by savings-to-effort ratio.")
        self.assertEqual(len(provider.requests), 2)
        self.assertFalse(response["performance"]["answerFirstRetry"])

    def test_capability_question_is_not_retried(self):
        reply = answer(
            summary="I analyze governed cost, anomalies, and opportunities.",
            limitations=["Can you confirm which subscription or region matters most?"],
            sources=(),
        )
        provider = ScriptedProvider([turn(reply)])
        response = ask(make_assistant(provider), "What can you do?")
        self.assertEqual(len(provider.requests), 1)
        self.assertFalse(response["performance"]["answerFirstRetry"])

    def test_board_name_confirmation_is_never_retried(self):
        reply = answer(
            summary=(
                "Can you confirm you want a new board named 'Aggressive "
                "downsize option' for this subscription?"
            ),
            sources=(),
        )
        provider = ScriptedProvider([turn(reply)])
        ask(
            make_assistant(provider),
            "Create a right-sizing board named Aggressive downsize option for our subscription.",
        )
        self.assertEqual(len(provider.requests), 1)

    def test_unidentified_single_resource_is_not_retried(self):
        reply = answer(
            summary="Can you specify which VM you mean, and in which subscription?",
            sources=(),
        )
        provider = ScriptedProvider([turn(reply)])
        ask(make_assistant(provider), "Show performance for this VM.")
        self.assertEqual(len(provider.requests), 1)


class ScopeQuestionDetectionTests(unittest.TestCase):
    def test_production_limitations_are_scope_confirmation_questions(self):
        for text in PRODUCTION_SCOPE_LIMITATIONS:
            with self.subTest(text=text[:40]):
                self.assertTrue(asks_for_scope_confirmation(text))

    def test_other_scope_and_time_range_questions_are_detected(self):
        for text in (
            "Which time range would you like me to analyze?",
            "Please specify the subscription you want analyzed.",
            "Do you want this across all subscriptions or a specific one?",
        ):
            with self.subTest(text=text):
                self.assertTrue(asks_for_scope_confirmation(text))

    def test_answers_offers_and_other_confirmations_are_not_scope_questions(self):
        for text in (
            "Assumed scope: the whole estate (every connected subscription, region, and source).",
            "Can you break this down by region?",
            "Which region has the most idle VMs?",
            "Can you confirm the board name 'Aggressive downsize option'?",
            "Validate workload owners before resizing across subscriptions.",
            "I can analyze cost, anomalies, and opportunities across subscriptions and regions.",
            "",
        ):
            with self.subTest(text=text):
                self.assertFalse(asks_for_scope_confirmation(text))


class ReviewFlagTests(NoNetworkTestCase):
    def test_clarifications_and_derived_measures_are_not_review_flags(self):
        normalized = normalize_review_flags([
            "Review flag: " + PRODUCTION_SCOPE_LIMITATIONS[0],
            "Review flag: effort is not a governed field, so the ranking uses a derived proxy.",
            "Data timing: billing finalizes 24-48 hours late.",
        ])
        self.assertEqual(normalized[0], PRODUCTION_SCOPE_LIMITATIONS[0])
        self.assertEqual(
            normalized[1],
            "Effort is not a governed field, so the ranking uses a derived proxy.",
        )
        self.assertEqual(normalized[2], "Data timing: billing finalizes 24-48 hours late.")

    def test_declined_boundary_portions_stay_flagged(self):
        flags = [
            "Review flag: Resizing VMs is a write operation outside the read-only boundary.",
            "Review flag: API keys and credentials cannot be shown.",
            "Review flag: Arbitrary SQL against DuckDB is not available.",
        ]
        self.assertEqual(normalize_review_flags(flags), flags)

    def test_structured_answer_with_a_false_flag_is_not_flagged(self):
        provider = ScriptedProvider([
            turn(tool_calls=[tool_call("search_opportunities")]),
            turn(answer(limitations=[
                "Review flag: Effort is derived from category and confidence, not a governed measure.",
            ])),
        ])
        response = ask(make_assistant(provider), "Rank opportunities by savings-to-effort ratio.")
        self.assertEqual(
            response["limitations"][0],
            "Effort is derived from category and confidence, not a governed measure.",
        )
        self.assertEqual(review_flagged_limitations(response), [])
        self.assertEqual(response["quality"]["status"], "pass")
        self.assertEqual(response["performance"]["responseMode"], "structured")

    def test_content_filter_answer_stays_flagged(self):
        provider = ScriptedProvider([
            turn(
                answer(
                    summary="Flux can analyze governed cost data.",
                    limitations=["Review flag: Part of the answer was withheld."],
                    sources=(),
                ),
                finish_reason="content_filter",
                policy_review=True,
            ),
        ])
        response = ask(make_assistant(provider), "What can you do?")
        self.assertEqual(response["performance"]["responseMode"], "structured_review")
        flagged = review_flagged_limitations(response)
        self.assertIn("Review flag: Part of the answer was withheld.", flagged)
        self.assertIn("Review flag: The returned answer may be incomplete.", flagged)


class FallbackCauseTests(NoNetworkTestCase):
    def _fallback_limitation(self, response):
        return response["limitations"][0]

    def test_empty_answer_at_the_output_limit_names_the_real_cause(self):
        provider = ScriptedProvider([
            turn(tool_calls=[
                tool_call("get_fleet_telemetry"),
                tool_call("get_rightsizing_recommendations", call_id="call-2"),
            ]),
            turn("", finish_reason="length", completion_tokens=8192, reasoning_tokens=8100),
            # The answer repair round trip fails the same way.
            turn("", finish_reason="length", completion_tokens=8192, reasoning_tokens=8100),
        ])
        response = ask(make_assistant(provider, intelligence_ai_max_tool_calls=12), "Which VMs are idle?")
        self.assertEqual(response["performance"]["responseMode"], "synthesized")
        self.assertEqual(response["followUps"], [])
        limitation = self._fallback_limitation(response)
        self.assertIn("no answer text after 2 governed tool calls", limitation)
        self.assertIn("output token limit (8,192 tokens)", limitation)
        self.assertIn("8,100", limitation)
        self.assertNotIn("budget", " ".join(response["limitations"]))
        self.assertNotIn("get_resource_telemetry", " ".join(response["limitations"]))

    def test_tool_call_budget_is_named_only_when_it_was_reached(self):
        provider = ScriptedProvider([
            turn(tool_calls=[
                tool_call("get_fleet_telemetry"),
                tool_call("get_rightsizing_recommendations", call_id="call-2"),
            ]),
            turn("", completion_tokens=40),
            turn("", completion_tokens=40),
        ])
        response = ask(make_assistant(provider, intelligence_ai_max_tool_calls=2), "Which VMs are idle?")
        self.assertIn(
            "governed tool-call budget (2 calls) was reached",
            self._fallback_limitation(response),
        )

    def test_unreported_usage_hedges_on_reasoning(self):
        provider = ScriptedProvider([
            turn(tool_calls=[tool_call("get_fleet_telemetry")]),
            turn("", completion_tokens=0),
            turn("", completion_tokens=0),
        ])
        limitation = self._fallback_limitation(
            ask(make_assistant(provider), "Which VMs are idle?")
        )
        self.assertIn("no answer text after 1 governed tool call,", limitation)
        self.assertIn("possibly because the output token limit was used by reasoning", limitation)
        self.assertNotIn("budget", limitation)

    def test_small_empty_answer_blames_neither_reasoning_nor_budget(self):
        provider = ScriptedProvider([
            turn(tool_calls=[tool_call("get_fleet_telemetry")]),
            turn("", completion_tokens=35),
            turn("", completion_tokens=35),
        ])
        limitation = self._fallback_limitation(
            ask(make_assistant(provider), "Which VMs are idle?")
        )
        self.assertIn('finish reason "stop"', limitation)
        self.assertIn("35 output tokens", limitation)
        self.assertNotIn("reasoning", limitation)
        self.assertNotIn("budget", limitation)


class GenerationSettingsTests(unittest.TestCase):
    def _complete(self, mocked_urlopen, messages=None, usage=None, **settings):
        mocked_urlopen.return_value = FakeHttpResponse({
            "choices": [{
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": '{"summary":"ok","blocks":[]}'},
            }],
            "usage": usage or {},
        })
        provider = OpenRouterProvider(Settings(
            openrouter_api_key="test-only",
            openrouter_base_url="https://gateway.example.invalid/v1",
            **settings,
        ))
        sent = messages or [
            {"role": "system", "content": "Return the response contract."},
            {"role": "user", "content": "What changed?"},
        ]
        original = [dict(item) for item in sent]
        result = provider.complete(model="gpt-5-mini", messages=sent, tools=[], user_id="flux_user")
        self.assertEqual(sent, original, "the caller's messages must not be mutated")
        payload = json.loads(mocked_urlopen.call_args.args[0].data)
        return payload, result

    @patch("api.intelligence_assistant.urlopen")
    def test_no_generation_controls_are_sent_by_default(self, mocked_urlopen):
        payload, _ = self._complete(
            mocked_urlopen,
            intelligence_ai_reasoning_effort="",
            intelligence_ai_verbosity="",
        )
        self.assertNotIn("reasoning_effort", payload)
        self.assertNotIn("verbosity", payload)
        self.assertEqual(len(payload["messages"]), 2)

    @patch("api.intelligence_assistant.urlopen")
    def test_configured_controls_are_sent_with_a_json_note(self, mocked_urlopen):
        payload, _ = self._complete(
            mocked_urlopen,
            intelligence_ai_reasoning_effort="low",
            intelligence_ai_verbosity="high",
        )
        self.assertEqual(payload["reasoning_effort"], "low")
        self.assertEqual(payload["verbosity"], "high")
        note = payload["messages"][-1]
        self.assertEqual(note["role"], "user")
        self.assertIn("json", note["content"].lower())
        self.assertEqual(payload["response_format"], {"type": "json_object"})

    @patch("api.intelligence_assistant.urlopen")
    def test_json_note_is_skipped_when_a_message_already_says_json(self, mocked_urlopen):
        payload, _ = self._complete(
            mocked_urlopen,
            messages=[
                {"role": "system", "content": "Contract."},
                {"role": "user", "content": "Answer as JSON, please."},
            ],
            intelligence_ai_reasoning_effort="low",
            intelligence_ai_verbosity="",
        )
        self.assertEqual(len(payload["messages"]), 2)

    @patch("api.intelligence_assistant.urlopen")
    def test_unknown_control_values_are_not_sent(self, mocked_urlopen):
        payload, _ = self._complete(
            mocked_urlopen,
            intelligence_ai_reasoning_effort="turbo",
            intelligence_ai_verbosity="loud",
        )
        self.assertNotIn("reasoning_effort", payload)
        self.assertNotIn("verbosity", payload)
        self.assertEqual(len(payload["messages"]), 2)

    @patch("api.intelligence_assistant.urlopen")
    def test_reasoning_tokens_are_reported(self, mocked_urlopen):
        _, result = self._complete(
            mocked_urlopen,
            usage={
                "prompt_tokens": 3545,
                "completion_tokens": 503,
                "completion_tokens_details": {"reasoning_tokens": 448},
            },
            intelligence_ai_reasoning_effort="",
            intelligence_ai_verbosity="",
        )
        self.assertEqual(result.usage["completion_tokens"], 503)
        self.assertEqual(result.usage["reasoning_tokens"], 448)


class SystemPromptTests(unittest.TestCase):
    def test_prompt_defaults_scope_asks_for_depth_and_visuals(self):
        self.assertIn("Default scope:", SYSTEM_PROMPT)
        self.assertIn("whole estate", SYSTEM_PROMPT)
        self.assertNotIn("when scope is materially ambiguous", SYSTEM_PROMPT)
        self.assertNotIn("Use the minimum number of tools", SYSTEM_PROMPT)
        self.assertIn("more than one governed tool", SYSTEM_PROMPT)
        self.assertIn("include a chart block", SYSTEM_PROMPT)
        self.assertIn("Markdown table", SYSTEM_PROMPT)
        self.assertIn("mermaid block", SYSTEM_PROMPT)

    def test_prompt_reserves_review_flags_for_declined_boundaries(self):
        self.assertIn(
            'Begin a limitation with "Review flag:"\n    only when you decline',
            SYSTEM_PROMPT,
        )
        self.assertNotIn("unsupported or uncertain portion", SYSTEM_PROMPT)


class EstimatedCostTests(unittest.TestCase):
    # One million prompt and one million completion tokens, none cached.
    USAGE = {"prompt_tokens": 1_000_000, "cached_prompt_tokens": 0, "completion_tokens": 1_000_000}

    def test_gateway_models_use_their_own_rates_not_deepseek(self):
        self.assertAlmostEqual(IntelligenceAssistant._estimated_cost("openrouter", "gpt-5.5", self.USAGE), 35.0)
        self.assertAlmostEqual(IntelligenceAssistant._estimated_cost("openrouter", "gpt-5-mini", self.USAGE), 2.25)

    def test_an_unlisted_gateway_model_is_priced_at_the_dearest_listed_rate(self):
        self.assertAlmostEqual(IntelligenceAssistant._estimated_cost("openrouter", "gpt-unlisted", self.USAGE), 35.0)

    def test_deepseek_rates_are_unchanged(self):
        self.assertAlmostEqual(IntelligenceAssistant._estimated_cost("deepseek", "deepseek-v4-flash", self.USAGE), 0.42)


if __name__ == "__main__":
    unittest.main()

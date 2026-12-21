"""Offline evaluation harness for Ask Flux tool use and answer richness.

Runs a small set of representative questions through the real Flux
Intelligence orchestration -- ``SYSTEM_PROMPT``, ``TOOL_DEFINITIONS`` and
``IntelligenceAssistant.chat`` -- against an OpenAI-compatible chat
completions endpoint. Every governed tool is replaced by a stub that serves
synthetic data, so nothing reads DuckDB, Azure, or real cost data, and nothing
is persisted.

For each question the harness checks that:

* the first model turn calls a relevant governed tool (data questions only);
* the answer does not ask the user to confirm, choose, define, or specify
  something (scope, view, term, threshold) when a default exists;
* the final answer passes ``validate_response`` as a structured answer, not a
  plain-text fallback or a synthesized list of governed tool results;
* the answer is not flagged for review;
* the answer carries a visual block (chart, Markdown table, or Mermaid) when
  the tool results hold comparable numbers;
* for a case with a tool budget (the six named servers), the analysis used at
  most that many governed tool calls and never hit the ``tool_limit`` error.

It prints a pass/fail table with block counts, tool calls, and token usage,
and exits 1 when any case fails.

The endpoint, key, and model come from the environment only::

    $env:FLUX_OPENROUTER_BASE_URL = "https://<gateway>/v1"
    $env:FLUX_OPENROUTER_API_KEY = "<gateway key>"
    $env:FLUX_EVAL_MODEL = "gpt-5-mini"
    python -m scripts.ask_flux_eval

Optional: FLUX_AI_MAX_OUTPUT_TOKENS (default 8192), FLUX_AI_REASONING_EFFORT,
and FLUX_AI_VERBOSITY, or the matching command-line flags. Every case makes
real, billed model requests. The unit tests drive this module with fake
providers only (tests/test_ask_flux_eval.py).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Callable, Iterable, Mapping, Sequence, TextIO

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from api.config import Settings  # noqa: E402
from api.intelligence_assistant import (  # noqa: E402
    _REASONING_EFFORT_VALUES,
    _VERBOSITY_VALUES,
    SYSTEM_PROMPT,
    TOOL_DEFINITIONS,
    WRITE_TOOL_NAMES,
    IntelligenceAssistant,
    OpenRouterProvider,
    asks_user_to_clarify,
    review_flagged_limitations,
    validate_response,
)


ENV_BASE_URL = "FLUX_OPENROUTER_BASE_URL"
ENV_API_KEY = "FLUX_OPENROUTER_API_KEY"
ENV_MODEL = "FLUX_EVAL_MODEL"
# Production FLUX_AI_MAX_OUTPUT_TOKENS since 2026-09-12.
DEFAULT_MAX_OUTPUT_TOKENS = 8192

DECLARED_TOOL_NAMES = frozenset(
    definition["function"]["name"] for definition in TOOL_DEFINITIONS
)
CHECK_NAMES = (
    "firstTurnTool",
    "noClarificationQuestion",
    "contract",
    "notFlagged",
    "visualEvidence",
    "toolBudget",
)

# A reader session: the write tool is refused exactly as in production.
EVAL_SESSION: dict[str, Any] = {
    "user": {"id": "ask-flux-eval", "tenantId": "offline-evaluation"},
    "permissions": {"canManageIntegrations": False},
}

SYNTHETIC_SUBSCRIPTION_ID = "00000000-0000-0000-0000-0000000e7a01"
SYNTHETIC_SUBSCRIPTION_NAME = "eval-subscription"
SYNTHETIC_VM_NAME = "vm-eval-web-01"
SYNTHETIC_LINEAGE = {
    "source": "ask-flux-eval synthetic fixture",
    "note": "Synthetic evaluation data; not an Azure estate.",
}


@dataclass(frozen=True)
class EvalCase:
    id: str
    question: str
    relevant_tools: frozenset[str] = frozenset()
    data_question: bool = True
    context: Mapping[str, Any] = field(
        default_factory=lambda: {"page": "intelligence"}
    )
    # Governed tool calls the answer may use at most; None leaves it unchecked.
    max_tool_calls: int | None = None


# Six named servers, the shape of the production questions that exhausted the
# tool budget when each name was resolved and read one call at a time.
NAMED_SERVERS: tuple[str, ...] = (
    "AZWEVALLIMS106",
    "AZWEVALRPA107",
    "AZWEVALSQL108",
    "AZWEVALWEB109",
    "AZWEVALFILE110",
    "AZWEVALAPP111",
)
NAMED_SERVERS_QUESTION = (
    "For these servers, tell me RAM, disk and CPU stats, current billed cost, "
    "and what a 3-year reserved cost will be assuming the planned SKU: "
    + ", ".join(NAMED_SERVERS)
)


# The purchase-plan review the Right-sizing plan page sends with "Review with
# Flux" (frontend/src/pages/RightsizingPlanPage.tsx), against a synthetic
# 60-VM board. In production (2026-09-17, ~400 VMs) the model pulled one
# dossier per member until the 12-call budget was gone and the whole answer
# was discarded with tool_limit.
PLAN_REVIEW_BOARD_NAME = "Evaluation purchase plan"
PLAN_REVIEW_QUESTION = (
    "Perform a deep review of the current right-sizing purchase plan "
    f'("{PLAN_REVIEW_BOARD_NAME}"). Approach: call get_rightsizing_plan once '
    "(it returns every bucket with its members' telemetry, recommendation, "
    "commitment coverage, and decision, plus the unassigned lane); use "
    "get_fleet_telemetry with names for any members that need more metrics; "
    "and pull the per-VM dossier only for the top three contested "
    "placements, never per VM. Compare each bucket's member count against "
    "its planned quantity; flag members whose governed telemetry, "
    "recommendation, or commitment coverage disagrees with their bucket's "
    "SKU or strategy; identify unassigned VMs that appear to fit an existing "
    "bucket. Weigh savings against performance risk and evidence coverage, "
    "and present everything as prioritized suggestions for the planners "
    "with the supporting evidence and confidence."
)


CASES: tuple[EvalCase, ...] = (
    EvalCase(
        id="plan-review",
        question=PLAN_REVIEW_QUESTION,
        relevant_tools=frozenset({
            "get_rightsizing_plan",
            "get_fleet_telemetry",
            "get_rightsizing_dossier",
        }),
        # The UI sends the review as a suggested prompt in Deep analysis
        # mode; the harness keeps the fast profile's 12-call budget so the
        # check is the stricter one.
        context={"page": "rightsizing", "promptSource": "suggested"},
        max_tool_calls=12,
    ),
    EvalCase(
        id="savings-to-effort",
        question="Rank our optimization opportunities by savings-to-effort ratio.",
        relevant_tools=frozenset({
            "search_opportunities",
            "get_workload_optimization",
            "get_rightsizing_recommendations",
        }),
    ),
    EvalCase(
        id="idle-vms-by-region",
        question="Which virtual machines are idle? Group them by region.",
        relevant_tools=frozenset({
            "get_rightsizing_recommendations",
            "get_fleet_telemetry",
            "search_opportunities",
            "search_inventory",
        }),
    ),
    EvalCase(
        id="top-anomalies-this-month",
        question="What are the top cost anomalies this month?",
        relevant_tools=frozenset({
            "get_cost_anomalies",
            "investigate_cost_change",
            "get_cost_summary",
        }),
    ),
    EvalCase(
        id="named-vm-rightsizing",
        question=f"Should {SYNTHETIC_VM_NAME} be right-sized, and to what size?",
        relevant_tools=frozenset({
            "get_rightsizing_dossier",
            "get_rightsizing_recommendations",
            "search_inventory",
            "get_fleet_telemetry",
            "get_resource_telemetry",
        }),
    ),
    EvalCase(
        id="six-named-servers",
        question=NAMED_SERVERS_QUESTION,
        relevant_tools=frozenset({
            "get_fleet_telemetry",
            "get_rightsizing_recommendations",
            "get_vm_commitment_estimate",
        }),
        max_tool_calls=3,
    ),
    EvalCase(
        id="capabilities",
        question="What can you do?",
        data_question=False,
    ),
)


# name, region, sku, cpu p95, memory p95, monthly cost, status, target sku,
# governed monthly saving
_VMS: tuple[tuple[str, str, str, float, float, float, str, str, float], ...] = (
    (SYNTHETIC_VM_NAME, "westus3", "Standard_D8s_v5", 11.2, 38.5, 560.64, "candidate", "Standard_D4s_v5", 280.32),
    ("vm-eval-batch-02", "eastus2", "Standard_E8s_v5", 1.4, 9.8, 655.10, "candidate", "", 655.10),
    ("vm-eval-api-03", "eastus2", "Standard_D4s_v5", 64.0, 71.2, 280.32, "needs_review", "", 0.0),
    ("vm-eval-jump-04", "westus3", "Standard_B2ms", 0.9, 12.0, 60.74, "candidate", "", 60.74),
    ("vm-eval-sql-05", "centralus", "Standard_E4s_v5", 42.5, 83.0, 327.04, "warming_up", "", 0.0),
    (NAMED_SERVERS[0], "westus3", "Standard_D4s_v5", 9.5, 41.0, 280.32, "candidate", "Standard_D2s_v5", 140.16),
    (NAMED_SERVERS[1], "westus3", "Standard_D8s_v5", 18.0, 55.5, 560.64, "candidate", "Standard_D4s_v5", 280.32),
    (NAMED_SERVERS[2], "westus3", "Standard_E8s_v5", 47.0, 88.0, 655.10, "needs_review", "", 0.0),
    (NAMED_SERVERS[3], "eastus2", "Standard_D4s_v5", 6.0, 30.0, 280.32, "candidate", "Standard_D2s_v5", 140.16),
    (NAMED_SERVERS[4], "eastus2", "Standard_D2s_v5", 2.5, 22.0, 140.16, "warming_up", "", 0.0),
    (NAMED_SERVERS[5], "westus3", "Standard_D4s_v5", 71.0, 76.0, 280.32, "needs_review", "", 0.0),
)

# Guest host names carry a DNS suffix, as Resource Graph reports them; the
# fleet tool matches on the short name either way.
_COMPUTER_NAMES = {name: f"{name.lower()}.eval.local" for name in NAMED_SERVERS}

# disk read IOPS p95, disk write IOPS p95 per named server
_DISK_IOPS = {
    NAMED_SERVERS[0]: (38.0, 21.0),
    NAMED_SERVERS[1]: (120.0, 64.0),
    NAMED_SERVERS[2]: (410.0, 236.0),
    NAMED_SERVERS[3]: (12.0, 6.0),
    NAMED_SERVERS[4]: (8.0, 44.0),
    NAMED_SERVERS[5]: (95.0, 40.0),
}

# Monthly pay-as-you-go list price and 3-year reservation upfront per SKU,
# in the shape of the governed retail price snapshot.
_RETAIL_PRICES = {
    "Standard_D2s_v5": (70.08, 841.0),
    "Standard_D4s_v5": (140.16, 1682.0),
    "Standard_D8s_v5": (280.32, 3364.0),
    "Standard_E4s_v5": (183.96, 2207.0),
    "Standard_E8s_v5": (367.92, 4415.0),
    "Standard_B2ms": (60.74, 729.0),
}


# The synthetic purchase-plan board: three buckets, an unassigned lane and a
# no-data pool over sixty VMs, in the same tuple shape as _VMS so the fleet
# and dossier stubs resolve plan members by name or resource id. Bucket
# members carry the fields the real get_rightsizing_plan returns per member.
PLAN_BUCKETS: tuple[tuple[str, str, int, float], ...] = (
    # bucketKey, strategy, planned quantity, planner reference monthly savings
    ("westus3|Standard_D4s_v5", "1-year reservation", 20, 1800.0),
    ("eastus2|Standard_E4s_v5", "3-year reservation", 12, 960.0),
    ("westus3|Standard_D2s_v5", "1-year savings plan", 8, 320.0),
)
PLAN_VM_COUNT = 60


def _plan_column(index: int) -> str:
    if index > 52:
        return "__nodata__"
    if index > 40:
        return "__unassigned__"
    return PLAN_BUCKETS[index % 3][0]


def _plan_vm(index: int) -> tuple[str, str, str, float, float, float, str, str, float]:
    column = _plan_column(index)
    region = (
        column.split("|")[0] if "|" in column
        else ("westus3" if index % 2 else "eastus2")
    )
    sku = ("Standard_D4s_v5", "Standard_D8s_v5", "Standard_E4s_v5", "Standard_E8s_v5")[index % 4]
    cpu = round(4.0 + (index * 7) % 60, 1)
    memory = round(20.0 + (index * 11) % 65, 1)
    cost = _RETAIL_PRICES[sku][0]
    if column == "__nodata__":
        status, target, saving = "warming_up", "", 0.0
    elif cpu < 20:
        status = "candidate"
        target = "Standard_D2s_v5" if cpu < 10 else "Standard_D4s_v5"
        saving = round(cost - _RETAIL_PRICES[target][0], 2)
        if saving <= 0:
            target, saving = "", 0.0
    elif cpu > 55:
        status, target, saving = "needs_review", "", 0.0
    else:
        status, target, saving = "candidate", "", 0.0
    return (f"vm-eval-plan-{index:02d}", region, sku, cpu, memory, cost, status, target, saving)


_PLAN_VMS: tuple[tuple[str, str, str, float, float, float, str, str, float], ...] = tuple(
    _plan_vm(index) for index in range(1, PLAN_VM_COUNT + 1)
)
_ALL_VMS = _VMS + _PLAN_VMS


def _short_name(value: Any) -> str:
    return str(value or "").strip().lower().split(".", 1)[0]


def _name_list(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [part for part in value.replace(";", ",").split(",")]
    if not isinstance(value, list):
        return []
    names: list[str] = []
    for item in value:
        short = _short_name(item)
        if short and short not in names:
            names.append(short)
    return names[:50]

# resource, region, kind, source, confidence, impact, monthly savings,
# current sku, recommended sku, actionability
_OPPORTUNITIES: tuple[tuple[str, str, str, str, str, str, float, str, str, str], ...] = (
    ("vm-eval-batch-02", "eastus2", "idle_vm", "flux_intelligence", "High", "High", 655.10, "Standard_E8s_v5", "", "actionable_now"),
    (SYNTHETIC_VM_NAME, "westus3", "rightsizing", "flux_intelligence", "High", "Medium", 280.32, "Standard_D8s_v5", "Standard_D4s_v5", "actionable_now"),
    ("disk-eval-data-06", "westus3", "unattached_disk", "azure_advisor", "High", "Low", 122.64, "Premium_LRS P30", "", "actionable_now"),
    ("vm-eval-api-03", "eastus2", "reserved_instance", "azure_advisor", "Medium", "High", 96.36, "Standard_D4s_v5", "", "portfolio_review"),
    ("vm-eval-jump-04", "westus3", "idle_vm", "flux_intelligence", "Medium", "Low", 60.74, "Standard_B2ms", "", "actionable_now"),
    ("vm-eval-sql-05", "centralus", "windows_ahb_eligibility_review", "flux_intelligence", "Review", "Medium", 0.0, "Standard_E4s_v5", "", "evidence_needed"),
)

_RIGHTSIZING_STATUSES = (
    "candidate",
    "needs_review",
    "warming_up",
    "partial_telemetry",
    "insufficient_telemetry",
    "target_rate_unavailable",
)


def _resource_id(name: str) -> str:
    provider = (
        "Microsoft.Compute/disks" if name.startswith("disk-")
        else "Microsoft.Compute/virtualMachines"
    )
    return (
        f"/subscriptions/{SYNTHETIC_SUBSCRIPTION_ID}/resourceGroups/"
        f"rg-eval-apps/providers/{provider}/{name}"
    )


def _matches(value: str, wanted: Any) -> bool:
    wanted_text = str(wanted or "").strip().lower()
    return not wanted_text or wanted_text in value.lower()


class SyntheticToolExecutor:
    """Stand-in for GovernedToolExecutor that serves synthetic evaluation data.

    It keeps the executor's gates -- SQL-shaped argument keys, undeclared
    tools, and the write tool for a reader session are refused the same way --
    so the orchestration sees the success and error shapes it would see in
    production without reading any real estate data.
    """

    def __init__(self, today: date | None = None):
        self.today = today or datetime.now(timezone.utc).date()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.outputs: list[dict[str, Any]] = []

    def execute_with_metadata(
        self,
        name: str,
        arguments: dict[str, Any],
        session: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        if any(
            str(key).lower() in {"sql", "querytext", "statement"}
            for key in arguments
        ):
            raise ValueError("Arbitrary SQL or query text is not accepted.")
        if name not in DECLARED_TOOL_NAMES:
            raise ValueError("The requested tool is not approved.")
        if name in WRITE_TOOL_NAMES:
            raise PermissionError(
                "Flux.Admin access is required to create a board via Intelligence."
            )
        self.calls.append((name, dict(arguments)))
        builder: Callable[[dict[str, Any]], dict[str, Any]] | None = getattr(
            self, f"_tool_{name}", None
        )
        data = builder(arguments) if builder else {
            "items": [],
            "total": 0,
            "note": "No synthetic records are defined for this tool.",
        }
        result = {**data, "lineage": SYNTHETIC_LINEAGE}
        self.outputs.append(result)
        return result, False

    # -- builders -----------------------------------------------------------

    def _vm_items(self, arguments: dict[str, Any]) -> list[tuple]:
        return [
            vm for vm in _VMS
            if _matches(vm[1], arguments.get("region"))
            and _matches(vm[0], arguments.get("search"))
        ]

    def _tool_get_report_catalog(self, _: dict[str, Any]) -> dict[str, Any]:
        return {
            "version": "eval",
            "reports": [
                {"id": "cost", "name": "Cost", "measures": ["ActualCost", "AmortizedCost"]},
                {"id": "opportunities", "name": "Optimization opportunities"},
                {"id": "anomalies", "name": "Cost anomalies"},
                {"id": "governance", "name": "Policy compliance"},
            ],
        }

    def _tool_search_documentation(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {
            "query": str(arguments.get("query") or ""),
            "results": [{
                "document": "docs/FLUX-INTELLIGENCE.md",
                "excerpt": (
                    "Ask Flux investigates cloud cost, inventory, telemetry, "
                    "governance, anomaly, and optimization data already "
                    "governed by FluxFinOps."
                ),
                "source": "repository",
            }],
            "limitation": "Only approved FluxFinOps repository documentation is searched.",
        }

    def _tool_search_opportunities(self, arguments: dict[str, Any]) -> dict[str, Any]:
        items = [
            {
                "opportunityId": f"eval-opportunity-{index}",
                "source": source,
                "kind": kind,
                "category": "Cost",
                "confidence": confidence,
                "impact": impact,
                "title": f"{name}: {kind.replace('_', ' ')}",
                "resourceId": _resource_id(name),
                "resourceName": name,
                "region": region,
                "subscriptionId": SYNTHETIC_SUBSCRIPTION_ID,
                "subscriptionName": SYNTHETIC_SUBSCRIPTION_NAME,
                "estimatedMonthlySavings": savings,
                "currency": "USD",
                "currentSku": current_sku,
                "recommendedSku": recommended_sku,
                "actionability": actionability,
            }
            for index, (
                name, region, kind, source, confidence, impact, savings,
                current_sku, recommended_sku, actionability,
            ) in enumerate(_OPPORTUNITIES, start=1)
            if _matches(region, arguments.get("region"))
            and _matches(source, arguments.get("source"))
            and _matches(f"{name} {kind}", arguments.get("search"))
        ]
        return {
            "items": items,
            "total": len(items),
            "limit": 50,
            "offset": 0,
            "summary": {
                "opportunities": len(items),
                "estimatedMonthlySavings": round(
                    sum(item["estimatedMonthlySavings"] for item in items), 2
                ),
                "currency": "USD",
            },
        }

    def _tool_get_workload_optimization(self, _: dict[str, Any]) -> dict[str, Any]:
        top = self._tool_search_opportunities({})["items"]
        return {
            "summary": {
                "opportunities": len(top),
                "actionableNow": sum(1 for item in top if item["actionability"] == "actionable_now"),
                "estimatedMonthlySavings": round(sum(item["estimatedMonthlySavings"] for item in top), 2),
                "currency": "USD",
            },
            "topOpportunities": top[:5],
            "coverageGaps": [],
        }

    def _tool_search_inventory(self, arguments: dict[str, Any]) -> dict[str, Any]:
        environments = {
            SYNTHETIC_VM_NAME: "prod",
            "vm-eval-batch-02": "dev",
            "vm-eval-api-03": "prod",
            "vm-eval-jump-04": "sandbox",
            "vm-eval-sql-05": "test",
        }
        items = [
            {
                "name": name,
                "resourceId": _resource_id(name),
                "resourceType": "microsoft.compute/virtualmachines",
                "subscriptionId": SYNTHETIC_SUBSCRIPTION_ID,
                "subscriptionName": SYNTHETIC_SUBSCRIPTION_NAME,
                "resourceGroup": "rg-eval-apps",
                "region": region,
                "sku": sku,
                "powerState": "deallocated" if cpu < 1 else "running",
                "tags": {"environment": environments.get(name, "prod"), "owner": "platform-team"},
                "effectiveVirtualTags": {
                    "environment": {"value": environments.get(name, "prod"), "source": "native"},
                },
            }
            for name, region, sku, cpu, *_ in self._vm_items(arguments)
        ]
        return {"items": items, "total": len(items), "limit": 50, "offset": 0}

    def _tool_get_fleet_telemetry(self, arguments: dict[str, Any]) -> dict[str, Any]:
        names = _name_list(arguments.get("names"))
        resource_ids = {
            str(item or "").strip().lower()
            for item in (arguments.get("resourceIds") or [])
            if str(item or "").strip()
        }
        if len(names) > 50 or len(resource_ids) > 50:
            raise ValueError("names accepts at most 50 entries per call.")
        rows = self._vm_items(arguments)
        if names or resource_ids:
            # Named lookups resolve plan members too; an unnamed fleet read
            # keeps the eleven-VM estate the other cases are written against.
            rows = [
                vm for vm in _ALL_VMS
                if _matches(vm[1], arguments.get("region"))
                and _matches(vm[0], arguments.get("search"))
            ]
            rows = [
                vm for vm in rows
                if _short_name(vm[0]) in names
                or _short_name(_COMPUTER_NAMES.get(vm[0], "")) in names
                or _resource_id(vm[0]).lower() in resource_ids
            ]
        matched = {_short_name(vm[0]) for vm in rows} | {
            _short_name(_COMPUTER_NAMES.get(vm[0], "")) for vm in rows
        }
        matched_ids = {_resource_id(vm[0]).lower() for vm in rows}
        unmatched = [name for name in names if name not in matched] + sorted(
            resource_id for resource_id in resource_ids if resource_id not in matched_ids
        )
        items = []
        for name, region, sku, cpu, memory, cost, status, target, saving in rows:
            read_iops, write_iops = _DISK_IOPS.get(name, (None, None))
            items.append({
                "name": name,
                "computerName": _COMPUTER_NAMES.get(name, ""),
                "resourceId": _resource_id(name),
                "region": region,
                "sku": sku,
                "powerState": "deallocated" if cpu < 1 else "running",
                "cpuAverage": round(cpu * 0.6, 1),
                "cpuP95": cpu,
                "cpuMaximum": round(min(cpu * 1.8, 100.0), 1),
                "memoryAverage": round(memory * 0.8, 1),
                "memoryP95": memory,
                "diskReadIopsP95": read_iops,
                "diskWriteIopsP95": write_iops,
                "diskTotalIopsP95": (
                    round(read_iops + write_iops, 1) if read_iops is not None else None
                ),
                "diskThroughputBytesPerSecP95": None,
                "coveragePercent": 96.0,
                "windowStart": (self.today - timedelta(days=14)).isoformat(),
                "windowEnd": self.today.isoformat(),
                "telemetrySources": ["azure_monitor", "logicmonitor"],
                # Named by meaning (api/cost_fields.py); the old keys trail
                # as deprecated aliases exactly as the real tool emits them.
                "actualMonthlyCostRunRate": cost,
                "actualM2DCost": round(cost * min(self.today.day, 30) / 30, 2),
                "actualLastMonthCost": round(cost * 0.98, 2),
                "actualMonthlyCost": cost,
                "mtdActualCost": round(cost * min(self.today.day, 30) / 30, 2),
                "costCurrency": "USD",
                "rightsizingStatus": status,
                "rightsizingTargetSku": target,
                "rightsizingMonthlySaving": saving,
                "telemetryStatus": "covered",
            })
        limitations = []
        if unmatched:
            limitations.append(
                f"{len(unmatched)} requested server(s) matched no governed "
                f"inventory record: {', '.join(unmatched)}. Report them as not "
                "found; never estimate values for them."
            )
        return {
            "items": items,
            "returned": len(items),
            "matching": len(items),
            "cpuEvidenceCount": len(items),
            "truncated": False,
            "requestedNames": names,
            "unmatched": unmatched,
            "metricNotes": {
                "disk": "Disk IOPS p95 is the VM-level Azure Monitor series; throughput needs LogicMonitor.",
                "memory": "Memory used percentage is a guest metric; RAM size is implied by the SKU.",
            },
            "limitations": limitations,
        }

    def _tool_get_vm_commitment_estimate(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_items = arguments.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError(
                "items is required: a list of {sku, region, quantity} objects, "
                "at most 20 per call."
            )
        if len(raw_items) > 20:
            raise ValueError("At most 20 SKU/region items per call.")
        default_region = str(arguments.get("region") or "").strip().lower()
        estimates = []
        unpriced = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                raise ValueError("Each item must be an object with sku and region.")
            sku = str(raw.get("sku") or "").strip()
            region = str(raw.get("region") or default_region).strip().lower()
            if not sku or not region:
                raise ValueError("Each item needs a sku and a region.")
            quantity = int(raw.get("quantity") or 1)
            price = next(
                (value for key, value in _RETAIL_PRICES.items() if key.lower() == sku.lower()),
                None,
            )
            if price is None:
                unpriced.append({"sku": sku, "region": region, "reason": "No governed retail price snapshot."})
                continue
            payg_monthly, ri_3y_upfront = price
            estimates.append({
                "sku": sku,
                "region": region,
                "priceProfile": "linux",
                "currency": "USD",
                "quantity": quantity,
                "status": "priced",
                "label": str(raw.get("label") or ""),
                "perUnit": {
                    "paygMonthly": payg_monthly,
                    "ri1YearUpfront": round(payg_monthly * 12 * 0.6, 2),
                    "ri1YearMonthlyAmortized": round(payg_monthly * 0.6, 2),
                    "ri3YearUpfront": ri_3y_upfront,
                    "ri3YearMonthlyAmortized": round(ri_3y_upfront / 36, 2),
                },
                "threeYearTotal": {
                    "payg": round(payg_monthly * 36 * quantity, 2),
                    "ri3Year": round(ri_3y_upfront * quantity, 2),
                    "ri1YearRenewedThreeTimes": round(payg_monthly * 12 * 0.6 * 3 * quantity, 2),
                    "ri3YearSavingsVsPayg": round((payg_monthly * 36 - ri_3y_upfront) * quantity, 2),
                    "ri3YearSavingsVsPaygPercent": round((1 - ri_3y_upfront / (payg_monthly * 36)) * 100, 1),
                },
            })
        return {
            "items": estimates,
            "returned": len(estimates),
            "unpriced": unpriced,
            "currencies": ["USD"] if estimates else [],
            "assumptions": {
                "basis": "Synthetic list prices in the shape of the governed retail price snapshot.",
                "amortization": "Reservation upfront over the term in months.",
            },
            "limitations": (
                [f"{len(unpriced)} SKU/region pair(s) have no governed retail price."]
                if unpriced else []
            ),
        }

    def _tool_get_rightsizing_recommendations(self, arguments: dict[str, Any]) -> dict[str, Any]:
        status = str(arguments.get("status") or "").strip()
        if status and status not in _RIGHTSIZING_STATUSES:
            raise ValueError(
                f"Unknown status {status!r}. Valid statuses: "
                f"{', '.join(_RIGHTSIZING_STATUSES)}."
            )
        items = [
            {
                "resourceId": _resource_id(name),
                "resourceName": name,
                "subscriptionId": SYNTHETIC_SUBSCRIPTION_ID,
                "region": region,
                "kind": "idle" if row_status == "candidate" and not target else "rightsizing",
                "status": row_status,
                "currentSku": sku,
                "targetSku": target,
                "cpuP95": cpu,
                "memoryP95": memory,
                "evidenceWindowDays": 30,
                "coverageFlag": "covered",
                "estimatedMonthlySaving": saving,
                "currency": "USD",
                "reason": f"CPU p95 {cpu}% and memory p95 {memory}% over 30 days.",
            }
            for name, region, sku, cpu, memory, _cost, row_status, target, saving in _VMS
            if not status or row_status == status
        ]
        return {
            "items": items,
            "total": len(items),
            "summary": {
                "virtualMachines": len(_VMS),
                "candidates": sum(1 for vm in _VMS if vm[6] == "candidate"),
                "needsReview": sum(1 for vm in _VMS if vm[6] == "needs_review"),
                "warmingUp": sum(1 for vm in _VMS if vm[6] == "warming_up"),
                "estimatedMonthlySaving": round(sum(vm[8] for vm in _VMS if vm[6] == "candidate"), 2),
            },
        }

    def _vm_for(self, arguments: dict[str, Any]) -> tuple | None:
        resource_id = str(arguments.get("resourceId") or "").strip()
        if not resource_id.startswith("/subscriptions/"):
            raise ValueError("An exact Azure resource ID is required.")
        leaf = resource_id.rstrip("/").rsplit("/", 1)[-1].lower()
        return next((vm for vm in _ALL_VMS if vm[0] == leaf), None)

    def _tool_get_resource_telemetry(self, arguments: dict[str, Any]) -> dict[str, Any]:
        vm = self._vm_for(arguments)
        if vm is None:
            return {"resourceId": arguments.get("resourceId"), "telemetryStatus": "no_data"}
        name, region, sku, cpu, memory, *_ = vm
        return {
            "resourceId": _resource_id(name),
            "name": name,
            "region": region,
            "sku": sku,
            "telemetryStatus": "covered",
            "metrics": {"cpuP95": cpu, "memoryP95": memory, "coveragePercent": 96.0},
        }

    def _tool_get_rightsizing_dossier(self, arguments: dict[str, Any]) -> dict[str, Any]:
        vm = self._vm_for(arguments)
        if vm is None:
            return {
                "resourceId": arguments.get("resourceId"),
                "found": False,
                "limitations": ["No governed evidence exists for this resource."],
            }
        name, region, sku, cpu, memory, cost, status, target, saving = vm
        return {
            "resourceId": _resource_id(name),
            "name": name,
            "region": region,
            "currentSku": sku,
            "assessment": {
                "status": status,
                "targetSku": target,
                "estimatedMonthlySaving": saving,
                "evidenceWindowDays": 30,
                "metricCoveragePercent": 96.0,
                "reason": f"CPU p95 {cpu}% and memory p95 {memory}% over 30 days.",
            },
            "telemetry": {
                "cpuP95": cpu,
                "memoryP95": memory,
                "sources": ["azure_monitor", "logicmonitor"],
            },
            "costHistory": {"days": 35, "actualCost": round(cost * 35 / 30, 2), "currency": "USD"},
            "commitmentExposure": {"reservationCoveredPercent": 0.0, "savingsPlanCoveredPercent": 0.0},
            "retailComparison": (
                {"currentMonthly": cost, "targetMonthly": round(cost - saving, 2), "currency": "USD"}
                if target else None
            ),
            "planAssignment": None,
        }

    def _tool_get_cost_anomalies(self, arguments: dict[str, Any]) -> dict[str, Any]:
        month_start = self.today.replace(day=1)

        def day(offset: int) -> str:
            return max(month_start, self.today - timedelta(days=offset)).isoformat()

        anomalies = [
            ("service", "Virtual Machines", day(3), "high", 1840.25, 910.40, 14.9),
            ("resource", "vm-eval-batch-02", day(5), "medium", 96.40, 21.60, 6.2),
            ("service", "Storage", day(8), "medium", 312.00, 205.00, 4.1),
        ]
        severity = str(arguments.get("severity") or "").strip().lower()
        items = [
            {
                "scopeType": scope_type,
                "scopeName": scope_name,
                "subscriptionId": SYNTHETIC_SUBSCRIPTION_ID,
                "usageDate": usage_date,
                "severity": row_severity,
                "status": "anomalous",
                "actualCost": actual,
                "baselineMedian": baseline,
                "kScore": k_score,
                "percentChange": round((actual - baseline) / baseline * 100, 1),
                "currency": "USD",
                "methodVersion": "cost-seasonal-mad-v1",
            }
            for scope_type, scope_name, usage_date, row_severity, actual, baseline, k_score in anomalies
            if not severity or row_severity == severity
        ]
        return {
            "items": items,
            "total": len(items),
            "summary": {
                "anomalous": len(items),
                "high": sum(1 for item in items if item["severity"] == "high"),
                "medium": sum(1 for item in items if item["severity"] == "medium"),
                "warmingUp": 0,
            },
        }

    def _tool_get_cost_summary(self, arguments: dict[str, Any]) -> dict[str, Any]:
        start = str(arguments.get("startDate") or self.today.replace(day=1).isoformat())
        end = str(arguments.get("endDate") or (self.today - timedelta(days=2)).isoformat())
        if end < start:
            end = start
        return {
            "period": {"start": start, "end": end},
            "costType": str(arguments.get("costType") or "AmortizedCost"),
            "summary": {
                "totalCost": 48210.55,
                "previousPeriodCost": 45102.10,
                "changePercent": 6.9,
                "currency": "USD",
            },
            "topServices": [
                {"serviceName": "Virtual Machines", "cost": 21904.12},
                {"serviceName": "Storage", "cost": 8120.44},
                {"serviceName": "Azure SQL Database", "cost": 6011.90},
            ],
        }

    def _tool_investigate_cost_change(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {
            "dailyCost": self._tool_get_cost_summary(arguments),
            "focusCharges": {
                "coverage": {"configuredScopes": 1, "availableScopes": 1},
                "topCharges": [
                    {"serviceName": "Virtual Machines", "chargeCategory": "Usage", "billedCost": 21904.12},
                ],
            },
            "contract": (
                "Daily history supports trends and period comparison. FOCUS "
                "supports charge-driver explanation. Coverage is independent."
            ),
        }

    # The builders below mirror the key names of the real handlers, so a
    # catalog prompt about owners, policy, the purchase plan, FOCUS charges,
    # commitments, or the fiscal outlook gets evidence instead of an empty stub.

    def _tool_get_focus_cost(self, arguments: dict[str, Any]) -> dict[str, Any]:
        start = str(arguments.get("startDate") or self.today.replace(day=1).isoformat())
        end = str(arguments.get("endDate") or (self.today - timedelta(days=2)).isoformat())

        def row(name: str, billed: float, effective: float, charges: int) -> dict[str, Any]:
            return {"name": name, "billedCost": billed, "effectiveCost": effective, "chargeCount": charges}

        return {
            "period": {"start": start, "end": max(start, end), "availableStart": "2026-01-01", "availableEnd": end},
            "currency": "USD",
            "currencyCount": 1,
            "summary": {
                "billedCost": 47120.40,
                "effectiveCost": 48210.55,
                "contractedCost": 52010.00,
                "listCost": 55210.00,
                "billedVsEffectiveDifference": -1090.15,
                "chargeCount": 1824,
                "resourceCount": 212,
                "purchaseBilledCost": 3650.00,
                "usageBilledCost": 43470.40,
                "commitmentEffectiveCost": 9120.00,
            },
            "bySubscription": [row(SYNTHETIC_SUBSCRIPTION_NAME, 47120.40, 48210.55, 1824)],
            "byService": [
                row("Virtual Machines", 21104.12, 21904.12, 910),
                row("Storage", 8120.44, 8120.44, 402),
                row("Azure SQL Database", 6011.90, 6011.90, 211),
            ],
            "byChargeCategory": [row("Usage", 43470.40, 44560.55, 1790), row("Purchase", 3650.00, 3650.00, 34)],
            "byPricingCategory": [row("Standard", 34350.40, 34350.40, 1510), row("Committed", 12770.00, 13860.15, 314)],
            "byCommitmentType": [row("Reservation", 6120.00, 6810.15, 210), row("Savings Plan", 3000.00, 2310.00, 104)],
            "bySku": [
                row("Standard_E8s_v5", 655.10, 655.10, 30),
                row("Standard_D8s_v5", 560.64, 560.64, 30),
                row("Premium_LRS P30", 122.64, 122.64, 30),
            ],
            "coverage": {"complete": True, "configuredScopes": 1, "availableScopes": 1, "missingScopes": []},
            "limitations": [],
        }

    def _tool_get_virtual_tag_showback(self, arguments: dict[str, Any]) -> dict[str, Any]:
        # value, cost, resource count per dimension; "Unclassified" has no value.
        values = {
            "owner": (("platform-team", 21904.12, 3), ("data-team", 9120.40, 2), ("Unclassified", 17186.03, 4)),
            "application": (("web", 18011.90, 3), ("batch", 12022.10, 2), ("Unclassified", 18176.55, 4)),
            "environment": (("prod", 30110.30, 4), ("dev", 9880.10, 3), ("Unclassified", 8220.15, 2)),
        }
        dimension = str(arguments.get("dimension") or "").strip().lower()
        if dimension not in values:
            dimension = "owner"
        rows = values[dimension]
        total = round(sum(cost for _, cost, _ in rows), 2)
        classified = round(sum(cost for value, cost, _ in rows if value != "Unclassified"), 2)
        return {
            "dimension": dimension,
            "dimensions": [
                {"key": key, "name": key.title(), "status": "active", "implicit": False}
                for key in values
            ],
            "costType": str(arguments.get("costType") or "AmortizedCost"),
            "currency": "USD",
            "summary": {
                "totalCost": total,
                "classifiedCost": classified,
                "classifiedPercent": round(classified / total * 100, 1),
                "valueCount": len(rows) - 1,
                "resourceCount": sum(count for _, _, count in rows),
            },
            "values": [
                {"value": value, "cost": cost, "resourceCount": count, "percentOfTotal": round(cost / total * 100, 1)}
                for value, cost, count in rows
            ],
            "resources": [
                {
                    "resourceId": _resource_id(name),
                    "name": name,
                    "subscriptionName": SYNTHETIC_SUBSCRIPTION_NAME,
                    "resourceGroup": "rg-eval-apps",
                    "resourceType": "microsoft.compute/virtualmachines",
                    "value": rows[index % len(rows)][0],
                    "source": "native" if rows[index % len(rows)][0] != "Unclassified" else "unclassified",
                    "cost": cost,
                }
                for index, (name, _region, _sku, _cpu, _memory, cost, *_rest) in enumerate(_VMS)
            ],
            "resourcesTruncated": False,
        }

    def _tool_get_governance_posture(self, _: dict[str, Any]) -> dict[str, Any]:
        # assignment, evaluated, compliant, non-compliant
        assignments = (
            ("Require an owner tag", 120, 96, 24),
            ("Allowed locations", 212, 208, 4),
            ("Deny public IPs on network interfaces", 64, 61, 3),
        )
        evaluated = sum(row[1] for row in assignments)
        compliant = sum(row[2] for row in assignments)
        percent = round(compliant / evaluated * 100, 1)
        return {
            "summary": {
                "evaluated": evaluated,
                "compliant": compliant,
                "nonCompliant": evaluated - compliant,
                "exempt": 0,
                "unknown": 0,
                "assignmentCount": len(assignments),
                "compliancePercent": percent,
                "observedAt": f"{self.today.isoformat()}T06:00:00Z",
            },
            "bySubscription": [{
                "id": SYNTHETIC_SUBSCRIPTION_ID,
                "name": SYNTHETIC_SUBSCRIPTION_NAME,
                "evaluated": evaluated,
                "compliant": compliant,
                "nonCompliant": evaluated - compliant,
                "exempt": 0,
                "assignmentCount": len(assignments),
                "compliancePercent": percent,
            }],
            "assignments": [
                {
                    "subscriptionId": SYNTHETIC_SUBSCRIPTION_ID,
                    "subscriptionName": SYNTHETIC_SUBSCRIPTION_NAME,
                    "assignmentId": (
                        f"/subscriptions/{SYNTHETIC_SUBSCRIPTION_ID}/providers/"
                        f"Microsoft.Authorization/policyAssignments/eval-{index}"
                    ),
                    "assignmentName": name,
                    "evaluated": total,
                    "compliant": ok,
                    "nonCompliant": total - ok,
                    "exempt": 0,
                    "unknown": 0,
                    "resourceCount": total,
                    "definitionCount": 1,
                }
                for index, (name, total, ok, _bad) in enumerate(assignments, start=1)
            ],
            "resources": [
                {
                    "subscriptionId": SYNTHETIC_SUBSCRIPTION_ID,
                    "subscriptionName": SYNTHETIC_SUBSCRIPTION_NAME,
                    "assignmentName": "Require an owner tag",
                    "definitionName": "Require a tag on resources",
                    "complianceState": "NonCompliant",
                    "resourceId": _resource_id(name),
                    "resourceName": name,
                    "resourceType": "microsoft.compute/virtualmachines",
                    "region": region,
                }
                for name, region, *_ in _VMS[:3]
            ],
        }

    @staticmethod
    def _plan_member(index: int, vm: tuple) -> dict[str, Any]:
        """One board member in the shape the real plan tool returns."""
        name, region, sku, cpu, memory, cost, status, target, saving = vm
        column = _plan_column(index)
        no_data = column == "__nodata__"
        return {
            "name": name,
            "resourceId": _resource_id(name),
            "sku": sku,
            "region": region,
            "subscriptionName": SYNTHETIC_SUBSCRIPTION_NAME,
            "cpuP95": None if no_data else cpu,
            "memoryP95": None if no_data or index % 5 == 0 else memory,
            "evidenceWindowDays": None if no_data else 30,
            "coveragePercent": None if no_data else 96.0,
            "telemetrySource": "" if no_data else "azure_monitor",
            "estimatedMonthlyCost": cost,
            "rightsizingStatus": status,
            "recommendationAction": "none" if no_data else ("rightsizing" if target else "review"),
            "recommendationTargetSku": target,
            "governedMonthlySaving": saving,
            "commitmentCovered": index % 7 == 0,
            "decision": "Confirmed" if index % 4 == 0 and "|" in column else "Pending",
            "note": "Kept on current size: batch window" if index == 16 else "",
        }

    def _tool_get_rightsizing_plan(self, arguments: dict[str, Any]) -> dict[str, Any]:
        columns: dict[str, list[tuple[int, tuple]]] = {
            key: [] for key in (
                [bucket[0] for bucket in PLAN_BUCKETS]
                + ["__unassigned__", "__nodata__", "__savingsplan__", "__excluded__"]
            )
        }
        for index, vm in enumerate(_PLAN_VMS, start=1):
            columns[_plan_column(index)].append((index, vm))
        decisions: dict[str, int] = {}
        for key, strategy, quantity, reference in PLAN_BUCKETS:
            for index, vm in columns[key]:
                decision = self._plan_member(index, vm)["decision"]
                decisions[decision] = decisions.get(decision, 0) + 1
        buckets = [
            {
                "bucketKey": key,
                "sku": key.split("|")[1],
                "region": key.split("|")[0],
                "strategy": strategy,
                "plannedQuantity": quantity,
                "memberCount": len(columns[key]),
                "plannerReferenceMonthlySavings": reference,
                "plannerReferenceMonthlyRi1y": None,
                "plannerReferenceRi1yUpfront": None,
                "governedMemberMonthlySavings": round(
                    sum(vm[8] for _index, vm in columns[key]), 2
                ),
                "membersReturned": len(columns[key]),
                "members": [self._plan_member(index, vm) for index, vm in columns[key]],
            }
            for key, strategy, quantity, reference in PLAN_BUCKETS
        ]
        assigned = sum(len(columns[key]) for key, *_ in PLAN_BUCKETS)
        result: dict[str, Any] = {
            "board": {
                "boardId": "eval-board-primary",
                "boardName": PLAN_REVIEW_BOARD_NAME,
                "selection": "The primary board. This tool always reads it.",
            },
            "planSummary": {
                "totalVms": len(_PLAN_VMS),
                "assigned": assigned,
                "noData": len(columns["__nodata__"]),
                "bucketCount": len(buckets),
                "plannedMonthlySavings": round(sum(bucket[3] for bucket in PLAN_BUCKETS), 2),
            },
            "buckets": buckets,
            "pools": {
                key: len(columns[key])
                for key in ("__unassigned__", "__nodata__", "__savingsplan__", "__excluded__")
            },
            "decisionCounts": decisions,
            "importedHistoricalCount": 0,
            "unassignedMembers": {
                "bucketKey": "__unassigned__",
                "totalMembers": len(columns["__unassigned__"]),
                "returned": len(columns["__unassigned__"]),
                "members": [
                    self._plan_member(index, vm) for index, vm in columns["__unassigned__"]
                ],
            },
            "memberCap": 400,
            "truncated": False,
        }
        requested = str(arguments.get("bucketKey") or "").strip()
        if requested and requested not in columns:
            result["bucketKeyError"] = "Unknown bucketKey. Valid keys: " + ", ".join(columns)
        elif requested:
            rows = columns[requested]
            result["bucketMembers"] = {
                "bucketKey": requested,
                "totalMembers": len(rows),
                "returned": len(rows),
                "members": [self._plan_member(index, vm) for index, vm in rows],
            }
        return result

    def _tool_get_commitment_inventory(self, _: dict[str, Any]) -> dict[str, Any]:
        reservations = [
            ("eval-ri-d4s-westus3", "Standard_D4s_v5", "westus3", 4, "P1Y", 95, 88.0, 86.4, 84.9),
            ("eval-ri-e4s-eastus2", "Standard_E4s_v5", "eastus2", 2, "P3Y", 410, 74.0, 76.1, 78.1),
        ]
        return {
            "asOf": self.today.isoformat(),
            "summary": {
                "activeCount": len(reservations),
                "totalQuantity": sum(row[3] for row in reservations),
                "vmInstanceQuantity": sum(row[3] for row in reservations),
                "fabricCapacityUnits": 0,
                "otherQuantity": 0,
                "historicalCount": 1,
                "expiringWithin120Days": 1,
                "expiringWithin30Days": 0,
                "averageUtilization30d": 81.5,
            },
            "reservations": [
                {
                    "reservationId": f"eval-reservation-{index}",
                    "name": name,
                    "sku": sku,
                    "resourceType": "VirtualMachines",
                    "region": region,
                    "quantity": quantity,
                    "term": term,
                    "scopeType": "Shared",
                    "expiryDate": (self.today + timedelta(days=days)).isoformat(),
                    "daysToExpiry": days,
                    "utilization1d": day1,
                    "utilization7d": day7,
                    "utilization30d": day30,
                }
                for index, (name, sku, region, quantity, term, days, day1, day7, day30) in enumerate(reservations, start=1)
            ],
        }

    def _tool_get_fiscal_year_outlook(self, _: dict[str, Any]) -> dict[str, Any]:
        start_year = self.today.year if self.today.month >= 7 else self.today.year - 1
        months = []
        for offset in range(12):
            year = start_year + (6 + offset) // 12
            month = (6 + offset) % 12 + 1
            actual = date(year, month, 1) < self.today.replace(day=1)
            amount = round(45000.0 + offset * 450.0, 2)
            months.append({
                "month": f"{year:04d}-{month:02d}",
                "status": "actual" if actual else "projected",
                "amount": amount,
                "lower": amount if actual else round(amount * 0.94, 2),
                "upper": amount if actual else round(amount * 1.06, 2),
            })
        actual_to_date = round(sum(item["amount"] for item in months if item["status"] == "actual"), 2)
        total = round(sum(item["amount"] for item in months), 2)
        return {
            "status": "ok",
            "fiscalYear": f"FY{start_year + 1}",
            "fyStartMonth": 7,
            "fyStart": f"{start_year:04d}-07-01",
            "fyEnd": f"{start_year + 1:04d}-06-30",
            "months": months,
            "actualToDate": actual_to_date,
            "projectedRemainder": round(total - actual_to_date, 2),
            "fyTotal": total,
            "fyLower": round(total * 0.96, 2),
            "fyUpper": round(total * 1.04, 2),
            "costType": "AmortizedCost",
            "currency": "USD",
            "budgetMonthly": 47000.0,
            "fyBudget": 564000.0,
            "fyVarianceVsBudget": round(total - 564000.0, 2),
            "assumptions": {
                "growthPercentMonthly": 1.0,
                "includePlannedSavings": True,
                "savingsRampMonths": 3,
                "updatedBy": "eval-admin",
            },
            "groups": [
                {
                    "id": "eval-group-data",
                    "name": "Data platform",
                    "currency": "USD",
                    "annualBudget": 180000.0,
                    "fyTotal": 191200.0,
                    "fyLower": 185000.0,
                    "fyUpper": 197800.0,
                    "variance": 11200.0,
                    "status": "over",
                    "virtualTagKey": "application",
                    "virtualTagValue": "batch",
                },
                {
                    "id": "eval-group-web",
                    "name": "Web",
                    "currency": "USD",
                    "annualBudget": 240000.0,
                    "fyTotal": 221400.0,
                    "fyLower": 214000.0,
                    "fyUpper": 228900.0,
                    "variance": -18600.0,
                    "status": "under",
                    "virtualTagKey": "application",
                    "virtualTagValue": "web",
                },
            ],
            "limitations": [],
        }


class EvalDatabase:
    """The slice of FluxDatabase that IntelligenceAssistant.chat touches.

    Spend is always zero and usage records stay in memory, so the harness
    never opens DuckDB or the operational store.
    """

    def __init__(self) -> None:
        self.usage_events: list[dict[str, Any]] = []

    def intelligence_usage_status(self, *_: Any, **__: Any) -> dict[str, Any]:
        return {"estimatedCostUsd": 0.0}

    def record_intelligence_usage(self, **kwargs: Any) -> None:
        self.usage_events.append({
            key: kwargs.get(key)
            for key in ("request_id", "status", "error_code", "tool_names")
        })

    def ai_intelligence_config(self) -> dict[str, Any]:
        return {}


class RecordingProvider:
    """Wraps a provider and records each model turn's tool calls and usage."""

    def __init__(self, inner: Any):
        self.inner = inner
        self.turns: list[dict[str, Any]] = []

    def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        user_id: str,
    ) -> Any:
        result = self.inner.complete(
            model=model, messages=messages, tools=tools, user_id=user_id
        )
        self.turns.append({
            "toolCalls": [
                str((call.get("function") or {}).get("name") or "")
                for call in result.message.get("tool_calls") or []
            ],
            "usage": dict(result.usage or {}),
            "finishReason": result.finish_reason,
        })
        return result


def build_settings(
    *,
    base_url: str,
    api_key: str,
    model: str,
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
    reasoning_effort: str = "",
    verbosity: str = "",
) -> Settings:
    return Settings(
        intelligence_ai_enabled=True,
        intelligence_ai_provider="openrouter",
        openrouter_base_url=base_url.rstrip("/"),
        openrouter_api_key=api_key,
        openrouter_chat_model=model,
        openrouter_benchmark_model=model,
        intelligence_ai_max_output_tokens=max_output_tokens,
        # Explicit so a FLUX_AI_MAX_TOOL_CALLS in the environment cannot
        # change what the plan-review case measures.
        intelligence_ai_max_tool_calls=12,
        intelligence_ai_max_tool_calls_deep=24,
        intelligence_ai_reasoning_effort=reasoning_effort,
        intelligence_ai_verbosity=verbosity,
        intelligence_ai_tool_cache_seconds=0,
        intelligence_ai_transcript_retention_days=0,
    )


def build_harness(
    settings: Settings,
    provider: Any,
    *,
    today: date | None = None,
) -> tuple[IntelligenceAssistant, RecordingProvider, SyntheticToolExecutor]:
    recorder = RecordingProvider(provider)
    tools = SyntheticToolExecutor(today=today)
    assistant = IntelligenceAssistant(EvalDatabase(), settings)  # type: ignore[arg-type]
    assistant.provider = recorder
    assistant.tools = tools  # type: ignore[assignment]
    return assistant, recorder, tools


def _block_has_content(block: dict[str, Any]) -> bool:
    if block.get("type") == "chart":
        return bool(block.get("data"))
    return bool(str(block.get("content") or "").strip())


def _is_table_divider(line: str) -> bool:
    stripped = line.strip()
    return "|" in stripped and "---" in stripped and not stripped.strip("|:- ")


def count_visual_blocks(answer: dict[str, Any] | None) -> dict[str, int]:
    """Charts with data, Markdown tables, and Mermaid diagrams in an answer."""
    counts = {"charts": 0, "tables": 0, "mermaid": 0}
    for block in (answer or {}).get("blocks") or []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "chart" and block.get("data"):
            counts["charts"] += 1
        elif kind == "mermaid" and str(block.get("content") or "").strip():
            counts["mermaid"] += 1
        elif kind == "markdown":
            counts["tables"] += sum(
                1
                for line in str(block.get("content") or "").splitlines()
                if _is_table_divider(line)
            )
    return counts


def tool_data_supports_visual(outputs: Iterable[Any]) -> bool:
    """Whether tool results hold comparable numbers worth a visual.

    True when any result contains a list of at least two records sharing a
    numeric field: a ranking, trend, distribution, or breakdown.
    """

    def walk(value: Any, depth: int) -> bool:
        if depth > 6:
            return False
        if isinstance(value, dict):
            return any(walk(item, depth + 1) for item in value.values())
        if isinstance(value, list):
            records = [item for item in value if isinstance(item, dict)]
            if len(records) >= 2:
                numeric_keys = [
                    {
                        key for key, item in record.items()
                        if isinstance(item, (int, float)) and not isinstance(item, bool)
                    }
                    for record in records
                ]
                if set.intersection(*numeric_keys):
                    return True
            return any(walk(item, depth + 1) for item in value)
        return False

    return any(walk(output, 0) for output in outputs)


def answer_text_for_clarification_check(answer: dict[str, Any]) -> str:
    """Answer text a clarifying question to the user could hide in.

    Follow-ups are excluded: they are requests the user may send back by
    design, and response validation already drops follow-ups that ask the
    user to confirm, define, choose, or specify something.
    """
    parts = [str(answer.get("summary") or "")]
    parts.extend(
        str(block.get("content") or "")
        for block in answer.get("blocks") or []
        if isinstance(block, dict) and block.get("type") == "markdown"
    )
    parts.extend(str(item) for item in answer.get("interpretations") or [])
    parts.extend(str(item) for item in answer.get("limitations") or [])
    return "\n".join(parts)


def evaluate_case(
    case: EvalCase,
    turns: Sequence[dict[str, Any]],
    answer: dict[str, Any] | None,
    *,
    tool_outputs: Sequence[Any] = (),
    error: str = "",
    error_code: str = "",
    duration_ms: int = 0,
) -> dict[str, Any]:
    first_turn_tools = list(turns[0]["toolCalls"]) if turns else []
    performance = (answer or {}).get("performance") or {}
    response_mode = str(performance.get("responseMode") or "")
    blocks = count_visual_blocks(answer)
    visual_supported = tool_data_supports_visual(tool_outputs)
    checks: dict[str, bool | None] = {
        "firstTurnTool": (
            bool(set(first_turn_tools) & case.relevant_tools)
            if case.data_question
            else None
        ),
    }
    if answer is None:
        checks.update(noClarificationQuestion=False, contract=False, notFlagged=False)
    else:
        checks["noClarificationQuestion"] = not asks_user_to_clarify(
            answer_text_for_clarification_check(answer)
        )
        validated = validate_response(answer)
        # A synthesized list of governed tool results is not a written answer.
        checks["contract"] = bool(
            validated["summary"].strip()
            and any(_block_has_content(block) for block in validated["blocks"])
            and not response_mode.startswith("plain_text")
            and response_mode != "synthesized"
        )
        checks["notFlagged"] = (
            not review_flagged_limitations(answer)
            and not response_mode.endswith("_review")
        )
    checks["visualEvidence"] = (
        (answer is not None and sum(blocks.values()) > 0)
        if visual_supported
        else None
    )
    tool_calls_made = int(performance.get("toolCallCount") or 0)
    if case.max_tool_calls is None:
        checks["toolBudget"] = None
    else:
        # A tool_limit failure leaves no answer: count the calls the
        # recorder saw, so the table still shows how far over budget it went.
        if answer is None:
            tool_calls_made = sum(len(turn.get("toolCalls") or []) for turn in turns)
        checks["toolBudget"] = (
            error_code != "tool_limit"
            and answer is not None
            and tool_calls_made <= case.max_tool_calls
        )

    def total(key: str) -> int:
        return sum(int((turn.get("usage") or {}).get(key) or 0) for turn in turns)

    return {
        "id": case.id,
        "passed": not error and all(value is not False for value in checks.values()),
        "checks": checks,
        "firstTurnTools": first_turn_tools,
        "toolsUsed": list((answer or {}).get("toolsUsed") or []),
        "toolCallCount": tool_calls_made,
        "maxToolCalls": case.max_tool_calls,
        "answerFirstRetry": bool(performance.get("answerFirstRetry")),
        # The budget ran out and Flux forced a final answer from the
        # evidence gathered instead of failing with tool_limit.
        "toolBudgetExhausted": bool(performance.get("toolBudgetExhausted")),
        "responseMode": response_mode,
        "blocks": blocks,
        "visualSupported": visual_supported,
        "modelCalls": len(turns),
        "usage": {
            "promptTokens": total("prompt_tokens"),
            "cachedPromptTokens": total("cached_prompt_tokens"),
            "completionTokens": total("completion_tokens"),
            "reasoningTokens": total("reasoning_tokens"),
        },
        "durationMs": duration_ms,
        "error": error,
        "errorCode": error_code,
    }


def run_case(
    assistant: IntelligenceAssistant,
    recorder: RecordingProvider,
    tools: SyntheticToolExecutor,
    case: EvalCase,
    *,
    model_profile: str = "fast",
    prompt_source: str = "typed",
) -> dict[str, Any]:
    recorder.turns.clear()
    tools.calls.clear()
    tools.outputs.clear()
    started = time.monotonic()
    answer: dict[str, Any] | None = None
    error = ""
    error_code = ""
    context = dict(case.context)
    if prompt_source != "typed":
        # How the UI marks a clicked suggestion or follow-up chip.
        context["promptSource"] = prompt_source
    try:
        answer = assistant.chat(
            messages=[{"role": "user", "content": case.question}],
            context=context,
            model_profile=model_profile,
            session=EVAL_SESSION,
        )
    except Exception as exc:  # reported in the table; one case must not stop the run
        error = f"{type(exc).__name__}: {str(exc)[:200]}"
        error_code = str(getattr(exc, "code", "") or "")
    return evaluate_case(
        case,
        list(recorder.turns),
        answer,
        tool_outputs=list(tools.outputs),
        error=error,
        error_code=error_code,
        duration_ms=int((time.monotonic() - started) * 1000),
    )


def _mark(value: bool | None) -> str:
    return "n/a" if value is None else ("PASS" if value else "FAIL")


def format_table(
    results: Sequence[dict[str, Any]],
    *,
    model: str = "",
    max_output_tokens: int | None = None,
    reasoning_effort: str = "",
    verbosity: str = "",
) -> str:
    prompt_sha = hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest()[:12]
    header = f"Ask Flux offline evaluation · model {model or 'unknown'}"
    if max_output_tokens:
        header += f" · max output tokens {max_output_tokens}"
    if reasoning_effort:
        header += f" · reasoning effort {reasoning_effort}"
    if verbosity:
        header += f" · verbosity {verbosity}"
    header += f" · system prompt sha256 {prompt_sha} · {len(TOOL_DEFINITIONS)} tools"
    columns = (
        "Case", "Result", "1st-turn tool", "No clarifying ask", "Contract",
        "Not flagged", "Visual", "Tool budget", "Charts/tables/mermaid",
        "Answer retry", "Model/tool calls", "Tokens in/out (reasoning)",
    )
    rows = [
        (
            result["id"],
            "PASS" if result["passed"] else "FAIL",
            _mark(result["checks"].get("firstTurnTool")),
            _mark(result["checks"].get("noClarificationQuestion")),
            _mark(result["checks"].get("contract")),
            _mark(result["checks"].get("notFlagged")),
            _mark(result["checks"].get("visualEvidence")),
            (
                "n/a" if result.get("maxToolCalls") is None
                else f"{_mark(result['checks'].get('toolBudget'))} (<= {result['maxToolCalls']})"
            ),
            (
                f"{result['blocks']['charts']}/{result['blocks']['tables']}/"
                f"{result['blocks']['mermaid']}"
            ),
            "yes" if result["answerFirstRetry"] else "no",
            f"{result['modelCalls']}/{result['toolCallCount']}",
            (
                f"{result['usage']['promptTokens']:,}/"
                f"{result['usage']['completionTokens']:,} "
                f"({result['usage']['reasoningTokens']:,})"
            ),
        )
        for result in results
    ]
    widths = [
        max([len(columns[index])] + [len(row[index]) for row in rows])
        for index in range(len(columns))
    ]

    def line(cells: Sequence[str]) -> str:
        return " | ".join(
            cell.ljust(widths[index]) for index, cell in enumerate(cells)
        ).rstrip()

    lines = [header, "", line(columns), "-+-".join("-" * width for width in widths)]
    lines.extend(line(row) for row in rows)
    passed = sum(1 for result in results if result["passed"])

    def total(key: str) -> int:
        return sum(result["usage"][key] for result in results)

    lines.extend([
        "",
        (
            f"{passed}/{len(results)} cases passed · "
            f"{sum(result['modelCalls'] for result in results)} model calls · "
            f"{sum(result['toolCallCount'] for result in results)} tool calls · "
            f"prompt tokens {total('promptTokens'):,} "
            f"(cached {total('cachedPromptTokens'):,}) · "
            f"completion tokens {total('completionTokens'):,} "
            f"(reasoning {total('reasoningTokens'):,})"
        ),
        "",
        "Detail:",
    ])
    for result in results:
        detail = (
            f"  {result['id']}: first turn -> "
            f"{', '.join(result['firstTurnTools']) or 'no tool calls'}; "
            f"tools used -> {', '.join(result['toolsUsed']) or 'none'}; "
            f"response mode {result['responseMode'] or 'none'}; "
            f"visual {'supported' if result['visualSupported'] else 'not supported'} by tool data"
        )
        if result.get("maxToolCalls") is not None:
            detail += f"; tool calls {result['toolCallCount']} of {result['maxToolCalls']} allowed"
        if result.get("toolBudgetExhausted"):
            detail += "; tool budget exhausted, final answer forced from the evidence gathered"
        if result["error"]:
            detail += f"; error {result['error']}"
            if result.get("errorCode"):
                detail += f" ({result['errorCode']})"
        lines.append(detail)
    return "\n".join(lines)


def _int_env(environ: Mapping[str, str], name: str, default: int) -> int:
    try:
        value = int(str(environ.get(name) or "").strip())
    except ValueError:
        return default
    return value if value > 0 else default


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Evaluate Ask Flux tool use and answer richness against an "
            "OpenAI-compatible endpoint with synthetic tool data. Reads "
            f"{ENV_BASE_URL}, {ENV_API_KEY}, and {ENV_MODEL} from the environment."
        )
    )
    parser.add_argument(
        "--case",
        action="append",
        dest="cases",
        metavar="ID",
        help="Run only this case (repeatable). See --list.",
    )
    parser.add_argument(
        "--max-output-tokens",
        type=int,
        default=None,
        help=(
            "Output token limit per model call. Defaults to "
            f"FLUX_AI_MAX_OUTPUT_TOKENS, else {DEFAULT_MAX_OUTPUT_TOKENS}."
        ),
    )
    parser.add_argument(
        "--reasoning-effort",
        choices=sorted(_REASONING_EFFORT_VALUES),
        default=None,
        help="Send reasoning_effort. Defaults to FLUX_AI_REASONING_EFFORT, else not sent.",
    )
    parser.add_argument(
        "--verbosity",
        choices=sorted(_VERBOSITY_VALUES),
        default=None,
        help="Send verbosity. Defaults to FLUX_AI_VERBOSITY, else not sent.",
    )
    parser.add_argument(
        "--prompt-source",
        choices=("typed", "suggested", "follow-up"),
        default="typed",
        help=(
            "Send every case as the UI sends it: typed (default), a clicked "
            "suggested question, or a clicked follow-up chip."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Also print per-case results as JSON (no prompts or answers).",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List the evaluation cases and exit without calling a model.",
    )
    return parser.parse_args(argv)


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    provider_factory: Callable[[Settings], Any] | None = None,
    out: TextIO | None = None,
) -> int:
    arguments = parse_args(argv)
    environment = os.environ if environ is None else environ
    stream = out or sys.stdout
    requested = set(arguments.cases or [])
    unknown = sorted(requested - {case.id for case in CASES})
    if unknown:
        print(f"Unknown case id(s): {', '.join(unknown)}", file=sys.stderr)
        return 2
    selected = [case for case in CASES if not requested or case.id in requested]
    if arguments.list:
        for case in selected:
            print(f"{case.id}: {case.question}", file=stream)
        return 0
    base_url = str(environment.get(ENV_BASE_URL) or "").strip()
    api_key = str(environment.get(ENV_API_KEY) or "").strip()
    model = str(environment.get(ENV_MODEL) or "").strip()
    missing = [
        name
        for name, value in (
            (ENV_BASE_URL, base_url),
            (ENV_API_KEY, api_key),
            (ENV_MODEL, model),
        )
        if not value
    ]
    if missing:
        print(
            f"Set {', '.join(missing)} in the environment. The endpoint, key, "
            "and model are read from the environment only.",
            file=sys.stderr,
        )
        return 2
    max_output_tokens = arguments.max_output_tokens or _int_env(
        environment, "FLUX_AI_MAX_OUTPUT_TOKENS", DEFAULT_MAX_OUTPUT_TOKENS
    )
    # Mirror the adapter: a value outside the accepted set is never sent, so
    # the table header must not report it either.
    env_effort = str(environment.get("FLUX_AI_REASONING_EFFORT") or "").strip().lower()
    env_verbosity = str(environment.get("FLUX_AI_VERBOSITY") or "").strip().lower()
    reasoning_effort = arguments.reasoning_effort or (
        env_effort if env_effort in _REASONING_EFFORT_VALUES else ""
    )
    verbosity = arguments.verbosity or (
        env_verbosity if env_verbosity in _VERBOSITY_VALUES else ""
    )
    settings = build_settings(
        base_url=base_url,
        api_key=api_key,
        model=model,
        max_output_tokens=max_output_tokens,
        reasoning_effort=reasoning_effort,
        verbosity=verbosity,
    )
    provider = (provider_factory or OpenRouterProvider)(settings)
    assistant, recorder, tools = build_harness(settings, provider)
    results = [
        run_case(
            assistant,
            recorder,
            tools,
            case,
            prompt_source=arguments.prompt_source,
        )
        for case in selected
    ]
    print(
        format_table(
            results,
            model=model,
            max_output_tokens=max_output_tokens,
            reasoning_effort=reasoning_effort,
            verbosity=verbosity,
        ),
        file=stream,
    )
    if arguments.json:
        print(json.dumps(results, indent=2), file=stream)
    return 0 if all(result["passed"] for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())

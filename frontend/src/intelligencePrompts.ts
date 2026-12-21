import type { Page } from "./types";

/**
 * Suggested questions offered when the Ask Flux thread is empty. Every prompt
 * must be answerable through the governed tool surface (cost, changes,
 * anomalies, opportunities, telemetry, inventory, governance, reports) so a
 * suggestion never leads to a refusal. Use only terms the governed data
 * defines: no teams, no "non-production", no "regions I do not normally use",
 * and no history the tools do not keep (created dates, posture trends).
 * Clicking a suggestion sends promptSource "suggested", and Flux must answer
 * it rather than ask a clarifying question (tests/test_ask_flux_answer_first.py
 * checks this catalog).
 */
type PromptCategory = {
  id: string;
  prompts: string[];
};

export const PROMPT_CATALOG: PromptCategory[] = [
  {
    id: "cost",
    prompts: [
      "What changed in amortized cost this month compared to last?",
      "Which subscriptions grew fastest over the last 30 days?",
      "Break down current spend by service and show the top movers.",
      "How does billed cost compare to amortized cost right now?",
      "Which resource groups account for the most spend, and what share of the total?",
      "Show the daily cost trend and call out any inflection points.",
      "How does this month's average daily cost compare with last quarter's?",
      "Which regions drive the most spend, and is that mix shifting?",
      "Break down spend by charge category and flag anything unusual.",
    ],
  },
  {
    id: "changes",
    prompts: [
      "What are the largest cost changes in the last 7 days, and why?",
      "Explain the biggest week-over-week increase in detail.",
      "Which resources added the most cost this month compared to last month?",
      "Which resources and services reduced cost the most this month?",
      "Which SKUs drove the largest cost increase this month compared to last?",
      "Attribute this month's increase to specific resources.",
      "Which single change had the largest impact on amortized cost?",
      "How did reservation and savings plan purchases change amortized cost this month?",
    ],
  },
  {
    id: "anomalies",
    prompts: [
      "Show open cost anomalies ranked by impact.",
      "Explain how Flux calculates a cost anomaly.",
      "Which anomalies from the last 7 days are not yet marked resolved?",
      "Is the most recent anomaly a real spike or a data artifact?",
      "Which services had the most anomalies in the last 7 days?",
      "Which anomalies are on individual resources, and how far above baseline are they?",
      "What is the total cost increase across current anomalies?",
      "Which subscriptions carry the largest anomalous cost increase?",
    ],
  },
  {
    id: "opportunities",
    prompts: [
      "Show the highest-value optimization opportunities and their confidence.",
      "Which savings need no resize or restart, such as unattached resources and commitments?",
      "Which opportunities have the best savings-to-effort ratio?",
      "How much are idle and orphaned resources costing me?",
      "Show high-confidence opportunities that are actionable now.",
      "What is my total identified savings, and how much is corroborated by more than one source?",
      "How much compute spend is on-demand rather than covered by reservations or savings plans?",
      "How much spend do reservations and savings plans cover, and how well are reservations used?",
    ],
  },
  {
    id: "rightsizing",
    prompts: [
      "Which VMs are the strongest right-sizing candidates?",
      "Where are telemetry coverage gaps limiting right-sizing decisions?",
      "Show oversized VMs with at least 30 days of observed data.",
      "Which VMs have high memory use (p95 over 80%) but low CPU use (p95 under 20%)?",
      "What would I save by actioning every high-confidence right-sizing?",
      "Which VMs average under 5% CPU, and what are they costing?",
      "Which right-sizing recommendations need review, and why?",
      "How complete is utilization telemetry, by subscription?",
      "Review the primary right-sizing purchase plan for placements that contradict telemetry.",
      "Which unassigned VMs in the purchase plan fit an existing commitment bucket?",
      "Summarize the purchase plan: buckets, quantities, and decision progress.",
    ],
  },
  {
    id: "inventory",
    prompts: [
      "How many VMs do I have, and in which regions?",
      "Find resources that are stopped but not deallocated.",
      "Which costly resources have no owner or application virtual tag?",
      "Which regions hold under 5% of my spend, and what runs there?",
      "List unattached public IPs, disks, and load balancers.",
      "Which resource types make up most of my inventory and cost?",
      "Show my largest resources by cost with their current SKU.",
      "Which Premium SSD disks could move to a cheaper tier?",
    ],
  },
  {
    id: "governance",
    prompts: [
      "What share of resources and spend is tagged, and where are the gaps?",
      "Which subscriptions have the most non-compliant policy results?",
      "How much spend is unallocated to a cost center?",
      "Which resource types appear most often among non-compliant resources?",
      "Which policy assignments have the most non-compliant resources?",
      "What share of spend has a named owner in virtual tags?",
      "Which budget groups are projected to exceed their fiscal-year budget?",
      "How much spend is untagged, and how has that changed since last month?",
    ],
  },
  {
    id: "reporting",
    prompts: [
      "What reports are available, and what does each one cover?",
      "How fresh is my cost data right now?",
      "Explain how Flux calculates amortized cost.",
      "Are any cost data scopes incomplete or behind, and what does that affect?",
      "How does Flux decide right-sizing confidence?",
      "What is FOCUS, and how does Flux use it?",
      "Summarize this month's cost story for an executive update.",
      "What feeds the opportunities page, and how often does it refresh?",
      "What will we spend this fiscal year, and how does it compare to budget?",
      "What assumptions are behind the fiscal-year forecast?",
    ],
  },
];

/**
 * Page whose subject matter maps onto a catalog category. Keyed loosely by
 * page id rather than the Page union so entries can be staged for pages that
 * are still in flight; an id that does not exist yet simply never matches.
 */
const PAGE_CATEGORY: Record<string, string> = {
  "cost-analysis": "cost",
  overview: "cost",
  changes: "changes",
  "cost-anomalies": "anomalies",
  opportunities: "opportunities",
  rightsizing: "rightsizing",
  inventory: "inventory",
  integrations: "governance",
  reports: "reporting",
};

function shuffled<T>(items: T[]): T[] {
  const copy = [...items];
  for (let index = copy.length - 1; index > 0; index -= 1) {
    const swap = Math.floor(Math.random() * (index + 1));
    [copy[index], copy[swap]] = [copy[swap], copy[index]];
  }
  return copy;
}

/**
 * One prompt from each of `count` distinct categories, so a draw always spans
 * different subject areas. When the caller is on a page that maps to a
 * category, that category leads; the rest stay random.
 */
export function pickSuggestions(page?: Page, count = 4): string[] {
  const pools = shuffled(PROMPT_CATALOG);
  const preferred = page ? PAGE_CATEGORY[page] : undefined;
  if (preferred) {
    const index = pools.findIndex((pool) => pool.id === preferred);
    if (index > 0) pools.unshift(...pools.splice(index, 1));
  }
  return pools
    .slice(0, count)
    .map((pool) => pool.prompts[Math.floor(Math.random() * pool.prompts.length)]);
}

import type { FiscalOutlook } from "../types";

/**
 * Scenario planner arithmetic (F5): stack savings levers on the fiscal-year
 * projection before any planned savings, and find when the budget breaks.
 *
 * Each lever ramps in the way the server's forecast applies planned savings
 * (api/forecasting.py): linearly over the configured ramp months from the
 * month it starts, never pushing a month below zero. A negative saving is a
 * cost and adds. Actual months are history and never change.
 */

export type ScenarioLever = {
  id: string;
  label: string;
  monthlySaving: number;
  enabled: boolean;
  /** "YYYY-MM"; the first projected month when not set. */
  startMonth: string;
  source: "board" | "assumption" | "custom";
};

export type ScenarioMonth = {
  month: string;
  status: "actual" | "inProgress" | "projected";
  baseline: number;
  scenario: number;
  cumulativeBaseline: number;
  cumulativeScenario: number;
  cumulativeBudget: number | null;
};

export type ScenarioResult = {
  months: ScenarioMonth[];
  baselineTotal: number;
  scenarioTotal: number;
  /** Scenario minus the annual budget; null without a budget. */
  variance: number | null;
  /** First month whose cumulative spend passes the annual budget. */
  envelopeExhaustedMonth: string | null;
  /** First month whose cumulative spend runs ahead of budget-to-date. */
  aheadOfBudgetMonth: string | null;
  /** Savings in effect in the final month, after ramps. */
  exitMonthlySaving: number;
};

function monthIndex(month: string): number {
  const [year, value] = month.split("-").map(Number);
  return year * 12 + (value - 1);
}

export function firstProjectedMonth(base: NonNullable<FiscalOutlook["scenarioBase"]>): string {
  return base.months.find((item) => item.status !== "actual")?.month ?? base.months[base.months.length - 1]?.month ?? "";
}

export function computeScenario(
  base: NonNullable<FiscalOutlook["scenarioBase"]>,
  levers: ScenarioLever[],
  budgetMonthly: number | null,
): ScenarioResult {
  const ramp = Math.max(base.savingsRampMonths, 0);
  const active = levers.filter((lever) => lever.enabled && Number.isFinite(lever.monthlySaving) && lever.monthlySaving !== 0);
  const annualBudget = budgetMonthly !== null ? budgetMonthly * 12 : null;
  let cumulativeBaseline = 0;
  let cumulativeScenario = 0;
  let envelopeExhaustedMonth: string | null = null;
  let aheadOfBudgetMonth: string | null = null;
  let exitMonthlySaving = 0;
  const months = base.months.map((item, index) => {
    let saving = 0;
    if (item.status !== "actual") {
      for (const lever of active) {
        const steps = monthIndex(item.month) - monthIndex(lever.startMonth) + 1;
        if (steps < 1) continue;
        saving += lever.monthlySaving * (ramp === 0 ? 1 : Math.min(steps / ramp, 1));
      }
    }
    const scenario = Math.max(item.amount - saving, 0);
    exitMonthlySaving = item.amount - scenario;
    cumulativeBaseline += item.amount;
    cumulativeScenario += scenario;
    const cumulativeBudget = budgetMonthly !== null ? budgetMonthly * (index + 1) : null;
    if (annualBudget !== null && envelopeExhaustedMonth === null && cumulativeScenario > annualBudget) {
      envelopeExhaustedMonth = item.month;
    }
    if (cumulativeBudget !== null && aheadOfBudgetMonth === null && cumulativeScenario > cumulativeBudget) {
      aheadOfBudgetMonth = item.month;
    }
    return {
      month: item.month,
      status: item.status,
      baseline: item.amount,
      scenario: Math.round(scenario * 100) / 100,
      cumulativeBaseline: Math.round(cumulativeBaseline * 100) / 100,
      cumulativeScenario: Math.round(cumulativeScenario * 100) / 100,
      cumulativeBudget,
    };
  });
  return {
    months,
    baselineTotal: Math.round(cumulativeBaseline * 100) / 100,
    scenarioTotal: Math.round(cumulativeScenario * 100) / 100,
    variance: annualBudget !== null ? Math.round((cumulativeScenario - annualBudget) * 100) / 100 : null,
    envelopeExhaustedMonth,
    aheadOfBudgetMonth,
    exitMonthlySaving: Math.round(exitMonthlySaving * 100) / 100,
  };
}

export function monthLabel(month: string | null): string {
  if (!month) return "—";
  const [year, value] = month.split("-").map(Number);
  return new Date(Date.UTC(year, value - 1, 1)).toLocaleString(undefined, { month: "short", year: "numeric", timeZone: "UTC" });
}

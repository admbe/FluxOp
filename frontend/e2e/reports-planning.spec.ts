import { expect, test, type Page } from "@playwright/test";

/**
 * Reports → Financial planning, after it moved into FinancialPlanningReport:
 * the tab renders the fiscal-year outlook, loads its reports once and keeps
 * them across tab switches, and Retry reloads after a failure.
 */

const session = {
  authenticated: true,
  authMode: "local",
  user: { id: "u1", displayName: "Test User", email: "test@example.com", tenantId: "t", roles: ["admin"], claimsSource: "test" },
  permissions: { canRead: true, canManageIntegrations: true, canSyncIntegrations: true },
  authActions: { loginPath: "/login", logoutPath: "/logout" },
};

const outlook = {
  status: "ready",
  fiscalYear: "FY2027",
  fyStartMonth: 7,
  fyStart: "2026-07-01",
  fyEnd: "2027-07-01",
  months: [
    { month: "2026-07", status: "actual", amount: 1000, lower: 1000, upper: 1000, seasonalBasis: false },
    { month: "2026-08", status: "projected", amount: 1100, lower: 900, upper: 1300, seasonalBasis: false },
  ],
  actualToDate: 1000,
  projectedRemainder: { amount: 1100, lower: 900, upper: 1300 },
  fyTotal: 2100,
  fyLower: 1900,
  fyUpper: 2300,
  historyMonths: 14,
  yoyFactor: null,
  backtestMape: 12.5,
  assumptions: { growthPercentMonthly: 0, plannedSavingsMonthly: 0, savingsRampMonths: 3 },
  methodVersion: "test-method-v1",
  reason: "",
  seasonalComparison: null,
  costType: "AmortizedCost",
  currency: "USD",
  budgetMonthly: null,
  fyBudget: null,
  fyVarianceVsBudget: null,
  fyVarianceVsBudgetModelled: null,
  fyVarianceCapped: false,
  fyVarianceCapPercent: 10,
  plannedSavingsMonthly: 0,
  planSavingsApplied: false,
  manualAssumptions: { items: [], monthlyNet: 0, applied: false },
  subscriptionCoverage: { covered: 1, configured: 1, details: [], uncovered: [] },
  groups: [],
  config: {
    fyStartMonth: 7, costType: "AmortizedCost", growthPercentMonthly: 0, includePlannedSavings: false,
    savingsRampMonths: 3, notes: "", updatedBy: "", updatedAt: "",
  },
  limitations: [],
};

const focusAnalytics = {
  available: true,
  period: { start: "2026-08-27", end: "2026-09-26", windowDays: 30 },
  currency: "USD",
  commitment: {
    committedEffectiveCost: 100, onDemandEffectiveCost: 100, coveragePercent: 50,
    commitments: [{ id: "ri-1", name: "ri-1", type: "Reservation", usedCost: 50, unusedCost: 50, utilizationPercent: 50 }],
  },
  pricing: {
    billedCost: 200, effectiveCost: 200, listCost: 0, contractedCost: 0, discountRealized: 0,
    discountPercent: null, pricedSharePercent: 0, byService: [], byPricingCategory: [],
  },
};

const utilization = {
  available: true,
  currency: "USD",
  partialLatestMonth: true,
  months: [
    { month: "2026-07", usedCost: null, unusedCost: null, utilizationPercent: null, committedEffectiveCost: null, onDemandEffectiveCost: null, coveragePercent: null, commitmentCount: 0, hasCharges: false },
    { month: "2026-08", usedCost: 80, unusedCost: 20, utilizationPercent: 80, committedEffectiveCost: 100, onDemandEffectiveCost: 0, coveragePercent: 100, commitmentCount: 1, hasCharges: true },
    { month: "2026-09", usedCost: 50, unusedCost: 50, utilizationPercent: 50, committedEffectiveCost: 100, onDemandEffectiveCost: 100, coveragePercent: 50, commitmentCount: 1, hasCharges: true },
  ],
};

async function mockApi(page: Page, { outlookFailures = 0, commitments = false } = {}) {
  const calls = { outlook: 0 };
  let failuresLeft = outlookFailures;
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace(/^\/api/, "");
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (path === "/session") return json(session);
    if (path === "/intelligence/status") return json({ enabled: false });
    if (path === "/reports/fiscal-outlook") {
      calls.outlook += 1;
      if (failuresLeft > 0) {
        failuresLeft -= 1;
        return json({ detail: "Outlook store unavailable" }, 503);
      }
      return json(outlook);
    }
    if (commitments && path === "/reports/focus-analytics") return json(focusAnalytics);
    if (commitments && path === "/reports/commitment-utilization") return json(utilization);
    // Executive summary, budgets, unit economics, FOCUS analytics and other
    // tabs' reports: fail so each takes its own empty or error path.
    return json({ detail: "not mocked" }, 503);
  });
  return calls;
}

test.describe("Reports financial planning tab", () => {
  test("renders the outlook and keeps it across tab switches without reloading", async ({ page }) => {
    const calls = await mockApi(page);
    await page.goto("/#/reports?tab=planning");
    await expect(page.getByRole("heading", { name: "Fiscal-year outlook — FY2027" })).toBeVisible();
    await expect(page.getByText("test-method-v1 · 14 months of history")).toBeVisible();
    expect(calls.outlook).toBe(1);

    await page.getByRole("tab", { name: "Geography" }).click();
    await expect(page.getByRole("heading", { name: "Fiscal-year outlook — FY2027" })).toBeHidden();
    await page.getByRole("tab", { name: "Financial planning" }).click();
    await expect(page.getByRole("heading", { name: "Fiscal-year outlook — FY2027" })).toBeVisible();
    expect(calls.outlook).toBe(1);
  });

  test("a failed outlook shows Retry, and Retry loads it", async ({ page }) => {
    const calls = await mockApi(page, { outlookFailures: 1 });
    await page.goto("/#/reports?tab=planning");
    await expect(page.getByText("Outlook store unavailable")).toBeVisible();
    await page.getByRole("button", { name: "Retry" }).click();
    await expect(page.getByRole("heading", { name: "Fiscal-year outlook — FY2027" })).toBeVisible();
    expect(calls.outlook).toBe(2);
  });

  test("commitment utilization by month renders from the trend endpoint", async ({ page }) => {
    await mockApi(page, { commitments: true });
    await page.goto("/#/reports?tab=planning");
    await expect(page.getByRole("heading", { name: "Commitments and pricing" })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Commitment utilization by month" })).toBeVisible();
    await expect(page.getByText("The latest month is in progress.")).toBeVisible();
  });

  test("the assumptions editor opens for an admin", async ({ page }) => {
    await mockApi(page);
    await page.goto("/#/reports?tab=planning");
    await page.getByRole("button", { name: "Assumptions" }).click();
    await expect(page.getByText("Planning assumptions")).toBeVisible();
    await expect(page.getByRole("button", { name: "+ Add assumption" })).toBeVisible();
  });
});

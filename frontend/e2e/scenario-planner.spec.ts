import { expect, test, type Page } from "@playwright/test";

/**
 * Reports → Financial planning → Scenario planner (F5): levers from the
 * outlook's scenarioBase switch on and off, what-if levers can be added and
 * removed, and the verdict names the month the budget envelope runs out.
 *
 * Numbers: FY Jul 2026–Jun 2027, $1,000 every month (2 actual, 10 projected),
 * a $950/month budget ($11,400 a year), no ramp so the arithmetic is exact.
 */

const session = {
  authenticated: true, authMode: "local",
  user: { id: "u1", displayName: "Test User", email: "test@example.com", tenantId: "t", roles: [], claimsSource: "test" },
  permissions: { canRead: true, canManageIntegrations: false, canSyncIntegrations: false },
  authActions: { loginPath: "/login", logoutPath: "/logout" },
};

const monthsList = ["2026-07", "2026-08", "2026-09", "2026-10", "2026-11", "2026-12", "2027-01", "2027-02", "2027-03", "2027-04", "2027-05", "2027-06"];
const baseMonths = monthsList.map((month, index) => ({ month, status: index < 2 ? "actual" : "projected", amount: 1000 }));

const outlook = {
  status: "ready", fiscalYear: "FY2027", fyStartMonth: 7, fyStart: "2026-07-01", fyEnd: "2027-07-01",
  months: baseMonths.map((item) => ({ ...item, amount: item.status === "actual" ? 1000 : 900, lower: 800, upper: 1000, seasonalBasis: false })),
  actualToDate: 2000, projectedRemainder: { amount: 9000, lower: 8000, upper: 10000 },
  fyTotal: 11000, fyLower: 10000, fyUpper: 12000, historyMonths: 14, yoyFactor: null, backtestMape: 10,
  assumptions: { growthPercentMonthly: 0, plannedSavingsMonthly: 100, savingsRampMonths: 0 },
  methodVersion: "test-method-v1", reason: "", seasonalComparison: null, costType: "AmortizedCost", currency: "USD",
  budgetMonthly: 950, fyBudget: 11400, fyVarianceVsBudget: -400, fyVarianceVsBudgetModelled: -400, fyVarianceCapped: false, fyVarianceCapPercent: 10,
  plannedSavingsMonthly: 200, planSavingsApplied: false,
  manualAssumptions: { items: [], monthlyNet: 100, applied: true },
  scenarioBase: {
    months: baseMonths,
    savingsRampMonths: 0,
    levers: [
      { id: "rightsizing-board", label: "Right-sizing plan (primary board)", monthlySaving: 200, enabled: false, source: "board" },
      { id: "assumption:a1", label: "Decommission wave 2", monthlySaving: 100, enabled: true, source: "assumption" },
      { id: "assumption:a2", label: "New security tooling", monthlySaving: -50, enabled: false, source: "assumption" },
    ],
  },
  subscriptionCoverage: { covered: 1, configured: 1, details: [], uncovered: [] },
  groups: [],
  config: { fyStartMonth: 7, costType: "AmortizedCost", growthPercentMonthly: 0, includePlannedSavings: false, savingsRampMonths: 0, notes: "", updatedBy: "", updatedAt: "" },
  limitations: [],
};

async function mockApi(page: Page) {
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname.replace(/^\/api/, "");
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (path === "/session") return json(session);
    if (path === "/intelligence/status") return json({ enabled: false });
    if (path === "/reports/fiscal-outlook") return json(outlook);
    return json({ detail: "not mocked" }, 503);
  });
}

test("levers change the scenario total and the month the envelope runs out", async ({ page }) => {
  await mockApi(page);
  await page.goto("/#/reports?tab=planning");
  const planner = page.getByRole("region", { name: "Scenario planner" });
  await expect(planner).toBeVisible();
  const summary = planner.getByRole("status");

  // Decommission ($100 x 10 projected months) is on by default.
  await expect(summary).toContainText("Before levers$12,000");
  await expect(summary).toContainText("This scenario$11,000");
  await expect(planner).toContainText("Stays within the $11,400 envelope, finishing at 96% of it.");

  // Without it, $1,000 a month passes $11,400 in the twelfth month.
  await planner.getByRole("checkbox", { name: "Decommission wave 2" }).uncheck();
  await expect(summary).toContainText("This scenario$12,000");
  await expect(summary).toContainText("+$600");
  await expect(planner).toContainText("The $11,400 envelope runs out in Jun 2027.");

  // A cost lever adds: +$50 x 10 months.
  await planner.getByRole("checkbox", { name: "New security tooling" }).check();
  await expect(summary).toContainText("This scenario$12,500");
  await planner.getByRole("checkbox", { name: "New security tooling" }).uncheck();

  // A what-if lever from January: $300 x 6 months.
  await planner.getByLabel("What-if lever name").fill("Dev shutdown nights");
  await planner.getByLabel("What-if monthly saving").fill("300");
  await planner.getByLabel("What-if start month").selectOption("2027-01");
  await planner.getByRole("button", { name: "Add" }).click();
  await expect(summary).toContainText("This scenario$10,200");
  await expect(planner).toContainText("Stays within the $11,400 envelope");

  // Moving its start to April leaves 3 months: $11,100.
  await planner.getByLabel("Dev shutdown nights start month").selectOption("2027-04");
  await expect(summary).toContainText("This scenario$11,100");

  await planner.getByRole("button", { name: "Remove Dev shutdown nights" }).click();
  await expect(summary).toContainText("This scenario$12,000");
});

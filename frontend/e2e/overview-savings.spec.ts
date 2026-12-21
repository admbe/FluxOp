import { expect, test, type Page } from "@playwright/test";

/**
 * Overview savings: realized savings by month (FOCUS negotiated + commitment
 * discounts with the effective savings rate) and the recommendation pipeline,
 * loaded from /api/overview/savings after the overview. Also the cost card on
 * the 1st and 2nd, when it shows the latest finalized month-to-date.
 */

const session = {
  authenticated: true,
  authMode: "local",
  user: { id: "u1", displayName: "Test User", email: "test@example.com", tenantId: "t", roles: ["admin"], claimsSource: "test" },
  permissions: { canRead: true, canManageIntegrations: true, canSyncIntegrations: true },
  authActions: { loginPath: "/login", logoutPath: "/logout" },
};

const overview = {
  summary: {
    resourceCount: 12, subscriptionCount: 1, regionCount: 1, tagCoveragePercent: 50, costCoverageCount: 1,
    estimatedM2DCost: 100, utilizationCoverageCount: 0, averageUtilizationPercent: null, opportunityCount: 4,
    acknowledgedOpportunityCount: 0, estimatedMonthlySavings: 9000, valuedOpportunityCount: 4, monthlyGrossSavings: 12000,
    monthlyRiskAdjustedSavings: 9000, skuValuedOpportunityCount: 0, costAnomalyCount: 0, costAnomalyIncrease: 0,
    costAnomalyCurrency: "USD", costAnomalyEvaluationDate: null,
  },
  periodComparison: null,
  finalizedMonthComparison: {
    mtdActual: 290000, priorMtdActual: 300000, deltaPercent: -3.3,
    mtdStart: "2026-09-01", mtdEnd: "2026-09-29", priorStart: "2026-08-01", priorEnd: "2026-08-29",
  },
  resourcesByType: [], resourcesByRegion: [], costByType: [], costBySubscription: [],
  commitmentCoverage: {
    status: "not_connected", eligibleCost: 0, coveredCost: 0, eligibleOnDemandCost: 0, coveragePercent: null,
    unknownEligibilityCost: 0, currency: "USD", periodStart: null, periodEnd: null, method: "",
  },
  commitmentCostMix: [], utilizationDistribution: [], telemetryCoverage: [], opportunitiesBySource: [],
  opportunitiesByKind: [], inventoryHistory: [], dailyCostTrend: [], latestSync: null, sourceFreshness: [],
  costDataStatus: { asOf: "2026-09-26T00:00:00Z", configuredSubscriptions: 1, datasets: [], source: "", warning: "" },
};

const month = (key: string, commitment: number | null, negotiated: number | null, esr: number | null, partial = false) => ({
  month: key,
  commitmentSavings: commitment,
  negotiatedDiscount: negotiated,
  totalSavings: commitment == null && negotiated == null ? null : (commitment ?? 0) + (negotiated ?? 0),
  esrPercent: esr,
  usageSpend: 300000,
  hasCharges: true,
  partial,
});

const savings = {
  trend: {
    available: true,
    currency: "USD",
    currencyCount: 1,
    months: [
      month("2026-07", 30000, 8000, 11.2),
      month("2026-08", 40000, 8000, 13.8),
      month("2026-09", 48000, 12000, 16.7),
      month("2026-10", 2000, 400, 15.9, true),
    ],
  },
  pipeline: {
    acceptedMonthly: 6000, acceptedCount: 3, implementedMonthly: 4000, implementedCount: 2,
    realizedMonthly: 3100, measuredCount: 2,
  },
};

async function mockApi(page: Page, savingsBody: unknown = savings) {
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname.replace(/^\/api/, "");
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (path === "/session") return json(session);
    if (path === "/intelligence/status") return json({ enabled: false });
    if (path === "/overview") return json(overview);
    if (path === "/overview/savings") return json(savingsBody);
    return json({ detail: "not mocked" }, 503);
  });
}

test("the overview charts realized savings and the savings pipeline", async ({ page }) => {
  await mockApi(page);
  await page.goto("/#/overview");
  const realized = page.locator(".chart-card", { has: page.getByRole("heading", { name: "Realized savings" }) });
  // September is the latest complete month; October is in progress.
  await expect(realized).toContainText("Saved in September 2026");
  await expect(realized).toContainText("$60,000");
  await expect(realized).toContainText("▲ 25.0% vs Aug '26");
  await expect(realized).toContainText("16.7%");
  await expect(realized).toContainText("Saved over 3 complete months");
  await expect(realized).toContainText("$146,000");
  await expect(realized).toContainText("Month in progress.");

  const pipeline = page.locator(".chart-card", { has: page.getByRole("heading", { name: "Savings pipeline" }) });
  await expect(pipeline.locator(".recharts-bar-rectangle")).toHaveCount(4);
  await expect(pipeline).toContainText("Realized");
});

test("without priced FOCUS charges the savings chart says so", async ({ page }) => {
  await mockApi(page, { ...savings, trend: { available: false } });
  await page.goto("/#/overview");
  await expect(page.getByText("No priced FOCUS charges yet")).toBeVisible();
  await expect(page.getByRole("heading", { name: "Savings pipeline" })).toBeVisible();
});

test("on the 1st the cost card shows the latest finalized month-to-date with its dates", async ({ page }) => {
  await mockApi(page);
  await page.goto("/#/overview");
  await expect(page.getByText("Actual cost (Sep 1 – Sep 29)")).toBeVisible();
  await expect(page.getByText("Aug 1 – Aug 29")).toBeVisible();
  await expect(page.getByText("▼ 3.3%")).toBeVisible();
});

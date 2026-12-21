import { expect, test, type Page } from "@playwright/test";

/**
 * Overview "since your last visit": hidden on a first visit; on a return
 * visit it states when, the window it used, and the counts, and each count
 * opens its page at that window.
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
    estimatedM2DCost: 100, utilizationCoverageCount: 0, averageUtilizationPercent: null, opportunityCount: 0,
    acknowledgedOpportunityCount: 0, estimatedMonthlySavings: 0, valuedOpportunityCount: 0, monthlyGrossSavings: 0,
    monthlyRiskAdjustedSavings: 0, skuValuedOpportunityCount: 0, costAnomalyCount: 0, costAnomalyIncrease: 0,
    costAnomalyCurrency: "USD", costAnomalyEvaluationDate: null,
  },
  periodComparison: null,
  resourcesByType: [], resourcesByRegion: [], costByType: [], costBySubscription: [],
  commitmentCoverage: {
    status: "not_connected", eligibleCost: 0, coveredCost: 0, eligibleOnDemandCost: 0, coveragePercent: null,
    unknownEligibilityCost: 0, currency: "USD", periodStart: null, periodEnd: null, method: "",
  },
  commitmentCostMix: [], utilizationDistribution: [], telemetryCoverage: [], opportunitiesBySource: [],
  opportunitiesByKind: [], inventoryHistory: [], dailyCostTrend: [], latestSync: null, sourceFreshness: [],
  costDataStatus: { asOf: "2026-09-26T00:00:00Z", configuredSubscriptions: 1, datasets: [], source: "", warning: "" },
};

async function mockApi(page: Page, seen: URL[]) {
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    seen.push(url);
    const path = url.pathname.replace(/^\/api/, "");
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (path === "/session") return json(session);
    if (path === "/intelligence/status") return json({ enabled: false });
    if (path === "/overview") return json(overview);
    if (path === "/changes") return json({ items: [], total: 12, limit: 1, offset: 0, facets: { changeTypes: [], subscriptions: [], resourceGroups: [] } });
    if (path === "/cost/anomalies") return json({ items: [], total: 1, limit: 1, offset: 0, facets: { costTypes: [], scopeTypes: [], subscriptions: [], services: [], severities: [] } });
    return json({ detail: "not mocked" }, 503);
  });
}

test("a first visit shows no since-last-visit line", async ({ page }) => {
  await mockApi(page, []);
  await page.goto("/#/overview");
  await expect(page.getByRole("heading", { name: "Cloud overview" })).toBeVisible();
  await expect(page.getByText("You were last here")).toHaveCount(0);
});

test("a return visit three days later reads the 7-day window and links to it", async ({ page }) => {
  const threeDaysAgo = new Date(Date.now() - 3 * 86_400_000 + 60_000).toISOString();
  await page.addInitScript((value) => {
    // Only a new browser session reads localStorage; keep the seed in place.
    if (!window.sessionStorage.getItem("flux-previous-visit")) window.localStorage.setItem("flux-last-seen", value);
  }, threeDaysAgo);
  const seen: URL[] = [];
  await mockApi(page, seen);
  await page.goto("/#/overview");
  await expect(page.getByText(/You were last here .*In the last 7 days:/)).toBeVisible();
  await expect(page.getByRole("button", { name: "12 inventory changes" })).toBeVisible();
  await expect(page.getByRole("button", { name: "1 cost anomaly" })).toBeVisible();
  const changesCall = seen.find((url) => url.pathname.endsWith("/changes"));
  expect(changesCall?.searchParams.get("windowDays")).toBe("7");

  await page.getByRole("button", { name: "12 inventory changes" }).click();
  await expect(page).toHaveURL(/#\/changes\?(.*&)?windowDays=7/);
  await expect(page.getByRole("combobox", { name: "Change window" })).toHaveValue("7");
});

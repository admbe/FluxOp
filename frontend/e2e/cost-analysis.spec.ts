import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";

import { costPlot, readAnalysis } from "../src/pages/costAnalysisModel";
import type { CostReport } from "../src/types";

const session = {
  authenticated: true, authMode: "local",
  user: { id: "u1", displayName: "Test User", email: "test@example.com", tenantId: "t", roles: [], claimsSource: "test" },
  permissions: { canRead: true, canManageIntegrations: false, canSyncIntegrations: false },
  authActions: { loginPath: "/login", logoutPath: "/logout" },
};
const report: CostReport = {
  period: { start: "2026-10-01", end: "2026-10-09", availableStart: "2026-01-01", availableEnd: "2026-10-09", previousStart: "2026-09-22", previousEnd: "2026-09-30" },
  summary: { costType: "ActualCost", currency: "USD", currencyCount: 2, totalCost: 6414.6, previousCost: 6120, changeAmount: 294.6, changePercent: 4.8, averageDailyCost: 712.73, resourceCount: 24, taggedResourceCount: 20, untaggedCost: 200 },
  costTypeComparison: { ActualCost: 6414.6 }, topMovers: { subscriptions: [], services: [], resources: [] },
  daily: Array.from({ length: 9 }, (_, i) => ({ date: `2026-10-${String(i + 1).padStart(2, "0")}`, amount: 712.733333333, cumulative: 6414.6 * (i + 1) / 9 })),
  bySubscription: [{ id: "one", name: "prod-eu-iaas-sub", value: 6414.6 }],
  byService: [{ name: "Virtual Machines", value: 2871.73 }, { name: "Storage", value: 2319.88 }, { name: "Backup", value: 791.33 }, { name: "Azure Site Recovery", value: 158.2 }, { name: "Virtual Network", value: 156.47 }],
  byRegion: [{ name: "westeurope", value: 5675.98 }, { name: "northeurope", value: 737.84 }, { name: "global", value: 0.78 }],
  byResourceGroup: [{ name: "prod-internal-westeurope-rg", value: 2924.73 }, { name: "prod-legacy-westeurope-rg", value: 2267.05 }, { name: "prod-asr-northeurope-rg", value: 820.03 }],
  inventory: [], resources: [{ resourceId: "/subscriptions/one/resourcegroups/rg/providers/test/vm-one", resourceName: "vm-one", resourceType: "test/vm", resourceGroup: "rg", region: "westeurope", subscriptionId: "one", cost: 4000 }],
  forecast: { status: "ready", historyDays: 120, points: Array.from({ length: 24 }, (_, i) => ({ date: `2026-10-${String(i + 8).padStart(2, "0")}`, amount: 736.29272727, lower: 600, upper: 850, baselinePoints: 8 })), forecastTotal: 17671, lowerTotal: 14400, upperTotal: 20400, backtestMape: 12, backtestPoints: 8, latencyDays: 2, dataThrough: "2026-10-07", monthly: [], methodVersion: "weekday-v1", reason: "Weekday baseline from finalized history." },
  budgetVariance: { status: "blocked_missing_targets", variance: null, reason: "No approved budget target is configured for this view." },
  dataCoverage: { configuredScopes: 2, availableScopes: 1, completeScopes: 1, complete: false, scopes: [{ id: "one", name: "prod-eu-iaas-sub", available: true, complete: true, status: "succeeded", retainedLastGood: false, statusCode: null, message: "", availableStart: "2026-01-01", availableEnd: "2026-10-09", rowCount: 100, observedAt: null }, { id: "two", name: "dev-platform-sub", available: false, complete: false, status: "not_collected", retainedLastGood: false, statusCode: null, message: "Awaiting collection", availableStart: null, availableEnd: null, rowCount: 0, observedAt: null }] },
  facets: { currencies: ["USD", "EUR"], subscriptions: [{ id: "one", name: "prod-eu-iaas-sub" }, { id: "two", name: "dev-platform-sub" }], services: ["Virtual Machines", "Storage", "Backup"] },
  lineage: { source: "daily_cost_history", grain: "Daily", toolkitReference: "", limitations: [] },
};

async function mockApi(page: Page) {
  const calls: URLSearchParams[] = [];
  await page.route("**/api/**", async route => {
    const url = new URL(route.request().url());
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (url.pathname === "/api/session") return json(session);
    if (url.pathname === "/api/intelligence/status") return json({ enabled: false });
    if (url.pathname === "/api/reports/cost") {
      calls.push(url.searchParams);
      const data = structuredClone(report);
      if (url.searchParams.get("groupBy")) data.groupedDaily = data.daily.map(point => ({ date: point.date, id: "item:Storage", name: "Storage", amount: point.amount }));
      return json(data);
    }
    if (url.pathname === "/api/alerts") return json({ items: [] });
    return json({ detail: "Not mocked" }, 503);
  });
  return calls;
}
const url = "/#/cost-analysis?from=2026-10-01&to=2026-10-31&currency=USD";

test("forecast joins after actuals without double counting latency overlap", () => {
  const state = readAnalysis(new URLSearchParams("from=2026-10-01&to=2026-10-31"));
  const plot = costPlot(report, state);
  expect(plot.projected).toBeCloseTo(22613.04, 2);
  expect(plot.rows.find(r => r.date === "2026-10-08")?.forecast).toBeUndefined();
  expect(plot.rows.find(r => r.date === "2026-10-09")?.forecast).toBe(6414.6);
  expect(plot.rows.find(r => r.date === "2026-10-10")?.actual).toBeNull();
  expect(costPlot({ ...report, forecast: { ...report.forecast, points: report.forecast.points.slice(0, 10) } }, state).projected).toBeNull();
});

test("scope, presets, drilldown and saved views survive reload", async ({ page }) => {
  const calls = await mockApi(page);
  await page.goto(url);
  await expect(page.getByTestId("analysis-total")).toHaveText("$6,414.60");
  await expect(page.getByTestId("analysis-forecast")).toHaveText("$22,613.04");
  await page.locator(".ca-scope summary").click();
  await page.getByRole("checkbox", { name: /prod-eu-iaas-sub/ }).check();
  await page.getByRole("checkbox", { name: /dev-platform-sub/ }).check();
  await expect.poll(() => calls.at(-1)?.getAll("subscriptionIds")).toEqual(["one", "two"]);
  await page.locator(".ca-scope summary").click();
  await page.getByRole("button", { name: "Cost by service", exact: true }).click();
  await expect.poll(() => calls.at(-1)?.get("groupBy")).toBe("service");
  await page.locator(".ca-breakdown").first().getByRole("button", { name: /Storage/ }).click();
  await expect.poll(() => calls.at(-1)?.get("serviceName")).toBe("Storage");
  await page.getByRole("button", { name: "Save view", exact: true }).click();
  await page.getByRole("textbox", { name: "View name" }).fill("Storage estate");
  await page.getByRole("dialog").getByRole("button", { name: "Save view", exact: true }).click();
  await page.reload();
  await expect(page.getByLabel("Group by", { exact: true })).toHaveValue("service");
  await expect.poll(() => calls.at(-1)?.get("serviceName")).toBe("Storage");
  await page.getByRole("button", { name: "Clear filters", exact: true }).click();
  await page.getByLabel("Saved views", { exact: true }).selectOption("Storage estate");
  await expect.poll(() => calls.at(-1)?.get("serviceName")).toBe("Storage");
});

test("resource table, CSV, missing data and responsive layout", async ({ page }) => {
  await mockApi(page);
  await page.setViewportSize({ width: 1440, height: 1100 });
  await page.goto(url);
  await expect(page.getByTestId("analysis-total")).toBeVisible();
  await page.screenshot({ path: "../../assessment/cost-analysis-preview.png", fullPage: true });
  await page.getByRole("button", { name: "Cost by resource", exact: true }).click();
  await expect(page.getByRole("button", { name: "vm-one", exact: true })).toBeVisible();
  const downloadPromise = page.waitForEvent("download");
  await page.getByRole("button", { name: "Download CSV" }).click();
  expect((await downloadPromise).suggestedFilename()).toContain("flux-cost-analysis");
  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBeTruthy();
  await page.getByLabel("Start date", { exact: true }).fill("2026-11-01");
  await expect(page.getByRole("alert").filter({ hasText: "Choose a start" })).toBeVisible();
  await expect(page.getByTestId("analysis-total")).toHaveCount(0);
});

test("API errors have retry and cannot leave previous totals under a new scope", async ({ page }) => {
  await mockApi(page);
  await page.goto(url);
  await expect(page.getByTestId("analysis-total")).toBeVisible();
  await page.route("**/api/reports/cost?**", route => route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ detail: "Cost snapshot unavailable" }) }));
  await page.getByLabel("Currency", { exact: true }).selectOption("EUR");
  await expect(page.getByTestId("analysis-total")).toHaveCount(0);
  await expect(page.getByText("Cost snapshot unavailable", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: /retry/i })).toBeVisible();
});

test("selected scope and amortized basis carry to Ask Flux and reload", async ({ page }) => {
  await mockApi(page);
  await page.route("**/api/intelligence/status", route => route.fulfill({ contentType: "application/json", body: JSON.stringify({ configured: true }) }));
  await page.goto(url + "&scope=one&serviceName=Storage");
  await expect(page.getByTestId("analysis-total")).toBeVisible();
  await page.getByLabel("Cost basis", { exact: true }).selectOption("AmortizedCost");
  await expect.poll(() => page.url()).toContain("basis=AmortizedCost");
  await page.reload();
  await expect(page.getByLabel("Cost basis", { exact: true })).toHaveValue("AmortizedCost");
  await page.getByRole("button", { name: "Open Ask Flux", exact: true }).click();
  await expect(page.getByRole("group", { name: "Assistant grounding" })).toContainText("Scope: 1 subscription");
  await expect(page.getByRole("group", { name: "Assistant grounding" })).toContainText("2026-10-01 to 2026-10-31");
  await page.getByRole("textbox", { name: "Ask Flux a question", exact: true }).fill("Explain this cost view");
  const sending = page.waitForRequest("**/api/intelligence/chat/stream");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  const payload = (await sending).postDataJSON();
  expect(payload.context).toMatchObject({ page: "cost-analysis", promptSource: "typed", filters: { scope: "one", dateRange: "2026-10-01..2026-10-31", currency: "USD", serviceName: "Storage" } });
});

for (const theme of ["light", "dark"]) {
  test(`cost analysis is accessible with data (${theme})`, async ({ page }) => {
    await page.addInitScript(value => {
      localStorage.setItem("flux-theme", value);
      localStorage.setItem("flux-theme-version", "2");
    }, theme);
    await mockApi(page);
    await page.goto(url);
    await expect(page.getByTestId("analysis-total")).toBeVisible();
    const result = await new AxeBuilder({ page }).include(".cost-analysis-page").withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze();
    expect(result.violations).toEqual([]);
  });
}

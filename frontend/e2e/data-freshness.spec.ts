import { expect, test, type Page } from "@playwright/test";

/**
 * Header "Data as of" chip → per-source freshness panel (E1). The chip
 * counts sources that are not current; the panel lists every source, says
 * why a stale one is stale, and offers administrators the pipeline status.
 * Other API calls fail, so only the shell and the overview feed matter.
 */

const now = Date.now();
const hoursAgo = (hours: number) => new Date(now - hours * 3_600_000).toISOString();

const sources = [
  { source: "azure_resource_graph", label: "Azure inventory", observedAt: hoursAgo(1), rowCount: 900, stale: false, ageHours: 1, staleAfterHours: 6, health: "healthy", schedule: "Every 2 hours" },
  {
    source: "cost_management", label: "Cost Management", observedAt: hoursAgo(50), rowCount: 400, stale: true, ageHours: 50, staleAfterHours: 36, health: "stale", schedule: "Daily",
    lastAttemptStatus: "failed", lastAttemptMessage: "Cost export throttled (429) for 3 scopes.", retainedLastGood: true, scopeTotal: 12, scopeSucceeded: 9,
  },
];

async function mockApi(page: Page, { admin }: { admin: boolean }) {
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname.replace(/^\/api/, "");
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (path === "/session") {
      return json({
        authenticated: true, authMode: "local",
        user: { id: "u", displayName: "Test", email: "t@example.com", tenantId: "t", roles: [], claimsSource: "test" },
        permissions: { canRead: true, canManageIntegrations: admin, canSyncIntegrations: false },
        authActions: { loginPath: "/l", logoutPath: "/o" },
        dataCurrency: { mode: "snapshot", snapshotVersion: 42, latestVersion: 42, generatedAt: hoursAgo(2) },
      });
    }
    if (path === "/overview") return json({ sourceFreshness: sources });
    if (path === "/intelligence/status") return json({ enabled: false });
    return json({ detail: "not mocked" }, 503);
  });
}

test("the data chip counts stale sources and opens a panel that explains them", async ({ page }) => {
  await mockApi(page, { admin: false });
  await page.goto("/#/inventory");
  const chip = page.getByRole("button", { name: /Data as of/ });
  await expect(chip).toContainText("1 need attention");
  await expect(chip).toHaveAttribute("aria-expanded", "false");

  await chip.click();
  const panel = page.getByRole("region", { name: "Data sources" });
  await expect(panel).toBeVisible();
  await expect(panel).toContainText("1 of 2 sources are not current.");
  await expect(panel).toContainText("Snapshot v42");
  // Stale sources first, each with its reason and scope progress.
  const items = panel.getByRole("listitem");
  await expect(items.first()).toContainText("Cost Management");
  await expect(items.first()).toContainText("Stale");
  await expect(items.first()).toContainText("Cost export throttled (429) for 3 scopes.");
  await expect(items.first()).toContainText("Showing the last good data.");
  await expect(items.first()).toContainText("9 of 12 scopes succeeded.");
  await expect(items.nth(1)).toContainText("Azure inventory");
  await expect(items.nth(1)).toContainText("Current");
  await expect(panel.getByRole("button", { name: "Open pipeline status" })).toHaveCount(0);

  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  await expect(chip).toBeFocused();
});

test("administrators can jump from the panel to the pipeline status", async ({ page }) => {
  await mockApi(page, { admin: true });
  await page.goto("/#/inventory");
  await page.getByRole("button", { name: /Data as of/ }).click();
  await page.getByRole("region", { name: "Data sources" }).getByRole("button", { name: "Open pipeline status" }).click();
  await expect(page).toHaveURL(/#\/integrations/);
  await expect(page.getByRole("region", { name: "Data sources" })).toHaveCount(0);
});

import { expect, test, type Page } from "@playwright/test";

/**
 * Header alert bell (F12): counts unread alerts from GET /api/alerts, lists
 * them with their reason, remembers "read" per browser by alert id, and
 * brings an alert back when its id (its content) changes.
 */

const session = {
  authenticated: true, authMode: "local",
  user: { id: "u", displayName: "Test", email: "t@example.com", tenantId: "t", roles: [], claimsSource: "test" },
  permissions: { canRead: true, canManageIntegrations: false, canSyncIntegrations: false },
  authActions: { loginPath: "/l", logoutPath: "/o" },
};

const anomalies = {
  id: "anomalies:abc", kind: "anomaly", severity: "high", title: "2 new cost anomalies in the last 7 days",
  detail: "Largest: vm-a +$900 a day. 1 high, 1 medium, not yet reviewed.", href: "#/cost-anomalies?windowDays=7", observedAt: null,
};
const budget = {
  id: "budget:us:715", kind: "budget", severity: "medium", title: "US projected $715,000 over budget",
  detail: "Budget $785,000, projected $1,500,000.", href: "#/reports?tab=planning", observedAt: null,
};

async function mockApi(page: Page, payload: { alerts: unknown[]; errors?: string[] }) {
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname.replace(/^\/api/, "");
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (path === "/session") return json(session);
    if (path === "/alerts") return json({ generatedAt: new Date().toISOString(), errors: [], ...payload });
    if (path === "/intelligence/status") return json({ enabled: false });
    return json({ detail: "not mocked" }, 503);
  });
}

test("the bell counts unread alerts, lists them, and Mark all read clears the count", async ({ page }) => {
  await mockApi(page, { alerts: [anomalies, budget], errors: ["sources: RuntimeError"] });
  await page.goto("/#/inventory");
  const bell = page.getByRole("button", { name: "Alerts: 2 unread" });
  await expect(bell).toBeVisible();

  await bell.click();
  const panel = page.getByRole("region", { name: "Alerts" });
  await expect(panel.getByRole("listitem")).toHaveCount(2);
  await expect(panel).toContainText("Largest: vm-a +$900 a day.");
  await expect(panel).toContainText("Some checks could not run: sources: RuntimeError.");
  await expect(panel.getByRole("link", { name: /US projected/ })).toHaveAttribute("href", "#/reports?tab=planning");

  await panel.getByRole("button", { name: "Mark all read" }).click();
  await expect(page.getByRole("button", { name: "Alerts", exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);

  // Read state survives a reload.
  await page.reload();
  await expect(page.getByRole("button", { name: "Alerts", exact: true })).toBeVisible();
});

test("an alert whose content changed comes back unread, and a link marks it read", async ({ page }) => {
  await page.addInitScript(() => window.localStorage.setItem("flux-alerts-read", JSON.stringify(["anomalies:abc", "budget:us:715"])));
  await mockApi(page, { alerts: [{ ...anomalies, id: "anomalies:def", title: "3 new cost anomalies in the last 7 days" }, budget] });
  await page.goto("/#/inventory");
  const bell = page.getByRole("button", { name: "Alerts: 1 unread" });
  await expect(bell).toBeVisible();
  await bell.click();
  await page.getByRole("region", { name: "Alerts" }).getByRole("link", { name: /3 new cost anomalies/ }).click();
  await expect(page).toHaveURL(/#\/cost-anomalies\?windowDays=7/);
  await expect(page.getByRole("button", { name: "Alerts", exact: true })).toBeVisible();
});

test("with nothing to report the panel says so", async ({ page }) => {
  await mockApi(page, { alerts: [] });
  await page.goto("/#/inventory");
  await page.getByRole("button", { name: "Alerts", exact: true }).click();
  await expect(page.getByRole("region", { name: "Alerts" })).toContainText("Nothing needs attention.");
});

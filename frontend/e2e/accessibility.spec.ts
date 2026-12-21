import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";

/**
 * Automated WCAG 2.1 A/AA check (axe-core) over the main pages in both
 * themes. Backend calls are left unmocked (503) apart from the session, so
 * each page is checked in its shell, header, filters and error/empty states;
 * pages with data-heavy content keep their own specs. Serious and critical
 * violations fail the build.
 */

const session = {
  authenticated: true,
  authMode: "local",
  user: { id: "u1", displayName: "Test User", email: "test@example.com", tenantId: "t", roles: ["admin"], claimsSource: "test" },
  permissions: { canRead: true, canManageIntegrations: true, canSyncIntegrations: true },
  authActions: { loginPath: "/login", logoutPath: "/logout" },
};

async function mockApi(page: Page) {
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname.replace(/^\/api/, "");
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (path === "/session") return json(session);
    if (path === "/intelligence/status") return json({ enabled: false });
    return json({ detail: "not mocked" }, 503);
  });
}

const PAGES = [
  "overview", "inventory", "changes", "cost-anomalies", "reports", "opportunities",
  "rightsizing", "commitments", "integrations", "analytics", "watch", "avd",
];

for (const theme of ["light", "dark"] as const) {
  for (const name of PAGES) {
    test(`${name} has no serious WCAG A/AA violations (${theme})`, async ({ page }) => {
      await page.addInitScript((value) => {
        try {
          window.localStorage.setItem("flux-theme", value);
          window.localStorage.setItem("flux-theme-version", "2");
        } catch { /* storage unavailable: default theme */ }
      }, theme);
      await mockApi(page);
      await page.goto(`/#/${name}`);
      await expect(page.locator("main, [role=main]").first()).toBeVisible();
      await page.waitForLoadState("networkidle");
      const result = await new AxeBuilder({ page })
        .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"])
        .analyze();
      const blocking = result.violations.filter((item) => item.impact === "serious" || item.impact === "critical");
      const summary = blocking.map((item) => `${item.impact} ${item.id}: ${item.nodes.slice(0, 3).map((node) => node.target.join(" ")).join(" | ")}`);
      expect(summary, summary.join("\n")).toEqual([]);
    });
  }
}

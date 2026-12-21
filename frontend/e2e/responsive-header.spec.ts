import { expect, test } from "@playwright/test";

/**
 * D7: the header after the palette, freshness chip and alert bell joined it.
 * At phone and tablet widths the page must not scroll sideways, and the new
 * controls must stay reachable.
 */

const session = {
  authenticated: true, authMode: "local",
  user: { id: "u1", displayName: "Test User", email: "test@example.com", tenantId: "t", roles: [], claimsSource: "test" },
  permissions: { canRead: true, canManageIntegrations: true, canSyncIntegrations: false },
  authActions: { loginPath: "/login", logoutPath: "/logout" },
  dataCurrency: { mode: "snapshot", snapshotVersion: 572, latestVersion: 572, generatedAt: new Date(Date.now() - 3_600_000).toISOString() },
  build: { version: "2.0.0", commit: "92465b5" },
};

const sources = [
  { source: "cost", label: "Cost Management", observedAt: new Date(Date.now() - 50 * 3_600_000).toISOString(), rowCount: 1, stale: true, ageHours: 50, staleAfterHours: 36, health: "stale", schedule: "Daily", lastAttemptMessage: "Throttled (429)" },
];

for (const width of [390, 768]) {
  test(`no sideways scroll and reachable header controls at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await page.route("**/api/**", async (route) => {
      const path = new URL(route.request().url()).pathname.replace(/^\/api/, "");
      const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
      if (path === "/session") return json(session);
      if (path === "/overview") return json({ sourceFreshness: sources });
      if (path === "/alerts") return json({ generatedAt: new Date().toISOString(), errors: [], alerts: [{ id: "a", kind: "budget", severity: "high", title: "Projected $153,500 over the fiscal-year budget", detail: "Budget $1,535,004.", href: "#/reports?tab=planning", observedAt: null }] });
      if (path === "/intelligence/status") return json({ enabled: false });
      return json({ detail: "not mocked" }, 503);
    });
    await page.goto("/#/inventory");
    const bell = page.getByRole("button", { name: /Alerts/ });
    await expect(bell).toBeVisible();
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(overflow, "page scrolls sideways").toBeLessThanOrEqual(0);

    // Both popovers open inside the viewport.
    await bell.click();
    const alerts = page.getByRole("region", { name: "Alerts" });
    await expect(alerts).toBeVisible();
    const alertsBox = await alerts.boundingBox();
    expect(alertsBox!.x).toBeGreaterThanOrEqual(0);
    expect(alertsBox!.x + alertsBox!.width).toBeLessThanOrEqual(width);
    await page.keyboard.press("Escape");

    const chip = page.getByRole("button", { name: /Data as of|Data sources/ });
    if (await chip.isVisible()) {
      await chip.click();
      const panel = page.getByRole("region", { name: "Data sources" });
      await expect(panel).toBeVisible();
      const box = await panel.boundingBox();
      expect(box!.x).toBeGreaterThanOrEqual(0);
      expect(box!.x + box!.width).toBeLessThanOrEqual(width);
    }
  });
}

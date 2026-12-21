import { expect, test, type Page } from "@playwright/test";

/**
 * Administration panels after they moved to components/admin/AdminPanels.tsx:
 * each tab still renders its panels. Backend calls the panels make are left
 * unmocked (503), so this checks that the panels mount and take their own
 * error paths, not their data.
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
    // The page waits for the Azure integration record before rendering tabs.
    if (path === "/integrations/azure") {
      return json({
        name: "Azure", tenantId: "t", enabled: true, authMode: "managed_identity",
        subscriptions: [{ subscriptionId: "s1", label: "Sub One" }],
        lastSyncAt: null, lastSyncStatus: "never", lastSyncMessage: "", updatedAt: null,
      });
    }
    return json({ detail: "not mocked" }, 503);
  });
}

test.describe("Administration panels", () => {
  test("Appearance shows the theme variant panel", async ({ page }) => {
    await mockApi(page);
    await page.goto("/#/integrations");
    await page.getByRole("tab", { name: "Appearance" }).click();
    await expect(page.getByRole("heading", { name: "Theme variant" })).toBeVisible();
    await expect(page.getByText("The default. Flat instrument styling")).toBeVisible();
  });

  test("System health shows database health and jobs", async ({ page }) => {
    await mockApi(page);
    await page.goto("/#/integrations");
    await page.getByRole("tab", { name: /System health/ }).click();
    await expect(page.getByRole("heading", { name: "Database health" })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Jobs" })).toBeVisible();
  });

  test("Configuration shows retention and the configuration audit", async ({ page }) => {
    await mockApi(page);
    await page.goto("/#/integrations");
    await page.getByRole("tab", { name: "Configuration" }).click();
    await expect(page.getByRole("heading", { name: "Retention" })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Configuration audit" })).toBeVisible();
  });
});

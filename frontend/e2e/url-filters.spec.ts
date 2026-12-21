import { expect, test, type Page } from "@playwright/test";

/**
 * E3: Inventory and Opportunities keep their filters in the URL as they
 * change, so a reload (or a shared link) opens the same view. Defaults stay
 * out of the URL; "All resources" / "All" are explicit so they survive.
 */

const session = {
  authenticated: true, authMode: "local",
  user: { id: "u1", displayName: "Test User", email: "test@example.com", tenantId: "t", roles: [], claimsSource: "test" },
  permissions: { canRead: true, canManageIntegrations: false, canSyncIntegrations: false },
  authActions: { loginPath: "/login", logoutPath: "/logout" },
};

const inventory = {
  items: [], total: 0, limit: 50, offset: 0,
  facets: {
    resourceTypes: ["microsoft.compute/virtualmachines", "microsoft.compute/disks"],
    subscriptions: [{ id: "s1", name: "Sub One" }],
    regions: ["westus3"], powerStates: ["running"], virtualTagDimensions: [],
  },
};

async function mockApi(page: Page) {
  const inventoryQueries: URLSearchParams[] = [];
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace(/^\/api/, "");
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (path === "/session") return json(session);
    if (path === "/intelligence/status") return json({ enabled: false });
    if (path === "/inventory") {
      inventoryQueries.push(url.searchParams);
      return json(inventory);
    }
    return json({ detail: "not mocked" }, 503);
  });
  return inventoryQueries;
}

test("Inventory filters follow into the URL and survive a reload", async ({ page }) => {
  const queries = await mockApi(page);
  await page.goto("/#/inventory");
  // The default VM scope is not written.
  await expect(page.getByRole("status").filter({ hasText: "Scope:" })).toContainText("Virtual machines");
  expect(page.url()).not.toContain("resourceType");

  await page.getByRole("textbox", { name: /search/i }).first().fill("sql");
  await expect.poll(() => new URL(page.url()).hash).toContain("search=sql");

  await page.getByRole("status").filter({ hasText: "Scope:" }).getByRole("button", { name: "All resources" }).click();
  await expect.poll(() => new URL(page.url()).hash).toContain("resourceType=");

  await page.reload();
  await expect(page.getByRole("textbox", { name: /search/i }).first()).toHaveValue("sql");
  await expect(page.getByRole("status").filter({ hasText: "Scope:" })).toContainText("All resource types");
  // The reloaded page asks for the same view (search is debounced).
  await expect.poll(() => queries[queries.length - 1]?.get("search")).toBe("sql");
  expect(queries[queries.length - 1].has("resourceType")).toBe(false);

  // Rewriting the URL did not add history entries.
  const length = await page.evaluate(() => window.history.length);
  expect(length).toBeLessThanOrEqual(2);
});

test("a deep-linked envelope key is kept while filters change", async ({ page }) => {
  await mockApi(page);
  await page.goto("/#/inventory?basis=amortized");
  await page.getByRole("textbox", { name: /search/i }).first().fill("web");
  await expect.poll(() => new URL(page.url()).hash).toContain("search=web");
  expect(new URL(page.url()).hash).toContain("basis=amortized");
});

test("Changes keeps its search and window in the URL across a reload", async ({ page }) => {
  const changeQueries: URLSearchParams[] = [];
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace(/^\/api/, "");
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (path === "/session") return json(session);
    if (path === "/intelligence/status") return json({ enabled: false });
    if (path === "/changes") {
      changeQueries.push(url.searchParams);
      return json({ items: [], total: 0, limit: 50, offset: 0, summary: { total: 0, created: 0, deleted: 0, configuration: 0 }, facets: { changeTypes: [], subscriptions: [], resourceGroups: [] } });
    }
    if (path === "/changes/anomalies") return json({ items: [], warmingUp: false });
    return json({ detail: "not mocked" }, 503);
  });
  await page.goto("/#/changes?windowDays=30");
  await expect.poll(() => changeQueries[changeQueries.length - 1]?.get("windowDays")).toBe("30");
  await page.getByRole("textbox").first().fill("vm-web");
  await expect.poll(() => new URL(page.url()).hash).toContain("search=vm-web");
  expect(new URL(page.url()).hash).toContain("windowDays=30");
  await page.reload();
  await expect(page.getByRole("textbox").first()).toHaveValue("vm-web");
  await expect.poll(() => changeQueries[changeQueries.length - 1]?.get("search")).toBe("vm-web");
  expect(changeQueries[changeQueries.length - 1].get("windowDays")).toBe("30");
});

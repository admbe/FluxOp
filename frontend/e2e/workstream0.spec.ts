import { expect, test, type Page } from "@playwright/test";

/**
 * Workstream 0 acceptance checks (see assessment/implementation-plan.md):
 *  UX01 resource panel shows a failure with retry, never a false empty state
 *  UX02 tab arrow keys move DOM focus together with selection
 *  UX03 filled buttons meet 4.5:1 text contrast in both themes
 *  UX09 inventory states its default VM scope and offers All resources
 */

const session = {
  authenticated: true,
  authMode: "local",
  user: { id: "u1", displayName: "Test User", email: "test@example.com", tenantId: "t", roles: ["admin"], claimsSource: "test" },
  permissions: { canRead: true, canManageIntegrations: true, canSyncIntegrations: true },
  authActions: { loginPath: "/login", logoutPath: "/logout" },
};

const vm = {
  resourceId: "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.Compute/virtualMachines/vm-1",
  name: "vm-1",
  resourceType: "microsoft.compute/virtualmachines",
  subscriptionId: "s1",
  subscriptionName: "Sub One",
  resourceGroup: "rg1",
  region: "westus3",
  kind: "",
  sku: "Standard_D2s_v5",
  provisioningState: "Succeeded",
  managedBy: "",
  powerState: "running",
  tags: { env: "prod" },
  estimatedM2DCost: 12.5,
  estimatedLastMonthCost: 40,
  amortizedM2DCost: 12.5,
  amortizedLastMonthCost: 40,
  costCurrency: "USD",
  costSource: "focus",
  utilizationPercent: null,
  utilizationSource: null,
  opportunityKind: null,
  opportunityReason: null,
  estimatedMonthlySavings: null,
  observedAt: "2026-09-20T00:00:00Z",
};

const inventory = {
  items: [vm],
  total: 1,
  limit: 50,
  offset: 0,
  facets: {
    resourceTypes: ["microsoft.compute/virtualmachines", "microsoft.compute/disks"],
    subscriptions: [{ id: "s1", name: "Sub One" }],
    regions: ["westus3"],
    powerStates: ["running"],
    virtualTagDimensions: [],
  },
};

type Failing = { tags?: boolean; opportunities?: boolean };

async function mockApi(page: Page, failing: Failing = {}) {
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace(/^\/api/, "");
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (path === "/session") return json(session);
    if (path === "/inventory") return json(inventory);
    if (path === "/virtual-tags/effective") {
      if (failing.tags) return json({ detail: "Virtual tag service unavailable" }, 503);
      return json({ resourceId: vm.resourceId, tags: { env: { value: "prod", source: "native" }, app: { value: "Finance", source: "rule", ruleName: "Finance rule" } } });
    }
    if (path === "/opportunities") {
      if (failing.opportunities) return json({ detail: "Opportunity store unavailable" }, 503);
      return json({ items: [], total: 0, limit: 25, offset: 0 });
    }
    if (path === "/telemetry/resource") return json({ metrics: [], sampleSeries: [], costDaily: [], matches: [] });
    if (path === "/intelligence/status") return json({ enabled: false });
    // Anything else fails loudly so a page takes its real error path instead
    // of rendering an unexpected shape.
    return json({ detail: "not mocked" }, 503);
  });
}

async function openResourcePanel(page: Page) {
  await page.goto("/#/inventory");
  await page.getByRole("button", { name: "vm-1" }).first().click();
  const dialog = page.getByRole("dialog", { name: "vm-1" });
  await expect(dialog).toBeVisible();
  return dialog;
}

test.describe("UX01 resource panel section failures", () => {
  test("a failed tag fetch shows an error with retry and keeps Azure tags", async ({ page }) => {
    await mockApi(page, { tags: true });
    const dialog = await openResourcePanel(page);
    const alert = dialog.getByRole("alert").filter({ hasText: "Effective tags unavailable" });
    await expect(alert).toBeVisible();
    await expect(alert.getByRole("button", { name: "Retry" })).toBeVisible();
    await expect(dialog.locator(".tag-list").first()).toContainText("env: prod");
    await expect(dialog.locator(".tag-list").first()).not.toContainText("No tags");
  });

  test("a failed opportunity fetch is not reported as no opportunities", async ({ page }) => {
    await mockApi(page, { opportunities: true });
    const dialog = await openResourcePanel(page);
    const alert = dialog.getByRole("alert").filter({ hasText: "Related opportunities could not be loaded" });
    await expect(alert).toBeVisible();
    await expect(dialog).not.toContainText("No related opportunities found");
  });

  test("a successful empty result still reads as no opportunities", async ({ page }) => {
    await mockApi(page);
    const dialog = await openResourcePanel(page);
    await expect(dialog).toContainText("No related opportunities found");
    await expect(dialog.locator(".tag-list").first()).toContainText("app: Finance");
    await expect(dialog.getByRole("alert")).toHaveCount(0);
  });

  test("retry recovers after the service comes back", async ({ page }) => {
    let fail = true;
    await mockApi(page);
    // Registered after the catch-all so it takes precedence (last route wins).
    await page.route("**/api/opportunities**", async (route) => {
      if (fail) return route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ detail: "down" }) });
      return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ items: [], total: 0, limit: 25, offset: 0 }) });
    });
    const dialog = await openResourcePanel(page);
    const alert = dialog.getByRole("alert").filter({ hasText: "Related opportunities could not be loaded" });
    await expect(alert).toBeVisible();
    fail = false;
    await alert.getByRole("button", { name: "Retry" }).click();
    await expect(dialog).toContainText("No related opportunities found");
  });
});

test.describe("UX02 tab keyboard focus", () => {
  test("arrow keys move focus and selection together, Home and End jump", async ({ page }) => {
    await mockApi(page);
    await page.goto("/#/analytics");
    const tablist = page.getByRole("tablist", { name: "Explore sections" });
    await expect(tablist).toBeVisible();
    const tabs = tablist.getByRole("tab");
    await tabs.nth(0).focus();
    await page.keyboard.press("ArrowRight");
    await expect(tabs.nth(1)).toBeFocused();
    await expect(tabs.nth(1)).toHaveAttribute("aria-selected", "true");
    // Wraps around, and a second press keeps moving (the original bug left
    // focus stranded on the first, now tabIndex=-1, button).
    await page.keyboard.press("ArrowRight");
    await expect(tabs.nth(0)).toBeFocused();
    await expect(tabs.nth(0)).toHaveAttribute("aria-selected", "true");
    await page.keyboard.press("End");
    await expect(tabs.nth(1)).toBeFocused();
    await expect(tabs.nth(1)).toHaveAttribute("aria-selected", "true");
    await page.keyboard.press("Home");
    await expect(tabs.nth(0)).toBeFocused();
    await expect(tabs.nth(0)).toHaveAttribute("aria-selected", "true");
  });
});

test.describe("UX03 button contrast", () => {
  function luminance(rgb: number[]): number {
    const [r, g, b] = rgb.map((v) => {
      const c = v / 255;
      return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  }
  function contrast(a: number[], b: number[]): number {
    const [l1, l2] = [luminance(a), luminance(b)].sort((x, y) => y - x);
    return (l1 + 0.05) / (l2 + 0.05);
  }
  function parse(color: string): number[] {
    return (color.match(/\d+(\.\d+)?/g) ?? []).slice(0, 3).map(Number);
  }

  for (const theme of ["light", "dark"] as const) {
    test(`filled .button text is at least 4.5:1 in ${theme} theme`, async ({ page }) => {
      await mockApi(page);
      await page.goto("/#/inventory");
      await page.evaluate((mode) => {
        document.documentElement.classList.toggle("dark", mode === "dark");
        const probe = document.createElement("button");
        probe.className = "button";
        probe.id = "contrast-probe";
        probe.textContent = "Probe";
        document.body.appendChild(probe);
      }, theme);
      const colors = await page.locator("#contrast-probe").evaluate((el) => {
        const style = getComputedStyle(el);
        return { fg: style.color, bg: style.backgroundColor, size: style.fontSize };
      });
      const ratio = contrast(parse(colors.fg), parse(colors.bg));
      expect(ratio, `${theme}: ${colors.fg} on ${colors.bg} = ${ratio.toFixed(2)}`).toBeGreaterThanOrEqual(4.5);
    });
  }
});

test.describe("UX09 inventory scope", () => {
  test("default VM scope is stated and All resources clears it", async ({ page }) => {
    await mockApi(page);
    await page.goto("/#/inventory");
    const scope = page.getByRole("status").filter({ hasText: "Scope:" });
    await expect(scope).toContainText("Virtual machines");
    await scope.getByRole("button", { name: "All resources" }).click();
    await expect(scope).toContainText("All resource types");
    await expect(scope.getByRole("button", { name: "All resources" })).toHaveCount(0);
    await expect(page.locator(".filters select").first()).toHaveValue("");
  });
});

test.describe("stale build after a deploy", () => {
  test("a page chunk that no longer exists reloads Flux once and the page renders", async ({ page }) => {
    await mockApi(page);
    let refused = 0;
    // The first request for the page module fails the way a removed hashed
    // chunk does after a deploy; the reload fetches it again.
    await page.route(/InventoryPage/, async (route) => {
      if (refused === 0) {
        refused += 1;
        await route.abort("failed");
        return;
      }
      await route.continue();
    });
    let loads = 0;
    page.on("load", () => {
      loads += 1;
    });
    await page.goto("/#/inventory");
    await expect(page.getByRole("button", { name: "vm-1" }).first()).toBeVisible();
    expect(refused).toBe(1);
    expect(loads).toBe(2);
    await expect(page.getByText("could not be displayed")).toHaveCount(0);
  });
});

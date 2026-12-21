import { expect, test, type Page } from "@playwright/test";

/**
 * Right-sizing plan: the expanded ("full width") board behaves like the other
 * overlays (hooks/useDialog). It is a labelled modal region, Tab stays inside
 * it, Escape exits it, and focus returns to the Expand button.
 */

const session = {
  authenticated: true,
  authMode: "local",
  user: { id: "u1", displayName: "Test User", email: "test@example.com", tenantId: "t", roles: ["admin"], claimsSource: "test" },
  permissions: { canRead: true, canManageIntegrations: true, canSyncIntegrations: true },
  authActions: { loginPath: "/login", logoutPath: "/logout" },
};

const vm = {
  vmKey: "vm-1", name: "vm-1", subscriptionName: "Sub One", resourceGroup: "rg1", region: "westus3",
  sku: "Standard_D4s_v5", estimatedMonthlyCost: 140, action: "downsize", targetSku: "Standard_D2s_v5",
  cpuP95: 12, coveragePercent: 96, windowDays: 14, estimatedMonthlySaving: 70, reason: "Low CPU",
  rightsizingStatus: "classified", telemetrySource: "azure_monitor", noData: false,
};

const plan = {
  boardId: "b1",
  boardName: "Primary board",
  boardDescription: "",
  vms: [vm],
  buckets: [],
  assignments: {},
  importedUnmatched: [],
  summary: {
    totalVms: 1, assigned: 0, noData: 0, bucketCount: 0, plannedMonthlySavings: 0,
    commitmentMonthlySavings: 0, reservationMonthlySavings: 0, savingsPlanMonthlySavings: 0,
    decommissionMonthlySavings: 0, reservationBucketCount: 0, savingsPlanBucketCount: 0,
    modeledSavingsPlanBuckets: 0, unmatchedMonthlySavings: 0, modeledReservationBuckets: 0,
    savingsPlanCandidates: 0, modeledSavingsPlanCandidates: 0,
  },
};

const boards = {
  boards: [{
    id: "b1", name: "Primary board", description: "", isPrimary: true, createdBy: "Test User",
    createdAt: null, updatedAt: null, bucketCount: 0, assignedCount: 0,
  }],
};

async function mockApi(page: Page) {
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname.replace(/^\/api/, "");
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (path === "/session") return json(session);
    if (path === "/intelligence/status") return json({ enabled: false });
    if (path === "/rightsizing/boards") return json(boards);
    if (path === "/rightsizing/plan") return json(plan);
    if (path === "/rightsizing/plan/log") return json({ entries: [] });
    return json({ detail: "not mocked" }, 503);
  });
}

test.describe("Right-sizing board full-width overlay", () => {
  test("is a labelled modal region that traps Tab, exits on Escape and returns focus", async ({ page }) => {
    await mockApi(page);
    await page.goto("/#/rightsizing");
    const expand = page.getByRole("button", { name: "Expand" });
    await expect(expand).toBeVisible();
    await expand.click();

    const overlay = page.getByRole("dialog", { name: "Right-sizing board, full width" });
    await expect(overlay).toBeVisible();
    await expect(overlay).toHaveAttribute("aria-modal", "true");

    // Tab through more controls than the overlay holds: focus never leaves it.
    for (let step = 0; step < 40; step += 1) {
      await page.keyboard.press("Tab");
      const inside = await overlay.evaluate((element) => element.contains(document.activeElement));
      expect(inside, `focus left the overlay after ${step + 1} Tab presses`).toBe(true);
    }

    await page.keyboard.press("Escape");
    await expect(overlay).toBeHidden();
    await expect(page.getByRole("button", { name: "Expand" })).toBeFocused();
  });
});

test.describe("Right-sizing plan pieces after the page split", () => {
  test("the board, VM detail, bucket form, decision log and board manager render and close", async ({ page }) => {
    await mockApi(page);
    await page.goto("/#/rightsizing");

    // Board: special lanes, and the VM card in Unassigned.
    const unassigned = page.getByRole("list", { name: "Unassigned members" });
    await expect(unassigned.getByRole("button", { name: /vm-1/ })).toBeVisible();

    // VM detail modal.
    await unassigned.getByRole("button", { name: /vm-1/ }).click();
    const detail = page.getByRole("dialog", { name: "vm-1 details" });
    await expect(detail).toBeVisible();
    await expect(detail).toContainText("Standard_D4s_v5");
    await expect(detail.getByLabel("Move virtual machine to bucket")).toHaveValue("__unassigned__");
    await detail.getByRole("tab", { name: "History" }).click();
    await expect(detail).toContainText("No decisions logged for this VM yet.");
    await detail.getByRole("button", { name: "Close" }).click();
    await expect(detail).toBeHidden();

    // New bucket form: Create stays disabled until region and SKU are set.
    await page.getByRole("button", { name: "New bucket" }).click();
    const bucket = page.getByRole("dialog", { name: "New bucket" });
    const create = bucket.getByRole("button", { name: "Create bucket" });
    await expect(create).toBeDisabled();
    await bucket.getByLabel("Region").fill("westus3");
    await bucket.getByLabel("SKU").fill("Standard_D2s_v5");
    await expect(create).toBeEnabled();
    await bucket.getByRole("button", { name: "Cancel" }).click();
    await expect(bucket).toBeHidden();

    // Decision log tab.
    await page.getByRole("tab", { name: "Decision log" }).click();
    await expect(page.getByText("No decisions logged yet.")).toBeVisible();

    // Board manager lists the boards.
    await page.getByRole("button", { name: "Manage boards" }).click();
    const manager = page.getByRole("dialog", { name: "Manage boards" });
    await expect(manager).toContainText("Primary board");
    await manager.getByRole("button", { name: "Close" }).click();
    await expect(manager).toBeHidden();
  });
});

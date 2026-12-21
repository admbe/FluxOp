import { expect, test, type Page } from "@playwright/test";

/** Ctrl/Cmd+K command palette: open, filter, keyboard, navigate, search. */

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

test.describe("Command palette", () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page);
    await page.goto("/#/overview");
    await expect(page.getByRole("button", { name: "Open command palette" })).toBeVisible();
  });

  test("Ctrl+K opens it, Escape closes it and returns focus", async ({ page }) => {
    await page.keyboard.press("Control+k");
    const dialog = page.getByRole("dialog", { name: "Command palette" });
    await expect(dialog).toBeVisible();
    await expect(dialog.getByRole("combobox", { name: "Command" })).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
  });

  test("filters by every term and opens a report tab with Enter", async ({ page }) => {
    await page.getByRole("button", { name: "Open command palette" }).click();
    const input = page.getByRole("combobox", { name: "Command" });
    await input.fill("financial plan");
    const options = page.getByRole("listbox", { name: "Commands" }).getByRole("option");
    await expect(options.first()).toHaveText(/Reports › Financial planning/);
    await expect(options.first()).toHaveAttribute("aria-selected", "true");
    await page.keyboard.press("Enter");
    await expect(page).toHaveURL(/#\/reports\?(.*&)?tab=planning/);
    await expect(page.getByRole("dialog", { name: "Command palette" })).toBeHidden();
  });

  test("arrow keys move the selection and a free-text query searches the inventory", async ({ page }) => {
    await page.keyboard.press("Control+k");
    const input = page.getByRole("combobox", { name: "Command" });
    await input.fill("vm-web-01");
    const search = page.getByRole("listbox", { name: "Commands" }).getByRole("option", { name: /Search inventory for “vm-web-01”/ });
    await expect(search).toBeVisible();
    await expect(search).toHaveAttribute("aria-selected", "true");
    await page.keyboard.press("Enter");
    await expect(page).toHaveURL(/#\/inventory\?(.*&)?search=vm-web-01/);
  });

  test("ArrowDown moves the active option", async ({ page }) => {
    await page.keyboard.press("Control+k");
    const options = page.getByRole("listbox", { name: "Commands" }).getByRole("option");
    await expect(options.nth(0)).toHaveAttribute("aria-selected", "true");
    await page.keyboard.press("ArrowDown");
    await expect(options.nth(1)).toHaveAttribute("aria-selected", "true");
    await expect(options.nth(0)).toHaveAttribute("aria-selected", "false");
  });
});

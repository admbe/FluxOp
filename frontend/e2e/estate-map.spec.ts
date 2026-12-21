import { expect, test, type Page } from "@playwright/test";

/**
 * Estate map (docs/ESTATE-MAP.md §3). The API is mocked with a synthetic
 * payload in the §2 contract shape: 60 nodes covering every kind, 150 edges
 * (membership, profile storage and traffic), facets and flags. Any endpoint
 * not mocked here answers 503 so an unexpected call cannot pass silently.
 */

type Node = Record<string, unknown> & { id: string; kind: string; subscriptionId: string };
type Edge = { id: string; source: string; target: string; kind: string; flows: number | null; bytes: number | null; ports: string[]; lastSeen: string | null };

const SUBS = [
  { id: "s-prod", name: "prod-sub", env: "prod" },
  { id: "s-dev", name: "dev-sub", env: "dev" },
  { id: "s-shd", name: "shd-sub", env: "shared" },
];
const RGS = ["rg-app", "rg-data", "rg-web"];

function arm(sub: string, rg: string, type: string, name: string) {
  return `/subscriptions/${sub}/resourceGroups/${rg}/providers/${type}/${name}`;
}

function buildPayload() {
  const nodes: Node[] = [];
  const base = (index: number) => {
    const sub = SUBS[index % 3];
    return { subscriptionId: sub.id, subscriptionName: sub.name, env: sub.env, resourceGroup: RGS[index % 3], region: index % 2 ? "eastus" : "westus3" };
  };
  for (let i = 0; i < 44; i += 1) {
    const name = `vm-${String(i).padStart(2, "0")}`;
    const b = base(i);
    const avd = i < 6;
    nodes.push({
      id: `e-${name}`, label: name, kind: "vm", canonicalId: arm(b.subscriptionId, b.resourceGroup, "Microsoft.Compute/virtualMachines", name), ...b,
      workload: avd ? "AVD" : i >= 6 && i <= 10 ? "SQL" : "", hostPool: avd ? `e-hp-${i % 2}` : null,
      monthlyCost: 20 + i * 37.5, attached: { disks: 1 + (i % 3), nics: 1 },
      recommendations: i % 5 === 0 ? { open: 2, monthlySavings: 40.5 } : { open: 0, monthlySavings: 0 },
      status: "", flags: i === 7 ? ["noTraffic"] : i === 8 ? ["powerOff"] : i === 3 ? ["unattributed"] : [],
      traffic: { flows: 0, peers: 0 },
    });
  }
  for (let i = 0; i < 2; i += 1) {
    const b = base(i);
    nodes.push({ id: `e-hp-${i}`, label: `hostpool-${i}`, kind: "host_pool", canonicalId: arm(b.subscriptionId, "rg-avd", "Microsoft.DesktopVirtualization/hostPools", `hostpool-${i}`), ...b, resourceGroup: "rg-avd", workload: "AVD", hostPool: null, monthlyCost: 900, recommendations: { open: 0, monthlySavings: 0 }, status: "", flags: [], traffic: null });
  }
  for (let i = 0; i < 5; i += 1) {
    const b = base(i);
    nodes.push({ id: `e-sa-${i}`, label: `storage${i}`, kind: "storage_account", canonicalId: arm(b.subscriptionId, b.resourceGroup, "Microsoft.Storage/storageAccounts", `storage${i}`), ...b, workload: "", hostPool: null, monthlyCost: 55 * (i + 1), recommendations: { open: i === 1 ? 1 : 0, monthlySavings: i === 1 ? 12 : 0 }, status: i === 0 ? "dormant" : i === 1 ? "suspect" : "live", flags: i === 0 ? ["protectionStopped"] : [], traffic: null });
  }
  for (let i = 0; i < 3; i += 1) {
    const b = base(i + 6);
    nodes.push({ id: `e-sql-${i}`, label: `sqlreg-${i}`, kind: "sql_vm_registration", canonicalId: arm(b.subscriptionId, b.resourceGroup, "Microsoft.SqlVirtualMachine/sqlVirtualMachines", `vm-0${6 + i}`), ...b, workload: "SQL", hostPool: null, monthlyCost: null, recommendations: null, status: "", flags: [], traffic: null });
  }
  for (let i = 0; i < 2; i += 1) {
    const b = base(i);
    nodes.push({ id: `e-law-${i}`, label: `workspace-${i}`, kind: "log_workspace", canonicalId: arm(b.subscriptionId, "rg-monitor", "Microsoft.OperationalInsights/workspaces", `workspace-${i}`), ...b, resourceGroup: "rg-monitor", workload: "", hostPool: null, monthlyCost: 300, recommendations: { open: 0, monthlySavings: 0 }, status: "", flags: [], traffic: null });
  }
  for (const group of ["internet", "azure-services", "private-unknown", "malicious"]) {
    nodes.push({ id: `e-ext-${group}`, label: group, kind: "external", canonicalId: `external:${group}`, subscriptionId: "", subscriptionName: "", resourceGroup: "", region: "", env: "", workload: "", hostPool: null, monthlyCost: null, recommendations: null, status: "", flags: [], traffic: null });
  }

  const edges: Edge[] = [];
  const edge = (source: string, target: string, kind: string, flows: number | null = null): Edge => ({
    id: `a-${edges.length}`, source, target, kind, flows, bytes: flows === null ? null : flows * 1400, ports: flows === null ? [] : ["TCP/445", "TCP/135"], lastSeen: flows === null ? null : "2026-09-24T10:00:00Z",
  });
  for (let i = 0; i < 6; i += 1) edges.push(edge(`e-vm-0${i}`, `e-hp-${i % 2}`, "member_of"));
  edges.push(edge("e-hp-0", "e-sa-2", "uses"), edge("e-hp-1", "e-sa-3", "uses"));
  const seen = new Set<string>();
  const vm = (i: number) => `e-vm-${String(i).padStart(2, "0")}`;
  const externals = ["internet", "azure-services", "private-unknown", "malicious"];
  for (let k = 0; edges.length < 150; k += 1) {
    const a = (k * 7 + 3) % 44;
    const toExternal = k % 9 === 0;
    const b = (k * 13 + 5 + Math.floor(k / 44)) % 44;
    if (a === 7 || (!toExternal && (b === 7 || a === b))) continue;
    const source = vm(a);
    const target = toExternal ? `e-ext-${externals[k % 4]}` : vm(b);
    const key = `${source}>${target}`;
    if (seen.has(key)) continue;
    seen.add(key);
    edges.push(edge(source, target, "talks_to", Math.round(10 ** (1 + (k % 7)) * (1 + (k % 3)))));
  }

  const facet = (key: (node: Node) => string, name?: (node: Node) => string) => {
    const counts = new Map<string, { id: string; name?: string; count: number }>();
    for (const node of nodes) {
      const id = key(node);
      if (!id && node.kind === "external") continue;
      const entry = counts.get(id) ?? { id, name: name?.(node), count: 0 };
      entry.count += 1;
      counts.set(id, entry);
    }
    return [...counts.values()];
  };
  return {
    generationId: "g-42", publicationId: "publication:554", builtAt: "2026-09-25T08:00:00Z",
    window: { flowDays: 30, costDays: 30 },
    nodes, edges,
    facets: {
      subscriptions: facet((n) => n.subscriptionId, (n) => String(n.subscriptionName)),
      resourceGroups: facet((n) => String(n.resourceGroup), (n) => String(n.resourceGroup)),
      regions: facet((n) => String(n.region)),
      envs: facet((n) => String(n.env)),
      kinds: facet((n) => n.kind),
      workloads: facet((n) => String(n.workload)),
    },
    totals: { nodes: nodes.length, edges: edges.length, hiddenByScope: 3 },
    truncated: { nodes: false, edges: true, droppedEdges: 12, minFlowsApplied: 5 },
    limits: { maxNodes: 3000, maxEdges: 15000 },
    warnings: ["2 VMs appear only in flow logs and are not in the inventory.", "Flow source window is 29 of 30 days."],
  };
}

const PAYLOAD = buildPayload();

async function mockEstate(page: Page, { enabled = true } = {}) {
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace(/^\/api/, "");
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (path === "/session") {
      return json({ authenticated: true, authMode: "local", user: { id: "u", displayName: "Test", email: "t@example.com", tenantId: "t", roles: [], claimsSource: "test" }, permissions: { canRead: true, canManageIntegrations: false, canSyncIntegrations: false }, authActions: { loginPath: "/l", logoutPath: "/o" }, features: { knowledge: enabled } });
    }
    if (path === "/knowledge/estate-map") return json(PAYLOAD);
    if (path === "/intelligence/status") return json({ enabled: false });
    return json({ detail: "not mocked" }, 503);
  });
}

const counts = (page: Page) => page.getByTestId("estate-map-counts");

async function shownNumbers(page: Page): Promise<{ vms: number; links: number }> {
  const text = (await counts(page).textContent()) ?? "";
  const match = text.match(/([\d,]+) of 44 VMs · ([\d,]+) of 150 links shown/);
  expect(match, `counts line: ${text}`).not.toBeNull();
  return { vms: Number(match![1].replace(/,/g, "")), links: Number(match![2].replace(/,/g, "")) };
}

async function openMap(page: Page, hash = "") {
  await mockEstate(page);
  await page.goto(`/#/estate-map${hash}`);
  await expect(counts(page)).toContainText(/of 44 VMs · [\d,]+ of 150 links shown/);
}

test("renders the map with counts, notices and the nav entry", async ({ page }) => {
  await openMap(page);
  const { vms, links } = await shownNumbers(page);
  // AVD hosts and isolated nodes are hidden by default; the 20th-percentile
  // threshold hides the quietest links.
  expect(vms).toBeGreaterThan(20);
  expect(vms).toBeLessThan(44);
  expect(links).toBeGreaterThan(0);
  expect(links).toBeLessThan(150);
  await expect(page.getByRole("button", { name: "Estate map" })).toBeVisible();
  await expect(page.getByText(/12 of the quietest traffic links/)).toBeVisible();
  await page.getByText("2 data warnings").click();
  await expect(page.getByText("Flow source window is 29 of 30 days.")).toBeVisible();
  // The canvas is focusable and described by the same counts.
  const canvas = page.getByTestId("estate-map-canvas");
  await expect(canvas).toHaveAttribute("tabindex", "0");
  await expect(page.locator("#estate-map-summary")).toContainText(`${vms} of 44 VMs`);
  const rendered = await page.evaluate(() => (window as unknown as { __estateMapCy?: { nodes: () => { length: number } } }).__estateMapCy?.nodes().length ?? 0);
  expect(rendered).toBe(60);
});

test("the nav entry and route are hidden when the knowledge feature is off", async ({ page }) => {
  await mockEstate(page, { enabled: false });
  await page.goto("/#/estate-map");
  await expect(page.getByText("The estate map is not enabled")).toBeVisible();
  await expect(page.getByRole("button", { name: "Estate map" })).toHaveCount(0);
});

test("a subscription filter reduces the count and updates the URL", async ({ page }) => {
  await openMap(page, "?sel=e-vm-10&basis=ActualCost");
  const before = await shownNumbers(page);
  await page.getByRole("button", { name: /^Subscription:/ }).click();
  await page.getByRole("group", { name: "Subscription" }).getByLabel(/dev-sub/).check();
  await expect.poll(async () => (await shownNumbers(page)).vms).toBeLessThan(before.vms);
  await expect(page).toHaveURL(/[?&]sub=s-dev/);
  // Envelope keys survive the page's own hash writes.
  await expect(page).toHaveURL(/sel=e-vm-10/);
  await expect(page).toHaveURL(/basis=ActualCost/);
});

test("the min-flows slider hides links", async ({ page }) => {
  await openMap(page);
  const before = await shownNumbers(page);
  const slider = page.getByRole("slider", { name: "Minimum flows per link" });
  await slider.focus();
  await page.keyboard.press("End");
  await expect.poll(async () => (await shownNumbers(page)).links).toBeLessThan(before.links);
  await expect(page).toHaveURL(/minFlows=\d+/);
  const narrowed = await shownNumbers(page);
  await page.keyboard.press("Home");
  // Fewer links than the default budget (800) are all shown by default, so
  // Home returns to the opening view rather than beyond it.
  await expect.poll(async () => (await shownNumbers(page)).links).toBeGreaterThan(narrowed.links);
  await expect.poll(async () => (await shownNumbers(page)).links).toBeGreaterThanOrEqual(before.links);
});

test("highlight dims the nodes that do not match", async ({ page }) => {
  await openMap(page);
  await page.getByLabel("Highlight").selectOption("recommendations");
  await expect(page).toHaveURL(/hl=recommendations/);
  await expect(page.getByText(/Highlight: Open recommendations/)).toBeVisible();
  const state = await page.evaluate(() => {
    const cy = (window as unknown as { __estateMapCy: { getElementById: (id: string) => { hasClass: (name: string) => boolean } } }).__estateMapCy;
    return { match: cy.getElementById("e-vm-10").hasClass("dim"), other: cy.getElementById("e-vm-11").hasClass("dim") };
  });
  expect(state).toEqual({ match: false, other: true });
});

test("clicking a node opens the side panel with cost and workspace link", async ({ page }) => {
  await openMap(page);
  // Returns nothing: serializing a Cytoscape collection back to the test is slow.
  await page.evaluate(() => {
    (window as unknown as { __estateMapCy: { getElementById: (id: string) => { emit: (name: string) => void } } }).__estateMapCy.getElementById("e-vm-12").emit("tap");
  });
  const panel = page.getByTestId("estate-map-node-panel");
  await expect(panel.getByRole("heading", { name: "vm-12" })).toBeVisible();
  await expect(panel.getByTestId("estate-map-cost")).toHaveText("$470 a month");
  const canonical = "/subscriptions/s-prod/resourceGroups/rg-app/providers/Microsoft.Compute/virtualMachines/vm-12";
  await expect(panel.getByRole("link", { name: "Open in workspace" })).toHaveAttribute("href", `#/knowledge?id=${encodeURIComponent(canonical)}`);
  await expect(panel.getByText("Top peers by flows")).toBeVisible();
  await expect(page).toHaveURL(/focus=e-vm-12/);
  // Ask Flux grounds the assistant on the node through the envelope.
  await panel.getByRole("button", { name: "Ask Flux about this" }).click();
  await expect(page).toHaveURL(new RegExp(`sel=${encodeURIComponent(canonical).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`));
});

test("a server-built link restores filters and focuses a node", async ({ page }) => {
  await openMap(page, "?sub=s-prod&hl=recommendations&focus=e-vm-15&color=cost&group=subscription&bogus=1&kind=nonsense");
  await expect(page.getByLabel("Colour by")).toHaveValue("cost");
  await expect(page.getByLabel("Group by")).toHaveValue("subscription");
  await expect(page.getByRole("button", { name: /^Subscription: prod-sub/ })).toBeVisible();
  await expect(page.getByTestId("estate-map-node-panel").getByRole("heading", { name: "vm-15" })).toBeVisible();
  const parents = await page.evaluate(() => (window as unknown as { __estateMapCy: { nodes: (s: string) => { length: number } } }).__estateMapCy.nodes(":parent").length);
  expect(parents).toBeGreaterThan(0);
});

test("table view lists the filtered nodes, sorts, selects and exports CSV", async ({ page }) => {
  await openMap(page);
  const { vms } = await shownNumbers(page);
  await page.getByRole("button", { name: "Table" }).click();
  await expect(page).toHaveURL(/view=table/);
  const table = page.getByRole("region", { name: "Estate map as a table" });
  await expect(table.getByRole("button", { name: "Export CSV" })).toBeVisible();
  const rows = table.locator("tbody tr");
  expect(await rows.count()).toBeGreaterThanOrEqual(vms);
  // Default sort: most expensive first.
  await expect(table.getByRole("columnheader", { name: /Monthly cost/ })).toHaveAttribute("aria-sort", "descending");
  await table.getByRole("button", { name: /^Name/ }).click();
  await expect(table.getByRole("columnheader", { name: /Name/ })).toHaveAttribute("aria-sort", "ascending");
  await table.getByRole("button", { name: "vm-20", exact: true }).click();
  const panel = page.getByTestId("estate-map-node-panel");
  await expect(panel.getByTestId("estate-map-cost")).toHaveText("$770 a month");
  await expect(panel.getByText(/2 open · \$40\.50\/mo counted savings/)).toBeVisible();
  const download = page.waitForEvent("download");
  await table.getByRole("button", { name: "Export CSV" }).click();
  const file = await download;
  expect(file.suggestedFilename()).toMatch(/^flux-estate-map-\d{4}-\d{2}-\d{2}\.csv$/);
});

test("Back restores the previous filters", async ({ page }) => {
  await openMap(page);
  const initial = await shownNumbers(page);
  await page.getByRole("button", { name: /^Subscription:/ }).click();
  await page.getByRole("group", { name: "Subscription" }).getByLabel(/dev-sub/).check();
  await expect(page).toHaveURL(/sub=s-dev/);
  await page.keyboard.press("Escape");
  const filtered = await shownNumbers(page);
  await page.getByLabel("Highlight").selectOption("powerOff");
  await expect(page).toHaveURL(/hl=powerOff/);

  await page.goBack();
  await expect(page).not.toHaveURL(/hl=/);
  await expect(page).toHaveURL(/sub=s-dev/);
  await expect(page.getByLabel("Highlight")).toHaveValue("");
  expect((await shownNumbers(page)).vms).toBe(filtered.vms);

  await page.goBack();
  await expect(page).not.toHaveURL(/sub=/);
  await expect(page.getByRole("button", { name: /^Subscription: All/ })).toBeVisible();
  await expect.poll(async () => (await shownNumbers(page)).vms).toBe(initial.vms);
});

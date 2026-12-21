import { expect, test, type Page } from "@playwright/test";

/**
 * Knowledge page (Workstream 1): entity view, provenance table, evidence
 * drawer, search, and the resource-panel entry point. API mocked; the
 * response shapes mirror api/knowledge/service.py.
 */

const VM_ID = "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.Compute/virtualMachines/AZWAppSQL100";
const vm = { entityId: "e-vm", entityType: "vm", displayName: "AZWAppSQL100", canonicalId: VM_ID, provider: "azure", subscriptionId: "s1", resourceGroup: "rg1", region: "westus3", status: "active", properties: { resourceType: "microsoft.compute/virtualmachines" } };
const disk = { entityId: "e-disk", entityType: "disk", displayName: "azwappsql100_datadisk_0", canonicalId: VM_ID.replace("virtualMachines/AZWAppSQL100", "disks/azwappsql100_datadisk_0"), provider: "azure", subscriptionId: "s1", resourceGroup: "rg1", region: "westus3", status: "active", properties: { resourceType: "microsoft.compute/disks" } };
const context = { schemaVersion: "flux-knowledge-v1", generation: "g-1", generationCreatedAt: "2026-09-20T00:00:00Z", publication: "publication:506" };
const attached = {
  assertionId: "a-1", version: 1, subjectId: "e-disk", predicate: "ATTACHED_TO", label: "has attached", objectId: "e-vm", value: null,
  sourceSystem: "resources_current", sourceRecord: `${disk.canonicalId}#managedBy`, sourceVersion: "publication:506", sourceTimestamp: null,
  assertionKind: "observed", methodVersion: "sql_workloads.attached_vm_id@v1", confidenceLevel: "exact", confidenceReasons: ["managedBy names the VM"],
  evidenceRefs: ["ev-1"], assertedBy: "flux", reviewStatus: "unreviewed", validFrom: null, validTo: null, recordedFrom: "2026-09-20T00:00:00Z", recordedTo: null,
  firstObservedAt: "2026-09-20T00:00:00Z", lastObservedAt: "2026-09-20T00:00:00Z", direction: "in", other: disk, readable: "azwappsql100_datadisk_0 is attached to AZWAppSQL100",
};
const classification = { ...attached, assertionId: "a-c", subjectId: "e-vm", predicate: "CLASSIFIED_AS", label: "is classified as", objectId: null, value: "workload=SQL", assertionKind: "inferred", confidenceLevel: "exact", confidenceReasons: ["signal:registration", "signal:image", "signal:name"] };

const reviews: unknown[] = [];
const savedViews: Record<string, unknown>[] = [];

async function mockKnowledge(page: Page, { enabled = true, admin = false } = {}) {
  reviews.length = 0;
  savedViews.length = 0;
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace(/^\/api/, "");
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (path === "/session") {
      return json({ authenticated: true, authMode: "local", user: { id: "u", displayName: "Test", email: "t@example.com", tenantId: "t", roles: [], claimsSource: "test" }, permissions: { canRead: true, canManageIntegrations: admin, canSyncIntegrations: false }, authActions: { loginPath: "/l", logoutPath: "/o" }, features: { knowledge: enabled } });
    }
    if (path === "/knowledge/reviews" && route.request().method() === "POST") {
      const body = route.request().postDataJSON();
      const review = { reviewId: "r-1", subjectId: "e-vm", assertionId: body.assertionId, dimension: "workload", proposedValue: "SQL", decision: body.decision, rationale: body.rationale, actor: "t@example.com", createdAt: "2026-09-21T00:00:00Z", expectedVersion: body.expectedVersion, applied: body.decision === "confirmed" ? "override_written" : "not_applicable", expiresAt: null };
      reviews.push(review);
      return json({ ...context, review, assertion: classification });
    }
    if (path === "/knowledge/entity") {
      const which = url.searchParams.get("id");
      const target = which === "e-disk" ? disk : vm;
      return json({ ...context, entity: target, classifications: target === vm ? [{ ...classification, review: reviews[0] ?? null }] : [], reviews, relationshipCounts: { outgoing: 2, incoming: 5 } });
    }
    if (path === "/knowledge/view" && route.request().method() === "POST") {
      const body = route.request().postDataJSON();
      return json({ ...context, spec: { schemaVersion: "flux-graph-view-v1", roots: body.roots, mode: body.mode ?? "neighborhood", predicates: ["ATTACHED_TO"], direction: "both", depth: body.depth ?? 2, limit: { nodes: 100, edges: 300 }, filters: { entityTypes: [] }, time: {}, explanation: "" }, viewHash: "h1", roots: ["e-vm"],
        nodes: [{ ...vm, depth: 0, classifications: [{ assertionId: "a-c", value: "workload=SQL", confidenceLevel: "exact", reviewStatus: "unreviewed" }] }, { ...disk, depth: 1, classifications: [] }],
        edges: [{ ...attached, source: "e-disk", target: "e-vm" }], groups: [{ entityType: "nic", count: 3, sample: [] }], counts: { nodes: 2, edges: 1, visited: 1, hiddenByScope: 0, grouped: 3 }, truncated: true, truncatedBy: ["nodes"], complete: false, elapsedMs: 3, coverage: {}, legend: {} });
    }
    if (path === "/knowledge/views" && route.request().method() === "POST") {
      const body = route.request().postDataJSON();
      savedViews.push({ viewId: "v1", owner: "t@example.com", name: body.name, spec: { ...body.spec, schemaVersion: "flux-graph-view-v1" }, notes: "", shared: false, createdAt: "2026-09-21T00:00:00Z", updatedAt: "2026-09-21T00:00:00Z", version: 1 });
      return json(savedViews[savedViews.length - 1]);
    }
    if (path === "/knowledge/views") return json({ ...context, items: savedViews });
    if (path === "/knowledge/recommendation") {
      const which = url.searchParams.get("id");
      if (which === "opportunity:advisor:abc") {
        return json({ ...context, recommendation: { entityId: "e-rec", entityType: "recommendation", displayName: "Right-size AZWAppSQL100", canonicalId: "opportunity:advisor:abc", provider: "flux", subscriptionId: "s1", resourceGroup: "rg1", region: "", status: "active", properties: { source: "azure_advisor", kind: "rightsize", estimatedMonthlySavings: 120, savingsCurrency: "USD", reason: "Low CPU" } },
          targets: [{ entity: vm, assertionId: "a-t", confidenceLevel: "exact", reasons: [] }],
          decisions: [{ entity: { entityId: "e-dec", entityType: "decision", displayName: "planned · ann", canonicalId: "decision:acknowledgement:advisor:abc", provider: "flux", subscriptionId: "s1", resourceGroup: "rg1", region: "", status: "active", properties: { status: "planned", actor: "ann@example.com", at: "2026-09-01T00:00:00Z", note: "Q4 board" } }, assertionId: "a-d", confidenceLevel: "reviewed", reasons: [] }],
          requires: [], requiredBy: [], execution: { status: "not_scheduled" }, axes: { decision: "planned", execution: "not_scheduled" } });
      }
      return json({ ...context, entity: vm, recommendations: [{ entityId: "e-rec", entityType: "recommendation", displayName: "Right-size AZWAppSQL100", canonicalId: "opportunity:advisor:abc", provider: "flux", subscriptionId: "s1", resourceGroup: "rg1", region: "", status: "active", properties: { source: "azure_advisor", lifecycleStatus: "open", planPlacement: "Q4" }, assertionId: "a-t" }] });
    }
    if (path === "/knowledge/avd/unattributed") {
      return json({ ...context, window: { start: "2026-08-22", end: "2026-09-20", days: 30 }, currency: "USD",
        summary: { shared: 7927.22, pools: 12000, total: 19927.22, sharedResources: 2, listed: 2, hiddenByScope: 0, hostsUnregistered: 59 },
        byBucket: [{ bucket: "otherStorage", count: 1, cost: 2437.66 }, { bucket: "network", count: 1, cost: 12.5 }],
        items: [
          { resourceId: "/subscriptions/x/resourceGroups/vdi/providers/Microsoft.Storage/storageAccounts/vdistoragepool", name: "vdistoragepool", resourceType: "microsoft.storage/storageaccounts", resourceGroup: "x/vdi", bucket: "otherStorage", cost: 2437.66, monthlyCost: 2477, entityId: "e-sa", inKnowledgeStore: true, reason: "Storage account is not recognised as profile storage (no profile share was collected for it).", remedy: "If it holds FSLogix profiles, the profile-shares collector must succeed for it; then tag it with avd-pool." },
          { resourceId: "/subscriptions/x/resourceGroups/vdi/providers/Microsoft.Network/networkSecurityGroups/nsg", name: "nsg", resourceType: "microsoft.network/networksecuritygroups", resourceGroup: "x/vdi", bucket: "network", cost: 12.5, monthlyCost: 12.7, entityId: null, inKnowledgeStore: false, reason: "Billed but not in the current inventory or knowledge store; the resource may have been deleted since the bill.", remedy: "Retirement is confirmed by inventory absence over consecutive runs, not by this line alone." },
        ],
        coverage: { financial: "estate service", membership: "register_only", profileStorage: "none" }, warnings: ["59 host(s) in 4 pool(s) billed in the window without being in the current session host register"] });
    }
    if (path.startsWith("/knowledge/views/") && route.request().method() === "DELETE") { savedViews.length = 0; return json({ deleted: "v1" }); }
    if (path === "/knowledge/neighbors") return json({ ...context, root: vm, edges: [attached], total: 1, returned: 1, offset: 0, limit: 100, truncated: false, hiddenByScope: 0, coverage: { attachments: "exact ARM fields", dependencies: "no runtime dependency collector is configured" } });
    if (path === "/knowledge/assertion") return json({ ...context, assertion: attached, subject: disk, object: vm, readable: attached.readable, history: [attached], evidence: [{ evidenceId: "ev-1", sourceSystem: "resources_current", locator: `resource_id=${disk.canonicalId.toLowerCase()}`, sourceVersion: "publication:506", capturedAt: null, checksum: "", status: "retained", summary: {} }] });
    if (path === "/knowledge/cost") return json({ ...context, entity: vm, window: { start: "2026-09-01", endInclusive: "2026-09-18", basis: "costs_current month-to-date" }, cost: { byType: [{ costType: "ActualCost", currency: "USD", amount: 110 }], mixedCurrency: false }, included: [{ entity: disk, assertionId: "a-1", confidenceLevel: "exact", amounts: { ActualCost: 10 } }], self: { amounts: { ActualCost: 100 } }, coverage: { financial: "complete", unpriced: [] }, hiddenByScope: 0, warnings: [] });
    if (path === "/knowledge/entities") return json({ ...context, items: url.searchParams.get("search")?.toLowerCase().includes("sql") ? [vm] : [], truncated: false });
    if (path === "/inventory") return json({ items: [{ resourceId: VM_ID, name: "AZWAppSQL100", resourceType: "microsoft.compute/virtualmachines", subscriptionId: "s1", subscriptionName: "Sub", resourceGroup: "rg1", region: "westus3", kind: "", sku: "", provisioningState: "Succeeded", managedBy: "", powerState: "running", tags: {}, estimatedM2DCost: 1, estimatedLastMonthCost: 1, amortizedM2DCost: 1, amortizedLastMonthCost: 1, costCurrency: "USD", costSource: "focus", utilizationPercent: null, utilizationSource: null, opportunityKind: null, opportunityReason: null, estimatedMonthlySavings: null, observedAt: "2026-09-20T00:00:00Z" }], total: 1, limit: 50, offset: 0, facets: { resourceTypes: ["microsoft.compute/virtualmachines"], subscriptions: [{ id: "s1", name: "Sub" }], regions: ["westus3"], powerStates: ["running"], virtualTagDimensions: [] } });
    if (path === "/virtual-tags/effective") return json({ resourceId: VM_ID, tags: {} });
    if (path === "/opportunities") return json({ items: [], total: 0, limit: 25, offset: 0 });
    if (path === "/telemetry/resource") return json({ metrics: [], sampleSeries: [], costDaily: [], matches: [] });
    if (path === "/intelligence/status") return json({ enabled: false });
    return json({ detail: "not mocked" }, 503);
  });
}

test("entity view lists relationships with provenance and opens evidence", async ({ page }) => {
  await mockKnowledge(page);
  await page.goto(`/#/knowledge?id=${encodeURIComponent(VM_ID)}`);
  await expect(page.getByRole("heading", { name: "AZWAppSQL100" }).first()).toBeVisible();
  await expect(page.getByText("workload=SQL")).toBeVisible();
  const row = page.getByRole("row", { name: /azwappsql100_datadisk_0 is attached to AZWAppSQL100/ });
  await expect(row).toBeVisible();
  await expect(row).toContainText("Exact");
  await expect(row).toContainText("resources_current");
  await row.getByRole("button", { name: "Evidence" }).click();
  // Evidence opens in the context side slot, not a drawer, so the table stays in view.
  const slot = page.getByRole("complementary", { name: "Context" });
  await expect(slot.getByRole("tab", { name: "Evidence" })).toHaveAttribute("aria-selected", "true");
  await expect(slot).toContainText("sql_workloads.attached_vm_id@v1");
  await expect(slot).toContainText("#managedBy");
  await expect(slot).toContainText("managedBy names the VM");
  await expect(slot).toContainText("resource_id=");
  await slot.getByRole("tab", { name: "Detail" }).click();
  await expect(slot).toContainText("Canonical id");
  await expect(page.getByText("ActualCost (USD)")).toBeVisible();
  await expect(page.getByText("$110", { exact: true })).toBeVisible();
});

test("search finds an entity and navigates to it", async ({ page }) => {
  await mockKnowledge(page);
  await page.goto("/#/knowledge");
  await page.getByLabel("Search entities").fill("appsql");
  await page.getByRole("button", { name: "AZWAppSQL100" }).click();
  await expect(page).toHaveURL(/#\/knowledge\?id=/);
  await expect(page.getByRole("heading", { name: "AZWAppSQL100" }).first()).toBeVisible();
});

test("resource panel links to relationships only when the feature is on", async ({ page }) => {
  await mockKnowledge(page);
  await page.goto("/#/inventory");
  await page.getByRole("button", { name: "AZWAppSQL100" }).first().click();
  const dialog = page.getByRole("dialog", { name: "AZWAppSQL100" });
  await dialog.getByRole("button", { name: "Relationships and evidence" }).click();
  await expect(page).toHaveURL(/#\/knowledge\?id=/);
});

test("feature off hides the entry point and explains the route", async ({ page }) => {
  await mockKnowledge(page, { enabled: false });
  await page.goto("/#/inventory");
  await page.getByRole("button", { name: "AZWAppSQL100" }).first().click();
  const dialog = page.getByRole("dialog", { name: "AZWAppSQL100" });
  await expect(dialog.getByRole("button", { name: "Relationships and evidence" })).toHaveCount(0);
  await page.goto("/#/knowledge");
  await expect(page.getByText("Relationships are not enabled")).toBeVisible();
});

test("an admin can confirm a classification with a rationale", async ({ page }) => {
  await mockKnowledge(page, { admin: true });
  await page.goto(`/#/knowledge?id=${encodeURIComponent(VM_ID)}`);
  await page.getByRole("button", { name: "Confirm" }).click();
  const dialog = page.getByRole("dialog", { name: /Confirm workload=SQL/ });
  await expect(dialog).toContainText("manual virtual-tag override");
  await dialog.getByLabel("Rationale").fill("Verified with the DBA team");
  await dialog.getByRole("button", { name: "Confirm and write tag" }).click();
  await expect(page.getByText("Confirmed by t@example.com · manual tag written")).toBeVisible();
  await expect(page.getByRole("button", { name: "Confirm" })).toHaveCount(0);
});

test("a reader sees no review buttons", async ({ page }) => {
  await mockKnowledge(page, { admin: false });
  await page.goto(`/#/knowledge?id=${encodeURIComponent(VM_ID)}`);
  await expect(page.getByText("workload=SQL")).toBeVisible();
  await expect(page.getByRole("button", { name: "Confirm" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Reject" })).toHaveCount(0);
});

test("graph tab shares selection with the detail slot and shows grouping and truncation", async ({ page }) => {
  await mockKnowledge(page);
  await page.goto(`/#/knowledge?id=${encodeURIComponent(VM_ID)}`);
  await page.getByRole("tab", { name: "Graph" }).click();
  const canvas = page.getByRole("group", { name: "Relationship graph" });
  await expect(canvas).toBeVisible();
  await expect(page.getByRole("status").filter({ hasText: "2 nodes, 1 edges shown" })).toContainText("more exist");
  await expect(page.getByRole("note", { name: /3 more nic/ })).toBeVisible();
  await canvas.getByRole("button", { name: /azwappsql100_datadisk_0/ }).click();
  const slot = page.getByRole("complementary", { name: "Context" });
  await expect(slot).toContainText("azwappsql100_datadisk_0");
  await expect(slot.getByRole("button", { name: "Focus here" })).toBeVisible();
  await expect(page).toHaveURL(/sel=e-disk/);
  // Keyboard: focus a node, arrow to the next, Enter selects.
  await canvas.getByRole("button", { name: /AZWAppSQL100, virtualmachines, root/ }).focus();
  await page.keyboard.press("ArrowRight");
  await page.keyboard.press("Enter");
  await expect(slot).toContainText("azwappsql100_datadisk_0");
  await page.getByRole("combobox", { name: "Layout" }).selectOption("force");
  await expect(canvas).toBeVisible();
});

test("save view stores the spec and lists it on the search page", async ({ page }) => {
  await mockKnowledge(page);
  await page.goto(`/#/knowledge?id=${encodeURIComponent(VM_ID)}&view=graph`);
  await page.getByRole("button", { name: "Save view" }).click();
  const dialog = page.getByRole("dialog", { name: "Save this view" });
  await dialog.getByLabel("Name").fill("SQL box neighbourhood");
  await dialog.getByRole("button", { name: "Save" }).click();
  await page.getByRole("button", { name: "Search" }).click();
  await expect(page.getByRole("button", { name: "SQL box neighbourhood", exact: true })).toBeVisible();
  await expect(page.getByText("Relationships · depth 2 · private")).toBeVisible();
  await page.getByRole("button", { name: "Delete SQL box neighbourhood" }).click();
  await expect(page.getByText("No saved views yet")).toBeVisible();
});

test("Ask Flux shows grounding chips from the selection and removing one clears it", async ({ page }) => {
  await mockKnowledge(page);
  await page.goto(`/#/knowledge?id=${encodeURIComponent(VM_ID)}`);
  await page.getByRole("button", { name: "Ask about selection" }).click();
  const panel = page.getByRole("dialog", { name: "Ask Flux" });
  const grounding = panel.getByRole("group", { name: "Assistant grounding" });
  await expect(grounding).toContainText("AZWAppSQL100");
  await grounding.getByRole("button", { name: "Remove AZWAppSQL100" }).click();
  await expect(grounding).toHaveCount(0);
  await expect(page).not.toHaveURL(/sel=/);
});

test("unattributed AVD report explains each resource and links back", async ({ page }) => {
  await mockKnowledge(page);
  await page.goto("/#/knowledge?report=avd-unattributed");
  await expect(page.getByRole("heading", { name: "Unattributed AVD spend" })).toBeVisible();
  await expect(page.getByText("$7,927")).toBeVisible();
  const row = page.getByRole("row", { name: /vdistoragepool/ });
  await expect(row).toContainText("not recognised as profile storage");
  await expect(row).toContainText("avd-pool");
  await expect(page.getByRole("row", { name: /nsg/ })).toContainText("not in inventory");
  await expect(page.getByText("59 host(s) in 4 pool(s)")).toBeVisible();
  await page.getByRole("button", { name: "Search" }).click();
  await page.getByRole("button", { name: "Unattributed AVD spend" }).click();
  await expect(page).toHaveURL(/report=avd-unattributed/);
});

test("a resource shows the recommendations targeting it, and a recommendation shows separate decision and execution axes", async ({ page }) => {
  await mockKnowledge(page);
  await page.goto(`/#/knowledge?id=${encodeURIComponent(VM_ID)}`);
  const slot = page.getByRole("complementary", { name: "Context" });
  await expect(slot).toContainText("Recommendations targeting this entity");
  await slot.getByRole("button", { name: "Right-size AZWAppSQL100" }).click();
  await expect(page).toHaveURL(/id=e-rec/);
});

// --- Defect regressions: context continuity, stubs, URL validation ---------

const intelligenceStatus = {
  enabled: true, configured: true, authorizationRole: "Flux.Reader", dataBoundary: "governed", conversationRetention: "30 days",
  transcriptRetentionDays: 30, usageRetentionDays: 90, budgetUsd: 100, stopAtUsd: 90, remainingBeforeStopUsd: 90, limitations: [],
  usage: { requestCount: 0, estimatedCostUsd: 0, promptTokens: 0, completionTokens: 0, lastRequestAt: null, averageLatencyMs: 0, p95LatencyMs: 0, successfulRequestCount: 0, failedRequestCount: 0, averageClientEndToEndMs: 0, p95ClientEndToEndMs: 0, averageModelLatencyMs: 0, averageGovernedToolLatencyMs: 0, averageDatabaseLatencyMs: 0, averageTransportIngressMs: 0, averageRenderMs: 0, retentionDays: 90 },
  quality: { status: "warming_up", retentionDays: 90, slowRequestThresholdMs: 30000, requestCount: 0, slowRequestCount: 0, flaggedForReviewCount: 0, structuredContractFailureCount: 0, assessedCount: 0, averageScore: null, regressionFailureCount: 0, qualityFlags: [], helpfulCount: 0, notHelpfulCount: 0, unratedCount: 0, helpfulPercent: null, responseModes: [], bottlenecks: [], openItem: "" },
};

test("an Ask Flux request carries the selected entity and filters from the envelope", async ({ page }) => {
  await mockKnowledge(page);
  let sentContext: Record<string, unknown> | null = null;
  await page.route("**/api/intelligence/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/intelligence/status")) return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(intelligenceStatus) });
    if (path.endsWith("/intelligence/chat/stream")) {
      sentContext = route.request().postDataJSON().context;
      return route.fulfill({ status: 200, contentType: "text/event-stream", body: `data: ${JSON.stringify({ event: "error", detail: "stopped by test", status: 500 })}\n\n` });
    }
    return route.fallback();
  });
  await page.goto(`/#/knowledge?id=${encodeURIComponent(VM_ID)}&basis=ActualCost&from=2026-08-01&to=2026-08-31`);
  await expect(page.getByRole("heading", { name: "AZWAppSQL100" }).first()).toBeVisible();
  await page.getByRole("button", { name: "Ask about selection" }).click();
  const panel = page.getByRole("dialog", { name: "Ask Flux" });
  await panel.getByLabel("Ask Flux a question").fill("What does this cost?");
  await panel.getByRole("button", { name: "Send" }).click();
  await expect(panel).toContainText("stopped by test");
  expect(sentContext).not.toBeNull();
  expect(sentContext!.selectedResourceId).toBe(VM_ID);
  expect(sentContext!.filters).toMatchObject({ costBasis: "ActualCost", dateRange: "2026-08-01..2026-08-31" });
});

test("sidebar navigation keeps the investigation context and drops page filters", async ({ page }) => {
  await mockKnowledge(page);
  await page.goto(`/#/knowledge?id=${encodeURIComponent(VM_ID)}&basis=ActualCost&from=2026-08-01&to=2026-08-31&scope=s1`);
  await expect(page.getByRole("heading", { name: "AZWAppSQL100" }).first()).toBeVisible();
  await page.getByRole("navigation", { name: "Primary navigation" }).getByRole("button", { name: "Inventory" }).click();
  await expect(page).toHaveURL(/#\/inventory\?/);
  const params = new URLSearchParams(new URL(page.url()).hash.split("?")[1]);
  expect(params.get("basis")).toBe("ActualCost");
  expect(params.get("from")).toBe("2026-08-01");
  expect(params.get("to")).toBe("2026-08-31");
  expect(params.get("scope")).toBe("s1");
  // Selection survives navigation (ux-redesign-spec: context continuity).
  expect(params.get("sel")).toBe(VM_ID);
  expect(params.get("id")).toBeNull();
});

test("knowledge view controls keep the envelope in the hash", async ({ page }) => {
  await mockKnowledge(page);
  await page.goto(`/#/knowledge?id=${encodeURIComponent(VM_ID)}&basis=ActualCost&gen=g-1`);
  await page.getByRole("tab", { name: "Graph" }).click();
  await expect(page).toHaveURL(/view=graph/);
  await expect(page).toHaveURL(/basis=ActualCost/);
  await expect(page).toHaveURL(/gen=g-1/);
  await page.getByRole("button", { name: "Search" }).click();
  await expect(page).toHaveURL(/basis=ActualCost/);
});

test("an unresolved neighbour renders as not in inventory instead of crashing", async ({ page }) => {
  await mockKnowledge(page);
  await page.route("**/api/knowledge/neighbors**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
    ...context, root: vm, edges: [{ ...attached, assertionId: "a-u", readable: "ghost is attached to AZWAppSQL100", other: { entityId: "e-ghost", unresolved: true } }],
    total: 1, returned: 1, offset: 0, limit: 100, truncated: false, hiddenByScope: 0, coverage: { attachments: "exact", dependencies: "none" },
  }) }));
  await page.goto(`/#/knowledge?id=${encodeURIComponent(VM_ID)}`);
  const row = page.getByRole("row", { name: /ghost is attached/ });
  await expect(row).toContainText("Not in inventory");
});

test("cost members and profile storage stubs are labelled by their entity id", async ({ page }) => {
  await mockKnowledge(page);
  await page.route("**/api/knowledge/cost**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
    ...context, entity: vm, cost: null, coverage: { financial: "complete" }, warnings: [],
    members: { registered: 1, priced: 0, items: [{ entity: { entityId: "e-member-stub" }, assertionId: "a-m", confidenceLevel: "exact" }] },
    profileStorage: [{ entity: { entityId: "e-storage-stub" }, assertionId: "a-p", confidenceLevel: "heuristic", reasons: ["name match"] }],
  }) }));
  await page.goto(`/#/knowledge?id=${encodeURIComponent(VM_ID)}`);
  await expect(page.getByRole("button", { name: "e-member-stub" })).toBeVisible();
  await expect(page.getByRole("button", { name: "e-storage-stub" })).toBeVisible();
});

test("unattributed AVD report survives a response with no summary or buckets", async ({ page }) => {
  await mockKnowledge(page);
  await page.route("**/api/knowledge/avd/unattributed**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
    ...context, coverage: { financial: "not_collected" }, warnings: ["The AVD estate service is unavailable."], items: [],
  }) }));
  await page.goto("/#/knowledge?report=avd-unattributed");
  await expect(page.getByRole("heading", { name: "Unattributed AVD spend" })).toBeVisible();
  await expect(page.getByText("The AVD estate service is unavailable.")).toBeVisible();
});

test("a failed saved-view delete is reported and the list is refreshed", async ({ page }) => {
  await mockKnowledge(page);
  savedViews.push({ viewId: "v9", owner: "t@example.com", name: "Keep me", spec: { roots: ["e-vm"], mode: "neighborhood", depth: 2 }, notes: "", shared: false, createdAt: "2026-09-21T00:00:00Z", updatedAt: "2026-09-21T00:00:00Z", version: 1 });
  let listCalls = 0;
  await page.route("**/api/knowledge/views**", (route) => {
    if (route.request().method() === "DELETE") return route.fulfill({ status: 403, contentType: "application/json", body: JSON.stringify({ detail: "Only the owner can delete this view." }) });
    if (route.request().method() === "GET") listCalls += 1;
    return route.fallback();
  });
  await page.goto("/#/knowledge");
  await expect(page.getByRole("button", { name: "Keep me", exact: true })).toBeVisible();
  const before = listCalls;
  await page.getByRole("button", { name: "Delete Keep me" }).click();
  await expect(page.getByText(/Could not delete "Keep me": Only the owner can delete this view/)).toBeVisible();
  await expect(page.getByRole("button", { name: "Keep me", exact: true })).toBeVisible();
  expect(listCalls).toBeGreaterThan(before);
});

test("invalid purpose, view and depth in the URL fall back to safe values", async ({ page }) => {
  await mockKnowledge(page);
  const graphDepths: number[] = [];
  await page.route("**/api/knowledge/view", (route) => {
    if (route.request().method() === "POST") graphDepths.push(route.request().postDataJSON().depth);
    return route.fallback();
  });
  await page.goto(`/#/knowledge?id=${encodeURIComponent(VM_ID)}&purpose=bogus&view=weird&depth=99`);
  await expect(page.getByRole("combobox", { name: "Purpose" })).toHaveValue("neighborhood");
  await expect(page.getByRole("tab", { name: "Table" })).toHaveAttribute("aria-selected", "true");
  await page.getByRole("tab", { name: "Graph" }).click();
  await expect(page.getByRole("combobox", { name: "Depth" })).toHaveValue("4");
  await expect.poll(() => graphDepths.length).toBeGreaterThan(0);
  expect(graphDepths.every((depth) => depth >= 1 && depth <= 4)).toBe(true);
});

test("the table applies the purpose's predicate preset", async ({ page }) => {
  await mockKnowledge(page);
  const requests: URLSearchParams[] = [];
  await page.route("**/api/knowledge/neighbors**", (route) => {
    requests.push(new URL(route.request().url()).searchParams);
    return route.fallback();
  });
  await page.goto(`/#/knowledge?id=${encodeURIComponent(VM_ID)}`);
  await expect(page.getByRole("row", { name: /azwappsql100_datadisk_0 is attached/ })).toBeVisible();
  expect(requests[requests.length - 1].get("predicates")).toBeNull();
  await page.getByRole("combobox", { name: "Purpose" }).selectOption("dependencies");
  await expect.poll(() => requests[requests.length - 1]?.get("predicates")).toBe("ATTACHED_TO,MEMBER_OF,USES");
  expect(requests[requests.length - 1].get("direction")).toBe("in");
  await expect(page.getByTestId("purpose-preset")).toContainText("Dependencies preset");
  // An explicit kind filter overrides the preset.
  await page.getByRole("button", { name: "Contains" }).click();
  await expect.poll(() => requests[requests.length - 1]?.get("predicates")).toBe("CONTAINS");
});

test("Back to a different root clears the previous focus", async ({ page }) => {
  await mockKnowledge(page);
  await page.goto(`/#/knowledge?id=${encodeURIComponent(VM_ID)}&view=graph`);
  const canvas = page.getByRole("group", { name: "Relationship graph" });
  await canvas.getByRole("button", { name: /azwappsql100_datadisk_0/ }).click();
  const slot = page.getByRole("complementary", { name: "Context" });
  await expect(slot.getByRole("button", { name: "Focus here" })).toBeVisible();
  // A hash-only change of root (what Back/Forward does) must reset the focus.
  await page.evaluate(() => { window.location.hash = "/knowledge?id=e-other&view=graph"; });
  await expect(slot.getByRole("button", { name: "Focus here" })).toHaveCount(0);
  await expect(slot).toContainText("AZWAppSQL100");
});


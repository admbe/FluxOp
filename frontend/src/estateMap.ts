import type { EstateMap, EstateMapEdge, EstateMapFacet, EstateMapNode } from "./types";
import { currentEnvelopeParams, hashParams } from "./viewState";

/**
 * Estate map model and filters (docs/ESTATE-MAP.md §3). Everything here is
 * pure and runs over the payload in memory: the page builds the Cytoscape
 * graph once and only shows or hides elements from what this computes, so a
 * filter change costs one pass over the nodes and edges (well under 10 ms at
 * the 3,000-node / 15,000-edge API limit), never a relayout or a refetch.
 */

export const KINDS = ["vm", "host_pool", "storage_account", "sql_vm_registration", "log_workspace", "external"] as const;

export const KIND_LABELS: Record<string, string> = {
  vm: "Virtual machine",
  host_pool: "Host pool",
  storage_account: "Storage account",
  sql_vm_registration: "SQL registration",
  log_workspace: "Log Analytics workspace",
  external: "External group",
};

/** Cytoscape node shape per kind; the legend draws the same shapes. */
export const KIND_SHAPES: Record<string, string> = {
  vm: "ellipse",
  host_pool: "hexagon",
  storage_account: "round-rectangle",
  sql_vm_registration: "diamond",
  log_workspace: "triangle",
  external: "star",
};

export const HIGHLIGHTS = [
  { id: "recommendations", label: "Open recommendations" },
  { id: "dormant", label: "Dormant or suspect" },
  { id: "noTraffic", label: "No traffic" },
  { id: "unattributed", label: "Unattributed AVD" },
  { id: "protectionStopped", label: "Protection stopped" },
  { id: "powerOff", label: "Power off" },
] as const;
export type Highlight = "" | (typeof HIGHLIGHTS)[number]["id"];

export const COLOR_BYS = [
  { id: "subscription", label: "Subscription" },
  { id: "region", label: "Region" },
  { id: "env", label: "Environment" },
  { id: "workload", label: "Workload" },
  { id: "cost", label: "Monthly cost" },
  { id: "recommendation", label: "Recommendation" },
  { id: "status", label: "Status" },
] as const;
export type ColorBy = (typeof COLOR_BYS)[number]["id"];

export const GROUP_BYS = [
  { id: "none", label: "No grouping" },
  { id: "subscription", label: "Subscription" },
  { id: "resourceGroup", label: "Resource group" },
] as const;
export type GroupBy = (typeof GROUP_BYS)[number]["id"];

export type MapView = "map" | "table";

export const FLAG_LABELS: Record<string, string> = {
  noTraffic: "No traffic",
  protectionStopped: "Protection stopped",
  unattributed: "Unattributed AVD",
  powerOff: "Power off",
};

/** Blank env/workload values travel in the URL as this token. */
export const NONE_VALUE = "none";

export type MapFilters = {
  q: string;
  sub: string[];
  rg: string[];
  region: string[];
  env: string[];
  kind: string[];
  workload: string[];
  hl: Highlight;
  /** null: the data-derived default (see defaultMinFlows). */
  minFlows: number | null;
  color: ColorBy;
  group: GroupBy;
  view: MapView;
  focus: string;
  ext: boolean;
  avd: boolean;
  storage: boolean;
  isolated: boolean;
};

export const DEFAULT_FILTERS: MapFilters = {
  q: "",
  sub: [],
  rg: [],
  region: [],
  env: [],
  kind: [],
  workload: [],
  hl: "",
  minFlows: null,
  color: "subscription",
  group: "none",
  view: "map",
  focus: "",
  ext: true,
  avd: false,
  storage: true,
  isolated: false,
};

const LIST_KEYS = ["sub", "rg", "region", "env", "kind", "workload"] as const;
type ListKey = (typeof LIST_KEYS)[number];
const TOGGLE_KEYS: Record<"ext" | "avd" | "storage" | "isolated", string> = { ext: "ext", avd: "avd", storage: "storage", isolated: "iso" };

/**
 * Hash keys (contract shared with the get_estate_map tool, which builds
 * links server-side): q, sub, rg (lower-case), region, env, kind, workload,
 * hl, minFlows, color, group, view, focus. The layer toggles are page-only
 * (ext, avd, storage, iso as 0/1) and written only when not the default.
 * Unknown or invalid values fall back to the defaults.
 */
export function filtersFromParams(params: URLSearchParams = hashParams()): MapFilters {
  const list = (key: string) => [...new Set((params.get(key) ?? "").split(",").map((item) => item.trim()).filter(Boolean))];
  const pick = <T extends string>(value: string | null, allowed: readonly { id: T }[], fallback: T): T =>
    allowed.find((item) => item.id === value)?.id ?? fallback;
  const toggle = (key: keyof typeof TOGGLE_KEYS) => {
    const value = params.get(TOGGLE_KEYS[key]);
    return value === "1" ? true : value === "0" ? false : DEFAULT_FILTERS[key];
  };
  const rawMin = params.get("minFlows");
  const min = rawMin !== null && rawMin.trim() !== "" ? Math.floor(Number(rawMin)) : NaN;
  return {
    q: (params.get("q") ?? "").slice(0, 200),
    sub: list("sub"),
    rg: list("rg").map((value) => value.toLowerCase()),
    region: list("region"),
    env: list("env"),
    kind: list("kind").filter((value) => (KINDS as readonly string[]).includes(value)),
    workload: list("workload"),
    hl: pick<Highlight>(params.get("hl"), HIGHLIGHTS, "") as Highlight,
    minFlows: Number.isFinite(min) && min >= 0 ? min : null,
    color: pick<ColorBy>(params.get("color"), COLOR_BYS, DEFAULT_FILTERS.color),
    group: pick<GroupBy>(params.get("group"), GROUP_BYS, DEFAULT_FILTERS.group),
    view: params.get("view") === "table" ? "table" : "map",
    focus: params.get("focus") ?? "",
    ext: toggle("ext"),
    avd: toggle("avd"),
    storage: toggle("storage"),
    isolated: toggle("isolated"),
  };
}

/** Page parameters for the hash; defaults are omitted so links stay short. */
export function filtersToParams(filters: MapFilters): Record<string, string> {
  const out: Record<string, string> = {};
  if (filters.q.trim()) out.q = filters.q.trim();
  for (const key of LIST_KEYS) if (filters[key].length) out[key] = filters[key].join(",");
  if (filters.hl) out.hl = filters.hl;
  if (filters.minFlows !== null) out.minFlows = String(filters.minFlows);
  if (filters.color !== DEFAULT_FILTERS.color) out.color = filters.color;
  if (filters.group !== DEFAULT_FILTERS.group) out.group = filters.group;
  if (filters.view !== DEFAULT_FILTERS.view) out.view = filters.view;
  if (filters.focus) out.focus = filters.focus;
  for (const key of Object.keys(TOGGLE_KEYS) as (keyof typeof TOGGLE_KEYS)[]) {
    if (filters[key] !== DEFAULT_FILTERS[key]) out[TOGGLE_KEYS[key]] = filters[key] ? "1" : "0";
  }
  return out;
}

/** Stable identity of a filter state, for comparing with the hash. */
export function filtersKey(filters: MapFilters): string {
  return new URLSearchParams(filtersToParams(filters)).toString();
}

/** The full hash for the estate map with these filters and the current envelope. */
export function estateMapHash(filters: MapFilters): string {
  const merged = { ...currentEnvelopeParams(), ...filtersToParams(filters) };
  const value = new URLSearchParams();
  for (const [key, item] of Object.entries(merged)) if (item) value.set(key, item);
  const suffix = value.toString();
  return `#/estate-map${suffix ? `?${suffix}` : ""}`;
}

// ── Model ────────────────────────────────────────────────────────────────

export type ModelNode = EstateMapNode & {
  index: number;
  search: string;
  rgKey: string;
  envKey: string;
  workloadKey: string;
  isAvdHost: boolean;
  /** Indexes into model.edges of every incident edge. */
  incident: number[];
};

export type Model = {
  payload: EstateMap;
  nodes: ModelNode[];
  byId: Map<string, ModelNode>;
  edges: EstateMapEdge[];
  vmTotal: number;
  /** Sorted ascending: flows of every talks_to edge. */
  talkFlows: number[];
  maxFlows: number;
};

export function buildModel(payload: EstateMap): Model {
  const nodes: ModelNode[] = (payload.nodes ?? []).map((node, index) => ({
    ...node,
    flags: node.flags ?? [],
    index,
    search: `${node.label ?? ""}\n${node.id}\n${node.canonicalId ?? ""}`.toLowerCase(),
    rgKey: (node.resourceGroup ?? "").toLowerCase(),
    envKey: node.env || NONE_VALUE,
    workloadKey: node.workload || NONE_VALUE,
    isAvdHost: node.kind === "vm" && (node.workload === "AVD" || Boolean(node.hostPool)),
    incident: [],
  }));
  const byId = new Map(nodes.map((node) => [node.id, node]));
  // Edges to nodes that are not in the payload (scope-filtered) are dropped.
  const edges = (payload.edges ?? []).filter((edge) => byId.has(edge.source) && byId.has(edge.target));
  edges.forEach((edge, index) => {
    byId.get(edge.source)!.incident.push(index);
    if (edge.target !== edge.source) byId.get(edge.target)!.incident.push(index);
  });
  const talkFlows = edges.filter((edge) => edge.kind === "talks_to").map((edge) => edge.flows ?? 0).sort((a, b) => a - b);
  return {
    payload,
    nodes,
    byId,
    edges,
    vmTotal: nodes.filter((node) => node.kind === "vm").length,
    talkFlows,
    maxFlows: talkFlows.length ? talkFlows[talkFlows.length - 1] : 0,
  };
}

/** Log-scale slider stops: 0, 1, 2, 5, 10, 20, 50, … up to the busiest link. */
export function flowSteps(maxFlows: number): number[] {
  const steps = [0];
  for (let magnitude = 1; steps[steps.length - 1] < maxFlows && magnitude < 1e15; magnitude *= 10) {
    for (const factor of [1, 2, 5]) {
      steps.push(factor * magnitude);
      if (factor * magnitude >= maxFlows) break;
    }
  }
  return steps;
}

/** Links shown by default: roughly the busiest this many, like the CMDB traffic map's opening view. */
export const DEFAULT_VISIBLE_LINKS = 800;

/**
 * Default threshold: the flow count of the DEFAULT_VISIBLE_LINKS-th busiest
 * link, snapped down to a slider stop. A percentile of all links left
 * thousands on screen on a real estate (8,751 of 15,000) and read as a
 * hairball; the user widens it with the slider.
 */
export function defaultMinFlows(model: Model): number {
  const flows = model.talkFlows;
  if (flows.length <= DEFAULT_VISIBLE_LINKS) return 0;
  const sorted = [...flows].sort((a, b) => a - b);
  const threshold = sorted[sorted.length - DEFAULT_VISIBLE_LINKS];
  const steps = flowSteps(model.maxFlows);
  let chosen = 0;
  for (const step of steps) if (step <= threshold) chosen = step;
  return chosen;
}

export function nearestStep(steps: number[], value: number): number {
  let best = 0;
  for (let index = 0; index < steps.length; index += 1) {
    if (steps[index] <= value) best = index;
  }
  return best;
}

export type Visibility = {
  nodes: Set<string>;
  edges: Set<string>;
  /** Search hits (empty when there is no search). */
  matches: Set<string>;
  counts: { vms: number; nodes: number; edges: number };
};

/** Nodes and edges shown for these filters: the one place filter semantics live. */
export function computeVisibility(model: Model, filters: MapFilters, minFlows: number): Visibility {
  const sets = Object.fromEntries(LIST_KEYS.map((key) => [key, new Set(filters[key])])) as Record<ListKey, Set<string>>;
  // An explicit filter for a layer wins over its toggle, so a link such as
  // workload=AVD from Ask Flux never lands on an empty map.
  const showExternal = filters.ext || sets.kind.has("external");
  const showStorage = filters.storage || sets.kind.has("storage_account");
  const showAvd = filters.avd || sets.workload.has("AVD");

  const passes = (node: ModelNode) =>
    (!sets.kind.size || sets.kind.has(node.kind)) &&
    (!sets.sub.size || sets.sub.has(node.subscriptionId)) &&
    (!sets.rg.size || sets.rg.has(node.rgKey)) &&
    (!sets.region.size || sets.region.has(node.region)) &&
    (!sets.env.size || sets.env.has(node.envKey)) &&
    (!sets.workload.size || sets.workload.has(node.workloadKey)) &&
    (showExternal || node.kind !== "external") &&
    (showStorage || node.kind !== "storage_account") &&
    (showAvd || !node.isAvdHost);

  const edgePasses = (edge: EstateMapEdge) => edge.kind !== "talks_to" || (edge.flows ?? 0) >= minFlows;

  let candidates = new Set<string>();
  for (const node of model.nodes) if (passes(node)) candidates.add(node.id);

  const matches = new Set<string>();
  const query = filters.q.trim().toLowerCase();
  if (query) {
    for (const id of candidates) if (model.byId.get(id)!.search.includes(query)) matches.add(id);
    // Search keeps each hit's direct peers so its connections stay on screen.
    const withPeers = new Set(matches);
    for (const id of matches) {
      for (const index of model.byId.get(id)!.incident) {
        const edge = model.edges[index];
        if (!edgePasses(edge)) continue;
        const other = edge.source === id ? edge.target : edge.source;
        if (candidates.has(other)) withPeers.add(other);
      }
    }
    candidates = withPeers;
  }
  // The focused node is always shown, like a selection in the CMDB map.
  const focus = filters.focus && model.byId.has(filters.focus) ? filters.focus : "";
  if (focus) candidates.add(focus);

  const edges = new Set<string>();
  const degree = new Map<string, number>();
  for (const edge of model.edges) {
    if (!candidates.has(edge.source) || !candidates.has(edge.target) || !edgePasses(edge)) continue;
    edges.add(edge.id);
    degree.set(edge.source, (degree.get(edge.source) ?? 0) + 1);
    degree.set(edge.target, (degree.get(edge.target) ?? 0) + 1);
  }

  const nodes = new Set<string>();
  let vms = 0;
  for (const id of candidates) {
    if (!filters.isolated && !degree.get(id) && id !== focus && !matches.has(id)) continue;
    nodes.add(id);
    if (model.byId.get(id)!.kind === "vm") vms += 1;
  }
  return { nodes, edges, matches, counts: { vms, nodes: nodes.size, edges: edges.size } };
}

export function highlightMatches(node: EstateMapNode, highlight: Highlight): boolean {
  switch (highlight) {
    case "recommendations": return (node.recommendations?.open ?? 0) > 0;
    case "dormant": return node.status === "dormant" || node.status === "suspect";
    case "": return true;
    default: return (node.flags ?? []).includes(highlight);
  }
}

/** Share of the larger set that differs between two visible sets. */
export function changeRatio(previous: Set<string>, next: Set<string>): number {
  if (!previous.size && !next.size) return 0;
  let differing = 0;
  for (const id of previous) if (!next.has(id)) differing += 1;
  for (const id of next) if (!previous.has(id)) differing += 1;
  return differing / Math.max(previous.size, next.size, 1);
}

// ── Facets ───────────────────────────────────────────────────────────────

export type Option = { value: string; label: string; count: number };

function fromNodes(nodes: ModelNode[], value: (node: ModelNode) => string, label: (node: ModelNode) => string): Option[] {
  const counts = new Map<string, Option>();
  for (const node of nodes) {
    const key = value(node);
    if (!key) continue;
    const entry = counts.get(key) ?? { value: key, label: label(node) || key, count: 0 };
    entry.count += 1;
    counts.set(key, entry);
  }
  return [...counts.values()].sort((a, b) => a.label.localeCompare(b.label));
}

function fromFacet(items: EstateMapFacet[] | undefined, map: (item: EstateMapFacet) => Option | null): Option[] | null {
  if (!items?.length) return null;
  const merged = new Map<string, Option>();
  for (const item of items) {
    const option = map(item);
    if (!option || !option.value) continue;
    const existing = merged.get(option.value);
    if (existing) existing.count += option.count;
    else merged.set(option.value, option);
  }
  return [...merged.values()].sort((a, b) => a.label.localeCompare(b.label));
}

/** Filter options from the payload facets, falling back to the nodes when a facet is absent. */
export function filterOptions(model: Model): Record<ListKey, Option[]> {
  const facets = model.payload.facets ?? ({} as EstateMap["facets"]);
  const blank = (value: string) => (value ? value : NONE_VALUE);
  const blankLabel = (value: string, label?: string) => (value ? label || value : "None");
  return {
    sub: fromFacet(facets.subscriptions, (item) => ({ value: item.id, label: item.name || item.id, count: item.count }))
      ?? fromNodes(model.nodes, (node) => node.subscriptionId, (node) => node.subscriptionName),
    rg: fromFacet(facets.resourceGroups, (item) => {
      // Resource-group filter values are lower-case names (the link contract).
      const name = String(item.name || item.id || "");
      const value = name.slice(name.lastIndexOf("/") + 1).toLowerCase();
      return { value, label: value, count: item.count };
    }) ?? fromNodes(model.nodes, (node) => node.rgKey, (node) => node.rgKey),
    region: fromFacet(facets.regions, (item) => ({ value: item.id, label: item.name || item.id, count: item.count }))
      ?? fromNodes(model.nodes, (node) => node.region, (node) => node.region),
    env: fromFacet(facets.envs, (item) => ({ value: blank(item.id), label: blankLabel(item.id, item.name), count: item.count }))
      ?? fromNodes(model.nodes, (node) => node.envKey, (node) => blankLabel(node.env)),
    kind: fromFacet(facets.kinds, (item) => ({ value: item.id, label: KIND_LABELS[item.id] ?? item.name ?? item.id, count: item.count }))
      ?? fromNodes(model.nodes, (node) => node.kind, (node) => KIND_LABELS[node.kind] ?? node.kind),
    workload: fromFacet(facets.workloads, (item) => ({ value: blank(item.id), label: blankLabel(item.id, item.name), count: item.count }))
      ?? fromNodes(model.nodes, (node) => node.workloadKey, (node) => blankLabel(node.workload)),
  };
}

/** Drops filter values the payload does not know, so a stale link falls back to "all". */
export function sanitizeFilters(filters: MapFilters, options: Record<ListKey, Option[]>): MapFilters {
  const next = { ...filters };
  for (const key of LIST_KEYS) {
    const known = new Set(options[key].map((option) => option.value));
    const kept = filters[key].filter((value) => known.has(value));
    if (kept.length !== filters[key].length) next[key] = kept;
  }
  return next;
}

// ── Appearance ───────────────────────────────────────────────────────────

/** Node diameter: sqrt of monthly cost, clamped; external groups are fixed. */
export function nodeSize(node: EstateMapNode): number {
  if (node.kind === "external") return 44;
  const cost = Math.max(0, node.monthlyCost ?? 0);
  return Math.round(Math.min(64, 14 + 3.2 * Math.sqrt(cost / 25)));
}

/** Edge width: log of flows for traffic, a hairline for membership. */
export function edgeWidth(edge: EstateMapEdge): number {
  if (edge.kind !== "talks_to") return 1;
  return Math.round(Math.min(8, 0.6 + Math.log10(Math.max(edge.flows ?? 1, 1)) * 0.9) * 10) / 10;
}

/** A design token's RGB channels as a colour Cytoscape can parse (it does not read CSS4 rgb()). */
export function tokenColor(token: string, alpha = 1): string {
  const channels = getComputedStyle(document.documentElement).getPropertyValue(token).trim().split(/[\s,]+/).map(Number);
  const [r, g, b] = channels.length >= 3 && channels.every(Number.isFinite) ? channels : [128, 128, 128];
  return alpha >= 1 ? `rgb(${r},${g},${b})` : `rgba(${r},${g},${b},${alpha})`;
}

export type LegendItem = { label: string; color: string };
export type Coloring = { colorOf: (node: ModelNode) => string; legend: LegendItem[] };

const COST_BANDS = [
  { max: 50, label: "Under $50", alpha: 0.25 },
  { max: 200, label: "$50–200", alpha: 0.45 },
  { max: 1000, label: "$200–1k", alpha: 0.65 },
  { max: 5000, label: "$1k–5k", alpha: 0.85 },
  { max: Infinity, label: "$5k and over", alpha: 1 },
];

/** Colours for a colour-by choice, resolved from the theme tokens now. */
export function coloring(model: Model, by: ColorBy): Coloring {
  const other = tokenColor("--chart-other");
  if (by === "cost") {
    const bands = COST_BANDS.map((band) => ({ ...band, color: tokenColor("--chart-2", band.alpha) }));
    return {
      colorOf: (node) => {
        if (node.monthlyCost === null || node.monthlyCost === undefined) return other;
        return bands.find((band) => node.monthlyCost! < band.max)!.color;
      },
      legend: [...bands.map((band) => ({ label: band.label, color: band.color })), { label: "Unknown", color: other }],
    };
  }
  if (by === "recommendation") {
    const savings = tokenColor("--warning");
    const open = tokenColor("--info");
    return {
      colorOf: (node) => ((node.recommendations?.open ?? 0) > 0 ? ((node.recommendations?.monthlySavings ?? 0) > 0 ? savings : open) : other),
      legend: [{ label: "Open, with counted savings", color: savings }, { label: "Open, no counted savings", color: open }, { label: "None open", color: other }],
    };
  }
  if (by === "status") {
    const colors: Record<string, string> = { live: tokenColor("--success"), dormant: tokenColor("--warning"), suspect: tokenColor("--danger") };
    return {
      colorOf: (node) => colors[node.status] ?? other,
      legend: [{ label: "Live", color: colors.live }, { label: "Dormant", color: colors.dormant }, { label: "Suspect", color: colors.suspect }, { label: "No verdict", color: other }],
    };
  }
  const key = (node: ModelNode): string =>
    by === "subscription" ? node.subscriptionId : by === "region" ? node.region : by === "env" ? node.env : node.workload;
  const label = (node: ModelNode): string =>
    by === "subscription" ? node.subscriptionName || node.subscriptionId : key(node);
  const counts = new Map<string, { label: string; count: number }>();
  for (const node of model.nodes) {
    if (node.kind === "external") continue;
    const value = key(node);
    if (!value) continue;
    const entry = counts.get(value) ?? { label: label(node), count: 0 };
    entry.count += 1;
    counts.set(value, entry);
  }
  // Slots go to the most common values in order; the tail folds into grey.
  const ranked = [...counts.entries()].sort((a, b) => b[1].count - a[1].count || a[1].label.localeCompare(b[1].label));
  const assigned = new Map<string, string>();
  const legend: LegendItem[] = [];
  ranked.slice(0, 8).forEach(([value, entry], index) => {
    const color = tokenColor(`--chart-${index + 1}`);
    assigned.set(value, color);
    legend.push({ label: entry.label, color });
  });
  const hasBlank = model.nodes.some((node) => node.kind !== "external" && !key(node));
  if (ranked.length > 8 || hasBlank) {
    const parts = [ranked.length > 8 ? `Other (${ranked.length - 8})` : "", hasBlank ? "None" : ""].filter(Boolean);
    legend.push({ label: parts.join(" or "), color: other });
  }
  const external = tokenColor("--text-muted");
  legend.push({ label: "External group", color: external });
  return {
    colorOf: (node) => (node.kind === "external" ? external : assigned.get(key(node)) ?? other),
    legend,
  };
}

// ── Formatting and export ────────────────────────────────────────────────

export function humanBytes(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  const units = ["B", "KB", "MB", "GB", "TB", "PB"];
  let amount = value;
  let unit = 0;
  while (amount >= 1024 && unit < units.length - 1) {
    amount /= 1024;
    unit += 1;
  }
  return `${amount >= 100 || unit === 0 ? Math.round(amount) : amount.toFixed(1)} ${units[unit]}`;
}

const integer = new Intl.NumberFormat("en-US");
export function count(value: number | null | undefined): string {
  return value === null || value === undefined ? "—" : integer.format(value);
}

export function money(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  return new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: value < 100 ? 2 : 0 }).format(value);
}

export type Peer = { node: ModelNode; edge: EstateMapEdge; outbound: boolean };

/** Busiest traffic peers of a node, by flows. */
export function topPeers(model: Model, node: ModelNode, limit = 10): Peer[] {
  return node.incident
    .map((index) => model.edges[index])
    .filter((edge) => edge.kind === "talks_to")
    .map((edge) => ({ edge, outbound: edge.source === node.id, node: model.byId.get(edge.source === node.id ? edge.target : edge.source)! }))
    .sort((a, b) => (b.edge.flows ?? 0) - (a.edge.flows ?? 0))
    .slice(0, limit);
}

export type TableColumn = {
  key: string;
  label: string;
  numeric?: boolean;
  value: (node: ModelNode) => string | number | null;
  display?: (node: ModelNode) => string;
};

export const TABLE_COLUMNS: TableColumn[] = [
  { key: "label", label: "Name", value: (node) => node.label },
  { key: "kind", label: "Kind", value: (node) => KIND_LABELS[node.kind] ?? node.kind },
  { key: "subscription", label: "Subscription", value: (node) => node.subscriptionName || node.subscriptionId },
  { key: "resourceGroup", label: "Resource group", value: (node) => node.resourceGroup },
  { key: "region", label: "Region", value: (node) => node.region },
  { key: "env", label: "Environment", value: (node) => node.env },
  { key: "workload", label: "Workload", value: (node) => node.workload },
  { key: "monthlyCost", label: "Monthly cost", numeric: true, value: (node) => node.monthlyCost, display: (node) => money(node.monthlyCost) },
  { key: "recommendations", label: "Open recs", numeric: true, value: (node) => node.recommendations?.open ?? 0, display: (node) => count(node.recommendations?.open ?? 0) },
  { key: "savings", label: "Savings / month", numeric: true, value: (node) => node.recommendations?.monthlySavings ?? 0, display: (node) => ((node.recommendations?.monthlySavings ?? 0) > 0 ? money(node.recommendations!.monthlySavings) : "—") },
  { key: "status", label: "Status", value: (node) => node.status },
  { key: "flags", label: "Flags", value: (node) => (node.flags ?? []).map((flag) => FLAG_LABELS[flag] ?? flag).join(", ") },
  { key: "flows", label: "Flows", numeric: true, value: (node) => node.traffic?.flows ?? null, display: (node) => count(node.traffic?.flows ?? null) },
  { key: "peers", label: "Peers", numeric: true, value: (node) => node.traffic?.peers ?? null, display: (node) => count(node.traffic?.peers ?? null) },
];

function csvCell(value: unknown): string {
  const text = value === null || value === undefined ? "" : String(value);
  return /[",\n\r]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}

export function nodesCsv(nodes: ModelNode[]): string {
  const header = [...TABLE_COLUMNS.map((column) => column.label), "Canonical id"];
  const lines = nodes.map((node) => [...TABLE_COLUMNS.map((column) => column.value(node)), node.canonicalId].map(csvCell).join(","));
  return [header.map(csvCell).join(","), ...lines].join("\n");
}

export function downloadText(name: string, mime: string, content: string) {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([content], { type: mime }));
  link.download = name;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(link.href), 0);
}

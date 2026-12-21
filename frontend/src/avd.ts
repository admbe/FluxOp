/**
 * Azure Virtual Desktop page: types, fetchers and formatters
 * (docs/AVD-MONITORING.md). Payloads mirror api/avd_report.py.
 */
import { request } from "./api";

export type AvdTab =
  | "overview"
  | "reliability"
  | "errors"
  | "performance"
  | "hosts"
  | "users"
  | "utilization"
  | "clients"
  | "cost"
  | "estate"
  | "coverage";

export const AVD_TABS: { id: AvdTab; label: string }[] = [
  { id: "overview", label: "Overview" },
  { id: "reliability", label: "Connection reliability" },
  { id: "errors", label: "Diagnostics" },
  { id: "performance", label: "Connection performance" },
  { id: "hosts", label: "Session hosts" },
  { id: "users", label: "Users" },
  { id: "utilization", label: "Utilization" },
  { id: "clients", label: "Clients" },
  { id: "cost", label: "Cost & efficiency" },
  { id: "estate", label: "Estate cost" },
  { id: "coverage", label: "Health & coverage" },
];

export const AVD_DAY_OPTIONS = [1, 2, 7, 14, 30, 90, 180, 365] as const;

export interface AvdFilters {
  days: number;
  hostPools: string[];
  subscriptions: string[];
}

export interface AvdFiltersEcho extends AvdFilters {
  windowStart: string;
  windowEnd: string;
  bucket: "hour" | "day";
}

export interface AvdNotCollected {
  status: "not_collected" | "invalid";
  filters: AvdFiltersEcho;
  message: string;
}

export interface AvdHostPoolOption {
  id: string;
  name: string;
  subscriptionId: string;
  location: string;
  hostPoolType: string;
  sessionHosts: number;
}

export interface AvdMeta {
  status: "ok" | "not_collected";
  hostPools: AvdHostPoolOption[];
  subscriptions: string[];
  collection: {
    lastRun: { status: string; startedAt: string | null; completedAt: string | null; message: string } | null;
    inventoryCollectedAt: string | null;
    dataRange: { first: string | null; last: string | null; connections: number } | null;
    forbiddenWorkspaces: string[];
    schedule: string;
  };
  message: string;
}

export interface AvdConnectionSummary {
  connections: number;
  succeeded: number;
  failed: number;
  inProgress: number;
  successRate: number | null;
  users: number;
  timeToConnectP50Ms: number | null;
  timeToConnectP95Ms: number | null;
  logonP50Ms: number | null;
  rttP50Ms: number | null;
  shortpathShare: number | null;
  sessionHours: number | null;
  usersWithFailures: number;
  newSessions: number;
  timeToConnectNewP50Ms: number | null;
  groupPolicyP50Ms: number | null;
}

export interface AvdTrendPoint {
  bucket: string;
  connections: number;
  succeeded: number;
  failed: number;
  successRate: number | null;
  users: number;
  timeToConnectP50Ms: number | null;
  timeToConnectP95Ms: number | null;
  logonP50Ms: number | null;
  rttP50Ms: number | null;
}

export interface AvdPoolStats {
  connections: number;
  succeeded?: number;
  failed?: number;
  successRate?: number | null;
  users?: number;
  usersWithFailures?: number;
  timeToConnectP50Ms?: number | null;
  timeToConnectP95Ms?: number | null;
  logonP50Ms?: number | null;
  profileLoadP50Ms?: number | null;
  shellReadyP50Ms?: number | null;
  rttP50Ms?: number | null;
  rttP95Ms?: number | null;
  bandwidthP50Kbps?: number | null;
  firstFrameP50Ms?: number | null;
  shortpathShare?: number | null;
  sessionHours?: number | null;
  lastConnection?: string | null;
  groupPolicyP50Ms?: number | null;
  newSessions?: number;
}

export interface AvdPoolRow extends AvdPoolStats {
  id: string;
  name: string;
  hostPoolType?: string;
  loadBalancerType?: string;
  maxSessionLimit?: number | null;
  location?: string;
}

export interface AvdGroupRow {
  key: string;
  label?: string;
  connections: number;
  succeeded: number;
  failed: number;
  successRate: number | null;
  users: number;
  timeToConnectP50Ms: number | null;
  rttP50Ms: number | null;
  rttP95Ms: number | null;
}

export interface AvdHostState {
  total: number;
  available: number;
  unavailable: number;
  shutdown: number;
  other: number;
  drain: number;
  sessions: number;
}

export interface AvdErrorGuidance {
  category: "network" | "sign_in" | "profile" | "session_host" | "service" | "other";
  categoryLabel: string;
  owner: string;
  meaning: string;
  action: string;
  learnMore: string;
  known: boolean;
}

export interface AvdErrorCategory {
  category: AvdErrorGuidance["category"];
  label: string;
  owner: string;
  errors: number;
  userCodePairs: number;
  codes: number;
  share: number | null;
}

export interface AvdErrorCode {
  codeSymbolic: string;
  code: string;
  count: number;
  users: number;
  hostPools: number;
  serviceError: boolean;
  activityType: string;
  source: string;
  message: string;
  lastSeen: string | null;
  firstSeen: string | null;
  guidance: AvdErrorGuidance;
}

export interface AvdOverview {
  status: "ok";
  filters: AvdFiltersEcho;
  summary: AvdConnectionSummary & {
    errors: number;
    usersWithErrors: number;
    hostPools: number;
    sessionHosts: AvdHostState;
    peakActiveSessions: number | null;
    peakAt: string | null;
    latestActiveSessions: number | null;
  };
  trend: AvdTrendPoint[];
  hostPools: AvdPoolRow[];
  topErrors: AvdErrorCode[];
}

export interface AvdReliability {
  status: "ok";
  filters: AvdFiltersEcho;
  summary: AvdConnectionSummary;
  trend: AvdTrendPoint[];
  byHostPool: AvdPoolRow[];
  byClient: AvdGroupRow[];
  byGatewayRegion: AvdGroupRow[];
  failureReasons: { reason: string; connections: number; users: number; serviceError: boolean }[];
  disconnectReasons: { reason: string; connections: number }[];
  topFailingUsers: { user: string; failed: number; connections: number; successRate: number | null; lastError: string; lastFailure: string | null }[];
}

export interface AvdRecentError {
  occurredAt: string | null;
  user: string;
  hostPoolId: string;
  hostPool: string;
  activityType: string;
  source: string;
  codeSymbolic: string;
  code: string;
  message: string;
  serviceError: boolean;
  correlationId: string;
  operation: string;
}

export interface AvdErrors {
  status: "ok";
  filters: AvdFiltersEcho;
  summary: { errors: number; users: number; codes: number };
  byCode: AvdErrorCode[];
  byCategory: AvdErrorCategory[];
  byActivity: { activityType: string; count: number }[];
  trendCodes: string[];
  trend: Array<{ bucket: string; total: number } & Record<string, number | string>>;
  recent: AvdRecentError[];
}

export interface AvdPerformance {
  status: "ok";
  filters: AvdFiltersEcho;
  summary: AvdConnectionSummary;
  trend: AvdTrendPoint[];
  timeToConnectBands: { band: string; connections: number }[];
  logon: {
    timeToConnectP50Ms: number | null;
    firstFrameP50Ms: number | null;
    logonP50Ms: number | null;
    profileLoadP50Ms: number | null;
    shellReadyP50Ms: number | null;
    credentialPromptP50Ms: number | null;
    logonP95Ms: number | null;
    profileLoadP95Ms: number | null;
    logonSamples: number;
    profileSamples: number;
    shellSamples: number;
    groupPolicyP50Ms: number | null;
    groupPolicyP95Ms: number | null;
  };
  transport: { transport: string; connections: number; rttP50Ms: number | null; rttP95Ms: number | null; failed: number }[];
  byHostPool: AvdPoolRow[];
  byGatewayRegion: AvdGroupRow[];
}

export interface AvdMetricSummary {
  average: number | null;
  p95: number | null;
  maximum: number | null;
  coveragePercent: number | null;
  windowEnd: string | null;
}

export interface AvdSessionHost {
  id: string;
  name: string;
  hostPoolId: string;
  hostPool: string;
  maxSessionLimit: number | null;
  status: string;
  allowNewSession: boolean | null;
  sessions: number;
  assignedUser: string;
  agentVersion: string;
  osVersion: string;
  updateState: string;
  lastHeartBeat: string | null;
  failedHealthChecks: string[];
  vmResourceId: string;
  vmSize: string;
  powerState: string;
  hoursReporting: number;
  availabilityPercent: number | null;
  hoursUnavailable: number;
  peakSessions: number | null;
  averageSessions: number | null;
  hoursFailingChecks: number;
  recentFailedChecks: { check: string; label: string; message: string }[];
  lastReportedHour: string | null;
  connections: number;
  failedConnections: number;
  users: number;
  logonP50Ms: number | null;
  profileLoadP50Ms: number | null;
  perfCounters: {
    cpuAverage: number | null;
    cpuP95: number | null;
    cpuMax: number | null;
    availableMbMin: number | null;
    inputDelayP95Ms: number | null;
    hours: number;
  } | null;
  vmTelemetry: { cpu?: AvdMetricSummary; memory?: AvdMetricSummary } | null;
}

export interface AvdSessionHosts {
  status: "ok";
  filters: AvdFiltersEcho;
  summary: AvdHostState & {
    latestAgentVersion: string;
    behindLatestAgent: number;
    failingHealthChecks: number;
    withPerfCounters: number;
    withVmTelemetry: number;
  };
  agentVersions: { version: string; hosts: number; latest: boolean }[];
  hosts: AvdSessionHost[];
}

export interface AvdUserRow {
  user: string;
  connections: number;
  succeeded: number;
  failed: number;
  successRate: number | null;
  lastConnection: string | null;
  hostPools: string[];
  sessionHosts: number;
  clients: string[];
  timeToConnectP50Ms: number | null;
  logonP50Ms: number | null;
  rttP50Ms: number | null;
  errors: number;
  sessionHours: number | null;
  lastFailure: string;
}

export interface AvdUsers {
  status: "ok";
  filters: AvdFiltersEcho;
  search: string;
  total: number;
  limit: number;
  users: AvdUserRow[];
}

export interface AvdUserConnection {
  startedAt: string | null;
  connectedAt: string | null;
  completedAt: string | null;
  outcome: "succeeded" | "failed" | "in_progress";
  hostPool: string;
  sessionHost: string;
  client: string;
  clientVersion: string;
  clientOs: string;
  transport: string;
  udpType: string;
  gatewayRegion: string;
  timeToConnectMs: number | null;
  logonMs: number | null;
  profileLoadMs: number | null;
  shellReadyMs: number | null;
  rttP50Ms: number | null;
  bandwidthP50Kbps: number | null;
  firstError: string;
  disconnectReason: string;
  sessionSeconds: number | null;
  correlationId: string;
  resource: string;
  connectionType: string;
  groupPolicyMs: number | null;
  newSession: boolean;
}

export interface AvdUserDetail {
  status: "ok";
  filters: AvdFiltersEcho;
  user: string;
  summary: { connections: number; succeeded: number; failed: number; successRate: number | null; errors: number };
  connections: AvdUserConnection[];
  errors: { occurredAt: string | null; codeSymbolic: string; message: string; activityType: string; source: string; serviceError: boolean; correlationId: string; hostPool: string }[];
}

export interface AvdDemandStats {
  peak: number;
  p99: number | null;
  p95: number | null;
  p90: number | null;
  median: number | null;
  mean: number;
}

export interface AvdDemand {
  measures: { active?: AvdDemandStats; disconnected?: AvdDemandStats; total?: AvdDemandStats };
  dailyPeaks: { weekdayMedian: number | null; weekdayMax: number | null; weekendMedian: number | null; weekendMax: number | null };
  licenceCurve: { licences: number; hoursOverActive: number; hoursOverTotal: number; daysOverActive: number; label: string }[];
  hours: number;
  days: number;
}

export interface AvdUtilization {
  status: "ok";
  filters: AvdFiltersEcho;
  summary: { peakActiveSessions: number | null; peakAt: string | null; latestActiveSessions: number | null; latestHour: string | null };
  concurrency: { hour: string; activeSessions: number; disconnectedSessions: number; hostsAvailable: number; hostsReporting: number }[];
  demand: AvdDemand;
  heatmap: { dayOfWeek: number; hour: number; averageSessions: number | null; maxSessions: number }[];
  hostPools: {
    id: string;
    name: string;
    hostPoolType: string;
    maxSessionLimit: number | null;
    peakSessions: number;
    averageSessions: number | null;
    hostsAtPeak: number;
    averageHostsAvailable: number | null;
    maxHostsAvailable: number;
    peakOccupancyPercent: number | null;
    idleHostHours: number;
    hostHours: number;
    idleHourShare: number | null;
  }[];
  autoscale: {
    scalingPlanId: string;
    scalingPlan: string;
    hostPoolId: string;
    hostPool: string;
    evaluations: number;
    failedEvaluations: number;
    averageOccupancyPercent: number | null;
    maxOccupancyPercent: number | null;
    averageActiveHosts: number | null;
    averageTotalHosts: number | null;
    averageSessions: number | null;
    commonPhase: string;
    lastReason: string;
    lastEvaluatedAt: string | null;
    capacityThresholdPercent: number | null;
    minActiveHostsPercent: number | null;
  }[];
}

export interface AvdClients {
  status: "ok";
  filters: AvdFiltersEcho;
  summary: { clientTypes: number; usersWithClientVersion: number; usersNotOnLatestSeen: number };
  byClient: AvdGroupRow[];
  versions: { clientType: string; label: string; version: string; connections: number; users: number; successRate: number | null; lastSeen: string | null; latestSeenForClient: boolean }[];
  byOs: AvdGroupRow[];
}

export interface AvdCoverage {
  status: "ok";
  filters: AvdFiltersEcho;
  summary: {
    hostPools: number;
    hostPoolsWithoutDiagnostics: number;
    hostPoolsMissingCategories: number;
    pooledWithoutScalingPlan: number;
    scaledPoolsWithoutAutoscaleLogs: number;
    workspacesForbidden: number;
    sessionHosts: number;
    hostsWithPerfCounters: number;
    unhealthyHosts: number;
    latestAgentVersion: string;
    hostsBehindLatestAgent: number;
  };
  hostPools: {
    id: string;
    name: string;
    hostPoolType: string;
    sessionHosts: number;
    hasDiagnostics: boolean;
    diagnosticsRead: boolean;
    missingCategories: string[];
    workspaces: string[];
    scalingPlan: { name: string; enabled: boolean; id: string } | null;
    needsScalingPlan: boolean;
    hostsWithPerfCounters: number;
  }[];
  scalingPlans: { id: string; name: string; hostPools: string[]; hasDiagnostics: boolean; missingCategories: string[]; timeZone: string }[];
  workspaces: {
    id: string;
    name: string;
    subscriptionId: string;
    resourceGroup: string;
    retentionInDays: number | null;
    perfOnly: boolean;
    access: "ok" | "forbidden" | "unresolved" | "pending";
    streams: { stream: string; status: string; collectedThrough: string | null; message: string }[];
  }[];
  agentVersions: { version: string; hosts: number; latest: boolean }[];
  osVersions: { version: string; hosts: number }[];
  unhealthyHosts: { name: string; hostPool: string; status: string; failedHealthChecks: string[]; updateState: string; updateErrorMessage: string; lastHeartBeat: string | null }[];
}

export interface AvdCostPool {
  id: string;
  name: string;
  hostPoolType: string;
  sessionHosts: number;
  hostsSeen: number;
  hostsUnregistered: number;
  unregisteredCost: number | null;
  resourceGroups: string[];
  scalingPlan: string;
  amortizedCost: number | null;
  monthlyCost: number | null;
  annualCost: number | null;
  actualCost: number | null;
  computeCost: number | null;
  storageCost: number | null;
  networkCost: number | null;
  connections: number;
  users: number;
  sessionHours: number | null;
  costPerUser: number | null;
  costPerSessionHour: number | null;
  capacityMeasured: boolean;
  hostHoursOn: number | null;
  computeCostPerHostHour: number | null;
  idleHostHours: number | null;
  excessHostHours: number | null;
  excessShare: number | null;
  excessComputeCost: number | null;
  billedComputeCost: number | null;
  excessBilledComputeCost: number | null;
  capacityDays: number;
  unitCostBasis: number | null;
  peakSessions: number;
  hostsOnAtPeak: number;
  hostsNeededAtPeak: number;
}

export interface AvdCost {
  status: "ok";
  filters: AvdFiltersEcho;
  window: { start: string; end: string; days: number };
  currency: string | null;
  method: string;
  summary: {
    amortizedCost: number | null;
    monthlyCost: number | null;
    annualCost: number | null;
    hostsSeen: number;
    hostsUnregistered: number;
    unregisteredCost: number | null;
    actualCost: number | null;
    computeCost: number | null;
    storageCost: number | null;
    networkCost: number | null;
    users: number;
    sessionHours: number | null;
    costPerUser: number | null;
    costPerSessionHour: number | null;
    hostHoursOn: number;
    excessHostHours: number;
    excessShare: number | null;
    excessComputeCost: number | null;
    excessComputeCostAnnualized: number | null;
    billedComputeCost: number | null;
    excessBilledComputeCost: number | null;
    excessBilledComputeCostAnnualized: number | null;
    poolsWithoutScalingPlan: number;
    resourcesCosted: number;
  };
  hostPools: AvdCostPool[];
  daily: Array<{ date: string; total: number | null; sessionHours: number; users: number } & Record<string, number | string | null>>;
  seriesKeys: string[];
  users: { user: string; allocatedCost: number | null; sessionHours: number; connections: number; hostPools: string[] }[];
  limitations: string[];
}

export interface AvdScaled {
  window: number | null;
  monthly: number | null;
  annual: number | null;
}

export interface AvdEstatePool {
  id: string;
  name: string;
  hostPoolType: string;
  scalingPlan: string;
  sessionHosts: number;
  hostsSeen: number;
  hostsUnregistered: number;
  directCost: number | null;
  unregisteredCost: number | null;
  profileCost: number;
  profileAccounts: string[];
  totalCost: number | null;
  monthlyCost: number | null;
  annualCost: number | null;
  users: number;
  sessionHours: number | null;
  costPerUserMonth: number | null;
  excessHostHours: number | null;
  excessShare: number | null;
  excessBilledComputeCost: number | null;
  idle: boolean;
}

export interface AvdProfileAccount {
  id: string;
  name: string;
  subscriptionId: string;
  resourceGroup: string;
  location: string;
  sku: string;
  kind: string;
  shares: string[];
  provisionedGib: number | null;
  usedGib: number | null;
  usedPercent: number | null;
  premium: boolean;
  cost: number | null;
  monthlyCost: number | null;
  annualCost: number | null;
  hostPools: string[];
  hostPoolIds: string[];
  attribution: "tag" | "resource-group" | "name" | "unattributed";
  inAvdGroups: boolean;
  rightsizeSaving: number | null;
  rightsizeSavingAnnual: number | null;
}

export interface AvdEstate {
  status: "ok";
  filters: AvdFiltersEcho;
  window: { start: string; end: string; days: number };
  currency: string | null;
  method: string;
  factors: { monthly: number; annual: number };
  summary: {
    total: AvdScaled;
    pools: AvdScaled;
    shared: AvdScaled;
    reductions: AvdScaled;
    optimised: AvdScaled;
    planning: AvdScaled;
    headroomPercent: number;
    users: number;
    costPerUserMonth: number | null;
    hostsSeen: number;
    hostsUnregistered: number;
    resourceGroups: number;
    profileAccounts: number;
    profileProvisionedGib: number | null;
    profileUsedGib: number | null;
    sharesCollectedAt: string | null;
  };
  stack: { key: string; label: string; resources: number; cost: number | null; monthlyCost: number | null; annualCost: number | null; note: string }[];
  hostPools: AvdEstatePool[];
  profileStorage: AvdProfileAccount[];
  reductions: { key: string; label: string; cost: number | null; monthlyCost: number | null; annualCost: number | null; basis: string }[];
  shared: { resourceId: string; name: string; resourceType: string; resourceGroup: string; bucket: string; cost: number; monthlyCost: number; annualCost: number }[];
  sharedTotal: number;
  limitations: string[];
}

export type AvdResult<T> = T | AvdNotCollected;

export function isCollected<T extends { status: string }>(value: T | AvdNotCollected): value is T {
  return value.status === "ok";
}

function filterParams(filters: AvdFilters, extra: Record<string, string> = {}): string {
  const params = new URLSearchParams({ days: String(filters.days) });
  if (filters.hostPools.length) params.set("hostPools", filters.hostPools.join(","));
  if (filters.subscriptions.length) params.set("subscriptions", filters.subscriptions.join(","));
  for (const [key, value] of Object.entries(extra)) if (value) params.set(key, value);
  return params.toString();
}

const TAB_PATHS: Record<Exclude<AvdTab, "users">, string> = {
  cost: "cost",
  estate: "estate",
  overview: "overview",
  reliability: "reliability",
  errors: "errors",
  performance: "performance",
  hosts: "session-hosts",
  utilization: "utilization",
  clients: "clients",
  coverage: "coverage",
};

/** Backend export dataset per tab (api/avd_export.py). Tabs whose content is
 *  charts rather than a table have none, so they show no export buttons. */
export const AVD_EXPORT_DATASETS: Partial<Record<AvdTab, string>> = {
  overview: "host-pools",
  hosts: "session-hosts",
  users: "users",
  utilization: "utilization",
  cost: "cost",
  estate: "estate",
  coverage: "coverage",
};

/** CSV or XLSX attachment of one table, under the page's current filters. */
export function avdExportUrl(dataset: string, filters: AvdFilters, format: "csv" | "xlsx"): string {
  return `/api/avd/export?${filterParams(filters, { dataset, format })}`;
}

/** The estate workbook (every sheet), over at least 30 days, at the headroom the Estate cost tab last used. */
export function avdReportUrl(filters: AvdFilters): string {
  let headroom = "10";
  try {
    const stored = window.localStorage.getItem("flux.avd.estate.headroom");
    const value = stored ? (JSON.parse(stored) as { value?: number }).value : undefined;
    if (typeof value === "number" && Number.isFinite(value)) headroom = String(value);
  } catch {
    // Blocked storage: the default headroom applies.
  }
  return `/api/avd/report?${filterParams({ ...filters, days: Math.max(30, filters.days) }, { headroom })}`;
}

export const avdApi = {
  meta: (signal?: AbortSignal) => request<AvdMeta>("/avd/meta", { signal }),
  overview: (filters: AvdFilters, signal?: AbortSignal) =>
    request<AvdResult<AvdOverview>>(`/avd/${TAB_PATHS.overview}?${filterParams(filters)}`, { signal }),
  reliability: (filters: AvdFilters, signal?: AbortSignal) =>
    request<AvdResult<AvdReliability>>(`/avd/${TAB_PATHS.reliability}?${filterParams(filters)}`, { signal }),
  errors: (filters: AvdFilters, signal?: AbortSignal) =>
    request<AvdResult<AvdErrors>>(`/avd/${TAB_PATHS.errors}?${filterParams(filters)}`, { signal }),
  performance: (filters: AvdFilters, signal?: AbortSignal) =>
    request<AvdResult<AvdPerformance>>(`/avd/${TAB_PATHS.performance}?${filterParams(filters)}`, { signal }),
  hosts: (filters: AvdFilters, signal?: AbortSignal) =>
    request<AvdResult<AvdSessionHosts>>(`/avd/${TAB_PATHS.hosts}?${filterParams(filters)}`, { signal }),
  utilization: (filters: AvdFilters, signal?: AbortSignal) =>
    request<AvdResult<AvdUtilization>>(`/avd/${TAB_PATHS.utilization}?${filterParams(filters)}`, { signal }),
  clients: (filters: AvdFilters, signal?: AbortSignal) =>
    request<AvdResult<AvdClients>>(`/avd/${TAB_PATHS.clients}?${filterParams(filters)}`, { signal }),
  coverage: (filters: AvdFilters, signal?: AbortSignal) =>
    request<AvdResult<AvdCoverage>>(`/avd/${TAB_PATHS.coverage}?${filterParams(filters)}`, { signal }),
  cost: (filters: AvdFilters, signal?: AbortSignal) =>
    request<AvdResult<AvdCost>>(`/avd/${TAB_PATHS.cost}?${filterParams(filters)}`, { signal }),
  estate: (filters: AvdFilters, headroom: number, signal?: AbortSignal) =>
    request<AvdResult<AvdEstate>>(`/avd/${TAB_PATHS.estate}?${filterParams(filters, { headroom: String(headroom) })}`, { signal }),
  users: (filters: AvdFilters, search: string, signal?: AbortSignal) =>
    request<AvdResult<AvdUsers>>(`/avd/users?${filterParams(filters, { search })}`, { signal }),
  userDetail: (filters: AvdFilters, user: string, signal?: AbortSignal) =>
    request<AvdResult<AvdUserDetail>>(`/avd/users/detail?${filterParams(filters, { user })}`, { signal }),
};

// ---------------------------------------------------------------- formatting

const NUMBER = new Intl.NumberFormat("en-US");

export function count(value: number | null | undefined): string {
  return value === null || value === undefined ? "–" : NUMBER.format(value);
}

export function pct(value: number | null | undefined, digits = 1): string {
  return value === null || value === undefined ? "–" : `${value.toFixed(digits)}%`;
}

/** Milliseconds as "850 ms", "12.4 s" or "3.1 min". */
export function duration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "–";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  const seconds = ms / 1000;
  if (seconds < 120) return `${seconds.toFixed(seconds < 10 ? 1 : 0)} s`;
  return `${(seconds / 60).toFixed(1)} min`;
}

export function sessionLength(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return "–";
  if (seconds < 3600) return `${Math.round(seconds / 60)} min`;
  const hours = seconds / 3600;
  return hours >= 100 ? `${NUMBER.format(Math.round(hours))} h` : `${hours.toFixed(1)} h`;
}

export function bandwidth(kbps: number | null | undefined): string {
  if (kbps === null || kbps === undefined) return "–";
  return kbps >= 1000 ? `${(kbps / 1000).toFixed(1)} Mbps` : `${Math.round(kbps)} kbps`;
}

/** A UTC bucket label: "Sep 18 14:00" for hours, "Sep 18" for days. */
export function bucketLabel(value: string, bucket: "hour" | "day"): string {
  const date = new Date(value);
  const month = date.toLocaleString("en-US", { month: "short", timeZone: "UTC" });
  const day = date.getUTCDate();
  if (bucket === "day") return `${month} ${day}`;
  return `${month} ${day} ${String(date.getUTCHours()).padStart(2, "0")}:00`;
}

/** Tone for a success rate: green at or above 95%, amber from 85%, red below. */
export function rateTone(value: number | null | undefined): "good" | "warn" | "bad" | "none" {
  if (value === null || value === undefined) return "none";
  if (value >= 95) return "good";
  if (value >= 85) return "warn";
  return "bad";
}

/** Money in the report currency, whole units above 100, cents below. */
export function money(value: number | null | undefined, currency: string | null): string {
  if (value === null || value === undefined) return "–";
  const code = currency && currency !== "Mixed" ? currency : "USD";
  return new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: code,
    maximumFractionDigits: Math.abs(value) >= 100 ? 0 : 2,
  }).format(value);
}

export const WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

export function filtersFromHash(params: URLSearchParams): AvdFilters {
  const days = Number(params.get("days"));
  return {
    days: AVD_DAY_OPTIONS.includes(days as (typeof AVD_DAY_OPTIONS)[number]) ? days : 7,
    hostPools: (params.get("hostPools") ?? "").split(",").filter(Boolean),
    subscriptions: (params.get("subscriptions") ?? "").split(",").filter(Boolean),
  };
}

export function tabFromHash(params: URLSearchParams): AvdTab {
  const value = params.get("tab") as AvdTab | null;
  return value && AVD_TABS.some((tab) => tab.id === value) ? value : "overview";
}

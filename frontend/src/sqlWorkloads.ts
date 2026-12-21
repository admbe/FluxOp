import { request } from "./api";

/* Reports -> SQL: the report's types and its fetchers, plus the admin seed
 * call (api/sql_workload_routes.py, docs/SQL-WORKLOADS.md). No React here. */

export type SqlCostFields = {
  actualM2DCost: number | null;
  actualLastMonthCost: number | null;
  actualMonthlyCostRunRate: number | null;
  mtdPeriodStart: string | null;
  mtdPeriodEnd: string | null;
  currency: string;
};

export type SqlResourceBase = SqlCostFields & {
  resourceId: string;
  name: string;
  resourceType: string;
  kind: string;
  subscriptionId: string;
  subscriptionName: string;
  resourceGroup: string;
  region: string;
  edition: string;
  licence: string;
  version: string;
  image: string;
};

export type SqlVmItem = SqlResourceBase & {
  vmSize: string;
  osType: string;
  osLicence: string;
  signals: string[];
  ruleReachable: boolean;
  registrationId: string;
  powerState: string;
  rightsizing: { status: string; currentSku: string; targetSku: string; estimatedMonthlySaving: number | null; currency: string } | null;
  diskTiering: { disks: number; candidates: number; monthlySavings: number } | null;
  dependencies: number;
  autoSchedule: string;
  onHours7d: { days: number; onHours: number; coverageHours: number } | null;
  sqlLicenceM2DCost: number | null;
  sqlLicenceLastMonthCost: number | null;
};

export type AzureSqlItem = SqlResourceBase & {
  sku: string;
  tier: string;
  objective: string;
  status: string;
  serverId: string;
  serverName: string;
  databases: number | null;
};

export type ArcSqlItem = SqlResourceBase & {
  instanceName: string;
  hostId: string;
  hostName: string;
  status: string;
  databases: number;
};

export type SqlOpportunity = {
  id: string;
  kind: string;
  title: string;
  source: string;
  category: string;
  impact: string;
  confidence: string;
  resourceId: string;
  resourceName: string;
  resourceType: string;
  estimatedMonthlySavings: number | null;
  savingsCurrency: string;
  lifecycleStatus: string;
  acknowledgementStatus: string;
  acknowledgedBy: string;
};

export type LicenceWindow = {
  attributedToSqlVms: number;
  outsideSqlVms: number;
  total: number;
  vmsCharged: number;
  currency: string;
} | null;

export type SqlVirtualTagStatus = {
  dimension: string;
  value: string;
  configured: boolean;
  activeRules: number;
  taggedCount: number;
  untaggedCount: number;
  bySource: Record<string, number>;
};

/* Posture section (api/sql_posture.py): server exposure and identity from the
 * flux-daily collection, Advisor beyond cost, activity log over 30 days. */
export type SqlPostureServer = {
  resourceId: string;
  name: string;
  subscriptionId: string;
  subscriptionName: string;
  resourceGroup: string;
  region: string;
  version: string;
  state: string;
  publicNetworkAccess: string;
  minimalTlsVersion: string;
  restrictOutboundNetworkAccess: string;
  privateEndpoints: number;
  firewallRules: { name: string; startIpAddress: string; endIpAddress: string }[];
  firewallRuleCount: number | null;
  allowAzureServicesRule: boolean;
  openInternetRules: number;
  entraAdmin: { login: string; principalType: string; administratorType: string; tenantId: string } | null;
  externalAdmin: boolean;
  azureADOnlyAuthentication: boolean | null;
  sources: Record<string, string>;
  errors: string[];
  flags: string[];
  flagLabels: string[];
  collectedAt: string | null;
};

export type SqlPostureAdvisorItem = {
  recommendationId: string;
  category: string;
  impact: string;
  problem: string;
  solution: string;
  resourceId: string;
  resourceName: string;
  resourceType: string;
  subscriptionName: string;
  lastUpdated: string | null;
  learnMoreLink: string;
  recommendationTypeId: string;
};

export type SqlActivityEvent = {
  eventId: string;
  resourceId: string;
  subscriptionId: string;
  timestamp: string | null;
  operation: string;
  operationLabel: string;
  status: string;
  subStatus: string;
  caller: string;
  correlationId: string;
  category: string;
  level: string;
};

export type SqlPostureSource = {
  runId?: string;
  collectedAt?: string | null;
  status?: string;
  message?: string;
  itemCount?: number;
  calls?: number;
  detail?: Record<string, unknown>;
};

export type SqlPostureData = {
  status: "ok" | "partial" | "not_collected";
  collectedAt: string | null;
  activityCollectedAt: string | null;
  summary: {
    servers: number;
    publicAccess: number;
    noTlsMinimum: number;
    sqlAuthEnabled: number;
    externalAdmins: number;
    noEntraAdmin: number;
    allowAzureServices: number;
    openInternet: number;
    outboundUnrestricted: number;
    withPrivateEndpoint: number;
    flagged: number;
    advisor: { total: number; byCategory: Record<string, number>; securityHigh: number; highAvailabilityHigh: number };
    activity: { events: number; callers: number; resources: number; days: number; windowStart: string | null; windowEnd: string | null };
  };
  servers: SqlPostureServer[];
  advisor: Record<string, SqlPostureAdvisorItem[]>;
  advisorItems: SqlPostureAdvisorItem[];
  activity: {
    events: SqlActivityEvent[];
    eventCount: number;
    resources: number;
    callers: number;
    operations: { operation: string; count: number }[];
    byCaller: { caller: string; count: number }[];
    byStatus: Record<string, number>;
    windowStart: string | null;
    windowEnd: string | null;
  };
  flagLabels: Record<string, string>;
  sources: { servers: SqlPostureSource; activity: SqlPostureSource };
  method: { version: string; exposure: string; identity: string; advisor: string; activity: string };
};

export type SqlUtilizationDatabase = {
  resourceId: string;
  name: string;
  kind: string;
  serverId: string;
  serverName: string;
  edition: string;
  sku: string;
  inPool: boolean;
  status: "idle" | "low" | "balanced" | "hot" | "unknown";
  reasons: string[];
  coveragePercent: number;
  cpuP95: number | null;
  dtuP95: number | null;
  storagePct: number | null;
};

export type SqlPoolCandidate = {
  serverId: string;
  serverName: string;
  databaseCount: number;
  databases: string[];
  combinedDtuP95: number;
  rationale: string;
};

export type SqlStorageRunway = {
  resourceId: string;
  name: string;
  currentPct: number | null;
  slopePctPerDay: number | null;
  daysToFull: number | null;
  label: string;
};

export type SqlUtilizationData = {
  databases: SqlUtilizationDatabase[];
  counts: Record<string, number>;
  poolCandidates: SqlPoolCandidate[];
  storageRunway: SqlStorageRunway[];
  methodVersion: string;
};

export type SqlLicenseData = {
  registrations: Record<string, unknown>[];
  paygCount: number;
  payg: { resourceId: string; name: string }[];
  arc: Record<string, unknown>[];
  unregisteredVms: string[];
  unregisteredCount: number;
};

export type SqlProtectionData = {
  summary: {
    servers: number; tdeOff: number; defenderOff: number; vaScansOff: number;
    pitrShort: number; noLtr: number; noDr: number; notCollected: number;
  };
  servers: {
    resourceId: string; name: string; databaseCount: number;
    defenderState: string | null; vaScansEnabled: boolean | null;
    failoverGroups: string[];
    databases: {
      name: string; tdeStatus: string | null; pitrDays: number | null;
      backupStorageRedundancy: string; longTermRetention: string | null;
      zoneRedundant: boolean | null;
    }[];
    flags: string[];
  }[];
};

export type SqlVmDiskFinding = {
  vmId: string; disk: string; lun: string; setting: string; expected: string;
  flag: string; flagLabel: string;
};

export type SqlGuestHost = {
  resourceId: string;
  guestCounters: { status: string; counters: string[]; missing: string[]; samples: number; lastSeen: string };
  heartbeat: { status: string; lastHeartbeat: string };
  oom: { hits: number; lastOom: string; vetoDownsize: boolean };
  errorlog: { status: string; counts: Record<string, number>; samples: number };
};

export type SqlGuestData = {
  hosts: SqlGuestHost[];
  collectedAt: string | null;
  vetoes: number;
  sick: number;
  hostCount: number;
};

export type SqlWorkloadReportData = {
  reportId: string;
  generatedAt: string;
  asOf: string;
  currency: string;
  counts: {
    sqlVms: number;
    sqlVmRegistrations: number;
    azureSqlServers: number;
    azureSqlDatabases: number;
    azureSqlManagedInstances: number;
    arcSqlInstances: number;
    arcSqlDatabases: number;
    dependencies: number;
    total: number;
    vmSignals: { registration: number; image: number; name: number; tag: number; ruleReachable: number; seedOnly: number };
  };
  cost: {
    actualM2DCost: number;
    actualLastMonthCost: number | null;
    actualMonthlyCostRunRate: number;
    dependenciesM2DCost: number;
    /** SQL resources plus the disks and NICs attached to the SQL VMs. */
    allInM2DCost: number;
    m2dCostUnknownResources: number;
    lastMonthCostUnknownResources: number;
    mtdPeriodStart: string | null;
    mtdPeriodEnd: string | null;
    lastMonthStart: string;
    lastMonthEnd: string;
    byKind: { sqlVms: number; azureSql: number; arcSql: number };
  };
  licence: {
    mix: Record<string, number>;
    windowsAhb: { enabled: number; notEnabled: number };
    sqlLicenceCharges: { monthToDate: LicenceWindow; lastMonth: LicenceWindow; meterCategory: string; meterPattern: string };
  };
  editions: Record<string, number>;
  virtualTag: SqlVirtualTagStatus;
  vms: SqlVmItem[];
  registrations: SqlResourceBase[];
  azureSql: AzureSqlItem[];
  arcSql: ArcSqlItem[];
  opportunities: SqlOpportunity[];
  opportunitySummary: { count: number; open: number; acknowledged: number; estimatedMonthlySavings: number };
  posture: SqlPostureData;
  utilization: SqlUtilizationData;
  license: SqlLicenseData;
  protection: SqlProtectionData;
  vmDisks: SqlVmDiskFinding[];
  guest: SqlGuestData;
  limitations: string[];
  method: { version: string; classifier: string; costs: string; licenceCharges: string; onHours: string; posture: string };
};

export const ADVISOR_CATEGORY_LABELS: Record<string, string> = {
  Security: "Security",
  HighAvailability: "High availability",
  OperationalExcellence: "Operational excellence",
  Cost: "Cost",
  Performance: "Performance",
};

export type SqlSeedResult = {
  sourceName: string;
  mode: string;
  classified: {
    total: number;
    byKind: Record<string, number>;
    ruleCovered: number;
    overrideCovered: number;
    sqlVms: { total: number; byRule: number; byOverride: number; signals: Record<string, number> };
    overrides: { workload: number; edition: number; licence: number; manualKept: number; total: number };
    rules: number;
    dimensions: number;
  };
  dryRun: {
    valid: boolean;
    hasChanges: boolean;
    summary: Record<string, { added: number; changed: number; removed: number; unchanged: number }>;
    errors: { section: string; location: string; field: string; message: string }[];
    warnings: { section: string; location: string; field: string; message: string }[];
  };
  applied: boolean;
  changeSetId: string | null;
  applySummary: Record<string, { added: number; changed: number; removed: number; unchanged: number }>;
};

export function fetchSqlWorkloads(signal?: AbortSignal): Promise<SqlWorkloadReportData> {
  return request<SqlWorkloadReportData>("/reports/sql-workloads", { signal });
}

export const SQL_WORKLOADS_EXPORT_URL = "/api/reports/sql-workloads/export";

/** Admin only. Without ``apply`` it is a dry run: counts and the diff, nothing written. */
export function seedSqlWorkloadTag(apply: boolean): Promise<SqlSeedResult> {
  return request<SqlSeedResult>(`/admin/virtual-tags/seed/sql-workload${apply ? "?apply=true" : ""}`, { method: "POST" });
}

export function sqlMoney(value: number | null | undefined, code: string): string {
  if (value === null || value === undefined) return "n/a";
  const currency = code && code !== "Mixed" ? code : "USD";
  return new Intl.NumberFormat("en-US", { style: "currency", currency, maximumFractionDigits: 0 }).format(value);
}

export const KIND_LABELS: Record<string, string> = {
  sql_vm: "SQL VM",
  sql_vm_registration: "SQL IaaS registration",
  azure_sql_server: "Azure SQL server",
  azure_sql_database: "Azure SQL database",
  azure_sql_managed_instance: "Azure SQL managed instance",
  arc_sql_instance: "Arc SQL instance",
  arc_sql_database: "Arc SQL database",
  sql_vm_dependency: "Attached disk / NIC",
};

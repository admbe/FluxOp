import { ApiError, formatApiError } from "./api";
import { trackBusy } from "./busy";

/* Reports -> Disk tiering: the report's types, its fetch, and the pure
 * filter / sort / threshold helpers the component uses. Nothing here touches
 * React or the DOM. */

export type DiskGroup = "Attached" | "Reserved (VM deallocated)" | "ASR replica" | "Unattached";
export type DiskStatus =
  | "Strong Candidate"
  | "Review"
  | "Latency / Queue Review"
  | "Keep / Validate"
  | "No metrics in window";

export const DISK_STATUSES: DiskStatus[] = [
  "Strong Candidate",
  "Review",
  "Latency / Queue Review",
  "Keep / Validate",
  "No metrics in window",
];
export const DISK_GROUPS: DiskGroup[] = ["Attached", "Reserved (VM deallocated)", "ASR replica", "Unattached"];

export type DiskTierRecord = {
  diskId: string;
  diskName: string;
  vmId: string;
  vmName: string;
  lun: string | null;
  subscriptionId: string;
  subscriptionName: string;
  resourceGroup: string;
  region: string;
  skuName: string;
  redundancy: string;
  sizeGib: number | null;
  premiumTier: number | null;
  standardTier: number | null;
  provisionedIops: number | null;
  provisionedMbps: number | null;
  diskState: string;
  group: DiskGroup;
  windowHours: number;
  hours: number;
  latencyHours: number;
  readIopsAvg: number | null;
  writeIopsAvg: number | null;
  latencyP95: number | null;
  latencySpikeP95: number | null;
  queueP95: number | null;
  premiumMonthlyPrice: number | null;
  standardMonthlyPrice: number | null;
  currency: string;
  priceMissing: string[];
  p95TotalIops: number | null;
  p95TotalMbps: number | null;
  iopsUtilization: number | null;
  throughputUtilization: number | null;
  status: DiskStatus;
  proposedTier: string;
  estimatedTransactionsMonthly: number | null;
  monthlySavings: number | null;
  annualSavings: number | null;
  rationale: string;
  notes: string;
  opportunityEligible: boolean;
  currentSku: string;
};

export type SavingsCell = { disks: number; annualSavings: number; monthlySavings?: number };
export type HeadlineKey =
  | "switchNowAttached"
  | "switchNowDeallocated"
  | "switchNow"
  | "reviewAttached"
  | "asrDecision"
  | "unattached"
  | "potential";

export type DiskTieringSummary = {
  matrix: { status: DiskStatus; groups: Record<DiskGroup, SavingsCell>; total: SavingsCell }[];
  groupTotals: Record<DiskGroup, SavingsCell>;
  total: SavingsCell;
  headline: Record<HeadlineKey, SavingsCell>;
};

export type DiskTieringThresholds = {
  strongMaxUtilization: number;
  reviewMaxUtilization: number;
  latencyReviewMs: number;
  queueReviewDepth: number;
  windowDays: number;
  hoursPerMonth: number;
};

export type DiskTieringRun = {
  runId: string;
  computedAt: string | null;
  status: string;
  windowStart: string | null;
  windowEnd: string | null;
  windowDays: number;
  diskCount: number;
  pricedCount: number;
  currency: string;
  message: string;
};

export type DiskTieringReportData = {
  status: "ok" | "not_collected";
  run: DiskTieringRun | null;
  thresholds: DiskTieringThresholds;
  defaults: DiskTieringThresholds;
  overridden: boolean;
  currency: string;
  items: DiskTierRecord[];
  summary: DiskTieringSummary;
  limitations: string[];
};

export type ThresholdOverrides = Partial<
  Pick<DiskTieringThresholds, "strongMaxUtilization" | "reviewMaxUtilization" | "latencyReviewMs" | "queueReviewDepth">
>;

export function overrideParams(overrides: ThresholdOverrides): URLSearchParams {
  const params = new URLSearchParams();
  if (overrides.strongMaxUtilization !== undefined) params.set("strongMax", String(overrides.strongMaxUtilization));
  if (overrides.reviewMaxUtilization !== undefined) params.set("reviewMax", String(overrides.reviewMaxUtilization));
  if (overrides.latencyReviewMs !== undefined) params.set("latencyMs", String(overrides.latencyReviewMs));
  if (overrides.queueReviewDepth !== undefined) params.set("queueDepth", String(overrides.queueReviewDepth));
  return params;
}

export function exportUrl(overrides: ThresholdOverrides): string {
  const query = overrideParams(overrides).toString();
  return `/api/reports/disk-tiering/export${query ? `?${query}` : ""}`;
}

export function fetchDiskTiering(
  overrides: ThresholdOverrides,
  signal?: AbortSignal,
): Promise<DiskTieringReportData> {
  return trackBusy(async () => {
    const query = overrideParams(overrides).toString();
    const response = await fetch(`/api/reports/disk-tiering${query ? `?${query}` : ""}`, { signal });
    if (!response.ok) {
      const payload: unknown = await response.json().catch(() => null);
      throw new ApiError(formatApiError(payload, `Request failed (${response.status})`), response.status);
    }
    return (await response.json()) as DiskTieringReportData;
  });
}

export type DiskFilters = {
  search: string;
  group: "" | DiskGroup;
  status: "" | DiskStatus;
  subscription: string;
  region: string;
  savingsOnly: boolean;
};

export const EMPTY_FILTERS: DiskFilters = {
  search: "",
  group: "",
  status: "",
  subscription: "",
  region: "",
  savingsOnly: false,
};

export type SortKey =
  | "diskName"
  | "group"
  | "premiumTier"
  | "p95TotalIops"
  | "p95TotalMbps"
  | "peakUtilization"
  | "latencyP95"
  | "hours"
  | "status"
  | "proposedTier"
  | "monthlySavings"
  | "annualSavings";

export type SortDirection = "asc" | "desc";

export function peakUtilization(record: DiskTierRecord): number | null {
  const values = [record.iopsUtilization, record.throughputUtilization].filter(
    (value): value is number => value !== null && value !== undefined,
  );
  return values.length ? Math.max(...values) : null;
}

export function diskInstance(record: DiskTierRecord): string {
  if (record.lun === "os") return `${record.vmName} · OS disk`;
  if (record.lun !== null && record.lun !== undefined && record.lun !== "") return `${record.vmName} · LUN ${record.lun}`;
  return record.vmName || "No VM attached";
}

export function filterRecords(items: DiskTierRecord[], filters: DiskFilters): DiskTierRecord[] {
  const needle = filters.search.trim().toLowerCase();
  return items.filter((record) => {
    if (filters.group && record.group !== filters.group) return false;
    if (filters.status && record.status !== filters.status) return false;
    if (filters.subscription && record.subscriptionId !== filters.subscription) return false;
    if (filters.region && record.region !== filters.region) return false;
    if (filters.savingsOnly && !(record.monthlySavings !== null && record.monthlySavings > 0)) return false;
    if (!needle) return true;
    return [
      record.diskName,
      record.vmName,
      record.resourceGroup,
      record.subscriptionName,
      record.subscriptionId,
      record.currentSku,
      record.proposedTier,
    ].some((value) => (value || "").toLowerCase().includes(needle));
  });
}

function sortValue(record: DiskTierRecord, key: SortKey): number | string | null {
  switch (key) {
    case "peakUtilization":
      return peakUtilization(record);
    case "status":
      return DISK_STATUSES.indexOf(record.status);
    case "group":
      return DISK_GROUPS.indexOf(record.group);
    default: {
      const value = record[key];
      return typeof value === "number" || typeof value === "string" ? value : null;
    }
  }
}

/** Sort by one column; blanks always sink to the bottom, ties fall back to the disk name. */
export function sortRecords(items: DiskTierRecord[], key: SortKey, direction: SortDirection): DiskTierRecord[] {
  const factor = direction === "asc" ? 1 : -1;
  return [...items].sort((left, right) => {
    const a = sortValue(left, key);
    const b = sortValue(right, key);
    if (a === null && b === null) return left.diskName.localeCompare(right.diskName);
    if (a === null) return 1;
    if (b === null) return -1;
    const order = typeof a === "number" && typeof b === "number" ? a - b : String(a).localeCompare(String(b));
    return order === 0 ? left.diskName.localeCompare(right.diskName) : order * factor;
  });
}

export function subscriptionOptions(items: DiskTierRecord[]): { id: string; name: string }[] {
  const names = new Map<string, string>();
  for (const record of items) names.set(record.subscriptionId, record.subscriptionName || record.subscriptionId);
  return [...names.entries()]
    .map(([id, name]) => ({ id, name }))
    .sort((a, b) => a.name.localeCompare(b.name));
}

export function regionOptions(items: DiskTierRecord[]): string[] {
  return [...new Set(items.map((record) => record.region).filter(Boolean))].sort();
}

export type ThresholdDraft = { strong: string; review: string; latency: string; queue: string };

function trimmed(value: number): string {
  return String(Number(value.toFixed(4)));
}

export function thresholdDraft(thresholds: DiskTieringThresholds): ThresholdDraft {
  return {
    strong: trimmed(thresholds.strongMaxUtilization * 100),
    review: trimmed(thresholds.reviewMaxUtilization * 100),
    latency: trimmed(thresholds.latencyReviewMs),
    queue: trimmed(thresholds.queueReviewDepth),
  };
}

/** Draft inputs -> overrides against the job's thresholds, or a validation message. */
export function parseThresholdDraft(
  draft: ThresholdDraft,
  base: DiskTieringThresholds,
): { overrides: ThresholdOverrides; error: string } {
  const strong = Number(draft.strong) / 100;
  const review = Number(draft.review) / 100;
  const latency = Number(draft.latency);
  const queue = Number(draft.queue);
  if ([strong, review, latency, queue].some((value) => Number.isNaN(value))) {
    return { overrides: {}, error: "Every threshold must be a number." };
  }
  if (strong < 0 || review > 1 || strong > review) {
    return { overrides: {}, error: "Utilisation bands must satisfy 0 ≤ strong ≤ review ≤ 100%." };
  }
  if (latency <= 0 || queue <= 0) {
    return { overrides: {}, error: "Latency and queue depth thresholds must be positive." };
  }
  const overrides: ThresholdOverrides = {};
  if (Math.abs(strong - base.strongMaxUtilization) > 1e-9) overrides.strongMaxUtilization = strong;
  if (Math.abs(review - base.reviewMaxUtilization) > 1e-9) overrides.reviewMaxUtilization = review;
  if (Math.abs(latency - base.latencyReviewMs) > 1e-9) overrides.latencyReviewMs = latency;
  if (Math.abs(queue - base.queueReviewDepth) > 1e-9) overrides.queueReviewDepth = queue;
  return { overrides, error: "" };
}

export function formatMoney(value: number | null | undefined, currency: string, digits = 0): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: currency || "USD",
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  }).format(value);
}

export function formatNumber(value: number | null | undefined, digits = 1): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return new Intl.NumberFormat("en-US", { maximumFractionDigits: digits, minimumFractionDigits: 0 }).format(value);
}

export function formatPercent(value: number | null | undefined, digits = 1): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return `${(value * 100).toFixed(digits)}%`;
}

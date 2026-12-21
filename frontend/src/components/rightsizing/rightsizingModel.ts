/** Shared constants and pure helpers for the right-sizing plan page. */
import type { PlanBucket, PlanLogEntry, RightsizingPlanBoard } from "../../types";

export const UNASSIGNED = "__unassigned__";
export const NODATA = "__nodata__";

export const SPECIAL_COLUMNS = [
  { key: UNASSIGNED, label: "Unassigned", cls: "rz-col--unassigned", hint: "Awaiting a plan decision" },
  { key: NODATA, label: "No monitoring data", cls: "rz-col--nodata", hint: "No telemetry evidence yet" },
  { key: "__review__", label: "Keep on demand", cls: "rz-col--unassigned", hint: "Resolve technical risk before commitment" },
  { key: "__savingsplan__", label: "Savings Plan candidates", cls: "rz-col--savings", hint: "Lifecycle-risk workloads; review commitment amount" },
  { key: "__decommission__", label: "Decommission", cls: "rz-col--decommission", hint: "Turned off, or planned off — saves the whole run rate" },
  { key: "__excluded__", label: "Excluded", cls: "rz-col--excluded", hint: "Keeping size and commitment as they are" },
];
export const DECISIONS = ["Pending", "Confirmed", "Needs discussion", "Deferred"];

// Recommendation "kind" values come from the governed evidence engine as
// machine keys (api/rightsizing.py); humanize them for badges and filters
// rather than showing e.g. the literal string "rightsizing_review".
const ACTION_LABELS: Record<string, string> = {
  resize: "Resize",
  shutdown: "Shutdown",
  rightsizing_review: "Needs review",
};
export function actionLabel(action: string): string {
  return ACTION_LABELS[action] ?? action.replaceAll("_", " ");
}

export function columnLabel(key: string, buckets: PlanBucket[]): string {
  const special = SPECIAL_COLUMNS.find((column) => column.key === key);
  if (special) return special.label;
  const bucket = buckets.find((item) => item.bucketKey === key);
  return bucket ? `${bucket.sku} — ${bucket.region}` : key;
}

export function strategyClass(strategy: string): string {
  const value = strategy.toLowerCase();
  if (value.includes("reservation")) return "rz-chip--ri";
  if (value.includes("savings")) return "rz-chip--sp";
  if (value.includes("keep")) return "rz-chip--keep";
  return "rz-chip--other";
}

export type BucketFormState = {
  mode: "new" | "edit";
  bucketKey?: string;
  region: string;
  sku: string;
  strategy: string;
  refQuantity: string;
  refMonthlyPayg: string;
  refMonthlyRi1y: string;
  refRi1yUpfront: string;
  refMonthlySp1y: string;
  refMonthlySavings: string;
  refReservationCheck: string;
  note: string;
};

export const BLANK_BUCKET_FORM: Omit<BucketFormState, "mode"> = {
  region: "", sku: "", strategy: "1-year reservation", refQuantity: "",
  refMonthlyPayg: "", refMonthlyRi1y: "", refRi1yUpfront: "",
  refMonthlySp1y: "", refMonthlySavings: "", refReservationCheck: "", note: "",
};

export function bucketToForm(bucket: PlanBucket): BucketFormState {
  return {
    mode: "edit",
    bucketKey: bucket.bucketKey,
    region: bucket.region,
    sku: bucket.sku,
    strategy: bucket.strategy || "1-year reservation",
    refQuantity: bucket.refQuantity !== null ? String(bucket.refQuantity) : "",
    refMonthlyPayg: bucket.refMonthlyPayg !== null ? String(bucket.refMonthlyPayg) : "",
    refMonthlyRi1y: bucket.refMonthlyRi1y !== null ? String(bucket.refMonthlyRi1y) : "",
    refRi1yUpfront: bucket.refRi1yUpfront !== null ? String(bucket.refRi1yUpfront) : "",
    refMonthlySp1y: bucket.refMonthlySp1y !== null ? String(bucket.refMonthlySp1y) : "",
    refMonthlySavings: bucket.refMonthlySavings !== null ? String(bucket.refMonthlySavings) : "",
    refReservationCheck: bucket.refReservationCheck,
    note: bucket.note,
  };
}

export function toNumberOrNull(value: string): number | null {
  const trimmed = value.trim();
  if (!trimmed) return null;
  const parsed = Number(trimmed);
  return Number.isFinite(parsed) ? parsed : null;
}

export type ImportTarget = "current" | "existing" | "new";

export type BoardFormState = { mode: "new" | "edit"; id?: string; name: string; description: string };

/** The plan as the JSON envelope the importer accepts, so an export doubles
 *  as a backup that can be re-imported (VMs are re-resolved by name on the
 *  way in). */
export function buildPlanExport(board: RightsizingPlanBoard, fullLog: PlanLogEntry[]) {
  const assignments: Record<string, string> = {};
  const vmMeta: Record<string, {
    decision: string;
    note: string;
    refMonthlyPayg: number | null;
    refMonthlyCommitment: number | null;
    refMonthlySavings: number | null;
    economicsStatus: string;
  }> = {};
  for (const [vmKey, assignment] of Object.entries(board.assignments)) {
    assignments[vmKey] = assignment.bucketKey;
    const hasFigures =
      assignment.refMonthlyPayg !== null
      || assignment.refMonthlyCommitment !== null
      || assignment.refMonthlySavings !== null
      || Boolean(assignment.economicsStatus);
    if ((assignment.decision && assignment.decision !== "Pending") || assignment.note || hasFigures) {
      // The per-VM modeled figures travel with the placement (the importer
      // reads them from vmMeta), so Savings Plan candidate and decommission
      // savings survive an export and re-import.
      vmMeta[vmKey] = {
        decision: assignment.decision,
        note: assignment.note,
        refMonthlyPayg: assignment.refMonthlyPayg,
        refMonthlyCommitment: assignment.refMonthlyCommitment,
        refMonthlySavings: assignment.refMonthlySavings,
        economicsStatus: assignment.economicsStatus,
      };
    }
  }
  const buckets: Record<string, unknown> = {};
  for (const bucket of board.buckets) {
    buckets[bucket.bucketKey] = {
      key: bucket.bucketKey,
      region: bucket.region,
      sku: bucket.sku,
      strategy: bucket.strategy,
      refQuantity: bucket.refQuantity,
      refMonthlyPaygBaseline: bucket.refMonthlyPayg,
      refMonthlyRi1YearCost: bucket.refMonthlyRi1y,
      refRi1YearUpfrontTotal: bucket.refRi1yUpfront,
      refMonthlySp1YearCost: bucket.refMonthlySp1y,
      refMonthlySavingsVsPayg: bucket.refMonthlySavings,
      refExistingReservationCheck: bucket.refReservationCheck,
      note: bucket.note,
    };
  }
  const vms = [
    ...board.vms.map((vm) => ({
      id: vm.vmKey,
      vmName: vm.name,
      subscriptionName: vm.subscriptionName,
      resourceGroup: vm.resourceGroup,
      region: vm.region,
    })),
    ...board.importedUnmatched.map((entry) => ({
      id: entry.vmKey,
      vmName: entry.vmName,
    })),
  ];
  return {
    exportedAtUtc: new Date().toISOString(),
    boardName: board.boardName,
    buckets,
    assignments,
    vmMeta,
    log: fullLog.map((entry) => ({
      ts: entry.ts ? Date.parse(entry.ts) : null,
      vmId: entry.vmKey,
      vmName: entry.vmName,
      from: entry.fromLabel,
      to: entry.toLabel,
      decision: entry.decision,
      note: entry.note,
    })),
    vms,
  };
}

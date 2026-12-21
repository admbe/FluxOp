import { Download, HardDrive, RotateCcw, ShieldAlert, SlidersHorizontal, Zap } from "lucide-react";
import { Fragment, useEffect, useMemo, useState } from "react";
import type { ReactNode } from "react";

import { isAbortError } from "../api";
import {
  DISK_GROUPS,
  DISK_STATUSES,
  EMPTY_FILTERS,
  diskInstance,
  exportUrl,
  fetchDiskTiering,
  filterRecords,
  formatMoney,
  formatNumber,
  formatPercent,
  parseThresholdDraft,
  peakUtilization,
  regionOptions,
  sortRecords,
  subscriptionOptions,
  thresholdDraft,
} from "../diskTiering";
import type {
  DiskFilters,
  DiskGroup,
  DiskStatus,
  DiskTierRecord,
  DiskTieringReportData,
  SortDirection,
  SortKey,
  ThresholdDraft,
  ThresholdOverrides,
} from "../diskTiering";
import { absoluteTime, relativeTime } from "../format";

import { Card, EmptyState, ErrorPanel, Loading } from "./Ui";
import "./DiskTieringReport.css";

const PAGE_SIZE = 200;

const COLUMNS: { key: SortKey; label: string; numeric?: boolean }[] = [
  { key: "diskName", label: "Disk" },
  { key: "group", label: "Group" },
  { key: "premiumTier", label: "Tier" },
  { key: "p95TotalIops", label: "P95 IOPS", numeric: true },
  { key: "p95TotalMbps", label: "P95 MB/s", numeric: true },
  { key: "peakUtilization", label: "Peak util.", numeric: true },
  { key: "latencyP95", label: "P95 latency", numeric: true },
  { key: "hours", label: "Hours", numeric: true },
  { key: "status", label: "Status" },
  { key: "proposedTier", label: "Proposed" },
  { key: "monthlySavings", label: "Monthly", numeric: true },
  { key: "annualSavings", label: "Annual", numeric: true },
];

const STATUS_PILL: Record<DiskStatus, string> = {
  "Strong Candidate": "pill",
  Review: "pill pill--flux",
  "Latency / Queue Review": "pill pill--warning",
  "Keep / Validate": "pill pill--muted",
  "No metrics in window": "pill pill--muted",
};

function MetricCard({ icon, label, value, detail }: { icon: ReactNode; label: string; value: string; detail: string }) {
  return (
    <Card className="report-metric">
      {icon}
      <span>{label}</span>
      <strong>{value}</strong>
      <small>{detail}</small>
    </Card>
  );
}

function disks(count: number): string {
  return `${count.toLocaleString("en-US")} disk${count === 1 ? "" : "s"}`;
}

export function DiskTieringReport({ active }: { active: boolean }) {
  const [overrides, setOverrides] = useState<ThresholdOverrides>({});
  const [data, setData] = useState<DiskTieringReportData | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [draft, setDraft] = useState<ThresholdDraft | null>(null);
  const [draftError, setDraftError] = useState("");
  const [filters, setFilters] = useState<DiskFilters>(EMPTY_FILTERS);
  const [sort, setSort] = useState<{ key: SortKey; direction: SortDirection }>({ key: "monthlySavings", direction: "desc" });
  const [expanded, setExpanded] = useState("");
  const [visible, setVisible] = useState(PAGE_SIZE);

  useEffect(() => {
    // Mounted only while the tab is shown: one request per activation or
    // threshold change, aborted if either changes before it lands.
    if (!active) return;
    const ac = new AbortController();
    setLoading(true);
    fetchDiskTiering(overrides, ac.signal)
      .then((value) => {
        if (ac.signal.aborted) return;
        setData(value);
        setError("");
        setDraft(thresholdDraft(value.thresholds));
      })
      .catch((reason) => {
        if (isAbortError(reason)) return;
        setError(reason instanceof Error ? reason.message : "The disk tiering report could not be loaded.");
      })
      .finally(() => {
        if (!ac.signal.aborted) setLoading(false);
      });
    return () => ac.abort();
  }, [active, overrides]);

  const items = useMemo(() => data?.items ?? [], [data]);
  const rows = useMemo(
    () => sortRecords(filterRecords(items, filters), sort.key, sort.direction),
    [items, filters, sort],
  );
  const subscriptions = useMemo(() => subscriptionOptions(items), [items]);
  const regions = useMemo(() => regionOptions(items), [items]);

  if (error && !data) return <ErrorPanel message={error} />;
  if (!data) return <Loading />;
  if (data.status !== "ok" || !data.run) {
    return (
      <Card>
        <EmptyState
          title="No disk tiering assessment yet"
          description={data.limitations[0] ?? "The flux-disk-tiering job has not produced an assessment."}
        />
      </Card>
    );
  }

  const run = data.run;
  const currency = data.currency || "USD";
  const headline = data.summary.headline;
  const reviewBand = `${formatPercent(data.thresholds.strongMaxUtilization, 0)}–${formatPercent(data.thresholds.reviewMaxUtilization, 0)}`;
  const savingsTotal = rows.reduce((sum, record) => sum + (record.annualSavings ?? 0), 0);

  function updateFilters(next: Partial<DiskFilters>) {
    setFilters((current) => ({ ...current, ...next }));
    setVisible(PAGE_SIZE);
  }

  function toggleSort(key: SortKey, numeric?: boolean) {
    setSort((current) =>
      current.key === key
        ? { key, direction: current.direction === "asc" ? "desc" : "asc" }
        : { key, direction: numeric ? "desc" : "asc" },
    );
  }

  function applyThresholds() {
    if (!draft || !data) return;
    const parsed = parseThresholdDraft(draft, data.defaults);
    setDraftError(parsed.error);
    if (!parsed.error) setOverrides(parsed.overrides);
  }

  function resetThresholds() {
    setDraftError("");
    setOverrides({});
    if (data) setDraft(thresholdDraft(data.defaults));
  }

  function focusCell(status: DiskStatus, group: DiskGroup | "") {
    updateFilters({ status, group });
  }

  return (
    <div className="disk-tiering" aria-busy={loading}>
      <div className="report-metrics-grid">
        <MetricCard
          icon={<Zap size={18} />}
          label="Switch now · per year"
          value={formatMoney(headline.switchNow.annualSavings, currency)}
          detail={`${disks(headline.switchNow.disks)}: strong candidates attached (${formatMoney(headline.switchNowAttached.annualSavings, currency)}) and on deallocated VMs (${formatMoney(headline.switchNowDeallocated.annualSavings, currency)})`}
        />
        <MetricCard
          icon={<SlidersHorizontal size={18} />}
          label="Review band · per year"
          value={formatMoney(headline.reviewAttached.annualSavings, currency)}
          detail={`${disks(headline.reviewAttached.disks)} attached at ${reviewBand} utilisation`}
        />
        <MetricCard
          icon={<ShieldAlert size={18} />}
          label="ASR decision · per year"
          value={formatMoney(headline.asrDecision.annualSavings, currency)}
          detail={`${disks(headline.asrDecision.disks)}: change in ASR replication settings, not on the disk`}
        />
        <MetricCard
          icon={<HardDrive size={18} />}
          label="Unattached · per year"
          value={formatMoney(headline.unattached.annualSavings, currency)}
          detail={`${disks(headline.unattached.disks)}: switch value; deleting saves the full Premium price`}
        />
      </div>

      <Card className="report-table-card disk-tiering-overview">
        <div className="chart-title">
          <div>
            <h2>Annual net savings by status and disk group</h2>
            <p>
              {formatMoney(headline.potential.annualSavings, currency)} per year across {disks(headline.potential.disks)} fits
              Standard SSD limits and nets a saving. Window {absoluteTime(run.windowStart)} to {absoluteTime(run.windowEnd)} ({run.windowDays} days) ·
              assessed {relativeTime(run.computedAt)} · {run.pricedCount.toLocaleString("en-US")} of {disks(run.diskCount)} priced
              {run.status === "partial" ? " · " : ""}
              {run.status === "partial" && <span className="pill pill--warning">Partial collection</span>}
              {data.overridden && <span className="pill pill--flux">What-if thresholds</span>}
            </p>
          </div>
        </div>
        <div className="report-table-wrap disk-tiering-matrix">
          <table>
            <thead>
              <tr>
                <th scope="col">Assessment status</th>
                {DISK_GROUPS.map((group) => (
                  <th key={group} scope="col">{group}</th>
                ))}
                <th scope="col">All groups</th>
              </tr>
            </thead>
            <tbody>
              {data.summary.matrix.map((row) => (
                <tr key={row.status}>
                  <th scope="row"><span className={STATUS_PILL[row.status]}>{row.status}</span></th>
                  {DISK_GROUPS.map((group) => {
                    const cell = row.groups[group];
                    return (
                      <td key={group}>
                        {cell.disks ? (
                          <button type="button" onClick={() => focusCell(row.status, group)} title="Show these disks">
                            <strong>{formatMoney(cell.annualSavings, currency)}</strong>
                            <small>{disks(cell.disks)}</small>
                          </button>
                        ) : (
                          <span className="muted">—</span>
                        )}
                      </td>
                    );
                  })}
                  <td>
                    <button type="button" onClick={() => focusCell(row.status, "")} title="Show these disks">
                      <strong>{formatMoney(row.total.annualSavings, currency)}</strong>
                      <small>{disks(row.total.disks)}</small>
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {data.limitations.length > 0 && (
          <ul className="disk-tiering-limitations">
            {data.limitations.map((limitation) => (
              <li key={limitation}>{limitation}</li>
            ))}
          </ul>
        )}
      </Card>

      {draft && (
        <Card className="report-table-card">
          <div className="chart-title">
            <div>
              <h2>Thresholds</h2>
              <p>
                What-if values re-sort the stored assessment on this page and in the export; the job keeps its own. Job values:{" "}
                strong ≤ {formatPercent(data.defaults.strongMaxUtilization, 0)}, review ≤ {formatPercent(data.defaults.reviewMaxUtilization, 0)},
                latency &gt; {formatNumber(data.defaults.latencyReviewMs)} ms, queue &gt; {formatNumber(data.defaults.queueReviewDepth)}.
              </p>
            </div>
          </div>
          <form
            className="disk-tiering-thresholds"
            onSubmit={(event) => {
              event.preventDefault();
              applyThresholds();
            }}
          >
            <label>
              <span>Strong candidate max utilisation (%)</span>
              <input type="number" min={0} max={100} step="0.5" value={draft.strong} onChange={(event) => setDraft({ ...draft, strong: event.target.value })} />
            </label>
            <label>
              <span>Review max utilisation (%)</span>
              <input type="number" min={0} max={100} step="0.5" value={draft.review} onChange={(event) => setDraft({ ...draft, review: event.target.value })} />
            </label>
            <label>
              <span>Latency review threshold (ms)</span>
              <input type="number" min={0} step="1" value={draft.latency} onChange={(event) => setDraft({ ...draft, latency: event.target.value })} />
            </label>
            <label>
              <span>Queue depth review threshold</span>
              <input type="number" min={0} step="0.1" value={draft.queue} onChange={(event) => setDraft({ ...draft, queue: event.target.value })} />
            </label>
            <div className="disk-tiering-thresholds__actions">
              <button type="submit" className="button" disabled={loading}>Apply</button>
              <button type="button" className="button button--secondary" onClick={resetThresholds} disabled={loading || !data.overridden}>
                <RotateCcw size={14} /> Reset
              </button>
            </div>
          </form>
          {(draftError || error) && <p className="disk-tiering-error" role="alert">{draftError || error}</p>}
        </Card>
      )}

      <Card className="disk-tiering-table-card">
        <div className="filters filters--wrap">
          <label className="search-field">
            <input
              type="search"
              placeholder="Search disk, VM, resource group, SKU"
              value={filters.search}
              onChange={(event) => updateFilters({ search: event.target.value })}
              aria-label="Search disks"
            />
          </label>
          <label className="select-field">
            <select value={filters.group} onChange={(event) => updateFilters({ group: event.target.value as DiskFilters["group"] })} aria-label="Disk group">
              <option value="">All groups</option>
              {DISK_GROUPS.map((group) => <option key={group} value={group}>{group}</option>)}
            </select>
          </label>
          <label className="select-field">
            <select value={filters.status} onChange={(event) => updateFilters({ status: event.target.value as DiskFilters["status"] })} aria-label="Assessment status">
              <option value="">All statuses</option>
              {DISK_STATUSES.map((status) => <option key={status} value={status}>{status}</option>)}
            </select>
          </label>
          <label className="select-field">
            <select value={filters.subscription} onChange={(event) => updateFilters({ subscription: event.target.value })} aria-label="Subscription">
              <option value="">All subscriptions</option>
              {subscriptions.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
            </select>
          </label>
          <label className="select-field">
            <select value={filters.region} onChange={(event) => updateFilters({ region: event.target.value })} aria-label="Region">
              <option value="">All regions</option>
              {regions.map((region) => <option key={region} value={region}>{region}</option>)}
            </select>
          </label>
          <label className="disk-tiering-toggle">
            <input type="checkbox" checked={filters.savingsOnly} onChange={(event) => updateFilters({ savingsOnly: event.target.checked })} />
            <span>With a saving</span>
          </label>
          <span className="disk-tiering-count">
            {disks(rows.length)} · {formatMoney(savingsTotal, currency)}/yr
          </span>
          <button type="button" className="button button--secondary" onClick={() => updateFilters(EMPTY_FILTERS)}>Clear</button>
          <a className="button" href={exportUrl(overrides)}>
            <Download size={14} /> Export XLSX
          </a>
        </div>
        <div className="table-wrap disk-tiering-table">
          <table>
            <thead>
              <tr>
                {COLUMNS.map((column) => (
                  <th
                    key={column.key}
                    scope="col"
                    className={column.numeric ? "is-numeric" : undefined}
                    aria-sort={sort.key === column.key ? (sort.direction === "asc" ? "ascending" : "descending") : "none"}
                  >
                    <button type="button" onClick={() => toggleSort(column.key, column.numeric)}>
                      {column.label}
                      <span aria-hidden="true">{sort.key === column.key ? (sort.direction === "asc" ? " ▲" : " ▼") : ""}</span>
                    </button>
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.slice(0, visible).map((record) => (
                <DiskRow
                  key={record.diskId}
                  record={record}
                  currency={currency}
                  expanded={expanded === record.diskId}
                  onToggle={() => setExpanded(expanded === record.diskId ? "" : record.diskId)}
                />
              ))}
              {rows.length === 0 && (
                <tr>
                  <td colSpan={COLUMNS.length} className="muted">No disks match these filters.</td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
        {rows.length > visible && (
          <div className="disk-tiering-more">
            <button type="button" className="button button--secondary" onClick={() => setVisible(visible + PAGE_SIZE)}>
              Show {Math.min(PAGE_SIZE, rows.length - visible).toLocaleString("en-US")} more of {(rows.length - visible).toLocaleString("en-US")}
            </button>
          </div>
        )}
      </Card>
    </div>
  );
}

function DiskRow({
  record,
  currency,
  expanded,
  onToggle,
}: {
  record: DiskTierRecord;
  currency: string;
  expanded: boolean;
  onToggle: () => void;
}) {
  const proposed = record.proposedTier || "—";
  return (
    <Fragment>
      <tr className={expanded ? "is-expanded" : undefined}>
        <td>
          <button type="button" className="disk-tiering-disk" onClick={onToggle} aria-expanded={expanded}>
            <strong>{record.diskName}</strong>
            <small>{diskInstance(record)}</small>
          </button>
        </td>
        <td>{record.group}</td>
        <td>{record.premiumTier ? `P${record.premiumTier}` : "—"}{record.redundancy === "ZRS" ? " ZRS" : ""}</td>
        <td className="is-numeric">{formatNumber(record.p95TotalIops, 0)}</td>
        <td className="is-numeric">{formatNumber(record.p95TotalMbps, 1)}</td>
        <td className="is-numeric">{formatPercent(peakUtilization(record))}</td>
        <td className="is-numeric">{record.latencyP95 === null ? "—" : `${formatNumber(record.latencyP95, 1)} ms`}</td>
        <td className="is-numeric">{record.hours.toLocaleString("en-US")}</td>
        <td><span className={STATUS_PILL[record.status]}>{record.status}</span></td>
        <td>{proposed}</td>
        <td className="is-numeric">{formatMoney(record.monthlySavings, currency, 2)}</td>
        <td className="is-numeric">{formatMoney(record.annualSavings, currency)}</td>
      </tr>
      {expanded && (
        <tr className="disk-tiering-detail">
          <td colSpan={COLUMNS.length}>
            <p><strong>Decision draft:</strong> {record.rationale}</p>
            <dl>
              <div><dt>Current</dt><dd>{record.currentSku} · {formatNumber(record.sizeGib, 0)} GiB · {formatNumber(record.provisionedIops, 0)} IOPS / {formatNumber(record.provisionedMbps, 0)} MB/s provisioned</dd></div>
              <div><dt>Utilisation</dt><dd>IOPS {formatPercent(record.iopsUtilization)} · throughput {formatPercent(record.throughputUtilization)} · {record.hours.toLocaleString("en-US")} of {record.windowHours.toLocaleString("en-US")} hours with data</dd></div>
              <div><dt>Latency</dt><dd>P95 {formatNumber(record.latencyP95, 1)} ms · spike P95 {formatNumber(record.latencySpikeP95, 1)} ms · queue P95 {formatNumber(record.queueP95, 2)}</dd></div>
              <div><dt>Prices / month</dt><dd>Premium {formatMoney(record.premiumMonthlyPrice, currency, 2)} · Standard {formatMoney(record.standardMonthlyPrice, currency, 2)} · est. transactions {formatMoney(record.estimatedTransactionsMonthly, currency, 2)}</dd></div>
              <div><dt>Scope</dt><dd>{record.subscriptionName || record.subscriptionId} / {record.resourceGroup} / {record.region} · ARG state {record.diskState}{record.opportunityEligible ? " · listed in Opportunities" : ""}</dd></div>
              <div><dt>Notes</dt><dd>{record.notes}</dd></div>
            </dl>
          </td>
        </tr>
      )}
    </Fragment>
  );
}

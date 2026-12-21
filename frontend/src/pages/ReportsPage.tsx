import {
  AlertTriangle,
  ArrowDownRight,
  ArrowUpRight,
  CalendarRange,
  CircleDollarSign,
  DatabaseZap,
  Download,
  Gauge,
  Lightbulb,
  RefreshCw,
  ShieldCheck,
  Tags,
} from "lucide-react";
import { lazy, Suspense, useEffect, useMemo, useRef, useState } from "react";
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  Legend,
  Line,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { api, ApiError, isAbortError } from "../api";
import { announceActivity } from "../busy";
import { DiskTieringReport } from "../components/DiskTieringReport";
import { RequestState } from "../components/RequestState";
import { SqlWorkloadReport } from "../components/SqlWorkloadReport";
import { StorageAuditReport } from "../components/StorageAuditReport";
import { Card, EmptyState, ErrorPanel, Loading, PageHeader, Tabs } from "../components/Ui";
import { VirtualTagsReport } from "../components/VirtualTagsReport";
import { compactNumber, percent, shortType } from "../format";
import { useRequest } from "../hooks/useRequest";
import { REPORT_EXTENSIONS } from "../reportExtensions";
import { useChartColors } from "../theme";
import type { AllocationReport, CommitmentInventory, CostReport, GovernanceReport, SavingsReport, TagHygieneReport, WorkloadReport } from "../types";
import { hashParams, navigateWithParams } from "../viewState";

import { FinancialPlanningReport } from "./FinancialPlanningReport";
import { GeographyReport } from "./GeographyReport";
import { money } from "./reportFormat";


// The built-in sections, then any an optional feature adds (reportExtensions).
type ReportTab = "cost" | "optimization" | "disk-tiering" | "sql" | "storage-audit" | "planning" | "geography" | "governance" | (string & {});

const EXTENSION_PANELS = REPORT_EXTENSIONS.map((extension) => ({ ...extension, Panel: lazy(extension.load) }));

const REPORT_TABS: { id: ReportTab; label: string }[] = [
  { id: "cost", label: "Cost analysis" },
  { id: "optimization", label: "Optimization" },
  { id: "disk-tiering", label: "Disk tiering" },
  { id: "sql", label: "SQL" },
  { id: "storage-audit", label: "Dormant storage" },
  { id: "planning", label: "Financial planning" },
  { id: "geography", label: "Geography" },
  { id: "governance", label: "Governance & allocation" },
  ...REPORT_EXTENSIONS.map(({ id, label }) => ({ id, label })),
];

/** Order-independent identity of a cost-report query. */
function reportQueryKey(params: URLSearchParams): string {
  const sorted = new URLSearchParams(params);
  sorted.sort();
  return sorted.toString();
}
function ReportMetric({
  label,
  value,
  detail,
  icon: Icon,
}: {
  label: string;
  value: string;
  detail: string;
  icon: typeof CircleDollarSign;
}) {
  return (
    <Card className="report-metric">
      <Icon size={18} />
      <span>{label}</span>
      <strong>{value}</strong>
      <small>{detail}</small>
    </Card>
  );
}

export function ReportsPage({ canManage = false }: { canManage?: boolean }) {
  const initial = hashParams();
  const chart = useChartColors();
  const colors = chart.series;
  const initialTab = REPORT_TABS.some((item) => item.id === initial.get("tab"))
    ? (initial.get("tab") as ReportTab)
    : "cost";
  const [tab, setTab] = useState<ReportTab>(initialTab);
  // An extension's section stays mounted (hidden) once opened, so its loaded
  // data and filters survive a switch to another report tab and back.
  const [openedExtensions, setOpenedExtensions] = useState<ReadonlySet<string>>(
    () => new Set(EXTENSION_PANELS.some((item) => item.id === initialTab) ? [initialTab] : []),
  );
  const [optimizationOpened, setOptimizationOpened] = useState(initialTab === "optimization");
  const [planningOpened, setPlanningOpened] = useState(initialTab === "planning");
  // Mount-on-first-visit flags are sticky: once a heavy tab has loaded, it
  // stays mounted (hidden) so its data and filters survive tab switches.
  // Set in an effect — never setState during render.
  useEffect(() => {
    if (EXTENSION_PANELS.some((item) => item.id === tab)) {
      setOpenedExtensions((opened) => (opened.has(tab) ? opened : new Set([...opened, tab])));
    }
    if (tab === "optimization") setOptimizationOpened(true);
    if (tab === "planning") setPlanningOpened(true);
  }, [tab]);
  const loadedTabs = useRef(new Set<ReportTab>());
  const [data, setData] = useState<CostReport | null>(null);
  const [error, setError] = useState("");
  const [costRequestId, setCostRequestId] = useState<string | null>(null);
  const [costRetryKey, setCostRetryKey] = useState(0);
  const [costType, setCostType] = useState("AmortizedCost");
  const [forecastDays, setForecastDays] = useState(30);
  const [currency, setCurrency] = useState("");
  const [subscription, setSubscription] = useState(initial.get("subscriptionId") ?? "");
  const [service, setService] = useState(initial.get("serviceName") ?? "");
  const [resource, setResource] = useState("");
  const [startDate, setStartDate] = useState("");
  const [endDate, setEndDate] = useState("");
  const [costLoading, setCostLoading] = useState(true);
  // Query key of a report already on screen because its response pinned the
  // server-chosen currency; consumed by the next cost-report effect run.
  const pinnedCurrencyQuery = useRef("");
  const [tagHygiene, setTagHygiene] = useState<TagHygieneReport | null>(null);
  const [allocation, setAllocation] = useState<AllocationReport | null>(null);
  const [savings, setSavings] = useState<SavingsReport | null>(null);
  const [commitmentsData, setCommitmentsData] = useState<CommitmentInventory | null>(null);
  const [governanceSubscription, setGovernanceSubscription] = useState("");
  const [governanceAssignment, setGovernanceAssignment] = useState("");
  const [governanceState, setGovernanceState] = useState("NonCompliant");

  // Workload and governance own their request state and render it inside
  // their own tab: a failure shows an error panel with Retry there, instead
  // of an indefinite Loading (and instead of the cost tab's error slot).
  const workload = useRequest<WorkloadReport>(
    (signal) => {
      announceActivity("report-workload", true);
      return api.workloadReport({ signal }).finally(() => announceActivity("report-workload", false));
    },
    { enabled: optimizationOpened },
  );
  const governance = useRequest<GovernanceReport>(
    (signal) => {
      const value = new URLSearchParams();
      if (governanceSubscription) value.set("subscriptionId", governanceSubscription);
      if (governanceAssignment) value.set("assignmentLevel", governanceAssignment);
      if (governanceState) value.set("state", governanceState);
      announceActivity("report-governance", true);
      return api.governanceReport(value, { signal }).finally(() => announceActivity("report-governance", false));
    },
    {
      enabled: tab === "governance",
      keepPreviousData: true,
      deps: [governanceSubscription, governanceAssignment, governanceState],
    },
  );
  const governanceFetching = governance.isFetching;

  const params = useMemo(() => {
    const value = new URLSearchParams({ costType });
    if (currency) value.set("currency", currency);
    if (subscription) value.set("subscriptionId", subscription);
    if (service) value.set("serviceName", service);
    if (resource) value.set("resourceId", resource);
    if (startDate) value.set("startDate", startDate);
    if (endDate) value.set("endDate", endDate);
    if (forecastDays !== 30) value.set("forecastDays", String(forecastDays));
    return value;
  }, [costType, currency, subscription, service, resource, startDate, endDate, forecastDays]);

  function switchTab(next: ReportTab) {
    setTab(next);
    const carried = Object.fromEntries(hashParams().entries());
    navigateWithParams("reports", { ...carried, tab: next });
  }

  useEffect(() => {
    if (tab !== "cost") return;
    const pinned = pinnedCurrencyQuery.current;
    pinnedCurrencyQuery.current = "";
    if (pinned && pinned === reportQueryKey(params)) {
      // The report on screen already answers this query (see below).
      setCostLoading(false);
      return;
    }
    const ac = new AbortController();
    setError("");
    setCostRequestId(null);
    setCostLoading(true);
    announceActivity("report-cost", true);
    api.costReport(params, { signal: ac.signal }).then((result) => {
      if (ac.signal.aborted) return;
      setData(result);
      if (!currency && result.summary.currency) {
        // Pin the server-chosen currency so later filter changes keep it.
        // A request without a currency is answered in exactly that
        // currency, so the params change the pin causes must not fetch the
        // same report a second time.
        const withCurrency = new URLSearchParams(params);
        withCurrency.set("currency", result.summary.currency);
        pinnedCurrencyQuery.current = reportQueryKey(withCurrency);
        setCurrency(result.summary.currency);
      }
    }).catch((reason) => {
      if (isAbortError(reason)) return;
      setError(reason instanceof Error ? reason.message : "The cost report could not load.");
      setCostRequestId(reason instanceof ApiError ? reason.requestId : null);
    }).finally(() => {
      if (!ac.signal.aborted) setCostLoading(false);
      announceActivity("report-cost", false);
    });
    return () => ac.abort();
  }, [tab, params, currency, costRetryKey]);

  // Each tab's reports load on first activation instead of all ten report
  // endpoints firing on mount for sections the visit may never open.
  useEffect(() => {
    if (loadedTabs.current.has(tab)) return;
    loadedTabs.current.add(tab);
    const group: Promise<unknown>[] = [];
    if (tab === "optimization") {
      group.push(
        api.savingsReport().then(setSavings).catch(() => setSavings(null)),
        api.commitments().then(setCommitmentsData).catch(() => setCommitmentsData(null)),
      );
    }
    if (tab === "governance") {
      group.push(
        api.tagHygieneReport().then(setTagHygiene).catch(() => setTagHygiene(null)),
        api.allocationReport().then(setAllocation).catch(() => setAllocation(null)),
      );
    }
    if (!group.length) return;
    announceActivity(`report-${tab}`, true);
    Promise.allSettled(group).finally(() =>
      announceActivity(`report-${tab}`, false),
    );
  }, [tab]);

  const code = data?.summary.currency || currency || "USD";
  const forecastChart = data ? [
    ...data.daily.slice(-30).map((point) => ({
      date: point.date,
      actual: point.amount,
      forecast: null,
      lower: null,
      upper: null,
    })),
    ...data.forecast.points.map((point) => ({
      date: point.date,
      actual: null,
      forecast: point.amount,
      lower: point.lower,
      upper: point.upper,
    })),
  ] : [];
  const taggedPercent = data?.summary.resourceCount
    ? data.summary.taggedResourceCount / data.summary.resourceCount * 100
    : null;
  const changedUp = (data?.summary.changeAmount || 0) >= 0;
  const ChangeIcon = changedUp ? ArrowUpRight : ArrowDownRight;

  return (
    <>
      <PageHeader
        eyebrow="Native Flux reporting"
        title="Cost summary"
        description="Feature-equivalent native reporting guided by Microsoft FinOps Toolkit v14, backed by governed DuckDB measures rather than Power BI."
      />

      <Tabs
        tabs={REPORT_TABS}
        active={tab}
        onChange={switchTab}
        label="Report sections"
        panels={EXTENSION_PANELS.map((item) => item.id)}
      />

      {tab === "cost" && (<>
      <Card className="report-filter-card" aria-busy={costLoading}>
        <div className="filters filters--wrap">
          <label className="select-field">
            <select aria-label="Cost type" value={costType} onChange={(event) => setCostType(event.target.value)}>
              <option value="AmortizedCost">Amortized cost</option>
              <option value="ActualCost">Actual cost</option>
            </select>
          </label>
          <label className="select-field">
            <select aria-label="Currency" value={currency} onChange={(event) => setCurrency(event.target.value)}>
              {(data?.facets.currencies || [currency]).filter(Boolean).map((value) => <option value={value} key={value}>{value}</option>)}
            </select>
          </label>
          <label className="select-field">
            <select aria-label="Subscription filter" value={subscription} onChange={(event) => setSubscription(event.target.value)}>
              <option value="">All subscriptions</option>
              {data?.facets.subscriptions.map((value) => <option value={value.id} key={value.id}>{value.name}</option>)}
            </select>
          </label>
          <label className="select-field">
            <select aria-label="Service filter" value={service} onChange={(event) => setService(event.target.value)}>
              <option value="">All services</option>
              {data?.facets.services.map((value) => <option value={value} key={value}>{value}</option>)}
            </select>
          </label>
          <label className="date-field"><CalendarRange size={15} /><input type="date" aria-label="Start date" value={startDate} min={data?.period.availableStart || undefined} max={endDate || data?.period.availableEnd || undefined} onChange={(event) => setStartDate(event.target.value)} /></label>
          <label className="date-field"><input type="date" aria-label="End date" value={endDate} min={startDate || data?.period.availableStart || undefined} max={data?.period.availableEnd || undefined} onChange={(event) => setEndDate(event.target.value)} /></label>
          <a className="button button--ghost" href={api.costReportExportUrl(params)}>
            <Download size={15} /> CSV
          </a>
          <a
            className="button button--ghost"
            href={api.costReportExportUrl(
              (() => { const next = new URLSearchParams(params); next.set("format", "xlsx"); return next; })(),
            )}
          >
            <Download size={15} /> Excel
          </a>
          <span className={`result-count${costLoading ? " result-count--loading" : ""}`} role="status" aria-live="polite">
            {costLoading ? <><RefreshCw className="spin" size={13} /> Updating results.</> : <>{data?.period.start || "—"} to {data?.period.end || "—"}</>}
          </span>
        </div>
        {resource && (
          <div className="inline-alert">
            <DatabaseZap size={15} />
            <span>Resource drilldown: {resource}</span>
            <button className="button button--ghost" onClick={() => setResource("")}>Clear</button>
          </div>
        )}
      </Card>

      {data && !data.dataCoverage.complete && (
        <div className="freshness-warning">
          <AlertTriangle size={16} />
          <span>
            <strong>
              Cost coverage is incomplete: {data.dataCoverage.completeScopes}/
              {data.dataCoverage.configuredScopes} subscriptions have complete {costType === "ActualCost" ? "actual" : "amortized"} history for this period.
            </strong>{" "}
            Missing or partial: {data.dataCoverage.scopes
              .filter((scope) => !scope.complete)
              .map((scope) => scope.name)
              .join(", ") || "none"}.
            Failed scopes remain visible in Integrations and are retried first.
          </span>
        </div>
      )}

      {error ? <ErrorPanel message={error} requestId={costRequestId} onRetry={() => setCostRetryKey((key) => key + 1)} retrying={costLoading} /> : !data ? <Loading /> : !data.daily.length ? (
        <Card className="report-empty-card"><EmptyState title="No daily cost rows match" description="Change the filters or allow the independent daily cost-history collector to complete more scopes." /></Card>
      ) : (
        <>
          <div className="report-metrics-grid">
            <ReportMetric
              label="Effective cost"
              value={money(data.summary.totalCost, code)}
              detail={`Actual ${money(data.costTypeComparison.ActualCost ?? null, code)} · Amortized ${money(data.costTypeComparison.AmortizedCost ?? null, code)}`}
              icon={CircleDollarSign}
            />
            <ReportMetric label="Period change" value={data.summary.changePercent === null ? "No comparison" : percent(data.summary.changePercent)} detail={`${money(data.summary.changeAmount, code)} versus prior period`} icon={ChangeIcon} />
            <ReportMetric label="Average daily" value={money(data.summary.averageDailyCost, code)} detail={`${money(data.summary.previousCost, code)} prior-period total`} icon={Gauge} />
            <ReportMetric label="Tagged coverage" value={percent(taggedPercent)} detail={`${money(data.summary.untaggedCost, code)} untagged cost`} icon={Tags} />
          </div>

          <div className="report-grid">
            <Card className="chart-card chart-card--wide">
              <div className="chart-title"><div><h2>Daily cost and running total</h2><p>Toolkit Summary and Running total equivalents</p></div><CircleDollarSign size={18} /></div>
              <div className="chart-area">
                <ResponsiveContainer width="100%" height="100%">
                  <AreaChart data={data.daily}>
                    <defs>
                      <linearGradient id="reportDailyFill" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stopColor={chart.primary} stopOpacity={0.35} /><stop offset="100%" stopColor={chart.primary} stopOpacity={0} /></linearGradient>
                    </defs>
                    <CartesianGrid vertical={false} stroke="rgb(var(--border))" />
                    <XAxis dataKey="date" tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 11 }} />
                    <YAxis yAxisId="daily" tickFormatter={(value) => compactNumber(Number(value))} tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 11 }} />
                    <YAxis yAxisId="total" orientation="right" tickFormatter={(value) => compactNumber(Number(value))} tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 11 }} />
                    <Tooltip formatter={(value) => money(Number(value), code)} contentStyle={{ background: "rgb(var(--surface-raised))", border: "1px solid rgb(var(--border-bright))", borderRadius: 10, color: "rgb(var(--text))" }} />
                    <Legend />
                    <Area yAxisId="daily" name="Daily cost" type="monotone" dataKey="amount" stroke={chart.primary} fill="url(#reportDailyFill)" />
                    <Line yAxisId="total" name="Running total" type="monotone" dataKey="cumulative" stroke={chart.info} dot={false} strokeWidth={2} />
                  </AreaChart>
                </ResponsiveContainer>
              </div>
            </Card>

            <Card className="chart-card chart-card--wide">
              <div className="chart-title">
                <div><h2>Operational forecast ({forecastDays} days)</h2><p>{data.forecast.reason}</p></div>
                <div className="fy-outlook__toolbar">
                  {[30, 60, 90].map((days) => (
                    <button
                      key={days}
                      className={`button button--secondary ${forecastDays === days ? "fy-horizon--active" : ""}`}
                      onClick={() => setForecastDays(days)}
                    >
                      {days}d
                    </button>
                  ))}
                  <CalendarRange size={18} />
                </div>
              </div>
              {forecastDays > 60 && (
                <p className="muted">Beyond 60 days the weekday model trends toward a run-rate; use the fiscal-year outlook above for budget horizons.</p>
              )}
              {data.forecast.status === "ready" ? (
                <>
                  <div className="forecast-summary">
                    <span><small>Expected</small><strong>{money(data.forecast.forecastTotal, code)}</strong></span>
                    <span><small>Governed range</small><strong>{money(data.forecast.lowerTotal, code)}–{money(data.forecast.upperTotal, code)}</strong></span>
                    <span><small>Backtest error</small><strong>{data.forecast.backtestMape === null ? "Warming up" : `${data.forecast.backtestMape}% MAPE (${data.forecast.backtestPoints} points)`}</strong></span>
                    {data.forecast.monthly.map((month) => <span key={month.month}><small>{month.month}</small><strong>{money(month.amount, code)} · {money(month.lower, code)}–{money(month.upper, code)}</strong></span>)}
                  </div>
                  <div className="chart-area">
                    <ResponsiveContainer width="100%" height="100%">
                      <AreaChart data={forecastChart}>
                        <CartesianGrid vertical={false} stroke="rgb(var(--border))" />
                        <XAxis dataKey="date" tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 11 }} />
                        <YAxis tickFormatter={(value) => compactNumber(Number(value))} tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 11 }} />
                        <Tooltip formatter={(value) => value === null ? "—" : money(Number(value), code)} contentStyle={{ background: "rgb(var(--surface-raised))", border: "1px solid rgb(var(--border-bright))", borderRadius: 10, color: "rgb(var(--text))" }} />
                        <Legend />
                        <Area name="Lower bound" type="monotone" dataKey="lower" stroke="none" fill={chart.info} fillOpacity={0.12} />
                        <Area name="Upper bound" type="monotone" dataKey="upper" stroke="none" fill={chart.info} fillOpacity={0.12} />
                        <Line name="Actual" type="monotone" dataKey="actual" stroke={chart.primary} dot={false} strokeWidth={2} />
                        <Line name="Forecast" type="monotone" dataKey="forecast" stroke={chart.info} strokeDasharray="5 4" dot={false} strokeWidth={2} />
                      </AreaChart>
                    </ResponsiveContainer>
                  </div>
                </>
              ) : <div className="signal-empty"><DatabaseZap size={24} /><strong>Forecast baseline is {data.forecast.status.replace("_", " ")}</strong><p>{data.forecast.reason}</p></div>}
              <p className="chart-method-note">{data.forecast.methodVersion} · excludes {data.forecast.latencyDays} billed-latency days · data through {data.forecast.dataThrough || "—"} · {data.budgetVariance.reason}</p>
            </Card>

            {[
              ["Subscriptions", data.bySubscription],
              ["Services", data.byService],
              ["Resource groups", data.byResourceGroup],
              ["Regions", data.byRegion],
            ].map(([title, values], chartIndex) => (
              <Card className="chart-card" key={title as string}>
                <div className="chart-title"><div><h2>{title as string}</h2><p>Top contributors in the selected period</p></div><ArrowUpRight size={18} /></div>
                <div className="chart-area">
                  <ResponsiveContainer width="100%" height="100%">
                    <BarChart data={values as { name: string; value: number }[]} layout="vertical" margin={{ left: 8, right: 18 }}>
                      <CartesianGrid horizontal={false} stroke="rgb(var(--border))" />
                      <XAxis type="number" tickFormatter={(value) => compactNumber(Number(value))} tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 11 }} />
                      <YAxis type="category" dataKey="name" width={140} tickFormatter={(value) => value.length > 18 ? `${value.slice(0, 16)}…` : value} tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted-bright))", fontSize: 11 }} />
                      <Tooltip formatter={(value) => money(Number(value), code)} contentStyle={{ background: "rgb(var(--surface-raised))", border: "1px solid rgb(var(--border-bright))", borderRadius: 10, color: "rgb(var(--text))" }} />
                      <Bar dataKey="value" radius={[0, 5, 5, 0]} barSize={14}>
                        {(values as { name: string; value: number }[]).map((_, index) => <Cell key={index} fill={colors[(chartIndex + index) % colors.length]} />)}
                      </Bar>
                    </BarChart>
                  </ResponsiveContainer>
                </div>
              </Card>
            ))}

            <Card className="report-table-card chart-card--wide">
              <div className="chart-title"><div><h2>Top cost movers</h2><p>Largest absolute resource changes versus the matching prior period</p></div><ArrowUpRight size={18} /></div>
              <div className="report-table-wrap">
                <table>
                  <thead><tr><th scope="col">Resource</th><th scope="col">Current</th><th scope="col">Previous</th><th scope="col">Change</th><th scope="col">Change %</th></tr></thead>
                  <tbody>{data.topMovers.resources.map((item) => (
                    <tr key={item.id}>
                      <td title={item.name}><button className="table-link" onClick={() => setResource(item.id)}>{item.name}</button></td>
                      <td>{money(item.current, code)}</td><td>{money(item.previous, code)}</td>
                      <td>{money(item.change, code)}</td><td>{item.changePercent === null ? "New" : percent(item.changePercent)}</td>
                    </tr>
                  ))}</tbody>
                </table>
              </div>
            </Card>

            <Card className="report-table-card chart-card--wide">
              <div className="chart-title"><div><h2>Inventory economics</h2><p>Resource count, effective cost, and cost per resource by type</p></div><DatabaseZap size={18} /></div>
              <div className="report-table-wrap">
                <table>
                  <thead><tr><th scope="col">Resource type</th><th scope="col">Resources</th><th scope="col">Effective cost</th><th scope="col">Cost/resource</th></tr></thead>
                  <tbody>{data.inventory.map((item) => <tr key={item.resourceType}><td>{shortType(item.resourceType)}</td><td>{item.resourceCount.toLocaleString()}</td><td>{money(item.cost, code)}</td><td>{money(item.costPerResource, code)}</td></tr>)}</tbody>
                </table>
              </div>
            </Card>

            <Card className="report-table-card chart-card--wide">
              <div className="chart-title"><div><h2>Top resources</h2><p>Resource-native equivalent of the Toolkit Resources breakdown</p></div><CircleDollarSign size={18} /></div>
              <div className="report-table-wrap">
                <table>
                  <thead><tr><th scope="col">Resource</th><th scope="col">Type</th><th scope="col">Resource group</th><th scope="col">Region</th><th scope="col">Effective cost</th></tr></thead>
                  <tbody>{data.resources.slice(0, 50).map((item) => <tr key={item.resourceId}><td title={item.resourceId}><button className="table-link" onClick={() => setResource(item.resourceId)}>{item.resourceName}</button></td><td>{shortType(item.resourceType)}</td><td>{item.resourceGroup || "—"}</td><td>{item.region || "—"}</td><td>{money(item.cost, code)}</td></tr>)}</tbody>
                </table>
              </div>
            </Card>

            <Card className="report-lineage-card chart-card--wide">
              <strong>{data.lineage.toolkitReference}</strong>
              <span>{data.lineage.source} · {data.lineage.grain}</span>
              {data.lineage.limitations.map((value) => <small key={value}>{value}</small>)}
            </Card>
          </div>
        </>
      )}

      </>)}

      {tab === "optimization" && (<>
      <div className="report-section-heading">
        <div>
          <span>Workload optimization</span>
          <h2>Opportunity and retirement portfolio</h2>
          <p>Native workload reporting combines Advisor, Flux Signals, valuation, persistence, and telemetry evidence.</p>
        </div>
        <Lightbulb size={22} />
        <a className="button button--ghost" href={api.retirementReportExportUrl()}><Download size={15} /> Retirement CSV</a>
      </div>
      <RequestState data={workload.data} error={workload.error} isFetching={workload.isFetching} retry={workload.retry} loadingLabel="Loading the workload report…">
        {(workload) => (
        <>
          <div className="report-metrics-grid">
            <ReportMetric label="Opportunities" value={workload.summary.total.toLocaleString()} detail={`${workload.summary.corroborated.toLocaleString()} corroborated`} icon={Lightbulb} />
            <ReportMetric label="Risk-adjusted value" value={compactNumber(workload.summary.monthlyRiskAdjustedValue)} detail="Estimated monthly, governed confidence" icon={CircleDollarSign} />
            <ReportMetric label="Telemetry ready" value={workload.summary.telemetryReady.toLocaleString()} detail="Findings with governed performance evidence" icon={Gauge} />
            <ReportMetric label="Retirement candidates" value={workload.summary.retirementCandidates.toLocaleString()} detail={`${compactNumber(workload.summary.retirementRiskAdjustedValue)} monthly value identified`} icon={DatabaseZap} />
          </div>
          <div className="report-grid">
            <Card className="chart-card chart-card--wide">
              <div className="chart-title"><div><h2>Savings evidence trend</h2><p>Historical risk-adjusted monthly value captured by valuation snapshots</p></div><CircleDollarSign size={18} /></div>
              <div className="chart-area">
                <ResponsiveContainer width="100%" height="100%">
                  <AreaChart data={workload.savingsTrend}>
                    <CartesianGrid vertical={false} stroke="rgb(var(--border))" />
                    <XAxis dataKey="date" tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 9 }} />
                    <YAxis tickFormatter={(value) => compactNumber(Number(value))} tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 10 }} />
                    <Tooltip formatter={(value) => compactNumber(Number(value))} contentStyle={{ background: "rgb(var(--surface-raised))", border: "1px solid rgb(var(--border-bright))", borderRadius: 10, color: "rgb(var(--text))" }} />
                    <Area type="monotone" dataKey="riskAdjustedValue" stroke={chart.primary} fill={chart.primary} fillOpacity={0.15} />
                  </AreaChart>
                </ResponsiveContainer>
              </div>
            </Card>
            <Card className="report-table-card chart-card--wide">
              <div className="chart-title"><div><h2>Coverage and candidate aging</h2><p>Telemetry gaps and persistence bands requiring attention</p></div><Gauge size={18} /></div>
              <div className="report-table-wrap">
                <table>
                  <thead><tr><th>Dimension</th><th>Status</th><th>Count</th></tr></thead>
                  <tbody>
                    {workload.coverageGaps.map((item) => <tr key={`coverage-${item.status}`}><td>Telemetry</td><td>{item.status}</td><td>{item.count.toLocaleString()}</td></tr>)}
                    {workload.byAge.map((item) => <tr key={`age-${item.name}`}><td>Candidate age</td><td>{item.name}</td><td>{item.count.toLocaleString()}</td></tr>)}
                  </tbody>
                </table>
              </div>
            </Card>
            <Card className="report-table-card chart-card--wide">
              <div className="chart-title"><div><h2>Top governed opportunities</h2><p>Ranked by risk-adjusted monthly value</p></div><Lightbulb size={18} /></div>
              <div className="report-table-wrap">
                <table>
                  <thead><tr><th>Resource</th><th>Finding</th><th>Confidence</th><th>Age</th><th>Risk-adjusted value</th></tr></thead>
                  <tbody>{workload.topOpportunities.map((item) => <tr key={item.id}><td title={item.resourceId}>{item.resourceName || item.title}</td><td>{item.title}</td><td>{item.confidence || "Review"}</td><td>{item.ageDays === null ? "—" : `${item.ageDays}d`}</td><td>{compactNumber(item.monthlyRiskAdjustedSavings || 0)}</td></tr>)}</tbody>
                </table>
              </div>
            </Card>
            <Card className="report-table-card chart-card--wide">
              <div className="chart-title"><div><h2>Retirement candidates</h2><p>Unused and orphaned assets; evidence for review, never auto-remediation</p></div><DatabaseZap size={18} /></div>
              <div className="report-table-wrap">
                <table>
                  <thead><tr><th>Resource</th><th>Type</th><th>Signal</th><th>Age</th><th>Owner tags</th><th>Monthly cost exposure</th><th>Evidence</th></tr></thead>
                  <tbody>{workload.retirementCandidates.map((item) => <tr key={item.id}><td title={item.resourceId}>{item.resourceName || item.title}</td><td>{shortType(item.resourceType)}</td><td>{item.title}</td><td>{item.ageDays === null ? "—" : `${item.ageDays}d`}</td><td>{item.ownershipReady ? item.ownershipTags.join(", ") : "Missing"}</td><td>{item.costExposure === null ? "—" : compactNumber(item.costExposure)}</td><td><a href={api.opportunityEvidenceUrl(item.id)}>Change request</a></td></tr>)}</tbody>
                </table>
              </div>
            </Card>
          </div>
        </>
        )}
      </RequestState>

      </>)}

      {tab === "geography" && (<>
      <div className="report-section-heading">
        <div>
          <span>Geographic lens</span>
          <h2>Cost & efficiency by geography</h2>
          <p>Where the spend is, what drives it, and how efficiently it is bought — from charge-level FOCUS data.</p>
        </div>
      </div>
      <GeographyReport active={tab === "geography"} />
      </>)}

      {tab === "disk-tiering" && (<>
      <div className="report-section-heading">
        <div>
          <span>Storage right-sizing</span>
          <h2>Premium SSD to Standard SSD tiering</h2>
          <p>Same-size Standard SSD tiers for Premium disks whose P95 load fits, net of transaction charges, from Azure Monitor platform metrics and the price sheet.</p>
        </div>
      </div>
      <DiskTieringReport active={tab === "disk-tiering"} />
      </>)}

      {tab === "sql" && <SqlWorkloadReport active canManage={canManage} />}
      {tab === "storage-audit" && <StorageAuditReport active />}

      {tab === "governance" && (<>
      <div className="report-section-heading">
        <div>
          <span>Governance posture</span>
          <h2>Azure Policy compliance</h2>
          <p>Assignment-level posture from Azure Resource Graph across configured subscriptions.</p>
        </div>
        <ShieldCheck size={22} />
      </div>
      <RequestState
        data={governance.data}
        error={governance.error}
        isFetching={governance.isFetching}
        retry={governance.retry}
        loadingLabel="Loading policy compliance…"
        isEmpty={(report) => !report.summary.observedAt}
        empty={<Card className="content-module"><EmptyState title="Policy posture is ready to collect" description="Run the next Azure synchronization to populate assignment-level compliance from PolicyResources." /></Card>}
      >
        {(governance) => (
        <>
          <Card className="report-filter-card" aria-busy={governanceFetching}>
            <div className="filters filters--wrap">
              <label className="select-field">
                <select value={governanceSubscription} onChange={(event) => { setGovernanceSubscription(event.target.value); setGovernanceAssignment(""); }}>
                  <option value="">All subscriptions</option>
                  {governance.bySubscription.map((item) => <option value={item.id} key={item.id}>{item.name}</option>)}
                </select>
              </label>
              <label className="select-field">
                <select value={governanceAssignment} onChange={(event) => setGovernanceAssignment(event.target.value)}>
                  <option value="">All assignments</option>
                  {governance.assignments.map((item) => <option value={item.assignmentId} key={`${item.subscriptionId}-${item.assignmentId}`}>{item.assignmentName}</option>)}
                </select>
              </label>
              <label className="select-field">
                <select value={governanceState} onChange={(event) => setGovernanceState(event.target.value)}>
                  <option value="NonCompliant">Non-compliant resources</option>
                  <option value="Exempt">Exempt resources</option>
                  <option value="">All detailed states</option>
                </select>
              </label>
            </div>
          </Card>
          <div className="report-metrics-grid">
            <ReportMetric label="Compliance" value={percent(governance.summary.compliancePercent)} detail={`${governance.summary.evaluated.toLocaleString()} policy states evaluated`} icon={ShieldCheck} />
            <ReportMetric label="Non-compliant" value={governance.summary.nonCompliant.toLocaleString()} detail="Policy-state records requiring attention" icon={ArrowUpRight} />
            <ReportMetric label="Assignments" value={governance.summary.assignmentCount.toLocaleString()} detail="Across configured subscriptions" icon={DatabaseZap} />
            <ReportMetric label="Exempt" value={governance.summary.exempt.toLocaleString()} detail={`Observed ${(governance.summary.observedAt ?? "").slice(0, 10)}`} icon={Tags} />
          </div>
          <Card className="report-table-card report-wide-card">
            <div className="chart-title"><div><h2>Policy assignments</h2><p>Highest non-compliant counts first</p></div><ShieldCheck size={18} /></div>
            <div className="report-table-wrap">
              <table>
                <thead><tr><th>Assignment</th><th>Subscription</th><th>Evaluated</th><th>Compliant</th><th>Non-compliant</th><th>Exempt</th></tr></thead>
                <tbody>{governance.assignments.map((item) => <tr key={`${item.subscriptionId}-${item.assignmentId}`}><td title={item.assignmentId}><button className="table-link" onClick={() => setGovernanceAssignment(item.assignmentId)}>{item.assignmentName}</button></td><td>{item.subscriptionName}</td><td>{item.evaluated.toLocaleString()}</td><td>{item.compliant.toLocaleString()}</td><td>{item.nonCompliant.toLocaleString()}</td><td>{item.exempt.toLocaleString()}</td></tr>)}</tbody>
              </table>
            </div>
          </Card>
          <Card className="report-table-card report-wide-card">
            <div className="chart-title"><div><h2>Policy resource drilldown</h2><p>Read-only non-compliant and exempt policy states from ARG</p></div><ShieldCheck size={18} /></div>
            <div className="report-table-wrap">
              <table>
                <thead><tr><th>Resource</th><th>Type</th><th>Assignment</th><th>Definition</th><th>State</th><th>Exemption</th></tr></thead>
                <tbody>{governance.resources.map((item) => (
                  <tr key={`${item.assignmentId}-${item.definitionId}-${item.resourceId}`}>
                    <td title={item.resourceId}>{item.resourceName}</td><td>{shortType(item.resourceType)}</td>
                    <td>{item.assignmentName}</td><td title={item.definitionId}>{item.definitionName || shortType(item.definitionId)}</td>
                    <td>{item.complianceState}</td><td title={item.exemptionId}>{item.exemptionId ? shortType(item.exemptionId) : "—"}</td>
                  </tr>
                ))}</tbody>
              </table>
            </div>
          </Card>
        </>
        )}
      </RequestState>

      </>)}

      {planningOpened && <FinancialPlanningReport canManage={canManage} active={tab === "planning"} />}

      {tab === "optimization" && (<>
      {commitmentsData && commitmentsData.summary.activeCount > 0 && (
        <Card className="chart-card chart-card--wide commitments-card">
          <div className="chart-title">
            <div>
              <h2>Reservation posture</h2>
              <p>Active commitments from the tenant-wide inventory, collected daily. Renewal decisions belong on the right-sizing plan board.</p>
            </div>
          </div>
          <div className="forecast-summary">
            <span><small>Active reservations</small><strong>{commitmentsData.summary.activeCount}</strong></span>
            <span><small>VM instances</small><strong>{commitmentsData.summary.vmInstanceQuantity}</strong></span>
            {commitmentsData.summary.fabricCapacityUnits > 0 && (
              <span><small>Fabric capacity units</small><strong>{commitmentsData.summary.fabricCapacityUnits}</strong></span>
            )}
            {commitmentsData.summary.otherQuantity > 0 && (
              <span><small>Other commitment units</small><strong>{commitmentsData.summary.otherQuantity}</strong></span>
            )}
            <span><small>Fleet 30-day utilization</small><strong>{commitmentsData.summary.averageUtilization30d !== null ? `${commitmentsData.summary.averageUtilization30d}%` : "—"}</strong></span>
            <span><small>Expiring ≤ 120 days</small><strong className={commitmentsData.summary.expiringWithin120Days ? "fy-over" : "fy-under"}>{commitmentsData.summary.expiringWithin120Days}</strong></span>
            <span><small>Expiring ≤ 30 days</small><strong className={commitmentsData.summary.expiringWithin30Days ? "fy-over" : "fy-under"}>{commitmentsData.summary.expiringWithin30Days}</strong></span>
          </div>
          <div className="commitments-table" role="table" aria-label="Active reservations">
            <div className="commitments-row commitments-row--head" role="row">
              <span>Name</span><span>SKU</span><span>Region</span><span>Qty</span><span>Term</span><span>Scope</span><span>Util 30d</span><span>Expires</span>
            </div>
            {commitmentsData.reservations.map((item) => (
              <div className={`commitments-row${item.daysToExpiry !== null && item.daysToExpiry <= 120 ? (item.daysToExpiry <= 30 ? " commitments-row--danger" : " commitments-row--warn") : ""}`} role="row" key={item.reservationId || item.name}>
                <span>{item.name}</span>
                <span>{item.sku}</span>
                <span>{item.region}</span>
                <span>{item.quantity}</span>
                <span>{item.term}</span>
                <span>{item.scopeType}</span>
                <span>{item.utilization30d !== null ? `${item.utilization30d.toFixed(1)}%` : "—"}</span>
                <span>{item.expiryDate || "—"}{item.daysToExpiry !== null ? ` (${item.daysToExpiry}d)` : ""}</span>
              </div>
            ))}
          </div>
        </Card>
      )}
      {savings && (savings.summary.acceptedCount + savings.summary.implementedCount + savings.summary.dismissedCount) > 0 && (
        <>
          <div className="report-section-heading section-heading">
            <div>
              <span className="eyebrow">FinOps outcomes</span>
              <h2>Savings realized</h2>
              <p>Recommendations tracked through implementation. Realized savings are measured from cost data — implementation baseline minus current run-rate — not assumed from estimates.</p>
            </div>
          </div>
          <div className="report-metrics-grid">
            <Card><small>Accepted</small><strong>{savings.summary.acceptedCount}</strong><em>{compactNumber(savings.summary.estimatedAcceptedMonthly)} est. monthly</em></Card>
            <Card><small>Implemented</small><strong>{savings.summary.implementedCount}</strong><em>{compactNumber(savings.summary.estimatedImplementedMonthly)} est. monthly</em></Card>
            {/* realizedMonthly is 0 when nothing is measured: no measurement, not $0. */}
            <Card><small>Realized monthly</small><strong>{savings.summary.measuredCount > 0 ? compactNumber(savings.summary.realizedMonthly) : "Not measured yet"}</strong><em>measured on {savings.summary.measuredCount} resources</em></Card>
            <Card><small>Dismissed</small><strong>{savings.summary.dismissedCount}</strong><em>excluded from pipeline</em></Card>
          </div>
          <Card className="report-table-card report-wide-card">
            <div className="chart-title"><div><h2>Tracked recommendations</h2><p>Baseline vs current actual monthly cost</p></div></div>
            <div className="report-table-wrap">
              <table>
                <thead><tr><th>Recommendation</th><th>Status</th><th>Estimated</th><th>Baseline</th><th>Current</th><th>Realized</th><th>By</th></tr></thead>
                <tbody>{savings.items.map((item) => (
                  <tr key={item.opportunityId}>
                    <td title={item.opportunityId}>{item.resourceId ? item.resourceId.split("/").slice(-1)[0] : item.opportunityId.slice(0, 40)}</td>
                    <td>{item.status}</td>
                    <td>{item.estimatedMonthlySavings != null ? compactNumber(item.estimatedMonthlySavings) : "—"}</td>
                    <td>{item.baselineMonthlyCost != null ? compactNumber(item.baselineMonthlyCost) : "—"}</td>
                    <td>{item.currentMonthlyCost != null ? compactNumber(item.currentMonthlyCost) : "—"}</td>
                    <td><strong>{item.realizedMonthlySavings != null ? compactNumber(item.realizedMonthlySavings) : "—"}</strong></td>
                    <td>{item.updatedBy || "—"}</td>
                  </tr>
                ))}</tbody>
              </table>
            </div>
          </Card>
        </>
      )}

      </>)}


      {tab === "governance" && (<>
      <VirtualTagsReport costType={costType} startDate={startDate} endDate={endDate} />
      {allocation && (
        <>
          <div className="report-section-heading section-heading">
            <div>
              <span className="eyebrow">Showback</span>
              <h2>Cost allocation</h2>
              <p>Actual month-to-date spend attributed to cost centers by tag, with shared spend prorated in proportion to direct usage.</p>
            </div>
          </div>
          {allocation.configured && allocation.summary && allocation.centers ? (
            <>
              <div className="report-metrics-grid">
                <Card><small>Allocated</small><strong>{allocation.summary.allocatedPercent ?? "—"}%</strong><em>of {compactNumber(allocation.summary.totalM2DCost)} actual, month to date</em></Card>
                <Card><small>Cost centers</small><strong>{allocation.summary.centerCount}</strong><em>tag keys: {allocation.config.costCenterTags.join(", ")}</em></Card>
                <Card><small>Shared pool prorated</small><strong>{compactNumber(allocation.summary.sharedPool)}</strong><em>{allocation.config.sharedValues.join(", ") || "no shared values configured"}</em></Card>
                <Card><small>Unallocated</small><strong>{compactNumber(allocation.summary.unallocatedCost)}</strong><em>{allocation.summary.unallocatedResourceCount.toLocaleString()} untagged resources — see Tag hygiene</em></Card>
              </div>
              <Card className="report-table-card report-wide-card">
                <div className="chart-title"><div><h2>Cost centers</h2><p>Direct spend plus prorated shared allocation</p></div><a className="button button--ghost" href={api.allocationExportUrl()}><Download size={15} /> Chargeback CSV</a></div>
                <div className="report-table-wrap">
                  <table>
                    <thead><tr><th>Cost center</th><th>Resources</th><th>Direct</th><th>Shared allocation</th><th>Total</th><th>% of spend</th></tr></thead>
                    <tbody>{allocation.centers.map((item) => (
                      <tr key={item.name}>
                        <td>{item.name}</td>
                        <td>{item.resourceCount.toLocaleString()}</td>
                        <td>{compactNumber(item.directCost)}</td>
                        <td>{compactNumber(item.sharedAllocation)}</td>
                        <td><strong>{compactNumber(item.totalCost)}</strong></td>
                        <td>{item.percentOfTotal ?? "—"}%</td>
                      </tr>
                    ))}</tbody>
                  </table>
                </div>
              </Card>
            </>
          ) : (
            <Card>
              <EmptyState
                title="Allocation is not configured"
                description="An administrator sets the cost-center tag keys (and optional shared values) under Integrations. Until then, spend cannot be attributed to cost centers."
              />
            </Card>
          )}
        </>
      )}

      {tagHygiene && (
        <>
          <div className="report-section-heading section-heading">
            <div>
              <span className="eyebrow">Allocation readiness</span>
              <h2>Tag hygiene</h2>
              <p>Spend can only be allocated to cost centers when the resources carrying it are tagged. Untagged spend is unallocatable spend.</p>
            </div>
          </div>
          <div className="report-metrics-grid">
            <Card><small>Tag coverage</small><strong>{tagHygiene.summary.taggedPercent ?? "—"}%</strong><em>{tagHygiene.summary.resourceCount.toLocaleString()} resources assessed</em></Card>
            <Card><small>Tagged spend</small><strong>{tagHygiene.summary.taggedCostPercent ?? "—"}%</strong><em>of {compactNumber(tagHygiene.summary.totalM2DCost)} actual, month to date</em></Card>
            <Card><small>Unallocatable spend</small><strong>{compactNumber(tagHygiene.summary.untaggedM2DCost)}</strong><em>on untagged resources, month to date</em></Card>
            <Card>
              <small>Required-tag compliance</small>
              <strong>{tagHygiene.summary.compliantPercent ?? "—"}%</strong>
              <em>{tagHygiene.summary.requiredTags.length ? tagHygiene.summary.requiredTags.join(", ") : "No required tags configured"}</em>
            </Card>
          </div>
          <div className="report-grid">
            <Card className="report-table-card">
              <div className="chart-title"><div><h2>By subscription</h2><p>Ordered by unallocatable spend</p></div></div>
              <div className="report-table-wrap">
                <table>
                  <thead><tr><th>Subscription</th><th>Resources</th><th>Tagged</th><th>Compliant</th><th>Untagged spend</th></tr></thead>
                  <tbody>{tagHygiene.bySubscription.map((item) => (
                    <tr key={item.subscriptionId}>
                      <td>{item.subscriptionName}</td>
                      <td>{item.resources.toLocaleString()}</td>
                      <td>{item.taggedPercent ?? "—"}%</td>
                      <td>{item.compliantPercent ?? "—"}%</td>
                      <td>{compactNumber(item.untaggedCost)}</td>
                    </tr>
                  ))}</tbody>
                </table>
              </div>
            </Card>
            <Card className="report-table-card">
              <div className="chart-title"><div><h2>Costliest untagged resources</h2><p>Tag these first to raise allocation coverage fastest</p></div></div>
              <div className="report-table-wrap">
                <table>
                  <thead><tr><th>Resource</th><th>Type</th><th>Cost (month to date)</th></tr></thead>
                  <tbody>{tagHygiene.topUntagged.map((item) => (
                    <tr key={item.resourceId}>
                      <td title={item.resourceId}>{item.name}</td>
                      <td>{shortType(item.resourceType)}</td>
                      <td>{compactNumber(item.m2dCost)}</td>
                    </tr>
                  ))}</tbody>
                </table>
              </div>
            </Card>
          </div>
        </>
      )}
      </>)}

      {EXTENSION_PANELS.filter((item) => openedExtensions.has(item.id)).map(({ id, Panel }) => (
        <div
          key={id}
          role="tabpanel"
          id={`tabpanel-${id}`}
          aria-labelledby={`tab-${id}`}
          hidden={tab !== id}
        >
          <Suspense fallback={<Loading />}>
            <Panel canManage={canManage} />
          </Suspense>
        </div>
      ))}

    </>
  );
}

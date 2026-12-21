import {
  ArrowLeft,
  ArrowRight,
  CalendarClock,
  CircleDollarSign,
  Download,
  Search,
  SlidersHorizontal,
  TrendingUp,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { api, isAbortError } from "../api";
import { InlineError, RequestState } from "../components/RequestState";
import { Sparkline } from "../components/Sparkline";
import {
  Card,
  EmptyState,
  PageHeader,
} from "../components/Ui";
import { WatchPinButton } from "../components/WatchPin";
import { compactNumber, relativeTime, shortType, titleCase } from "../format";
import { useAction, useRequest } from "../hooks/useRequest";
import { windowFromParam } from "../lastVisit";
import { useChartColors } from "../theme";
import type { CostAnomalies, CostAnomalyContributor, CostHistoryStatus } from "../types";
import { hashParams, useHashSync } from "../viewState";

function money(value: number | null, currencyCode: string): string {
  if (value === null) return "Not available";
  if (!currencyCode || currencyCode === "Mixed") {
    const suffix = currencyCode === "Mixed" ? " (mixed currencies)" : "";
    return `${value.toLocaleString(undefined, { maximumFractionDigits: 2 })}${suffix}`;
  }
  return Intl.NumberFormat("en-US", {
    style: "currency",
    currency: currencyCode,
    maximumFractionDigits: 2,
  }).format(value);
}
function changePercent(value: number | null): string {
  return value === null ? "new spend" : `${value >= 0 ? "+" : ""}${value.toFixed(1)}%`;
}

type CostAnomaly = CostAnomalies["items"][number];

/** Mergeable slice of a decomposition item onto a contributor row. */
function pickSplit(item: CostAnomalyContributor | undefined): Partial<CostAnomalyContributor> {
  if (!item || item.driver === undefined) return {};
  return {
    quantityCurrent: item.quantityCurrent,
    quantityPrevious: item.quantityPrevious,
    unitPriceCurrent: item.unitPriceCurrent,
    unitPricePrevious: item.unitPricePrevious,
    usageVariance: item.usageVariance,
    rateVariance: item.rateVariance,
    driver: item.driver,
    decompositionBasis: item.decompositionBasis,
  };
}

/** Short driver badge for a contributor row: Usage / Rate / Mixed. */
function driverBadge(item: CostAnomalyContributor): string | null {
  if (item.driver === "usage") return "Usage ↑";
  if (item.driver === "rate") return "Rate ↑";
  if (item.driver === "mixed") return "Mixed";
  return null;
}

function driverTitle(item: CostAnomalyContributor): string | undefined {
  if (item.driver === undefined || item.driver === "unknown") return undefined;
  const parts = [
    `Usage variance ${money(item.usageVariance ?? null, item.currency)}`,
    `Rate variance ${money(item.rateVariance ?? null, item.currency)}`,
  ];
  if (item.quantityCurrent !== null && item.quantityCurrent !== undefined
    && item.quantityPrevious !== null && item.quantityPrevious !== undefined) {
    parts.push(`Quantity ${item.quantityPrevious} → ${item.quantityCurrent}`);
  }
  if (item.unitPriceCurrent !== null && item.unitPriceCurrent !== undefined
    && item.unitPricePrevious !== null && item.unitPricePrevious !== undefined) {
    parts.push(`Unit price ${item.unitPricePrevious} → ${item.unitPriceCurrent}`);
  }
  return parts.join(" · ");
}

/** One anomaly. Review and contributor requests live here, so a failure is
 *  reported on this card with Retry and the rest of the list stays put. */
function CostAnomalyCard({
  anomaly,
  canManage,
  onReview,
}: {
  anomaly: CostAnomaly;
  canManage: boolean;
  onReview: (anomaly: CostAnomaly, reviewStatus: CostAnomaly["reviewStatus"]) => Promise<void>;
}) {
  const [contributors, setContributors] = useState<CostAnomalyContributor[] | null>(null);
  const review = useAction(onReview);
  const loadContributors = useAction(async () => {
    const result = await api.costAnomalyContributors(anomaly);
    // Overlay the usage-vs-rate split where FOCUS quantity evidence
    // exists; unknown-basis contributors keep the cost-only view.
    // A decomposition failure must not hide the contributor list.
    const split = await api.costAnomalyDecomposition(anomaly).catch(() => null);
    if (split) {
      const byId = new Map(split.items.map((item) => [item.id, item]));
      setContributors(result.items.map((item) => ({ ...item, ...pickSplit(byId.get(item.id)) })));
    } else {
      setContributors(result.items);
    }
  });

  function toggleContributors() {
    if (contributors) {
      setContributors(null);
      loadContributors.reset();
      return;
    }
    void loadContributors.run();
  }

  return (
    <Card className="cost-anomaly-card">
      <div className="cost-anomaly-card__signal">
        <span className={`pill cost-anomaly-pill cost-anomaly-pill--${anomaly.status === "warming_up" ? "warming" : anomaly.severity}`}>
          {anomaly.status === "warming_up" ? "Warming up" : titleCase(anomaly.severity)}
        </span>
        <small>{titleCase(anomaly.scopeType)} scope</small>
      </div>
      <div className="cost-anomaly-card__identity">
        <h2>{anomaly.resourceName || anomaly.scopeId}</h2>
        <p>
          {anomaly.resourceType ? `${shortType(anomaly.resourceType)} · ` : ""}
          {anomaly.serviceName ? `${anomaly.serviceName} · ` : ""}
          {anomaly.resourceGroup || anomaly.subscriptionId}
        </p>
        <span>{anomaly.reason}</span>
      </div>
      <div className="cost-anomaly-card__numbers">
        {anomaly.recentDailyAmounts?.length > 1 && (
          <span className="cost-anomaly-sparkline" title="Daily spend, last 14 finalized days">
            <Sparkline values={anomaly.recentDailyAmounts} />
          </span>
        )}
        <span><small>Current day</small><strong>{money(anomaly.currentAmount, anomaly.currency)}</strong></span>
        <span><small>Seasonal baseline</small><strong>{money(anomaly.baselineMedian, anomaly.currency)}</strong></span>
        <span><small>Previous week</small><strong>{money(anomaly.previousWeekAmount, anomaly.currency)}</strong></span>
        <span><small>Increase</small><strong>{money(anomaly.absoluteChange, anomaly.currency)}</strong></span>
        <span><small>Change</small><strong>{changePercent(anomaly.percentChange)}</strong></span>
      </div>
      <div className="cost-anomaly-card__evidence">
        <span>{anomaly.baselinePoints} weekday points</span>
        {anomaly.kScore !== null && <span>{anomaly.kScore.toFixed(1)} robust score</span>}
        <span>{titleCase(anomaly.reviewStatus)}</span>
        <time>{anomaly.evaluationDate}</time>
      </div>
      <div className="cost-anomaly-card__review">
        <a
          className="button button--ghost"
          href={api.costAnomalyEvidenceUrl(anomaly)}
        >
          <Download size={14} />
          Evidence
        </a>
        <button
          className="button button--ghost"
          disabled={loadContributors.pending}
          aria-expanded={contributors !== null}
          onClick={toggleContributors}
        >
          {contributors ? "Hide contributors" : loadContributors.pending ? "Loading…" : "Contributors"}
        </button>
        {anomaly.scopeType === "resource" && anomaly.resourceId && (
          <WatchPinButton vmId={anomaly.resourceId} name={anomaly.resourceName || anomaly.scopeId} />
        )}
        {canManage && anomaly.status === "anomalous" && (
          <>
          {(["investigating", "acknowledged", "resolved"] as const).map((value) => (
            <button
              className="button button--ghost"
              disabled={review.pending}
              key={value}
              onClick={() => void review.run(anomaly, value)}
            >
              {titleCase(value)}
            </button>
          ))}
          </>
        )}
        {review.error && (
          <InlineError message={`The review status was not saved. ${review.error.message}`} error={review.error} onRetry={review.retry} retrying={review.pending} />
        )}
        {loadContributors.error && (
          <InlineError message={`Contributors could not be loaded. ${loadContributors.error.message}`} error={loadContributors.error} onRetry={loadContributors.retry} retrying={loadContributors.pending} />
        )}
      </div>
      {contributors && (
        <div className="cost-anomaly-contributors">
          <strong>Top contributors versus previous week</strong>
          {contributors.length ? contributors.map((item) => {
            const badge = driverBadge(item);
            return (
              <span key={item.id} title={driverTitle(item)}>
                <b>{item.name}</b>
                {money(item.current, item.currency)} · {money(item.change, item.currency)} change
                {badge && <em className={`cost-anomaly-driver cost-anomaly-driver--${item.driver}`}> · {badge}</em>}
              </span>
            );
          }) : <span>No lower-grain contributors were available.</span>}
        </div>
      )}
    </Card>
  );
}

export function CostAnomaliesPage({ canManage = false }: { canManage?: boolean }) {
  const chart = useChartColors();
  const [initial] = useState(hashParams);
  const [search, setSearch] = useState(initial.get("search") ?? "");
  const [costType, setCostType] = useState(initial.get("costType") === "ActualCost" ? "ActualCost" : "AmortizedCost");
  const [scopeType, setScopeType] = useState(initial.get("scopeType") ?? "");
  const [subscription, setSubscription] = useState(initial.get("subscriptionId") ?? "");
  const [service, setService] = useState(initial.get("serviceName") ?? "");
  const [severity, setSeverity] = useState(initial.get("severity") ?? "");
  // "All statuses" is an explicit empty value so it survives a reload.
  const [status, setStatus] = useState(initial.has("status") ? initial.get("status") ?? "" : "anomalous");
  const [windowDays, setWindowDays] = useState(() => windowFromParam(initial.get("windowDays"), 7));
  useHashSync("cost-anomalies", {
    search: search || null,
    costType: costType === "AmortizedCost" ? null : costType,
    scopeType: scopeType || null,
    subscriptionId: subscription || null,
    serviceName: service || null,
    severity: severity || null,
    status: status === "anomalous" ? null : status,
    windowDays: windowDays === 7 ? null : String(windowDays),
  });
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(50);

  const params = useMemo(() => {
    const value = new URLSearchParams();
    if (search) value.set("search", search);
    if (costType) value.set("costType", costType);
    if (scopeType) value.set("scopeType", scopeType);
    if (subscription) value.set("subscriptionId", subscription);
    if (service) value.set("serviceName", service);
    if (severity) value.set("severity", severity);
    if (status) value.set("status", status);
    value.set("windowDays", String(windowDays));
    value.set("limit", String(pageSize));
    value.set("offset", String(page * pageSize));
    return value;
  }, [
    search,
    costType,
    scopeType,
    subscription,
    service,
    severity,
    status,
    windowDays,
    page,
    pageSize,
  ]);

  useEffect(() => {
    setPage(0);
  }, [
    search,
    costType,
    scopeType,
    subscription,
    service,
    severity,
    status,
    windowDays,
    pageSize,
  ]);

  // The list keeps the previous page on screen while a filter change or a
  // review refresh runs; only the first load shows the loading panel.
  const anomalies = useRequest<CostAnomalies>(
    (signal) => api.costAnomalies(params, { signal }),
    { deps: [params], keepPreviousData: true, debounceMs: search ? 220 : 0 },
  );
  const data = anomalies.data;

  // The cost-history banner is informational: when it cannot load, a small
  // notice says so and the anomaly list is unaffected.
  const costHistory = useRequest<CostHistoryStatus>(
    (signal) => api.costHistoryStatus({ signal }).catch((reason: unknown) => {
      if (!isAbortError(reason)) void api.postClientError("cost-history-status", reason);
      throw reason;
    }),
  );

  const maxPage = data ? Math.max(Math.ceil(data.total / pageSize) - 1, 0) : 0;
  const summaryCurrency = data?.summary.currency || "";

  async function updateReview(anomaly: CostAnomaly, reviewStatus: CostAnomaly["reviewStatus"]) {
    await api.reviewCostAnomaly(anomaly, reviewStatus, anomaly.reviewNote);
    await anomalies.refetch();
  }

  return (
    <>
      <PageHeader
        eyebrow="Spend intelligence"
        title="Cost anomalies"
        description="Daily actual and amortized cost compared with a governed matching-weekday median and median absolute deviation baseline."
      />

      {costHistory.error && (
        <InlineError
          message={`Cost history status unavailable: ${costHistory.error.message}`}
          error={costHistory.error}
          onRetry={costHistory.retry}
          retrying={costHistory.isFetching}
          className="stale-data-notice"
        />
      )}
      {costHistory.data?.latestRun && (
        <div className={`inline-alert ${
          costHistory.data.latestRun.status === "succeeded"
            ? ""
            : "inline-alert--error"
        }`}>
          <CalendarClock size={16} />
          <div>
            <strong>
              Cost history {costHistory.data.latestRun.status} ·{" "}
              {costHistory.data.latestRun.completedScopes}/{costHistory.data.latestRun.expectedScopes} scopes
            </strong>
            <p>
              {costHistory.data.latestRun.message}
              {costHistory.data.latestRun.failedScopes
                ? ` ${costHistory.data.latestRun.failedScopes} scopes will be retried first.`
                : ""}
            </p>
          </div>
        </div>
      )}

      {data && (
        <div className="opportunity-summary-grid cost-anomaly-summary-grid">
          <Card>
            <small>Active anomalies</small>
            <strong>{data.summary.anomalyCount.toLocaleString()}</strong>
          </Card>
          <Card>
            <small>Daily increase</small>
            <strong>{money(data.summary.totalIncrease, summaryCurrency)}</strong>
          </Card>
          <Card>
            <small>Scopes evaluated</small>
            <strong>{data.summary.evaluatedCount.toLocaleString()}</strong>
          </Card>
          <Card>
            <small>Evaluation date</small>
            <strong>{data.summary.evaluationDate || "Not run"}</strong>
            <em>{relativeTime(data.summary.evaluatedAt)}</em>
          </Card>
        </div>
      )}

      {!!data?.summary.warmingCount && (
        <div className="inline-alert cost-anomaly-baseline-note">
          <CalendarClock size={16} />
          {data.summary.warmingCount.toLocaleString()} subscription or service baseline
          {data.summary.warmingCount === 1 ? " is" : "s are"} warming up. Resource-level
          warming records are intentionally suppressed.
        </div>
      )}

      {data?.summary.evaluationDate && (
        <Card className="cost-anomaly-trend-card">
          <div className="chart-title">
            <div>
              <h2>Daily {titleCase(costType)} trend</h2>
              <p>
                Estate total.{" "}
                {(data.trendLatencyDays ?? 0) > 0
                  ? `The most recent ${data.trendLatencyDays} day${data.trendLatencyDays === 1 ? "" : "s"} are hidden here and excluded from anomaly evaluation: Cost Management has not finalized them, so charting them would show a false drop.`
                  : "All retained days are shown, including days Cost Management may not have finalized."}
              </p>
            </div>
            <TrendingUp size={18} />
          </div>
          <div className="chart-area">
            <ResponsiveContainer width="100%" height="100%">
              <AreaChart data={data.trend}>
                <defs>
                  <linearGradient id="costAnomalyFill" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stopColor={chart.info} stopOpacity={0.4} />
                    <stop offset="100%" stopColor={chart.info} stopOpacity={0} />
                  </linearGradient>
                </defs>
                <CartesianGrid vertical={false} stroke="rgb(var(--border))" />
                <XAxis dataKey="date" tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 10 }} />
                <YAxis tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 10 }} tickFormatter={(value) => compactNumber(Number(value))} />
                <Tooltip
                  formatter={(value) => money(Number(value), summaryCurrency)}
                  contentStyle={{ background: "rgb(var(--surface-raised))", border: "1px solid rgb(var(--border-bright))", borderRadius: 10, color: "rgb(var(--text))" }}
                />
                <Area type="monotone" dataKey="amount" stroke={chart.info} strokeWidth={2.4} fill="url(#costAnomalyFill)" />
              </AreaChart>
            </ResponsiveContainer>
          </div>
        </Card>
      )}

      <Card className="opportunity-filter-card" aria-busy={anomalies.isFetching}>
        <div className="filters filters--wrap">
          <label className="search-field">
            <Search size={17} />
            <input value={search} onChange={(event) => setSearch(event.target.value)} placeholder="Search resource, group, service…" aria-label="Search cost anomalies" />
          </label>
          <label className="select-field">
            <SlidersHorizontal size={16} />
            <select aria-label="Cost type" value={costType} onChange={(event) => setCostType(event.target.value)}>
              <option value="AmortizedCost">Amortized cost</option>
              <option value="ActualCost">Actual cost</option>
            </select>
          </label>
          <label className="select-field">
            <select aria-label="Scope" value={scopeType} onChange={(event) => setScopeType(event.target.value)}>
              <option value="">All scopes</option>
              <option value="subscription">Subscriptions</option>
              <option value="service">Services</option>
              <option value="resource">Resources</option>
            </select>
          </label>
          <label className="select-field">
            <select aria-label="Subscription" value={subscription} onChange={(event) => setSubscription(event.target.value)}>
              <option value="">All subscriptions</option>
              {data?.facets.subscriptions.map((value) => <option key={value.id} value={value.id}>{value.name}</option>)}
            </select>
          </label>
          <label className="select-field">
            <select aria-label="Service" value={service} onChange={(event) => setService(event.target.value)}>
              <option value="">All services</option>
              {data?.facets.services.map((value) => <option key={value} value={value}>{value}</option>)}
            </select>
          </label>
          <label className="select-field">
            <select aria-label="Severity" value={severity} onChange={(event) => setSeverity(event.target.value)}>
              <option value="">All severities</option>
              {data?.facets.severities.map((value) => <option key={value} value={value}>{titleCase(value)}</option>)}
            </select>
          </label>
          <label className="select-field">
            <select aria-label="Status" value={status} onChange={(event) => setStatus(event.target.value)}>
              <option value="anomalous">Anomalies</option>
              <option value="warming_up">Warming up</option>
              <option value="">All statuses</option>
            </select>
          </label>
          <label className="select-field"><select value={windowDays} onChange={(event) => setWindowDays(Number(event.target.value))} aria-label="Anomaly window"><option value={1}>Last 24 hours</option><option value={7}>Last 7 days</option><option value={14}>Last 14 days</option><option value={30}>Last 30 days</option><option value={90}>Last 90 days</option><option value={0}>All retained history</option></select></label>
          <span className="result-count" role="status" aria-live="polite">{data?.total.toLocaleString() || 0} results</span>
          <a className="button button--ghost" href={api.costAnomaliesExportUrl(params)}>
            <Download size={15} />
            Export CSV
          </a>
        </div>
      </Card>

      <RequestState
        data={data}
        error={anomalies.error}
        isFetching={anomalies.isFetching}
        retry={anomalies.retry}
        loadingLabel="Loading cost anomalies…"
        isEmpty={(value) => value.items.length === 0}
        empty={data && (
          <Card>
            <EmptyState
              title={data.summary.evaluatedAt ? "No cost anomalies match" : "Cost baseline has not run yet"}
              description={data.summary.evaluatedAt
                ? "No findings match the active filters. A quiet result is expected when daily cost remains inside its seasonal baseline."
                : "The independent daily cost job will backfill history and publish the first governed baseline."}
              action={data.summary.evaluatedAt ? undefined : <span className="muted"><CircleDollarSign size={15} /> Scheduled daily at 12:30 UTC</span>}
            />
          </Card>
        )}
      >
        {(result) => (
        <>
          <div className="cost-anomaly-list" aria-busy={anomalies.isFetching}>
            {result.items.map((anomaly) => (
              <CostAnomalyCard
                key={`${anomaly.scopeType}-${anomaly.scopeId}-${anomaly.costType}`}
                anomaly={anomaly}
                canManage={canManage}
                onReview={updateReview}
              />
            ))}
          </div>
          <div className="pagination">
            <button type="button" className="button button--ghost" disabled={page === 0 || anomalies.isFetching} onClick={() => setPage((value) => value - 1)}><ArrowLeft size={15} />Previous</button>
            <span>Page {page + 1} of {maxPage + 1}</span>
            <select value={pageSize} onChange={(event) => setPageSize(Number(event.target.value))} aria-label="Results per page"><option value={25}>25 per page</option><option value={50}>50 per page</option><option value={100}>100 per page</option></select>
            <button type="button" className="button button--ghost" disabled={page >= maxPage || anomalies.isFetching} onClick={() => setPage((value) => value + 1)}>Next<ArrowRight size={15} /></button>
          </div>
        </>
        )}
      </RequestState>
    </>
  );
}

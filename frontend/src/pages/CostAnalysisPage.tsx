import { ChevronLeft, ChevronRight, Download, Filter, RefreshCw, Share2 } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { Area, Bar, CartesianGrid, Cell, ComposedChart, Legend, Pie, PieChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

import { api } from "../api";
import { EmptyState, ErrorPanel, Loading, PageHeader } from "../components/Ui";
import { useContextEnvelope } from "../context";
import { useRequest } from "../hooks/useRequest";
import { useChartColors } from "../theme";
import type { CostReport } from "../types";
import { hashParams, SavedViews, useHashSync } from "../viewState";

import { analysisMoney as money, analysisQuery, costPlot, downloadAnalysis, GROUPS, monthRange, PRESETS, readAnalysis, type AnalysisState, type Group } from "./costAnalysisModel";
import "./CostAnalysisPage.css";

export function CostAnalysisPage() {
  const [state, setState] = useState(() => readAnalysis(hashParams()));
  const [scopeSearch, setScopeSearch] = useState("");
  const [message, setMessage] = useState("");
  const [shareFallback, setShareFallback] = useState("");
  const { update: updateEnvelope } = useContextEnvelope();
  const colors = useChartColors();
  const patch = (value: Partial<AnalysisState>) => setState(current => ({ ...current, ...value }));
  // Publish the current investigation to Ask Flux. Keep this effect before
  // useHashSync: the envelope omits its default amortized basis, whereas
  // this page must write that choice explicitly (its default is actual).
  useEffect(() => {
    updateEnvelope({ scopeIds: state.scope.split(",").filter(Boolean), costBasis: state.basis === "AmortizedCost" ? "AmortizedCost" : "ActualCost", dateRange: state.from && state.to ? { from: state.from, to: state.to } : null, selectedEntityIds: state.resourceId ? [state.resourceId] : [] });
  }, [state.scope, state.basis, state.from, state.to, state.resourceId, updateEnvelope]);
  useHashSync("cost-analysis", state);
  useEffect(() => {
    const read = () => { if (window.location.hash.startsWith("#/cost-analysis")) setState(readAnalysis(hashParams())); };
    window.addEventListener("hashchange", read);
    return () => window.removeEventListener("hashchange", read);
  }, []);
  const query = analysisQuery(state).toString();
  const validDates = Boolean(state.from && state.to && state.from <= state.to && (Date.parse(state.to) - Date.parse(state.from)) / 86400000 <= 366);
  const request = useRequest(async signal => ({ query, report: await api.costReport(new URLSearchParams(query), { signal }) }), {
    deps: [query], enabled: validDates, keepPreviousData: true, debounceMs: 150,
    onSuccess: result => {
      // Preserve the first currency across scope changes, saved views and
      // links. An automatic currency must not silently change under a filter.
      if (result.report.summary.currency) setState(current => current.currency ? current : { ...current, currency: result.report.summary.currency });
    },
  });
  // Retain facets while fetching, but never label an old scope's money with
  // the newly selected scope, dates, currency or basis.
  const data = validDates && request.data?.query === query ? request.data.report : null;
  const facets = request.data?.report.facets;
  const plot = useMemo(() => data ? costPlot(data, state) : null, [data, state]);
  const selected = state.scope.split(",").filter(Boolean);
  const scopeLabel = selected.length === 0 ? "All subscriptions" : selected.length === 1 ? facets?.subscriptions.find(s => s.id === selected[0])?.name ?? selected[0] : `${selected.length} subscriptions`;
  const code = data?.summary.currency ?? state.currency;
  const amount = (value: number | null) => value === null ? "Unavailable" : money(value, code);
  const filters = (["serviceName", "resourceGroup", "region", "resourceId"] as const).filter(key => state[key]);
  const preset = PRESETS.find(p => p.group === state.group && p.grain === state.grain && p.chart === state.chart);

  function toggleSubscription(id: string) {
    const ids = new Set(selected);
    if (ids.has(id)) ids.delete(id); else ids.add(id);
    patch({ scope: [...ids].join(",") });
  }
  function shiftMonth(delta: number) {
    const start = new Date(`${state.from}T00:00:00Z`);
    const from = new Date(Date.UTC(start.getUTCFullYear(), start.getUTCMonth() + delta, 1)).toISOString().slice(0, 10);
    const to = new Date(Date.UTC(start.getUTCFullYear(), start.getUTCMonth() + delta + 1, 0)).toISOString().slice(0, 10);
    patch({ from, to });
  }
  async function share() {
    try { await navigator.clipboard.writeText(window.location.href); setMessage("View link copied. Anyone opening it needs Flux access."); setShareFallback(""); }
    catch { setShareFallback(window.location.href); setMessage("Copy the view link below."); }
  }

  return <div className="cost-analysis-page">
    <PageHeader eyebrow="FINOPS / COST MANAGEMENT" title="Cost analysis" description="Your Azure costs, across every connected subscription. Start broad. Drill into what matters." />
    <div className="ca-toolbar">
      <SavedViews page="cost-analysis" current={() => ({ ...state })} onApply={params => setState(readAnalysis(new URLSearchParams(params)))} />
      <button className="button button--secondary" onClick={() => void share()}><Share2 size={15} /> Share view</button>
      <button className="button button--secondary" disabled={!data} onClick={() => data && downloadAnalysis(data, state)}><Download size={15} /> Download CSV</button>
      <button className="button button--secondary" disabled={request.isFetching || !validDates} onClick={() => void request.refetch()}><RefreshCw size={15} /> Refresh</button>
      <span className="ca-toolbar-note">Saved views stay in this browser</span>
    </div>
    {message && <p role="status" className="ca-notice">{message}</p>}
    {shareFallback && <input aria-label="View link" readOnly value={shareFallback} onFocus={event => event.target.select()} />}

    <section className="ca-controls" aria-label="Cost analysis controls">
      <div className="ca-scope-row">
        <details className="ca-scope">
          <summary><small>SCOPE</small><strong>{scopeLabel}</strong><span aria-hidden="true">⌄</span></summary>
          <div className="ca-scope-menu">
            <p>Select one, several, or all subscriptions.</p>
            <button className="button button--secondary" onClick={() => patch({ scope: "" })}>All subscriptions</button>
            <input aria-label="Search subscriptions" placeholder="Find a subscription…" value={scopeSearch} onChange={e => setScopeSearch(e.target.value)} />
            <div className="ca-scope-options">
              {facets?.subscriptions.filter(s => `${s.name} ${s.id}`.toLowerCase().includes(scopeSearch.toLowerCase())).map(s => <label key={s.id}><input type="checkbox" checked={selected.includes(s.id)} onChange={() => toggleSubscription(s.id)} /><span>{s.name}<small>{s.id}</small></span></label>)}
              {!facets && <p>Subscriptions load with the cost report.</p>}
            </div>
            <small>No individual selection means all subscriptions.</small>
          </div>
        </details>
        <div className="ca-date-controls">
          <button className="button button--secondary" aria-label="Previous month" onClick={() => shiftMonth(-1)}><ChevronLeft size={16} /></button>
          <label>From<input aria-label="Start date" type="date" value={state.from} onChange={e => patch({ from: e.target.value })} /></label>
          <label>To<input aria-label="End date" type="date" value={state.to} onChange={e => patch({ to: e.target.value })} /></label>
          <button className="button button--secondary" aria-label="Next month" onClick={() => shiftMonth(1)}><ChevronRight size={16} /></button>
          <button className="button button--secondary" onClick={() => patch(monthRange())}>This month</button>
        </div>
        <label className="ca-basis">Cost basis<select aria-label="Cost basis" value={state.basis} onChange={e => patch({ basis: e.target.value })}><option value="ActualCost">Actual cost</option><option value="AmortizedCost">Amortized cost</option></select></label>
        <label>Currency<select aria-label="Currency" value={state.currency} onChange={e => patch({ currency: e.target.value })}><option value="">{data?.summary.currency ? `${data.summary.currency} (automatic)` : "Automatic"}</option>{facets?.currencies.map(c => <option key={c}>{c}</option>)}</select></label>
      </div>
      <div className="ca-presets" aria-label="Quick views">{PRESETS.map(p => <button key={p.label} aria-pressed={p === preset} onClick={() => patch({ group: p.group, grain: p.grain, chart: p.chart })}>{p.label}</button>)}</div>
      <details className="ca-filter-panel">
        <summary><Filter size={14} /> Add filter {filters.length > 0 && <span>({filters.length} active)</span>}</summary>
        <div className="ca-filter-fields">
          <label>Service name<select aria-label="Service filter" value={state.serviceName} onChange={e => patch({ serviceName: e.target.value })}><option value="">All services</option>{[...new Set([...(facets?.services ?? []), state.serviceName].filter(Boolean))].map(s => <option key={s}>{s}</option>)}</select></label>
          <label>Resource group<input aria-label="Resource group filter" placeholder="Exact resource group" value={state.resourceGroup} onChange={e => patch({ resourceGroup: e.target.value })} /></label>
          <label>Location<input aria-label="Location filter" placeholder="e.g. westeurope" value={state.region} onChange={e => patch({ region: e.target.value })} /></label>
          <label>Resource ID<input aria-label="Resource ID filter" placeholder="Full Azure resource ID" value={state.resourceId} onChange={e => patch({ resourceId: e.target.value })} /></label>
        </div>
      </details>
      {filters.length > 0 && <div className="ca-chips">{filters.map(key => <button key={key} onClick={() => patch({ [key]: "" })} title={`Remove ${state[key]}`}>{state[key]} <span aria-hidden="true">×</span></button>)}<button onClick={() => patch({ serviceName: "", resourceGroup: "", region: "", resourceId: "" })}>Clear filters</button></div>}
    </section>
    {!validDates && <p role="alert" className="ca-notice">Choose a start and end date in order, up to 366 days apart.</p>}
    {request.error && <ErrorPanel message={request.error.message} onRetry={request.retry} retrying={request.isFetching} requestId={request.error.requestId} />}
    {!data && request.isFetching && <Loading label="Loading costs for this scope…" />}
    {data && plot && <>
      <div className="ca-metrics">
        <div className="ca-primary-metric"><small>{state.basis === "ActualCost" ? "ACTUAL" : "AMORTIZED"} COST ({code || "unspecified currency"})</small><strong data-testid="analysis-total">{amount(data.summary.totalCost)}</strong><span>Recorded through {data.period.end ?? "no billed days"}</span></div>
        <div><small>FORECAST AT PERIOD END</small><strong data-testid="analysis-forecast">{amount(plot.projected)}</strong><span>{plot.projected !== null ? `Estimate through ${state.to}` : data.forecast.status !== "ready" ? data.forecast.reason : "No complete forecast for this period"}</span></div>
        <div><small>PREVIOUS COMPARABLE PERIOD</small><strong>{amount(data.summary.previousCost)}</strong><span>{data.period.previousStart ?? "—"} → {data.period.previousEnd ?? "—"}</span></div>
        <div><small>SUBSCRIPTION COVERAGE</small><strong>{data.dataCoverage.availableScopes} / {data.dataCoverage.configuredScopes}</strong><span>{data.dataCoverage.complete ? "Coverage available for the recorded window" : "Partial coverage · review data notes below"}</span></div>
      </div>
      <section className="ca-trend ca-card">
        <div className="ca-chart-header"><div><h2>{preset?.label ?? "Custom view"}</h2><p>{scopeLabel} · {state.from} – {state.to}</p></div><div className="ca-chart-options">
          <label>Group by<select aria-label="Group by" value={state.group} onChange={e => patch({ group: e.target.value as Group })}>{Object.entries(GROUPS).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></label>
          <label>Granularity<select aria-label="Granularity" value={state.grain} onChange={e => patch({ grain: e.target.value as AnalysisState["grain"] })}><option value="accumulated">Accumulated</option><option value="daily">Daily</option></select></label>
          <label>Chart<select aria-label="Chart type" value={state.chart} onChange={e => patch({ chart: e.target.value as AnalysisState["chart"] })}><option value="area">Area</option><option value="bar">Column</option><option value="table">Table</option></select></label>
        </div></div>
        {!data.daily.length ? <EmptyState title="No cost data in this view" description="Try a different period or remove a filter. An empty view does not establish that the subscription has no spend." /> : state.chart === "table" ? <CostTable data={data} state={state} onResource={resourceId => patch({ resourceId })} /> : <div className="ca-plot" role="img" aria-label={`${state.grain} ${state.basis === "ActualCost" ? "actual" : "amortized"} cost chart, ${amount(data.summary.totalCost)} recorded. Select Table for exact values.`}>
          <ResponsiveContainer width="100%" height="100%"><ComposedChart data={plot.rows} stackOffset="sign" margin={{ top: 12, right: 15, bottom: 12, left: 10 }}>
            <CartesianGrid stroke={colors.gridline} vertical={false} />
            <XAxis dataKey="date" minTickGap={28} tickFormatter={value => new Date(`${value}T00:00:00Z`).toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" })} tick={{ fill: colors.muted, fontSize: 12 }} axisLine={false} tickLine={false} />
            <YAxis width={65} tickFormatter={value => new Intl.NumberFormat(undefined, { notation: "compact" }).format(value)} tick={{ fill: colors.muted, fontSize: 12 }} axisLine={false} tickLine={false} />
            <Tooltip formatter={value => amount(Number(value))} contentStyle={{ background: colors.surface, borderColor: colors.border, color: colors.text }} />
            <Legend />
            {plot.series.map((s, i) => state.chart === "area" ? <Area key={s.id} dataKey={s.id} name={s.name} stackId="cost" stroke={s.id === "__tail__" ? colors.other : colors.series[i % 8]} fill={s.id === "__tail__" ? colors.other : colors.series[i % 8]} fillOpacity={0.58} type="linear" isAnimationActive={false} /> : <Bar key={s.id} dataKey={s.id} name={s.name} stackId="cost" fill={s.id === "__tail__" ? colors.other : colors.series[i % 8]} isAnimationActive={false} />)}
            {plot.hasForecast && (state.chart === "area" ? <Area dataKey="forecast" name="Forecast (estimate)" stroke={colors.primary} strokeDasharray="5 4" fill={colors.primary} fillOpacity={0.13} isAnimationActive={false} /> : <Bar dataKey="forecast" name="Forecast (estimate)" fill={colors.primary} fillOpacity={0.25} isAnimationActive={false} />)}
          </ComposedChart></ResponsiveContainer>
        </div>}
        <p className="ca-method">{state.group ? "Top 7 groups by absolute cost; all remaining charges, including credits, are included in Other. Forecast is shown only in ungrouped charts." : `${state.basis === "ActualCost" ? "Invoice basis" : "Reservations and savings plans spread over usage"}. Forecast uses Flux’s governed daily model, not Azure’s forecast.`} Billing can arrive 24–48 hours late.</p>
      </section>
      <div className="ca-breakdowns">
        <Breakdown title="Service name" items={data.byService} total={data.summary.totalCost} currency={code} onSelect={name => patch({ serviceName: name })} />
        <Breakdown title="Location" items={data.byRegion} total={data.summary.totalCost} currency={code} onSelect={name => patch({ region: name })} />
        <Breakdown title="Resource group" items={data.byResourceGroup} total={data.summary.totalCost} currency={code} onSelect={name => patch({ resourceGroup: name })} />
      </div>
      <details className="ca-data-notes ca-card" open={!data.dataCoverage.complete || Boolean(data.period.note)}><summary>Data coverage & methodology {data.dataCoverage.complete ? "" : "· partial coverage"}</summary>
        {data.period.note && <p>{data.period.note}</p>}
        <p>{data.summary.currencyCount > 1 ? `Multiple billing currencies exist. This view includes only ${code || "charges with unspecified currency"}; amounts are never converted or added across currencies.` : `Amounts are in ${code || "an unspecified source currency"}.`} Budget comparison is not available for this view.</p>
        <p>{data.forecast.reason} {data.forecast.methodVersion} · Forecast baseline through {data.forecast.dataThrough ?? "unavailable"} · {data.forecast.latencyDays} latency days excluded.</p>
        {data.lineage.limitations.map(note => <p key={note}>{note}</p>)}
        <ul>{data.dataCoverage.scopes.map(s => <li key={s.id}><strong>{s.name}</strong> — {s.available ? s.complete ? "Covered" : "Partial history" : "Unavailable"} {s.availableEnd && `· through ${s.availableEnd}`} {s.retainedLastGood && "· retained last good data"}{s.message && ` · ${s.message}`}</li>)}</ul>
      </details>
    </>}
  </div>;
}

function Breakdown({ title, items, total, currency, onSelect }: { title: string; items: { name: string; value: number }[]; total: number; currency: string; onSelect: (name: string) => void }) {
  const colors = useChartColors();
  const top = items.slice(0, 5).map(item => ({ ...item, tail: false }));
  const remainder = total - top.reduce((sum, item) => sum + item.value, 0);
  const rows = Math.abs(remainder) > 0.02 ? [...top, { name: "Other", value: remainder, tail: true }] : top;
  const canRing = rows.length > 0 && rows.every(row => row.value >= 0) && total > 0;
  return <section className="ca-card ca-breakdown"><h3>{title}</h3><p>Choose a value to filter this view</p><div className="ca-breakdown-body">
    {canRing && <div className="ca-donut" aria-hidden="true" inert><ResponsiveContainer width="100%" height="100%"><PieChart><Pie data={rows} dataKey="value" nameKey="name" innerRadius="62%" outerRadius="90%" paddingAngle={1} isAnimationActive={false}>{rows.map((row, i) => <Cell key={`${row.tail}:${row.name}`} fill={row.tail ? colors.other : colors.series[i]} />)}</Pie></PieChart></ResponsiveContainer></div>}
    <ul>{rows.map((row, i) => <li key={`${row.tail}:${row.name}`}><button disabled={row.tail} onClick={() => onSelect(row.name)} style={{ borderLeftColor: row.tail ? colors.other : colors.series[i] }}><span title={row.name}>{row.name}</span><strong>{money(row.value, currency)}</strong></button></li>)}</ul>
  </div>{!items.length && <p>No recorded charges for this breakdown.</p>}{rows.some(row => row.value < 0) && <small>Credits included. A ring is omitted because net values include negatives.</small>}</section>;
}

function CostTable({ data, state, onResource }: { data: CostReport; state: AnalysisState; onResource: (id: string) => void }) {
  const [search, setSearch] = useState("");
  const [limit, setLimit] = useState(50);
  const rows = state.group === "resource" ? data.resources.filter(r => `${r.resourceName} ${r.resourceId}`.toLowerCase().includes(search.toLowerCase())) : [];
  const plot = costPlot(data, state);
  return <div className="ca-cost-table">
    {state.group === "resource" ? <><input aria-label="Find resource in table" placeholder="Find a resource…" value={search} onChange={e => { setSearch(e.target.value); setLimit(50); }} /><p>{rows.length} resources · largest cost first. Charges without a resource ID remain in the headline total.</p><div className="table-wrap"><table><thead><tr><th>Resource</th><th>Resource group</th><th>Location</th><th>Cost ({data.summary.currency})</th></tr></thead><tbody>{rows.slice(0, limit).map(r => <tr key={r.resourceId}><td><button className="ca-text-button" title={r.resourceId} onClick={() => onResource(r.resourceId)}>{r.resourceName}</button></td><td>{r.resourceGroup || "Unallocated"}</td><td>{r.region || "Global/unmapped"}</td><td>{money(r.cost, data.summary.currency)}</td></tr>)}</tbody></table></div>{rows.length > limit && <button className="button button--secondary" onClick={() => setLimit(limit + 50)}>Show 50 more</button>}</> : <div className="table-wrap"><table><thead><tr><th>Date</th>{plot.series.map(s => <th key={s.id}>{s.name}</th>)}{plot.hasForecast && <th>Forecast (estimate)</th>}</tr></thead><tbody>{plot.rows.map(row => <tr key={row.date}><td>{row.date}</td>{plot.series.map(s => <td key={s.id}>{row[s.id] == null ? "—" : money(Number(row[s.id]), data.summary.currency)}</td>)}{plot.hasForecast && <td>{row.forecast == null ? "—" : money(Number(row.forecast), data.summary.currency)}</td>}</tr>)}</tbody></table></div>}
  </div>;
}

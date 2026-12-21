import { AlertTriangle, CircleDollarSign, DatabaseZap, Download, Lightbulb } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import {
  Area,
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  ComposedChart,
  Legend,
  Line,
  ResponsiveContainer,
  ReferenceLine,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { api } from "../api";
import { announceActivity } from "../busy";
import { ScenarioPlanner } from "../components/ScenarioPlanner";
import { Card, Loading } from "../components/Ui";
import { compactNumber } from "../format";
import { useChartColors } from "../theme";
import type { BudgetReport, CommitmentUtilizationTrend, ExecutiveSummary, FiscalOutlook, FocusAnalyticsReport, PlanningAssumption, UnitEconomicsReport } from "../types";

import { money } from "./reportFormat";

/**
 * The Financial planning tab of Reports: fiscal-year outlook and its
 * assumptions editor, planning pulse, executive summary, budgets, unit
 * economics and charge-level FOCUS commitment/pricing analysis.
 *
 * ReportsPage mounts it on the first visit to the tab and keeps it mounted,
 * so its reports load once and survive switching tabs; it renders nothing
 * while another tab is active.
 */
export function FinancialPlanningReport({ canManage, active }: { canManage: boolean; active: boolean }) {
  const chart = useChartColors();
  const [outlook, setOutlook] = useState<FiscalOutlook | null>(null);
  const [outlookError, setOutlookError] = useState("");
  const [outlookRetryKey, setOutlookRetryKey] = useState(0);
  const [outlookSaving, setOutlookSaving] = useState(false);
  const [editAssumptions, setEditAssumptions] = useState(false);
  const [draftStartMonth, setDraftStartMonth] = useState(7);
  const [draftCostType, setDraftCostType] = useState("AmortizedCost");
  const [draftGrowth, setDraftGrowth] = useState("0");
  const [draftSavings, setDraftSavings] = useState(false);
  const [draftRamp, setDraftRamp] = useState("3");
  const [draftNotes, setDraftNotes] = useState("");
  const [draftItems, setDraftItems] = useState<PlanningAssumption[]>([]);
  const [focusAnalytics, setFocusAnalytics] = useState<FocusAnalyticsReport | null>(null);
  const [utilizationTrend, setUtilizationTrend] = useState<CommitmentUtilizationTrend | null>(null);
  const [budgets, setBudgets] = useState<BudgetReport | null>(null);
  const [unitEconomics, setUnitEconomics] = useState<UnitEconomicsReport | null>(null);
  const [executive, setExecutive] = useState<ExecutiveSummary | null>(null);

  const applyOutlook = (value: FiscalOutlook) => {
    setOutlook(value);
    setDraftStartMonth(value.config.fyStartMonth);
    setDraftCostType(value.config.costType);
    setDraftGrowth(String(value.config.growthPercentMonthly));
    setDraftSavings(value.config.includePlannedSavings);
    setDraftRamp(String(value.config.savingsRampMonths));
    setDraftNotes(value.config.notes);
    setDraftItems(value.manualAssumptions?.items ?? []);
  };

  const patchDraftItem = (index: number, patch: Partial<PlanningAssumption>) => {
    setDraftItems((items) => items.map((item, i) => (i === index ? { ...item, ...patch } : item)));
  };

  async function saveAssumptions() {
    setOutlookSaving(true);
    setOutlookError("");
    try {
      await api.saveFiscalOutlookConfig({
        fyStartMonth: draftStartMonth,
        costType: draftCostType,
        growthPercentMonthly: Number(draftGrowth) || 0,
        includePlannedSavings: draftSavings,
        savingsRampMonths: Number(draftRamp) || 0,
        notes: draftNotes,
      });
      const result = await api.savePlanningAssumptions(
        draftItems
          .filter((item) => item.label.trim().length > 0)
          .map((item) => ({
            id: item.id,
            label: item.label.trim(),
            monthlyAmount: Math.abs(Number(item.monthlyAmount) || 0),
            direction: item.direction,
            includeInReports: item.includeInReports,
            enabled: item.enabled,
            notes: item.notes,
          })),
      );
      applyOutlook(result);
      setEditAssumptions(false);
    } catch (reason) {
      setOutlookError(reason instanceof Error ? reason.message : "The assumptions could not be saved.");
    } finally {
      setOutlookSaving(false);
    }
  }

  function exportOutlookCsv() {
    if (!outlook) return;
    const lines = [
      "month,status,amount,lower,upper,currency",
      ...outlook.months.map((item) =>
        `${item.month},${item.status},${item.amount},${item.lower},${item.upper},${outlook.currency}`,
      ),
      `FY_TOTAL,${outlook.fiscalYear},${outlook.fyTotal},${outlook.fyLower},${outlook.fyUpper},${outlook.currency}`,
    ];
    const blob = new Blob([lines.join("\n")], { type: "text/csv" });
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = `flux-fiscal-outlook-${outlook.fiscalYear}.csv`;
    link.click();
    URL.revokeObjectURL(link.href);
  }

  // Loads once when the tab is first opened, and again on Retry. The ref keeps
  // StrictMode's second effect run (development only) from fetching twice.
  const loadedKey = useRef<number | null>(null);
  useEffect(() => {
    if (loadedKey.current === outlookRetryKey) return;
    loadedKey.current = outlookRetryKey;
    announceActivity("report-planning", true);
    Promise.allSettled([
      api.fiscalOutlook().then((value) => { applyOutlook(value); setOutlookError(""); }).catch((reason) =>
        setOutlookError(reason instanceof Error ? reason.message : "The fiscal outlook could not load."),
      ),
      api.executiveSummary().then(setExecutive).catch(() => setExecutive(null)),
      api.budgetReport().then(setBudgets).catch(() => setBudgets(null)),
      api.unitEconomicsReport().then(setUnitEconomics).catch(() => setUnitEconomics(null)),
      api.focusAnalyticsReport().then(setFocusAnalytics).catch(() => setFocusAnalytics(null)),
      api.commitmentUtilization().then(setUtilizationTrend).catch(() => setUtilizationTrend(null)),
    ]).finally(() => announceActivity("report-planning", false));
  }, [outlookRetryKey]);

  const outlookChart = outlook ? outlook.months.map((item) => ({
    month: item.month,
    actual: item.status === "actual" ? item.amount : null,
    projected: item.status !== "actual" ? item.amount : null,
    lower: item.status !== "actual" ? item.lower : null,
    upper: item.status !== "actual" ? item.upper : null,
    budget: outlook.budgetMonthly,
  })) : [];
  // Months with no FOCUS charges keep null figures so the chart shows a gap,
  // never a zero bar or a 0% point.
  const utilizationChart = utilizationTrend?.available && utilizationTrend.months
    ? utilizationTrend.months.map((item) => ({
      month: item.month,
      used: item.usedCost,
      unused: item.unusedCost,
      utilization: item.utilizationPercent,
      coverage: item.coveragePercent,
    }))
    : [];
  const groupChart = outlook ? outlook.groups.map((group) => ({
    name: group.name,
    projected: group.fyTotal,
    budget: group.annualBudget,
    variance: group.variance,
    over: group.variance > 0,
  })) : [];

  if (!active) return null;

  return (
    <>
      <div className="report-grid report-grid--single">
            <Card className="chart-card chart-card--wide fy-outlook">
              <div className="chart-title">
                <div>
                  <h2>Fiscal-year outlook{outlook ? ` — ${outlook.fiscalYear}` : ""}</h2>
                  <p>{outlook ? `${outlook.costType} · governed monthly actuals plus a stated-assumption projection to ${outlook.fyEnd.slice(0, 7)}` : "Loading the fiscal-year projection…"}</p>
                </div>
                <div className="fy-outlook__toolbar">
                  <button className="button button--secondary" onClick={exportOutlookCsv} disabled={!outlook}><Download size={14} />CSV</button>
                  {canManage && (
                    <button className="button button--secondary" onClick={() => setEditAssumptions((value) => !value)} disabled={!outlook}>
                      {editAssumptions ? "Close assumptions" : "Assumptions"}
                    </button>
                  )}
                </div>
              </div>
              {outlookError && (
                <div className="inline-alert inline-alert--error">
                  <span>{outlookError}</span>
                  <button
                    type="button"
                    className="button button--secondary"
                    onClick={() => { setOutlookError(""); setOutlookRetryKey((key) => key + 1); }}
                  >
                    Retry
                  </button>
                </div>
              )}
              {!outlook && !outlookError && <Loading />}
              {outlook && outlook.status === "not_connected" && (
                <div className="signal-empty"><DatabaseZap size={24} /><strong>No monthly history yet</strong><p>The next cost-history synchronization collects up to thirteen months of monthly totals from Cost Management.</p></div>
              )}
              {outlook && outlook.status !== "not_connected" && (
                <>
                  {editAssumptions && canManage && (
                    <div className="fy-editor">
                      <label>FY starts
                        <select value={draftStartMonth} onChange={(event) => setDraftStartMonth(Number(event.target.value))}>
                          {["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"].map((name, index) => (
                            <option key={name} value={index + 1}>{name}</option>
                          ))}
                        </select>
                      </label>
                      <label>Cost basis
                        <select value={draftCostType} onChange={(event) => setDraftCostType(event.target.value)}>
                          <option value="AmortizedCost">Amortized</option>
                          <option value="ActualCost">Actual</option>
                        </select>
                      </label>
                      <label>Growth %/month
                        <input value={draftGrowth} onChange={(event) => setDraftGrowth(event.target.value)} inputMode="decimal" />
                      </label>
                      <label className="fy-editor__check">
                        <input type="checkbox" checked={draftSavings} onChange={(event) => setDraftSavings(event.target.checked)} />
                        Apply plan savings ({money(outlook.plannedSavingsMonthly, outlook.currency)}/mo from the primary right-sizing board)
                      </label>
                      <label>Savings ramp (months)
                        <input value={draftRamp} onChange={(event) => setDraftRamp(event.target.value)} inputMode="numeric" />
                      </label>
                      <label className="fy-editor__notes">Notes
                        <input value={draftNotes} onChange={(event) => setDraftNotes(event.target.value)} maxLength={500} placeholder="Recorded with the assumptions" />
                      </label>
                      <div className="fy-assumptions">
                        <div className="fy-assumptions__head">
                          <strong>Planning assumptions</strong>
                          <small>Your own savings or cost estimates — decommissions, licence changes, project work. Applied to the projection when enabled; listed on exports when checked.</small>
                        </div>
                        {draftItems.map((item, index) => (
                          <div className="fy-assumption" key={item.id || `new-${index}`}>
                            <input aria-label="Assumption label" value={item.label} maxLength={120} placeholder="e.g. Decommission wave 2" onChange={(event) => patchDraftItem(index, { label: event.target.value })} />
                            <input aria-label="Monthly amount" value={String(item.monthlyAmount)} inputMode="decimal" placeholder="$/month" onChange={(event) => patchDraftItem(index, { monthlyAmount: Number(event.target.value.replace(/[^0-9.]/g, "")) || 0 })} />
                            <select aria-label="Direction" value={item.direction} onChange={(event) => patchDraftItem(index, { direction: event.target.value as "saving" | "cost" })}>
                              <option value="saving">Saving</option>
                              <option value="cost">Added cost</option>
                            </select>
                            <label className="fy-assumption__flag">
                              <input type="checkbox" checked={item.enabled} onChange={(event) => patchDraftItem(index, { enabled: event.target.checked })} />
                              Apply
                            </label>
                            <label className="fy-assumption__flag">
                              <input type="checkbox" checked={item.includeInReports} onChange={(event) => patchDraftItem(index, { includeInReports: event.target.checked })} />
                              In reports
                            </label>
                            <input aria-label="Assumption notes" value={item.notes} maxLength={500} placeholder="Basis for the estimate" onChange={(event) => patchDraftItem(index, { notes: event.target.value })} />
                            <button className="button button--ghost" aria-label={`Remove ${item.label || "assumption"}`} onClick={() => setDraftItems((items) => items.filter((_, i) => i !== index))}>Remove</button>
                          </div>
                        ))}
                        <div className="fy-assumptions__head">
                          <button
                            className="button button--ghost"
                            onClick={() => setDraftItems((items) => [...items, { id: "", label: "", monthlyAmount: 0, direction: "saving", includeInReports: true, enabled: true, notes: "" }])}
                          >
                            + Add assumption
                          </button>
                          <span className="fy-assumptions__net">
                            Net effect of applied items: {money(draftItems.reduce((sum, item) => sum + (item.enabled ? (item.direction === "saving" ? 1 : -1) * (Number(item.monthlyAmount) || 0) : 0), 0), outlook.currency)}/mo
                          </span>
                        </div>
                      </div>
                      <button className="button" onClick={() => void saveAssumptions()} disabled={outlookSaving}>{outlookSaving ? "Saving…" : "Save"}</button>
                    </div>
                  )}
                  <div className="forecast-summary">
                    <span><small>Actual to date</small><strong>{money(outlook.actualToDate, outlook.currency)}</strong></span>
                    <span><small>Projected remainder</small><strong>{money(outlook.projectedRemainder.amount, outlook.currency)}</strong></span>
                    <span><small>{outlook.fiscalYear} total</small><strong>{money(outlook.fyTotal, outlook.currency)}</strong></span>
                    <span><small>Governed range</small><strong>{money(outlook.fyLower, outlook.currency)}–{money(outlook.fyUpper, outlook.currency)}</strong></span>
                    {outlook.fyBudget !== null && (
                      <span
                        title={outlook.fyVarianceCapped ? `Pinned to ±${outlook.fyVarianceCapPercent}% of the annual budget. The projection's own variance is ${outlook.fyVarianceVsBudgetModelled !== null && outlook.fyVarianceVsBudgetModelled > 0 ? "+" : ""}${money(outlook.fyVarianceVsBudgetModelled, outlook.currency)}.` : undefined}
                      >
                        <small>vs budget ({money(outlook.fyBudget, outlook.currency)}){outlook.fyVarianceCapped ? ` · pinned at ${outlook.fyVarianceCapPercent}%` : ""}</small>
                        <strong className={outlook.fyVarianceVsBudget !== null && outlook.fyVarianceVsBudget > 0 ? "fy-over" : "fy-under"}>
                          {outlook.fyVarianceVsBudget !== null && outlook.fyVarianceVsBudget > 0 ? "+" : ""}{money(outlook.fyVarianceVsBudget, outlook.currency)}
                        </strong>
                      </span>
                    )}
                  </div>
                  {outlook.groups.length > 0 && (
                    <div className="fy-groups">
                      {outlook.groups.map((group) => {
                        const over = group.variance > 0;
                        const share = group.annualBudget > 0 ? Math.min(group.fyTotal / group.annualBudget, 1.35) : 0;
                        return (
                          <div className="fy-group" key={group.id}>
                            <div className="fy-group__title">
                              <strong>{group.name}</strong>
                              <span
                                className={over ? "fy-over" : "fy-under"}
                                title={group.varianceCapped ? `Pinned to ±${outlook.fyVarianceCapPercent}% of this group's envelope; the projection's own variance is ${group.varianceModelled > 0 ? "+" : ""}${money(group.varianceModelled, group.currency)}.` : undefined}
                              >
                                {over ? "+" : ""}{money(group.variance, group.currency)} vs {money(group.annualBudget, group.currency)}{group.varianceCapped ? " *" : ""}
                              </span>
                            </div>
                            <div className="fy-group__bar" role="img" aria-label={`${group.name} projected ${money(group.fyTotal, group.currency)} of ${money(group.annualBudget, group.currency)}`}>
                              <i style={{ width: `${Math.min(share, 1) * 100}%` }} className={over ? "fy-group__fill fy-group__fill--over" : "fy-group__fill"} />
                            </div>
                            <small>
                              {money(group.actualToDate, group.currency)} actual · projected {money(group.fyTotal, group.currency)} ({money(group.fyLower, group.currency)}–{money(group.fyUpper, group.currency)})
                              {group.coveredMembers < group.memberCount ? ` · ${group.coveredMembers}/${group.memberCount} subscriptions backfilled` : ""}
                            </small>
                          </div>
                        );
                      })}
                    </div>
                  )}
                  <div className="chart-area">
                    <ResponsiveContainer width="100%" height="100%">
                      <ComposedChart data={outlookChart}>
                        <CartesianGrid vertical={false} stroke="rgb(var(--border))" />
                        <XAxis dataKey="month" tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 9 }} />
                        <YAxis tickFormatter={(value) => compactNumber(Number(value))} tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 10 }} />
                        <Tooltip formatter={(value) => value === null ? "—" : money(Number(value), outlook.currency)} contentStyle={{ background: "rgb(var(--surface-raised))", border: "1px solid rgb(var(--border-bright))", borderRadius: 10, color: "rgb(var(--text))" }} />
                        <Area name="Upper bound" type="monotone" dataKey="upper" stroke="none" fill={chart.info} fillOpacity={0.12} />
                        <Area name="Lower bound" type="monotone" dataKey="lower" stroke="none" fill="rgb(var(--background))" fillOpacity={0.7} />
                        <Bar name="Actual" dataKey="actual" fill={chart.primary} radius={[3, 3, 0, 0]} />
                        <Bar name="Projected" dataKey="projected" fill={chart.info} fillOpacity={0.55} radius={[3, 3, 0, 0]} />
                        {outlook.budgetMonthly !== null && <Line name="Monthly budget" type="monotone" dataKey="budget" stroke={chart.warning} strokeDasharray="6 4" dot={false} strokeWidth={2} />}
                      </ComposedChart>
                    </ResponsiveContainer>
                  </div>
                  <p className="chart-method-note">
                    {outlook.methodVersion} · {outlook.historyMonths} months of history
                    {outlook.backtestMape !== null ? ` · backtest ${outlook.backtestMape}% MAPE` : ""}
                    {outlook.seasonalComparison ? ` · seasonal comparison ${money(outlook.seasonalComparison.fyTotal, outlook.currency)} (not used for executive forecast)` : ""}
                    {outlook.config.growthPercentMonthly ? ` · growth assumption ${outlook.config.growthPercentMonthly}%/mo` : ""}
                    {outlook.plannedSavingsMonthly > 0 ? ` · plan savings applied` : ""}
                    {outlook.config.updatedBy ? ` · assumptions by ${outlook.config.updatedBy}` : ""}
                    {outlook.limitations.length ? ` · ${outlook.limitations.join(" ")}` : ""}
                  </p>
                  {(outlook.subscriptionCoverage.uncovered?.some((item) => item.requiresAdminAction) ?? false) && (
                    <div className="coverage-note forecast-coverage-detail">
                      <strong>Cost-history collection needs administrator attention</strong>
                      <p>These subscriptions have a failed collection and no retained history. They are excluded from the outlook until corrected:</p>
                      <ul>
                        {outlook.subscriptionCoverage.uncovered?.filter((item) => item.requiresAdminAction).map((item) => (
                          <li key={item.subscriptionId}>
                            <span>{item.label}</span>
                            <small>{item.subscriptionId} · {item.lastIngestionStatus ? `${item.lastIngestionStatus} · ` : ""}{item.lastIngestionMessage}</small>
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                </>
              )}
            </Card>

      </div>

      {outlook && outlook.status !== "not_connected" && outlook.scenarioBase && (
        <div className="report-grid report-grid--single">
          <ScenarioPlanner outlook={outlook} />
        </div>
      )}

      {outlook && outlook.status !== "not_connected" && (
        <div className="planning-insight-grid">
          <Card className="planning-pulse-card">
            <div className="chart-title">
              <div><span className="eyebrow">Decision lens</span><h2>Planning pulse</h2><p>Signals that change the planning conversation.</p></div>
              <Lightbulb size={18} />
            </div>
            <div className="planning-pulse-list">
              <div>
                <span>Budget variance</span>
                <strong className={outlook.fyVarianceVsBudget !== null && outlook.fyVarianceVsBudget > 0 ? "fy-over" : "fy-under"}>
                  {outlook.fyVarianceVsBudget === null ? "Not configured" : `${outlook.fyVarianceVsBudget > 0 ? "+" : ""}${money(outlook.fyVarianceVsBudget, outlook.currency)}`}
                </strong>
                <small>
                  {outlook.fyBudget === null
                    ? "Add an annual target to quantify variance."
                    : `${outlook.fyVarianceVsBudget !== null && outlook.fyVarianceVsBudget > 0 ? "Over" : "Under"} budget: projected ${money(outlook.fyTotal, outlook.currency)} against ${money(outlook.fyBudget, outlook.currency)}.`}
                  {outlook.fyVarianceCapped
                    ? ` Pinned to ±${outlook.fyVarianceCapPercent}% of budget by design while history is short — the projection's own variance is ${outlook.fyVarianceVsBudgetModelled !== null && outlook.fyVarianceVsBudgetModelled > 0 ? "+" : ""}${money(outlook.fyVarianceVsBudgetModelled, outlook.currency)} on ${outlook.historyMonths} complete month(s).`
                    : ""}
                </small>
              </div>
              <div>
                <span>Forecast uncertainty</span>
                <strong>{money(Math.max(0, outlook.fyUpper - outlook.fyLower), outlook.currency)}</strong>
                <small>Width of the governed FY range; lower is more predictable.</small>
              </div>
              <div>
                <span>Plan savings applied</span>
                <strong>{outlook.plannedSavingsMonthly > 0 ? `${money(outlook.plannedSavingsMonthly, outlook.currency)}/mo` : "None"}</strong>
                <small>
                  {outlook.config.includePlannedSavings ? `Ramp assumption: ${outlook.config.savingsRampMonths} months.` : "Enable right-sizing savings in assumptions to model the impact."}
                  {outlook.manualAssumptions?.applied ? ` Manual assumptions: ${money(outlook.manualAssumptions.monthlyNet, outlook.currency)}/mo across ${outlook.manualAssumptions.items.filter((item) => item.enabled).length} item(s).` : ""}
                </small>
              </div>
            </div>
          </Card>

          {groupChart.length > 0 && (
            <Card className="chart-card planning-group-chart">
              <div className="chart-title"><div><span className="eyebrow">Portfolio exposure</span><h2>Projected vs annual budget</h2><p>Budget groups ranked by their FY envelope.</p></div><CircleDollarSign size={18} /></div>
              <div className="planning-group-chart__area">
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart data={groupChart} layout="vertical" margin={{ top: 4, right: 20, bottom: 4, left: 12 }} barCategoryGap="28%">
                    <CartesianGrid horizontal={false} stroke="rgb(var(--border))" />
                    <XAxis type="number" tickFormatter={(value) => compactNumber(Number(value))} tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 10 }} />
                    <YAxis type="category" dataKey="name" width={92} tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 10 }} />
                    <Tooltip formatter={(value) => money(Number(value), outlook.currency)} contentStyle={{ background: "rgb(var(--surface-raised))", border: "1px solid rgb(var(--border-bright))", borderRadius: 10, color: "rgb(var(--text))" }} />
                    <Legend />
                    <Bar name="Annual budget" dataKey="budget" fill={chart.warning} fillOpacity={0.45} radius={[0, 3, 3, 0]} />
                    <Bar name="FY projected" dataKey="projected" radius={[0, 3, 3, 0]}>
                      {groupChart.map((item) => <Cell key={item.name} fill={item.over ? chart.danger : chart.primary} />)}
                    </Bar>
                    <ReferenceLine x={0} stroke="rgb(var(--border-bright))" />
                  </BarChart>
                </ResponsiveContainer>
              </div>
            </Card>
          )}
        </div>
      )}

      {executive && (
        <>
          <div className="report-section-heading section-heading">
            <div>
              <span className="eyebrow">Leadership view</span>
              <h2>Executive summary</h2>
              <p>Month-to-date position across spend, budgets, anomalies, and savings — one governed page. Generated {new Date(executive.generatedAt).toLocaleString()}.</p>
            </div>
            <div className="fy-outlook__toolbar">
              <a className="button button--ghost" href={api.executiveExportUrl()}><Download size={15} /> Excel workbook</a>
              <button className="button button--ghost" onClick={() => window.print()}><Download size={15} /> Print / PDF</button>
            </div>
          </div>
          <div className="report-metrics-grid">
            <Card>
              <small>Finalized MTD spend</small>
              <strong>
                {executive.spend?.mtdActual != null ? compactNumber(executive.spend.mtdActual) : "—"}
                {executive.spend?.deltaPercent != null && (
                  <em className={`metric-delta ${executive.spend.deltaPercent > 0 ? "metric-delta--up" : "metric-delta--down"}`}>
                    {executive.spend.deltaPercent > 0 ? "▲" : "▼"} {Math.abs(executive.spend.deltaPercent).toFixed(1)}%
                  </em>
                )}
              </strong>
              <em>
                {executive.spend?.priorMtdActual != null
                  ? `vs ${compactNumber(executive.spend.priorMtdActual)} same span last month`
                  : "No data for the prior period"}
              </em>
            </Card>
            <Card>
              <small>Budget status</small>
              <strong>{executive.budgets ? executive.budgets.targets.filter((t) => t.status === "over").length + " over · " + executive.budgets.targets.filter((t) => t.status === "at_risk").length + " at risk" : "No targets set"}</strong>
              <em>{executive.budgets ? `${executive.budgets.targets.length} budget targets tracked` : "Admins set targets under Integrations"}</em>
            </Card>
            <Card>
              <small>Active cost anomalies</small>
              <strong>{executive.anomalies.count ?? 0}</strong>
              <em>{compactNumber(executive.anomalies.dailyIncrease ?? 0)} daily increase</em>
            </Card>
            <Card>
              <small>Savings</small>
              {/* realizedMonthly is 0 when nothing is measured: no measurement, not $0. */}
              <strong>{executive.savings.measuredCount > 0 ? `${compactNumber(executive.savings.realizedMonthly)} realized` : "Not measured yet"}</strong>
              <em>{compactNumber(executive.savings.estimatedImplementedMonthly)} est. implemented · {executive.savings.acceptedCount} accepted</em>
            </Card>
          </div>
          {executive.serviceComposition && (
            <Card className="report-table-card report-wide-card">
              <div className="chart-title">
                <div>
                  <h2>Service composition</h2>
                  <p>Billing-service labels compared with the resource/economic view · MTD actual</p>
                </div>
              </div>
              {executive.serviceComposition.mixedSourceClassification && (
                <div className="freshness-warning report-note">
                  <AlertTriangle size={16} />
                  <span>{executive.serviceComposition.note}</span>
                </div>
              )}
              <div className="service-composition-grid">
                <div>
                  <h3>Billing-service view</h3>
                  <p className="chart-method-note">Preserves the provider/source classification used for the bill.</p>
                  <div className="report-table-wrap">
                    <table>
                      <thead><tr><th>Service</th><th>MTD actual</th></tr></thead>
                      <tbody>{executive.serviceComposition.billingServices.map((item) => (
                        <tr key={item.name}><td>{item.name}</td><td>{compactNumber(item.amount)}</td></tr>
                      ))}</tbody>
                    </table>
                  </div>
                </div>
                <div>
                  <h3>Resource/economic view</h3>
                  <p className="chart-method-note">Uses resource identity where available; unresolved charges remain labeled.</p>
                  <div className="report-table-wrap">
                    <table>
                      <thead><tr><th>Economic category</th><th>MTD actual</th></tr></thead>
                      <tbody>{executive.serviceComposition.economicCategories.map((item) => (
                        <tr key={item.name}><td>{item.name}</td><td>{compactNumber(item.amount)}</td></tr>
                      ))}</tbody>
                    </table>
                  </div>
                </div>
              </div>
              <p className="chart-method-note service-composition-source">Sources: {executive.serviceComposition.sources.map((item) => item.name).join(", ") || "No source recorded"}. {executive.serviceComposition.note}</p>
            </Card>
          )}
        </>
      )}

      {budgets?.configured && (
        <>
          <div className="report-section-heading section-heading">
            <div>
              <span className="eyebrow">Targets</span>
              <h2>Budgets</h2>
              <p>Finalized actuals vs admin-set monthly targets, with a labeled linear run-rate projection through {budgets.period?.finalizedThrough}.</p>
            </div>
          </div>
          <Card className="report-table-card report-wide-card">
            <div className="report-table-wrap">
              <table>
                <thead><tr><th>Scope</th><th>Budget</th><th>MTD actual</th><th>Burn</th><th>Projected</th><th>Status</th></tr></thead>
                <tbody>{budgets.targets.map((item) => (
                  <tr key={`${item.scopeType}-${item.scopeId}`}>
                    <td>{item.scopeType === "estate" ? "Entire estate" : item.scopeId}</td>
                    <td>{compactNumber(item.monthlyAmount)} {item.currency}</td>
                    <td>{item.mtdActual != null ? compactNumber(item.mtdActual) : "—"}</td>
                    <td>{item.burnPercent ?? "—"}%</td>
                    <td>{item.projectedMonthly != null ? compactNumber(item.projectedMonthly) : "—"} ({item.projectedPercent ?? "—"}%)</td>
                    <td><span className={`pill budget-pill budget-pill--${item.status}`}>{(item.status || "").replace("_", " ")}</span></td>
                  </tr>
                ))}</tbody>
              </table>
            </div>
          </Card>
        </>
      )}

      {unitEconomics?.configured && unitEconomics.summary && unitEconomics.units && (
        <>
          <div className="report-section-heading section-heading">
            <div>
              <span className="eyebrow">Unit economics</span>
              <h2>Spend by {unitEconomics.summary.dimensionLabel}</h2>
              <p>Actual MTD cost attributed to the configured business dimension. {compactNumber(unitEconomics.summary.unattributedCost)} is unattributed.</p>
            </div>
          </div>
          <Card className="report-table-card report-wide-card">
            <div className="report-table-wrap">
              <table>
                <thead><tr><th>{unitEconomics.summary.dimensionLabel}</th><th>Resources</th><th>Cost (month to date)</th><th>Cost (last month)</th><th>% of spend</th></tr></thead>
                <tbody>{unitEconomics.units.map((item) => (
                  <tr key={item.name}>
                    <td>{item.name}</td>
                    <td>{item.resourceCount.toLocaleString()}</td>
                    <td>{compactNumber(item.m2dCost)}</td>
                    <td>{item.lastMonthCost === null ? "—" : compactNumber(item.lastMonthCost)}</td>
                    <td>{item.percentOfTotal ?? "—"}%</td>
                  </tr>
                ))}</tbody>
              </table>
            </div>
          </Card>
        </>
      )}


      {focusAnalytics?.available && focusAnalytics.commitment && focusAnalytics.pricing && (
        <>
          <div className="report-section-heading section-heading">
            <div>
              <span className="eyebrow">Charge-level FOCUS analysis</span>
              <h2>Commitments and pricing</h2>
              <p>Reservation and Savings Plan utilization plus realized discounts, computed from the governed FOCUS charge ledger ({focusAnalytics.period?.windowDays}-day window).</p>
            </div>
          </div>
          <div className="report-metrics-grid">
            <Card><small>Commitment coverage</small><strong>{focusAnalytics.commitment.coveragePercent ?? "—"}%</strong><em>{compactNumber(focusAnalytics.commitment.committedEffectiveCost)} committed · {compactNumber(focusAnalytics.commitment.onDemandEffectiveCost)} on-demand</em></Card>
            <Card><small>Discount realized</small><strong>{compactNumber(focusAnalytics.pricing.discountRealized)}</strong><em>{focusAnalytics.pricing.discountPercent !== null ? `${focusAnalytics.pricing.discountPercent}% below list · list price on ${focusAnalytics.pricing.pricedSharePercent ?? 0}% of usage spend` : focusAnalytics.pricing.pricedSharePercent ? `rate withheld · list price on ${focusAnalytics.pricing.pricedSharePercent}% of usage spend` : "no list-priced usage in window"}</em></Card>
            <Card><small>Effective cost</small><strong>{compactNumber(focusAnalytics.pricing.effectiveCost)}</strong><em>billed {compactNumber(focusAnalytics.pricing.billedCost)}</em></Card>
            <Card><small>Active commitments</small><strong>{focusAnalytics.commitment.commitments.length}</strong><em>with charge-level utilization</em></Card>
          </div>
          {utilizationChart.length >= 2 && (
            <Card className="chart-card chart-card--wide">
              <div className="chart-title">
                <div>
                  <h2>Commitment utilization by month</h2>
                  <p>Used and unused reservation and savings plan cost from FOCUS charges, with utilization and coverage. {utilizationTrend?.partialLatestMonth ? "The latest month is in progress." : ""}</p>
                </div>
              </div>
              <div className="chart-area">
                <ResponsiveContainer width="100%" height="100%">
                  <ComposedChart data={utilizationChart}>
                    <CartesianGrid vertical={false} stroke="rgb(var(--border))" />
                    <XAxis dataKey="month" tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 10 }} />
                    <YAxis yAxisId="cost" tickFormatter={(value) => compactNumber(Number(value))} tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 10 }} />
                    <YAxis yAxisId="percent" orientation="right" domain={[0, 100]} tickFormatter={(value) => `${value}%`} tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 10 }} />
                    <Tooltip
                      formatter={(value, name) => value === null || value === undefined ? "No figures" : String(name).includes("%") ? `${value}%` : money(Number(value), utilizationTrend?.currency || focusAnalytics.currency || "USD")}
                      contentStyle={{ background: "rgb(var(--surface-raised))", border: "1px solid rgb(var(--border-bright))", borderRadius: 10, color: "rgb(var(--text))" }}
                    />
                    <Legend />
                    <Bar yAxisId="cost" name="Used" dataKey="used" stackId="commitment" fill={chart.primary} />
                    <Bar yAxisId="cost" name="Unused" dataKey="unused" stackId="commitment" fill={chart.warning} radius={[3, 3, 0, 0]} />
                    <Line yAxisId="percent" name="Utilization %" dataKey="utilization" stroke={chart.info} strokeWidth={2} dot={{ r: 3 }} connectNulls={false} />
                    <Line yAxisId="percent" name="Coverage %" dataKey="coverage" stroke={chart.danger} strokeDasharray="5 4" strokeWidth={2} dot={false} connectNulls={false} />
                  </ComposedChart>
                </ResponsiveContainer>
              </div>
              <p className="chart-method-note">
                Utilization is used / (used + unused) commitment cost; coverage is committed / (committed + on-demand) usage. A month with no commitment charges shows no utilization rather than 0%.
              </p>
            </Card>
          )}
          <div className="report-grid">
            <Card className="report-table-card">
              <div className="chart-title"><div><h2>Commitment utilization</h2><p>Used vs unused effective cost per commitment</p></div></div>
              <div className="report-table-wrap">
                <table>
                  <thead><tr><th>Commitment</th><th>Type</th><th>Used</th><th>Unused</th><th>Utilization</th></tr></thead>
                  <tbody>{focusAnalytics.commitment.commitments.map((item) => (
                    <tr key={item.id}>
                      <td title={item.id}>{item.name}</td>
                      <td>{item.type || "—"}</td>
                      <td>{compactNumber(item.usedCost)}</td>
                      <td>{compactNumber(item.unusedCost)}</td>
                      <td>{item.utilizationPercent ?? "—"}%</td>
                    </tr>
                  ))}</tbody>
                </table>
              </div>
            </Card>
            <Card className="report-table-card">
              <div className="chart-title"><div><h2>Discount realization by service</h2><p>List vs effective cost</p></div></div>
              <div className="report-table-wrap">
                <table>
                  <thead><tr><th>Service</th><th>List</th><th>Effective</th><th>Discount</th></tr></thead>
                  <tbody>{focusAnalytics.pricing.byService.map((item) => (
                    <tr key={item.serviceName}>
                      <td>{item.serviceName}</td>
                      <td>{compactNumber(item.listCost)}</td>
                      <td>{compactNumber(item.effectiveCost)}</td>
                      <td>{item.discountPercent ?? "—"}%</td>
                    </tr>
                  ))}
                  {(focusAnalytics.pricing.otherServicesEffectiveCost ?? 0) > 0 && (
                    <tr key="__other">
                      <td>Other</td>
                      <td>—</td>
                      <td>{compactNumber(focusAnalytics.pricing.otherServicesEffectiveCost!)}</td>
                      <td>—</td>
                    </tr>
                  )}</tbody>
                </table>
              </div>
            </Card>
          </div>
          {(focusAnalytics.method || focusAnalytics.independentSource || (focusAnalytics.limitations && focusAnalytics.limitations.length)) && (
            <Card className="method-card">
              <div className="chart-method-note">
                {focusAnalytics.method && <p><strong>Method:</strong> {focusAnalytics.method}</p>}
                {focusAnalytics.independentSource && <p><strong>Independent source:</strong> {focusAnalytics.independentSource}</p>}
                {focusAnalytics.limitations && focusAnalytics.limitations.length > 0 && (
                  <ul>{focusAnalytics.limitations.map((v,i) => <li key={i}><small>{v}</small></li>)}</ul>
                )}
              </div>
            </Card>
          )}
        </>
      )}

    </>
  );
}

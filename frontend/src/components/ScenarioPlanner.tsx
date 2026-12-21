import { Plus, Trash2 } from "lucide-react";
import { useMemo, useState } from "react";
import { CartesianGrid, ComposedChart, Legend, Line, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

import { compactNumber } from "../format";
import { money } from "../pages/reportFormat";
import { computeScenario, firstProjectedMonth, monthLabel, type ScenarioLever } from "../pages/scenarioModel";
import { useChartColors } from "../theme";
import type { FiscalOutlook } from "../types";

import { Card } from "./Ui";

/**
 * Scenario planner (F5): switch savings levers on and off, move their start
 * month, add what-if levers, and see the fiscal-year total against the budget
 * and the month the envelope runs out. Exploratory only: nothing here is
 * saved or changes the published outlook; the planning assumptions editor
 * above is where a lever becomes part of the plan.
 */
export function ScenarioPlanner({ outlook }: { outlook: FiscalOutlook }) {
  const base = outlook.scenarioBase!;
  const chart = useChartColors();
  const start = firstProjectedMonth(base);
  const projectedMonths = base.months.filter((item) => item.status !== "actual").map((item) => item.month);
  const [levers, setLevers] = useState<ScenarioLever[]>(() =>
    base.levers.map((lever) => ({ ...lever, startMonth: start, source: lever.source })),
  );
  const [draft, setDraft] = useState({ label: "", amount: "", startMonth: start });

  const result = useMemo(() => computeScenario(base, levers, outlook.budgetMonthly), [base, levers, outlook.budgetMonthly]);
  const currency = outlook.currency;
  const annualBudget = outlook.fyBudget;

  function update(id: string, change: Partial<ScenarioLever>) {
    setLevers((current) => current.map((lever) => (lever.id === id ? { ...lever, ...change } : lever)));
  }

  function addCustom() {
    const amount = Number(draft.amount);
    if (!draft.label.trim() || !Number.isFinite(amount) || amount === 0) return;
    setLevers((current) => [
      ...current,
      { id: `custom:${Date.now()}`, label: draft.label.trim(), monthlySaving: amount, enabled: true, startMonth: draft.startMonth, source: "custom" },
    ]);
    setDraft({ label: "", amount: "", startMonth: start });
  }

  const verdict = annualBudget === null
    ? "No estate budget is set, so there is no envelope to test against."
    : result.envelopeExhaustedMonth
      ? `The ${money(annualBudget, currency)} envelope runs out in ${monthLabel(result.envelopeExhaustedMonth)}.`
      : `Stays within the ${money(annualBudget, currency)} envelope, finishing at ${Math.round((result.scenarioTotal / annualBudget) * 100)}% of it.`;

  return (
    <section className="scenario-planner-section" aria-labelledby="scenario-planner-title">
    <Card className="chart-card chart-card--wide scenario-planner">
      <div className="chart-title">
        <div>
          <h2 id="scenario-planner-title">Scenario planner</h2>
          <p>Stack savings levers on the projection before any planned savings. Exploratory: nothing here is saved.</p>
        </div>
      </div>
      <div className="fy-summary scenario-summary" role="status" aria-live="polite">
        <span><small>Before levers</small><strong>{money(result.baselineTotal, currency)}</strong></span>
        <span><small>This scenario</small><strong>{money(result.scenarioTotal, currency)}</strong></span>
        {result.variance !== null && (
          <span>
            <small>vs budget</small>
            <strong className={result.variance > 0 ? "fy-over" : "fy-under"}>{result.variance > 0 ? "+" : ""}{money(result.variance, currency)}</strong>
          </span>
        )}
        <span><small>Saving by year end</small><strong>{money(result.exitMonthlySaving, currency)}/mo</strong></span>
      </div>
      <p className="scenario-verdict">
        {verdict}
        {annualBudget !== null && result.aheadOfBudgetMonth ? ` Spend runs ahead of budget-to-date from ${monthLabel(result.aheadOfBudgetMonth)}.` : ""}
      </p>

      <table className="scenario-levers" aria-label="Savings levers">
        <thead><tr><th scope="col">Lever</th><th scope="col">Monthly saving</th><th scope="col">Starts</th><th scope="col" aria-label="Remove" /></tr></thead>
        <tbody>
          {levers.map((lever) => (
            <tr key={lever.id}>
              <td>
                <label className="scenario-lever__toggle">
                  <input type="checkbox" checked={lever.enabled} onChange={(event) => update(lever.id, { enabled: event.target.checked })} />
                  {lever.label}
                  {lever.source === "custom" && <span className="pill pill--muted">what-if</span>}
                </label>
              </td>
              <td className={lever.monthlySaving < 0 ? "fy-over" : undefined}>
                {lever.monthlySaving < 0 ? `+${money(-lever.monthlySaving, currency)} cost` : money(lever.monthlySaving, currency)}
              </td>
              <td>
                <select aria-label={`${lever.label} start month`} value={lever.startMonth} onChange={(event) => update(lever.id, { startMonth: event.target.value })}>
                  {projectedMonths.map((month) => <option key={month} value={month}>{monthLabel(month)}</option>)}
                </select>
              </td>
              <td>
                {lever.source === "custom" && (
                  <button className="icon-button" onClick={() => setLevers((current) => current.filter((item) => item.id !== lever.id))} aria-label={`Remove ${lever.label}`}>
                    <Trash2 size={13} />
                  </button>
                )}
              </td>
            </tr>
          ))}
          <tr className="scenario-levers__new">
            <td><input aria-label="What-if lever name" placeholder="What-if lever, e.g. Dev shutdown nights" value={draft.label} onChange={(event) => setDraft({ ...draft, label: event.target.value })} /></td>
            <td><input aria-label="What-if monthly saving" inputMode="decimal" placeholder="Saving/mo (negative = cost)" value={draft.amount} onChange={(event) => setDraft({ ...draft, amount: event.target.value })} /></td>
            <td>
              <select aria-label="What-if start month" value={draft.startMonth} onChange={(event) => setDraft({ ...draft, startMonth: event.target.value })}>
                {projectedMonths.map((month) => <option key={month} value={month}>{monthLabel(month)}</option>)}
              </select>
            </td>
            <td>
              <button className="button button--secondary" onClick={addCustom} disabled={!draft.label.trim() || !Number(draft.amount)}>
                <Plus size={13} />Add
              </button>
            </td>
          </tr>
        </tbody>
      </table>

      <div className="chart-area">
        <ResponsiveContainer width="100%" height="100%">
          <ComposedChart data={result.months}>
            <CartesianGrid vertical={false} stroke="rgb(var(--border))" />
            <XAxis dataKey="month" tickFormatter={(value) => monthLabel(String(value))} tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 9 }} />
            <YAxis tickFormatter={(value) => compactNumber(Number(value))} tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 10 }} />
            <Tooltip labelFormatter={(value) => monthLabel(String(value))} formatter={(value) => value === null ? "—" : money(Number(value), currency)} contentStyle={{ background: "rgb(var(--surface-raised))", border: "1px solid rgb(var(--border-bright))", borderRadius: 10, color: "rgb(var(--text))" }} />
            <Legend />
            <Line name="Cumulative before levers" type="monotone" dataKey="cumulativeBaseline" stroke={chart.info} strokeDasharray="4 4" dot={false} strokeWidth={2} />
            <Line name="Cumulative scenario" type="monotone" dataKey="cumulativeScenario" stroke={chart.primary} dot={false} strokeWidth={2.5} />
            {outlook.budgetMonthly !== null && <Line name="Budget to date" type="monotone" dataKey="cumulativeBudget" stroke={chart.warning} strokeDasharray="6 4" dot={false} strokeWidth={1.5} />}
            {annualBudget !== null && <ReferenceLine y={annualBudget} stroke={chart.danger} strokeDasharray="3 3" label={{ value: "Annual budget", fill: "rgb(var(--text-muted))", fontSize: 10, position: "insideTopLeft" }} />}
          </ComposedChart>
        </ResponsiveContainer>
      </div>
      <p className="chart-method-note">
        Levers ramp in over {base.savingsRampMonths} month{base.savingsRampMonths === 1 ? "" : "s"} from their start, as the published outlook applies planned savings; actual months never change.
        The right-sizing lever is priced from the primary board's reconciled economics.
      </p>
    </Card>
    </section>
  );
}

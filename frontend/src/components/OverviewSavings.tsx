import { ArrowUpRight, PiggyBank } from "lucide-react";
import { useEffect, useState } from "react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  ComposedChart,
  Legend,
  Line,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { api } from "../api";
import { compactNumber, currency } from "../format";
import { useChartColors } from "../theme";
import type { OverviewSavings as OverviewSavingsData, OverviewSavingsMonth } from "../types";

import { Card } from "./Ui";

const tooltipStyle = {
  background: "rgb(var(--surface-raised))",
  border: "1px solid rgb(var(--border-bright))",
  borderRadius: 10,
  color: "rgb(var(--text))",
};
const tick = { fill: "rgb(var(--text-muted))", fontSize: 11 };

function monthLabel(month: string, { partial = false, long = false } = {}) {
  const [year, number] = month.split("-").map(Number);
  const date = new Date(Date.UTC(year, number - 1, 1));
  const label = long
    ? date.toLocaleString(undefined, { month: "long", year: "numeric", timeZone: "UTC" })
    : `${date.toLocaleString(undefined, { month: "short", timeZone: "UTC" })} '${String(year).slice(2)}`;
  return partial ? `${label}*` : label;
}

/** The latest complete month with a total, and the one before it. */
function latestComplete(months: OverviewSavingsMonth[]) {
  const complete = months.filter((month) => !month.partial && month.totalSavings != null);
  return {
    latest: complete.at(-1) ?? null,
    previous: complete.at(-2) ?? null,
  };
}

/**
 * Savings effort on the overview: realized savings by month (negotiated and
 * commitment discounts from FOCUS, with the effective savings rate) and the
 * recommendation pipeline from identified to measured realization. Loaded
 * from /api/overview/savings after the overview itself, so it never delays
 * the page.
 */
export function OverviewSavings({ identifiedMonthly }: { identifiedMonthly: number }) {
  const chart = useChartColors();
  const [data, setData] = useState<OverviewSavingsData | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    api
      .overviewSavings({ signal: controller.signal })
      .then(setData)
      .catch(() => {
        if (!controller.signal.aborted) setFailed(true);
      });
    return () => controller.abort();
  }, []);

  if (failed) return null;

  const trend = data?.trend.available ? data.trend : null;
  const money = (value: number | null | undefined) =>
    value == null ? "Withheld" : currency(value, trend?.currency || undefined);
  const months = trend?.months ?? [];
  const { latest, previous } = latestComplete(months);
  const completeMonths = months.filter((month) => !month.partial && month.totalSavings != null);
  // No complete month with a total means no trailing figure, not $0.
  const trailing = completeMonths.length
    ? completeMonths.reduce((sum, month) => sum + (month.totalSavings ?? 0), 0)
    : null;
  const change =
    latest?.totalSavings != null && previous?.totalSavings
      ? ((latest.totalSavings - previous.totalSavings) / Math.abs(previous.totalSavings)) * 100
      : null;
  const chartData = months.map((month) => ({ ...month, label: monthLabel(month.month, { partial: month.partial }) }));

  const pipeline = data?.pipeline;
  // savings_report reports realizedMonthly 0 when nothing is measured yet;
  // that is no measurement, not $0 realized, so the bar is left empty.
  const realizedMeasured = (pipeline?.measuredCount ?? 0) > 0;
  const stages: { name: string; value: number | null; detail: string }[] = pipeline
    ? [
        { name: "Identified", value: identifiedMonthly, detail: "open, risk-adjusted" },
        { name: "Accepted", value: pipeline.acceptedMonthly, detail: `${pipeline.acceptedCount} estimated` },
        { name: "Implemented", value: pipeline.implementedMonthly, detail: `${pipeline.implementedCount} estimated` },
        realizedMeasured
          ? { name: "Realized", value: pipeline.realizedMonthly, detail: `measured on ${pipeline.measuredCount}` }
          : { name: "Realized", value: null, detail: "not measured yet" },
      ]
    : [];
  const stageColors = [chart.warning, chart.info, chart.purple, chart.primary];

  return (
    <div className="dashboard-grid savings-grid">
      <Card className="chart-card">
        <div className="chart-title">
          <div>
            <h2>Realized savings</h2>
            <p>
              Negotiated and commitment discounts vs list price, by month
              {trend && trend.currencyCount > 1 ? ` · ${trend.currency} charges only` : ""}
            </p>
          </div>
          <ArrowUpRight size={18} />
        </div>
        {!data ? (
          <div className="chart-area" aria-busy="true" />
        ) : trend && months.some((month) => month.totalSavings != null) ? (
          <>
            <div className="savings-headline">
              {latest && (
                <div>
                  <span>Saved in {monthLabel(latest.month, { long: true })}</span>
                  <strong>{money(latest.totalSavings)}</strong>
                  {change != null && previous && (
                    // More savings is good: green up, red down (the reverse
                    // of the cost card's delta colors).
                    <em
                      className={`metric-delta ${change >= 0 ? "metric-delta--down" : "metric-delta--up"}`}
                      title={`${monthLabel(latest.month)} ${money(latest.totalSavings)} vs ${monthLabel(previous.month)} ${money(previous.totalSavings)}`}
                    >
                      {change >= 0 ? "▲" : "▼"} {Math.abs(change).toFixed(1)}% vs {monthLabel(previous.month)}
                    </em>
                  )}
                </div>
              )}
              {latest?.esrPercent != null && (
                <div>
                  <span>Effective savings rate</span>
                  <strong>{latest.esrPercent.toFixed(1)}%</strong>
                </div>
              )}
              {trailing != null && (
                <div>
                  <span>Saved over {completeMonths.length} complete {completeMonths.length === 1 ? "month" : "months"}</span>
                  <strong>{money(trailing)}</strong>
                </div>
              )}
            </div>
            <div className="chart-area">
              <ResponsiveContainer width="100%" height="100%">
                <ComposedChart data={chartData} margin={{ left: 4, right: 4 }}>
                  <CartesianGrid vertical={false} stroke="rgb(var(--border))" />
                  <XAxis dataKey="label" tickLine={false} axisLine={false} tick={tick} />
                  <YAxis
                    yAxisId="money"
                    tickLine={false}
                    axisLine={false}
                    tick={tick}
                    tickFormatter={(value) => compactNumber(Number(value))}
                  />
                  <YAxis
                    yAxisId="rate"
                    orientation="right"
                    tickLine={false}
                    axisLine={false}
                    tick={tick}
                    unit="%"
                    width={40}
                  />
                  <Tooltip
                    contentStyle={tooltipStyle}
                    formatter={(value, name) =>
                      name === "Effective savings rate"
                        ? value == null ? "Withheld" : `${Number(value).toFixed(1)}%`
                        : money(value == null ? null : Number(value))
                    }
                  />
                  <Legend wrapperStyle={{ color: "rgb(var(--text-muted-bright))", fontSize: 11 }} />
                  <Bar
                    yAxisId="money"
                    name="Commitment savings"
                    dataKey="commitmentSavings"
                    stackId="savings"
                    fill={chart.primary}
                    maxBarSize={28}
                  />
                  <Bar
                    yAxisId="money"
                    name="Negotiated discount"
                    dataKey="negotiatedDiscount"
                    stackId="savings"
                    fill={chart.info}
                    radius={[5, 5, 0, 0]}
                    maxBarSize={28}
                  />
                  <Line
                    yAxisId="rate"
                    name="Effective savings rate"
                    dataKey="esrPercent"
                    stroke={chart.warning}
                    strokeWidth={2.2}
                    dot={{ r: 2.5 }}
                    connectNulls={false}
                  />
                </ComposedChart>
              </ResponsiveContainer>
            </div>
            <p className="chart-method-note">
              FOCUS usage charges priced on both sides; a month without a comparable list price is withheld, not
              zero. Components are guarded separately and need not sum to the total.
              {months.some((month) => month.partial) ? " * Month in progress." : ""}
            </p>
          </>
        ) : (
          <div className="signal-empty">
            <PiggyBank size={25} />
            <strong>No priced FOCUS charges yet</strong>
            <p>Realized savings appear once FOCUS cost exports with list and contracted prices are imported.</p>
          </div>
        )}
      </Card>

      <Card className="chart-card">
        <div className="chart-title">
          <div>
            <h2>Savings pipeline</h2>
            <p>Monthly value from identified to measured realization</p>
          </div>
          <ArrowUpRight size={18} />
        </div>
        {!data ? (
          <div className="chart-area" aria-busy="true" />
        ) : (
          <>
            <div className="chart-area">
              <ResponsiveContainer width="100%" height="100%">
                <BarChart data={stages} layout="vertical" margin={{ left: 4, right: 16 }}>
                  <CartesianGrid horizontal={false} stroke="rgb(var(--border))" />
                  <XAxis
                    type="number"
                    tickLine={false}
                    axisLine={false}
                    tick={tick}
                    tickFormatter={(value) => compactNumber(Number(value))}
                  />
                  <YAxis
                    type="category"
                    dataKey="name"
                    width={92}
                    tickLine={false}
                    axisLine={false}
                    tick={{ fill: "rgb(var(--text-muted-bright))", fontSize: 11 }}
                  />
                  <Tooltip
                    contentStyle={tooltipStyle}
                    formatter={(value, _name, item) => [
                      value == null
                        ? "Not measured"
                        : `${currency(Number(value), trend?.currency || undefined)} / month`,
                      (item?.payload as { detail?: string } | undefined)?.detail ?? "",
                    ]}
                  />
                  <Bar dataKey="value" radius={[0, 6, 6, 0]} barSize={18}>
                    {stages.map((stage, index) => (
                      <Cell key={stage.name} fill={stageColors[index]} />
                    ))}
                  </Bar>
                </BarChart>
              </ResponsiveContainer>
            </div>
            <p className="chart-method-note">
              Accepted and implemented are estimates; realized is measured from cost data (baseline minus current
              run-rate).
              {realizedMeasured ? "" : " No implemented recommendation has a measured realization yet."}
            </p>
          </>
        )}
      </Card>
    </div>
  );
}

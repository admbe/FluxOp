import { Globe2, LifeBuoy, Percent, TrendingUp } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import {
  Area,
  AreaChart,
  CartesianGrid,
  Cell,
  Legend,
  Line,
  LineChart,
  Pie,
  PieChart,
  ReferenceLine,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
  ZAxis,
} from "recharts";

import { api, isAbortError } from "../api";
import { Card, EmptyState, ErrorPanel, Loading } from "../components/Ui";
import { compactNumber } from "../format";
import { useChartColors } from "../theme";
import type { GeographyReport as GeographyReportData } from "../types";

function money(value: number | null | undefined, code: string): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: code || "USD",
    maximumFractionDigits: 0,
  }).format(value);
}

function share(value: number, total: number): string {
  return total > 0 ? `${((value / total) * 100).toFixed(1)}%` : "—";
}

/** 11px is the smallest size the rest of Flux uses; the charts previously sat
 *  a step below it, which is what made them read as a foreign component. */
const AXIS_TICK = { fill: "rgb(var(--text-muted))", fontSize: 11 } as const;
const TOOLTIP_STYLE = {
  background: "rgb(var(--surface-raised))",
  border: "1px solid rgb(var(--border-bright))",
  borderRadius: 10,
  color: "rgb(var(--text))",
  fontSize: 12,
} as const;

/** Axis label helpers so every chart states its bearings (report feedback
 *  2026-08-10: charts shipped with no X/Y orientation at all). */
const xLabel = (text: string) => ({
  value: text,
  position: "insideBottom" as const,
  offset: -4,
  fill: "rgb(var(--text-muted))",
  fontSize: 11,
});
const yLabel = (text: string) => ({
  value: text,
  angle: -90,
  position: "insideLeft" as const,
  fill: "rgb(var(--text-muted))",
  fontSize: 11,
});

/** Spend that exists to survive losing a region. ASR bills against the region
 *  being protected rather than the region being replicated into, so this is a
 *  region's own resilience premium, not somebody else's footprint. */
const RESILIENCE_DOMAINS = ["asr", "backup"] as const;

const OPERATING_LABELS: Record<string, string> = {
  US: "United States",
  UK: "United Kingdom",
  EU: "Europe",
  Other: "Elsewhere",
  Shared: "Shared",
};

export function GeographyReport({ active }: { active: boolean }) {
  const chart = useChartColors();
  const [data, setData] = useState<GeographyReportData | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    // The tab mounts this component only while it is shown, so one request
    // per activation is the whole contract. This effect used to set a
    // "loaded" flag listed in its own dependencies: the re-run's cleanup
    // aborted the request it had just started, the abort was swallowed as
    // expected, and the page sat on "Loading workspace" forever.
    if (!active) return;
    const ac = new AbortController();
    api
      .geographyReport({ signal: ac.signal })
      .then((value) => {
        if (ac.signal.aborted) return;
        setData(value);
      })
      .catch((reason) => {
        if (isAbortError(reason)) return;
        setError(
          reason instanceof Error
            ? reason.message
            : "The geography report could not be loaded.",
        );
      });
    return () => ac.abort();
  }, [active]);

  // Colour follows the region, never its rank, so filtering or a quiet month
  // never repaints the survivors. The two non-places take the tail greys
  // rather than a series slot they would otherwise steal from a real region.
  const geoColor = useMemo(() => {
    const palette: Record<string, string> = {};
    let slot = 0;
    for (const geo of data?.geographies ?? []) {
      if (geo.key === "other") palette[geo.key] = chart.other;
      else if (geo.key === "shared") palette[geo.key] = chart.muted;
      else palette[geo.key] = chart.series[slot++ % chart.series.length];
    }
    return palette;
  }, [data, chart]);

  const geoLabel = useMemo(
    () =>
      Object.fromEntries(
        (data?.geographies ?? []).map((geo) => [geo.key, geo.label]),
      ) as Record<string, string>,
    [data],
  );

  if (error) return <ErrorPanel message={error} />;
  if (!data) return <Loading />;
  if (data.status !== "ok") {
    return (
      <EmptyState
        title="No FOCUS charge data yet"
        description="The geography report reads charge-level FOCUS exports; run a cost-details synchronization to populate it."
      />
    );
  }

  const code = data.currency;
  const activeGeos = data.geographies.filter((geo) =>
    data.trend.some((row) => (row.byGeo[geo.key] ?? 0) > 0.005),
  );
  const domainLabel = Object.fromEntries(
    data.domains.map((domain) => [domain.key, domain.label]),
  ) as Record<string, string>;

  const trendRows = data.trend.map((row) => ({ ...row.byGeo, month: row.month }));

  const shareRows = activeGeos
    .map((geo) => ({
      label: geo.label,
      key: geo.key,
      amount: data.share[geo.key] ?? 0,
    }))
    .filter((row) => row.amount > 0.005)
    .sort((a, b) => b.amount - a.amount);
  const shareTotal = shareRows.reduce((sum, row) => sum + row.amount, 0);

  // Resilience: replication and backup, both for the month on screen and as a
  // series, because the question is whether DR is growing with the estate.
  const resilienceOf = (geo: string) =>
    RESILIENCE_DOMAINS.reduce(
      (sum, domain) => sum + (data.matrix[geo]?.[domain] ?? 0),
      0,
    );
  const resilienceTotal = activeGeos.reduce(
    (sum, geo) => sum + resilienceOf(geo.key),
    0,
  );
  const resilienceRows = activeGeos
    .map((geo) => {
      const amount = resilienceOf(geo.key);
      const total = Object.values(data.matrix[geo.key] ?? {}).reduce(
        (sum, value) => sum + value,
        0,
      );
      return {
        key: geo.key,
        label: geo.label,
        amount,
        total,
        intensity: total > 0 ? (amount / total) * 100 : 0,
      };
    })
    .filter((row) => row.amount > 0.005)
    .sort((a, b) => b.amount - a.amount);
  const resilienceTrend = data.trend.map((row) => ({
    month: row.month,
    asr: row.byDomain?.asr ?? 0,
    backup: row.byDomain?.backup ?? 0,
  }));
  const resilienceCharted = resilienceTrend.some(
    (row) => row.asr > 0.005 || row.backup > 0.005,
  );

  // Efficiency: spend on one axis, discount on the other, so a region that is
  // both large and badly bought is visibly the one to negotiate first.
  const efficiencyRows = activeGeos
    .map((geo) => ({
      key: geo.key,
      label: geo.label,
      spend: data.pricingByGeo[geo.key]?.effective ?? 0,
      esr: data.pricingByGeo[geo.key]?.esr,
      pricedShare: data.pricingByGeo[geo.key]?.pricedShare ?? 0,
    }))
    .filter((row) => row.esr !== null && row.esr !== undefined && row.spend > 0.005)
    .map((row) => ({ ...row, esr: row.esr as number }));
  const unratedGeos = activeGeos.length - efficiencyRows.length;

  const moverByGeo = Object.fromEntries(
    data.movers.map((row) => [row.geo, row]),
  ) as Record<string, GeographyReportData["movers"][number] | undefined>;
  const monthDelta = activeGeos.reduce(
    (sum, geo) => sum + (moverByGeo[geo.key]?.delta ?? 0),
    0,
  );

  const ledgerRows = activeGeos
    .map((geo) => ({
      key: geo.key,
      label: geo.label,
      geography: OPERATING_LABELS[geo.operating] ?? geo.operating,
      business: geo.business,
      month: data.share[geo.key] ?? 0,
      delta: moverByGeo[geo.key]?.delta ?? 0,
      deltaPercent: moverByGeo[geo.key]?.deltaPercent ?? null,
      window: data.pricingByGeo[geo.key]?.effective ?? 0,
      esr: data.pricingByGeo[geo.key]?.esr ?? null,
      resilience: resilienceOf(geo.key),
    }))
    .sort((a, b) => b.month - a.month);

  // The heat table replaces a 100% stacked bar and a plain grid of numbers
  // with one object: the money stays readable while the shading shows where
  // it concentrates. Alpha is square-rooted so small but real cells survive.
  const heatDomains = data.domains.filter((domain) =>
    activeGeos.some((geo) => (data.matrix[geo.key]?.[domain.key] ?? 0) > 0.005),
  );
  const heatMax = Math.max(
    0.01,
    ...activeGeos.flatMap((geo) =>
      heatDomains.map((domain) => data.matrix[geo.key]?.[domain.key] ?? 0),
    ),
  );
  const domainTotal = (domain: string) =>
    activeGeos.reduce(
      (sum, geo) => sum + (data.matrix[geo.key]?.[domain] ?? 0),
      0,
    );

  return (
    <>
      <div className="report-metrics-grid">
        <Card className="report-metric">
          <Globe2 size={18} />
          <span>Effective spend · {data.months.length} months</span>
          <strong>{money(data.totals.effective, code)}</strong>
          <small>
            {activeGeos.length} regions across{" "}
            {new Set(activeGeos.map((geo) => geo.operating)).size} geographies
          </small>
        </Card>
        <Card className="report-metric">
          <TrendingUp size={18} />
          <span>{data.shareMonth} spend</span>
          <strong>{money(shareTotal, code)}</strong>
          <small>
            {data.movers.length >= 2
              ? `${monthDelta >= 0 ? "+" : "−"}${money(Math.abs(monthDelta), code)} on the month before`
              : "needs two complete months to compare"}
          </small>
        </Card>
        <Card className="report-metric">
          <LifeBuoy size={18} />
          <span>Resilience premium · {data.shareMonth}</span>
          <strong>{money(resilienceTotal, code)}</strong>
          <small>
            {share(resilienceTotal, shareTotal)} of the month · replication and
            backup
          </small>
        </Card>
        <Card className="report-metric">
          <Percent size={18} />
          <span>Effective Savings Rate</span>
          <strong>{data.totals.esr !== null ? `${data.totals.esr}%` : "—"}</strong>
          <small>
            like-for-like · list price published on {data.totals.pricedShare ?? 0}%
            of usage spend
          </small>
        </Card>
      </div>

      <div className="report-grid">
        <Card className="chart-card chart-card--wide">
          <div className="chart-title">
            <div>
              <h2>Where the estate runs</h2>
              <p>
                Monthly effective cost by Azure region.
                {data.latestMonthComplete
                  ? ""
                  : ` ${data.latestMonth} is still collecting.`}
              </p>
            </div>
            <Globe2 size={18} />
          </div>
          <div className="chart-area">
            <ResponsiveContainer width="100%" height="100%">
              <AreaChart data={trendRows} margin={{ top: 4, bottom: 16, left: 8 }}>
                <defs>
                  {activeGeos.map((geo) => (
                    <linearGradient
                      key={geo.key}
                      id={`geoFill-${geo.key}`}
                      x1="0"
                      y1="0"
                      x2="0"
                      y2="1"
                    >
                      <stop offset="0%" stopColor={geoColor[geo.key]} stopOpacity={0.6} />
                      <stop offset="100%" stopColor={geoColor[geo.key]} stopOpacity={0.24} />
                    </linearGradient>
                  ))}
                </defs>
                <CartesianGrid vertical={false} stroke="rgb(var(--border))" />
                <XAxis
                  dataKey="month"
                  tickLine={false}
                  axisLine={false}
                  tick={AXIS_TICK}
                  minTickGap={16}
                  label={xLabel("Month")}
                />
                <YAxis
                  tickFormatter={(value) => compactNumber(Number(value))}
                  tickLine={false}
                  axisLine={false}
                  tick={AXIS_TICK}
                  label={yLabel(`Effective cost (${code})`)}
                />
                <Tooltip
                  formatter={(value, name) => [
                    money(Number(value), code),
                    geoLabel[String(name)] ?? name,
                  ]}
                  contentStyle={TOOLTIP_STYLE}
                />
                <Legend verticalAlign="top" align="left" height={40} />
                {activeGeos.map((geo) => (
                  <Area
                    key={geo.key}
                    dataKey={geo.key}
                    name={geo.label}
                    stackId="regions"
                    type="monotone"
                    stroke={geoColor[geo.key]}
                    strokeWidth={1.4}
                    fill={`url(#geoFill-${geo.key})`}
                  />
                ))}
              </AreaChart>
            </ResponsiveContainer>
          </div>
        </Card>

        <Card className="chart-card">
          <div className="chart-title">
            <div>
              <h2>Share of the estate — {data.shareMonth}</h2>
              <p>Latest complete month of effective cost.</p>
            </div>
          </div>
          <div className="donut-wrap">
            <ResponsiveContainer width="54%" height={230}>
              <PieChart>
                <Pie
                  data={shareRows}
                  dataKey="amount"
                  nameKey="label"
                  innerRadius={58}
                  outerRadius={88}
                  paddingAngle={2}
                  stroke="rgb(var(--surface-raised))"
                  strokeWidth={2}
                >
                  {shareRows.map((row) => (
                    <Cell key={row.key} fill={geoColor[row.key]} />
                  ))}
                </Pie>
                <Tooltip
                  formatter={(value) => [
                    `${money(Number(value), code)} · ${share(Number(value), shareTotal)}`,
                    "Effective cost",
                  ]}
                  contentStyle={TOOLTIP_STYLE}
                />
              </PieChart>
            </ResponsiveContainer>
            <div className="legend">
              {shareRows.slice(0, 7).map((row) => (
                <div key={row.key}>
                  <span style={{ background: geoColor[row.key] }} />
                  <label>{row.label}</label>
                  <strong>{share(row.amount, shareTotal)}</strong>
                </div>
              ))}
            </div>
          </div>
        </Card>

        <Card className="chart-card">
          <div className="chart-title">
            <div>
              <h2>How well each region is bought</h2>
              <p>
                Discount against spend — the large, weakly discounted region is
                the one to negotiate first.
                {unratedGeos > 0
                  ? ` ${unratedGeos} region${unratedGeos === 1 ? "" : "s"} carry no published list price and cannot be rated.`
                  : ""}
              </p>
            </div>
          </div>
          <div className="chart-area">
            <ResponsiveContainer width="100%" height="100%">
              <ScatterChart margin={{ top: 8, right: 16, bottom: 16, left: 8 }}>
                <CartesianGrid stroke="rgb(var(--border))" />
                <XAxis
                  type="number"
                  dataKey="spend"
                  name="Effective cost"
                  tickFormatter={(value) => compactNumber(Number(value))}
                  tickLine={false}
                  axisLine={false}
                  tick={AXIS_TICK}
                  label={xLabel(`Effective cost, ${data.months.length} months (${code})`)}
                />
                <YAxis
                  type="number"
                  dataKey="esr"
                  name="ESR"
                  tickFormatter={(value) => `${value}%`}
                  tickLine={false}
                  axisLine={false}
                  tick={AXIS_TICK}
                  label={yLabel("ESR (% off list)")}
                />
                <ZAxis type="number" dataKey="spend" range={[90, 560]} />
                {data.totals.esr !== null && (
                  <ReferenceLine
                    y={data.totals.esr}
                    stroke="rgb(var(--text-muted))"
                    strokeDasharray="4 4"
                    label={{
                      value: `estate ${data.totals.esr}%`,
                      position: "insideTopRight",
                      fill: "rgb(var(--text-muted))",
                      fontSize: 11,
                    }}
                  />
                )}
                <Tooltip
                  cursor={{ strokeDasharray: "3 3", stroke: "rgb(var(--border-bright))" }}
                  contentStyle={TOOLTIP_STYLE}
                  formatter={(value, name, item) =>
                    name === "ESR"
                      ? [
                          `${Number(value).toFixed(1)}% off list, rated on ${item?.payload?.pricedShare ?? "—"}% of its usage spend`,
                          item?.payload?.label ?? "ESR",
                        ]
                      : [money(Number(value), code), "Effective cost"]
                  }
                />
                <Scatter data={efficiencyRows}>
                  {efficiencyRows.map((row) => (
                    <Cell key={row.key} fill={geoColor[row.key]} fillOpacity={0.78} />
                  ))}
                </Scatter>
              </ScatterChart>
            </ResponsiveContainer>
          </div>
        </Card>

        <Card className="chart-card">
          <div className="chart-title">
            <div>
              <h2>Cost of being recoverable</h2>
              <p>Site Recovery and backup spend per month, across all regions.</p>
            </div>
            <LifeBuoy size={18} />
          </div>
          <div className="chart-area">
            {resilienceCharted ? (
              <ResponsiveContainer width="100%" height="100%">
                <LineChart data={resilienceTrend} margin={{ top: 4, bottom: 16, left: 8 }}>
                  <CartesianGrid vertical={false} stroke="rgb(var(--border))" />
                  <XAxis
                    dataKey="month"
                    tickLine={false}
                    axisLine={false}
                    tick={AXIS_TICK}
                    minTickGap={16}
                    label={xLabel("Month")}
                  />
                  <YAxis
                    tickFormatter={(value) => compactNumber(Number(value))}
                    tickLine={false}
                    axisLine={false}
                    tick={AXIS_TICK}
                    label={yLabel(`Effective cost (${code})`)}
                  />
                  <Tooltip
                    formatter={(value) => money(Number(value), code)}
                    contentStyle={TOOLTIP_STYLE}
                  />
                  <Legend verticalAlign="top" align="left" height={26} />
                  <Line
                    dataKey="asr"
                    name={domainLabel.asr ?? "ASR / DR"}
                    type="monotone"
                    stroke={chart.info}
                    strokeWidth={2}
                    dot={false}
                  />
                  <Line
                    dataKey="backup"
                    name={domainLabel.backup ?? "Backup"}
                    type="monotone"
                    stroke={chart.purple}
                    strokeWidth={2}
                    dot={false}
                  />
                </LineChart>
              </ResponsiveContainer>
            ) : (
              <p className="geo-intensity-empty">
                No Site Recovery or backup charges in this window.
              </p>
            )}
          </div>
        </Card>

        <Card className="chart-card">
          <div className="chart-title">
            <div>
              <h2>Resilience intensity — {data.shareMonth}</h2>
              <p>
                What each region spends to be recoverable, as a proportion of
                what it spends to run.
              </p>
            </div>
          </div>
          {resilienceRows.length ? (
            <div className="geo-intensity">
              {resilienceRows.map((row) => (
                <div key={row.key}>
                  <label>{row.label}</label>
                  <strong>{money(row.amount, code)}</strong>
                  <span>
                    <i
                      style={{
                        width: `${Math.min(100, row.intensity)}%`,
                        background: geoColor[row.key],
                      }}
                    />
                  </span>
                  <small>
                    {row.intensity.toFixed(1)}% of {money(row.total, code)} run
                    in this region
                  </small>
                </div>
              ))}
            </div>
          ) : (
            <p className="geo-intensity-empty">
              No replication or backup charges landed in {data.shareMonth}.
            </p>
          )}
        </Card>

        <Card className="report-table-card chart-card--wide">
          <div className="chart-title">
            <div>
              <h2>Region ledger</h2>
              <p>
                Every region that carried spend, newest complete month first.
              </p>
            </div>
          </div>
          <div className="report-table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Region</th>
                  <th>Geography</th>
                  <th>
                    {data.shareMonth}
                    <span className="geo-col-note">effective</span>
                  </th>
                  <th>
                    Change
                    <span className="geo-col-note">vs prior month</span>
                  </th>
                  <th>
                    {data.months.length}-month
                    <span className="geo-col-note">effective</span>
                  </th>
                  <th>
                    ESR
                    <span className="geo-col-note">% off list</span>
                  </th>
                  <th>
                    Resilience
                    <span className="geo-col-note">ASR + backup</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {ledgerRows.map((row) => (
                  <tr key={row.key}>
                    <td>{row.label}</td>
                    <td>
                      {row.geography}
                      {row.business !== row.geography ? ` · ${row.business}` : ""}
                    </td>
                    <td className="geo-num">{money(row.month, code)}</td>
                    <td
                      className={`geo-num ${row.delta > 0.005 ? "geo-delta--up" : row.delta < -0.005 ? "geo-delta--down" : ""}`}
                    >
                      {Math.abs(row.delta) > 0.005
                        ? `${row.delta > 0 ? "+" : "−"}${money(Math.abs(row.delta), code)}${row.deltaPercent !== null ? ` (${row.deltaPercent > 0 ? "+" : ""}${row.deltaPercent}%)` : ""}`
                        : "—"}
                    </td>
                    <td className="geo-num">{money(row.window, code)}</td>
                    <td className="geo-num">
                      {row.esr !== null ? `${row.esr}%` : "not rated"}
                    </td>
                    <td className="geo-num">
                      {row.resilience > 0.005
                        ? `${money(row.resilience, code)} · ${share(row.resilience, row.month)}`
                        : "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>

        <Card className="report-table-card chart-card--wide">
          <div className="chart-title">
            <div>
              <h2>Region × cost domain — {data.shareMonth}</h2>
              <p>
                Effective cost for the latest complete month; shading follows
                the size of the cell, so the estate's centre of gravity reads
                without hunting through the numbers.
              </p>
            </div>
          </div>
          <div className="report-table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Region</th>
                  {heatDomains.map((domain) => (
                    <th key={domain.key}>
                      {domain.label}
                      <span className="geo-col-note">
                        {data.pricingByDomain[domain.key]?.esr !== null &&
                        data.pricingByDomain[domain.key]?.esr !== undefined
                          ? `ESR ${data.pricingByDomain[domain.key]?.esr}%`
                          : "not rated"}
                      </span>
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {activeGeos.map((geo) => (
                  <tr key={geo.key}>
                    <td>{geo.label}</td>
                    {heatDomains.map((domain) => {
                      const value = data.matrix[geo.key]?.[domain.key] ?? 0;
                      const weight = Math.sqrt(Math.max(value, 0) / heatMax);
                      return (
                        <td
                          key={domain.key}
                          className={`geo-heat${weight > 0.55 ? " geo-heat--strong" : ""}`}
                          style={
                            value > 0.005
                              ? {
                                  background: `rgb(var(--primary) / ${(weight * 0.4).toFixed(3)})`,
                                }
                              : undefined
                          }
                        >
                          {value > 0.005 ? money(value, code) : "—"}
                        </td>
                      );
                    })}
                  </tr>
                ))}
                <tr className="geo-total-row">
                  <td>All regions</td>
                  {heatDomains.map((domain) => (
                    <td key={domain.key} className="geo-heat">
                      {money(domainTotal(domain.key), code)}
                    </td>
                  ))}
                </tr>
              </tbody>
            </table>
          </div>
        </Card>
      </div>
    </>
  );
}

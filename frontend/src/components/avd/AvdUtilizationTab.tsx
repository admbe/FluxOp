import { useEffect, useState } from "react";
import { Area, CartesianGrid, ComposedChart, Legend, Line, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

import type { AvdDemand, AvdFilters, AvdUtilization } from "../../avd";
import { WEEKDAYS, avdApi, bucketLabel, count, money, pct } from "../../avd";
import { axisTick, gridProps, tooltipProps, useChartColors } from "../../explore/chartTheme";
import { absoluteTime, relativeTime } from "../../format";

import { AvdTabState, ChartCard, Metric, NoRows, TableCard, useAvdTab } from "./AvdShared";

function ConcurrencyChart({ data }: { data: AvdUtilization["concurrency"] }) {
  const colors = useChartColors();
  const rows = data.map((row) => ({ ...row, label: bucketLabel(row.hour, "hour") }));
  if (!rows.length) return <NoRows />;
  return (
    <ResponsiveContainer width="100%" height="100%">
      <ComposedChart data={rows} margin={{ left: 4, right: 4, top: 4 }}>
        <CartesianGrid {...gridProps(colors)} />
        <XAxis dataKey="label" tick={axisTick(colors)} tickLine={false} axisLine={false} minTickGap={36} />
        <YAxis yAxisId="sessions" tick={axisTick(colors)} tickLine={false} axisLine={false} allowDecimals={false} />
        <YAxis yAxisId="hosts" orientation="right" tick={axisTick(colors)} tickLine={false} axisLine={false} allowDecimals={false} />
        <Tooltip {...tooltipProps(colors)} formatter={(value) => count(Number(value))} />
        <Legend />
        <Area yAxisId="sessions" type="monotone" dataKey="activeSessions" name="Active sessions" stackId="s" stroke={colors.series[0]} fill={colors.series[0]} fillOpacity={0.35} />
        <Area yAxisId="sessions" type="monotone" dataKey="disconnectedSessions" name="Disconnected sessions" stackId="s" stroke={colors.series[3]} fill={colors.series[3]} fillOpacity={0.25} />
        <Line yAxisId="hosts" type="stepAfter" dataKey="hostsAvailable" name="Hosts available" stroke={colors.warning} strokeWidth={2} dot={false} />
      </ComposedChart>
    </ResponsiveContainer>
  );
}

function Heatmap({ data }: { data: AvdUtilization["heatmap"] }) {
  if (!data.length) return <NoRows />;
  const max = Math.max(1, ...data.map((cell) => cell.averageSessions ?? 0));
  const byKey = new Map(data.map((cell) => [`${cell.dayOfWeek}-${cell.hour}`, cell]));
  return (
    <div className="avd-heatmap" role="table" aria-label="Average active sessions by weekday and hour (UTC)">
      <div className="avd-heatmap__row" role="row">
        <span className="avd-heatmap__label" role="columnheader" />
        {Array.from({ length: 24 }, (_, hour) => (
          <span key={hour} className="avd-heatmap__hour" role="columnheader">{hour % 3 === 0 ? hour : ""}</span>
        ))}
      </div>
      {WEEKDAYS.map((day, dayIndex) => (
        <div key={day} className="avd-heatmap__row" role="row">
          <span className="avd-heatmap__label" role="rowheader">{day}</span>
          {Array.from({ length: 24 }, (_, hour) => {
            const cell = byKey.get(`${dayIndex}-${hour}`);
            const value = cell?.averageSessions ?? 0;
            return (
              <span
                key={hour}
                role="cell"
                className="avd-heatmap__cell"
                style={{ opacity: cell ? 0.12 + 0.88 * (value / max) : 0.04 }}
                title={`${day} ${String(hour).padStart(2, "0")}:00 UTC: ${cell ? `${value} average, ${cell.maxSessions} peak` : "no data"}`}
              />
            );
          })}
        </div>
      ))}
    </div>
  );
}

const PRICE_KEY = "flux.avd.licencePrice";

/** Peak, percentiles and the licence curve: what a per-concurrent-user
 *  product would have to be sized on. */
function DemandProfile({ demand }: { demand: AvdDemand }) {
  const [price, setPrice] = useState<number>(() => {
    try {
      return Number(window.localStorage.getItem(PRICE_KEY) ?? 79.2) || 79.2;
    } catch {
      return 79.2;
    }
  });
  useEffect(() => {
    try {
      window.localStorage.setItem(PRICE_KEY, String(price));
    } catch {
      // Storage blocked: the price simply does not persist.
    }
  }, [price]);
  const measures = [
    ["Active sessions", demand.measures.active, "Signed in and working: the floor for any concurrency licence."],
    ["Disconnected sessions", demand.measures.disconnected, "Closed the client without signing out: the desktop is still held."],
    ["Occupied desktops", demand.measures.total, "Active + disconnected: what must exist at peak unless sign-out is forced."],
  ] as const;
  const peaks = demand.dailyPeaks;
  return (
    <>
      <TableCard title="Demand profile" description={`Hourly maxima over ${count(demand.hours)} hours on ${count(demand.days)} days, all pools at the same instant (not summed per pool).`}>
        {demand.measures.active ? (
          <table>
            <thead><tr><th>Measure</th><th>Peak</th><th>p99</th><th>p95</th><th>p90</th><th>Median</th><th>Mean</th></tr></thead>
            <tbody>
              {measures.map(([label, stats, why]) => (
                <tr key={label} className={label === "Occupied desktops" ? "avd-stack-total" : undefined}>
                  <td>{label}<small className="avd-sub">{why}</small></td>
                  <td className="num">{count(stats?.peak)}</td>
                  <td className="num">{count(stats?.p99)}</td>
                  <td className="num">{count(stats?.p95)}</td>
                  <td className="num">{count(stats?.p90)}</td>
                  <td className="num">{count(stats?.median)}</td>
                  <td className="num">{stats?.mean ?? "–"}</td>
                </tr>
              ))}
              <tr>
                <td>Daily peak, active<small className="avd-sub">The peak recurs: weekday median against weekend median.</small></td>
                <td className="num" colSpan={3}>weekdays {count(peaks.weekdayMedian)} median · {count(peaks.weekdayMax)} max</td>
                <td className="num" colSpan={3}>weekends {count(peaks.weekendMedian)} median · {count(peaks.weekendMax)} max</td>
              </tr>
            </tbody>
          </table>
        ) : <NoRows />}
      </TableCard>
      <TableCard
        title="Licence sizing"
        description="Hours per 30 days a licence cap would have been exceeded, on active sessions and on occupied desktops. Which measure applies depends on whether a disconnected session releases the licence."
        action={
          <label className="select-field avd-input" title="Per licence per month, list or quoted">
            <span className="field-label">Price / licence / month</span>
            <input type="number" inputMode="decimal" step="0.01" value={price} onChange={(event) => setPrice(Number(event.target.value) || 0)} />
          </label>
        }
      >
        {demand.licenceCurve.length ? (
          <table>
            <thead><tr><th>Licences</th><th>Per year at this price</th><th>Hours over cap (active)</th><th>Days affected</th><th>Hours over cap (occupied)</th></tr></thead>
            <tbody>
              {demand.licenceCurve.map((row) => (
                <tr key={row.licences} className={row.label ? "avd-stack-total" : undefined}>
                  <td>{count(row.licences)}{row.label ? <small className="avd-sub">{row.label}</small> : null}</td>
                  <td className="num">{money(row.licences * price * 12, null)}</td>
                  <td className="num">{row.hoursOverActive}</td>
                  <td className="num">{row.daysOverActive}</td>
                  <td className="num">{row.hoursOverTotal}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : <NoRows />}
      </TableCard>
    </>
  );
}

export function AvdUtilizationTab({ filters }: { filters: AvdFilters }) {
  const request = useAvdTab(avdApi.utilization, filters);
  return (
    <AvdTabState request={request} label="utilization">
      {(data) => {
        const idleHours = data.hostPools.reduce((sum, row) => sum + row.idleHostHours, 0);
        const hostHours = data.hostPools.reduce((sum, row) => sum + row.hostHours, 0);
        return (
          <>
            <div className="avd-metrics">
              <Metric label="Peak concurrent sessions" value={count(data.summary.peakActiveSessions)} detail={data.summary.peakAt ? absoluteTime(data.summary.peakAt) : undefined} />
              <Metric label="Active sessions (latest hour)" value={count(data.summary.latestActiveSessions)} detail={data.summary.latestHour ? relativeTime(data.summary.latestHour) : undefined} />
              <Metric label="Pool-hours with no sessions" value={count(idleHours)} detail={`${pct(hostHours ? (100 * idleHours) / hostHours : null)} of pool-hours with a host available`} tone={idleHours ? "warn" : "none"} />
              <Metric label="Scaling plans evaluating" value={count(new Set(data.autoscale.map((row) => row.scalingPlanId)).size)} detail={`${count(data.autoscale.reduce((sum, row) => sum + row.evaluations, 0))} evaluations`} />
            </div>
            <div className="report-grid report-grid--single">
              <ChartCard title="Concurrent sessions" description="Hourly peak of active and disconnected sessions from the agent heartbeat, against hosts available (UTC)." tall>
                <ConcurrencyChart data={data.concurrency} />
              </ChartCard>
            </div>
            <div className="report-grid avd-gap">
              <DemandProfile demand={data.demand} />
            </div>
            <div className="report-grid avd-gap">
              <ChartCard title="When people work" description="Average active sessions by weekday and hour (UTC).">
                <Heatmap data={data.heatmap} />
              </ChartCard>
              <TableCard title="Capacity by host pool" description="Peak occupancy = peak sessions / (hosts available at the peak × max sessions per host). Pooled pools only.">
                {data.hostPools.length ? (
                  <table>
                    <thead><tr><th>Host pool</th><th>Peak sessions</th><th>Average</th><th>Hosts at peak</th><th>Peak occupancy</th><th>Idle pool-hours</th></tr></thead>
                    <tbody>
                      {data.hostPools.map((row) => (
                        <tr key={row.id}>
                          <td>{row.name}<small className="avd-sub">{row.hostPoolType}{row.maxSessionLimit && row.maxSessionLimit < 999999 ? ` · max ${row.maxSessionLimit}/host` : ""}</small></td>
                          <td className="num">{count(row.peakSessions)}</td>
                          <td className="num">{row.averageSessions ?? "–"}</td>
                          <td className="num">{count(row.hostsAtPeak)}</td>
                          <td className="num">{pct(row.peakOccupancyPercent)}</td>
                          <td className="num">{count(row.idleHostHours)}<small className="avd-sub">{pct(row.idleHourShare)}</small></td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : <NoRows />}
              </TableCard>
            </div>
            <div className="report-grid report-grid--single avd-gap">
              <TableCard title="Scaling plan evaluations" description="From the host pools' AutoscaleEvaluationPooled logs. Pools that list categories without it show nothing here (see Health & coverage).">
                {data.autoscale.length ? (
                  <table>
                    <thead>
                      <tr><th>Scaling plan</th><th>Host pool</th><th>Evaluations</th><th>Failed</th><th>Avg occupancy</th><th>Max occupancy</th><th>Active / total hosts</th><th>Thresholds</th><th>Last decision</th></tr>
                    </thead>
                    <tbody>
                      {data.autoscale.map((row) => (
                        <tr key={`${row.scalingPlanId}-${row.hostPoolId}`}>
                          <td>{row.scalingPlan}<small className="avd-sub">{row.commonPhase}</small></td>
                          <td>{row.hostPool}</td>
                          <td className="num">{count(row.evaluations)}</td>
                          <td className="num">{count(row.failedEvaluations)}</td>
                          <td className="num">{pct(row.averageOccupancyPercent)}</td>
                          <td className="num">{pct(row.maxOccupancyPercent)}</td>
                          <td className="num">{row.averageActiveHosts ?? "–"} / {row.averageTotalHosts ?? "–"}</td>
                          <td className="num">{pct(row.capacityThresholdPercent, 0)} cap · {pct(row.minActiveHostsPercent, 0)} min</td>
                          <td className="avd-message" title={row.lastEvaluatedAt ?? ""}>{row.lastReason}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : <NoRows text="No scaling plan evaluations were logged in this window." />}
              </TableCard>
            </div>
          </>
        );
      }}
    </AvdTabState>
  );
}

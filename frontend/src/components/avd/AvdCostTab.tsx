import { AlertTriangle } from "lucide-react";
import { Bar, CartesianGrid, ComposedChart, Legend, Line, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

import type { AvdCost, AvdFilters } from "../../avd";
import { avdApi, count, money, pct } from "../../avd";
import { axisTick, gridProps, seriesColor, tooltipProps, useChartColors } from "../../explore/chartTheme";

import { AvdTabState, ChartCard, Metric, NoRows, TableCard, useAvdTab } from "./AvdShared";

function DailyCostChart({ data }: { data: AvdCost }) {
  const colors = useChartColors();
  const keys = data.seriesKeys;
  if (!data.daily.length) return <NoRows />;
  const rows = data.daily.map((point) => ({ ...point, label: point.date.slice(5) }));
  return (
    <ResponsiveContainer width="100%" height="100%">
      <ComposedChart data={rows} margin={{ left: 4, right: 4, top: 4 }}>
        <CartesianGrid {...gridProps(colors)} />
        <XAxis dataKey="label" tick={axisTick(colors)} tickLine={false} axisLine={false} minTickGap={20} />
        <YAxis yAxisId="cost" tick={axisTick(colors)} tickLine={false} axisLine={false} tickFormatter={(value) => money(Number(value), data.currency)} />
        <YAxis yAxisId="hours" orientation="right" tick={axisTick(colors)} tickLine={false} axisLine={false} />
        <Tooltip
          {...tooltipProps(colors)}
          formatter={(value, name) => (name === "Session hours" ? count(Math.round(Number(value))) : money(Number(value), data.currency))}
        />
        <Legend itemSorter={(item) => [...keys, "Session hours"].indexOf(String(item.value))} />
        {keys.map((key) => (
          <Bar key={key} yAxisId="cost" dataKey={key} stackId="cost" fill={seriesColor(colors, keys, key)} />
        ))}
        <Line yAxisId="hours" type="monotone" dataKey="sessionHours" name="Session hours" stroke={colors.warning} strokeWidth={2} dot={false} />
      </ComposedChart>
    </ResponsiveContainer>
  );
}

export function AvdCostTab({ filters, onOpenUser }: { filters: AvdFilters; onOpenUser: (user: string) => void }) {
  const request = useAvdTab(avdApi.cost, filters);
  return (
    <AvdTabState request={request} label="cost and efficiency">
      {(data) => {
        const s = data.summary;
        const c = data.currency;
        return (
          <>
            <p className="avd-note avd-note--top">
              Host pools only, for {data.window.start} to {data.window.end} ({data.window.days} complete billed days) across {count(s.resourcesCosted)} resources: the session host
              VMs and their disks and NICs, including hosts autoscale created and deleted. Profile storage and everything else in the AVD groups is on the Estate cost tab.
              Amortized cost spreads reservations over their term.
            </p>
            {data.limitations.length ? (
              <div className="inline-alert avd-alert avd-alert--inline" role="status">
                <AlertTriangle size={15} aria-hidden="true" />
                <ul className="avd-limitations">{data.limitations.map((item) => <li key={item}>{item}</li>)}</ul>
              </div>
            ) : null}
            <div className="avd-metrics">
              <Metric label={`Host pools, ${data.window.days} days (amortized)`} value={money(s.amortizedCost, c)} detail={`billed ${money(s.actualCost, c)}`} />
              <Metric label="Host pools, per month" value={money(s.monthlyCost, c)} detail={`${money(s.annualCost, c)} a year at this rate`} />
              <Metric
                label="Hosts billed"
                value={count(s.hostsSeen)}
                detail={s.hostsUnregistered ? `${count(s.hostsUnregistered)} not in the current register: ${money(s.unregisteredCost, c)}` : "all in the current register"}
                tone={s.hostsUnregistered ? "warn" : "none"}
              />
              <Metric label="Cost per active user" value={money(s.costPerUser, c)} detail={`${count(s.users)} users in the window`} />
              <Metric label="Cost per session-hour" value={money(s.costPerSessionHour, c)} detail={`${count(Math.round(s.sessionHours ?? 0))} session hours`} />
              <Metric
                label="Excess host-hours"
                value={pct(s.excessShare)}
                detail={`${count(s.excessHostHours)} of ${count(s.hostHoursOn)} host-hours carried no needed sessions`}
                tone={(s.excessShare ?? 0) > 40 ? "warn" : "none"}
              />
              <Metric
                label="Excess compute cost"
                value={money(s.excessComputeCost, c)}
                detail={s.excessComputeCostAnnualized !== null ? `about ${money(s.excessComputeCostAnnualized, c)} a year at this rate` : undefined}
                tone={s.excessComputeCost ? "warn" : "none"}
              />
              <Metric
                label="Excess billed compute"
                value={money(s.excessBilledComputeCost, c)}
                detail={
                  s.excessBilledComputeCostAnnualized !== null
                    ? `what deallocating would take off the bill: about ${money(s.excessBilledComputeCostAnnualized, c)} a year`
                    : "what deallocating would take off the bill"
                }
                tone={s.excessBilledComputeCost ? "warn" : "none"}
              />
              <Metric label="Compute / storage / network" value={money(s.computeCost, c)} detail={`storage ${money(s.storageCost, c)}, network ${money(s.networkCost, c)}`} />
              <Metric label="Pooled pools without a scaling plan" value={count(s.poolsWithoutScalingPlan)} tone={s.poolsWithoutScalingPlan ? "warn" : "none"} />
            </div>
            <div className="report-grid report-grid--single">
              <ChartCard title="Daily cost and usage" description="Amortized cost by host pool (bars) against session hours (line)." tall>
                <DailyCostChart data={data} />
              </ChartCard>
            </div>
            <div className="report-grid report-grid--single avd-gap">
              <TableCard
                title="Host pools"
                description="Excess host-hours are hosts that were on beyond what the sessions needed (sessions ÷ max per host, rounded up). Excess cost counts compute only."
              >
                {data.hostPools.length ? (
                  <table>
                    <thead>
                      <tr>
                        <th>Host pool</th><th>Amortized</th><th>Per month</th><th>Per year</th><th>Users</th><th>Per user</th><th>Per session-hour</th>
                        <th>Host-hours on</th><th>Excess</th><th>Excess cost</th><th>Peak: on / needed</th><th>Scaling plan</th>
                      </tr>
                    </thead>
                    <tbody>
                      {data.hostPools.map((row) => (
                        <tr key={row.id}>
                          <td>
                            {row.name}
                            <small className="avd-sub">
                              {row.hostPoolType} · {count(row.hostsSeen)} hosts{row.hostsUnregistered ? ` (${count(row.hostsUnregistered)} not registered)` : ""}
                            </small>
                          </td>
                          <td className="num">{money(row.amortizedCost, c)}<small className="avd-sub">compute {money(row.computeCost, c)}</small></td>
                          <td className="num">{money(row.monthlyCost, c)}</td>
                          <td className="num">{money(row.annualCost, c)}</td>
                          <td className="num">{count(row.users)}</td>
                          <td className="num">{money(row.costPerUser, c)}</td>
                          <td className="num">{money(row.costPerSessionHour, c)}</td>
                          <td className="num">{count(row.hostHoursOn)}<small className="avd-sub">{money(row.computeCostPerHostHour, c)}/h</small></td>
                          <td className="num">{count(row.excessHostHours)}<small className="avd-sub">{pct(row.excessShare)}</small></td>
                          <td className="num">{money(row.excessComputeCost, c)}<small className="avd-sub">billed {money(row.excessBilledComputeCost, c)}</small></td>
                          <td className="num">
                            {row.capacityMeasured ? (
                              <>{count(row.hostsOnAtPeak)} / {count(row.hostsNeededAtPeak)}<small className="avd-sub">{count(row.peakSessions)} sessions</small></>
                            ) : "–"}
                          </td>
                          <td>{row.scalingPlan || ((row.hostPoolType || "").toLowerCase() === "pooled" ? <span className="pill pill--muted">None</span> : "–")}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : <NoRows />}
              </TableCard>
            </div>
            <div className="report-grid report-grid--single avd-gap">
              <TableCard title="User showback" description="Each pool's amortized cost, over the days with connection history, split by the user's share of its session hours. The 100 highest are listed.">
                {data.users.length ? (
                  <table>
                    <thead><tr><th>User</th><th>Allocated cost</th><th>Session hours</th><th>Connections</th><th>Host pools</th></tr></thead>
                    <tbody>
                      {data.users.map((row) => (
                        <tr key={row.user} className="avd-row-link" onClick={() => onOpenUser(row.user)}>
                          <td>{row.user}</td>
                          <td className="num">{money(row.allocatedCost, c)}</td>
                          <td className="num">{row.sessionHours.toFixed(1)}</td>
                          <td className="num">{count(row.connections)}</td>
                          <td>{row.hostPools.join(", ")}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : <NoRows />}
              </TableCard>
            </div>
          </>
        );
      }}
    </AvdTabState>
  );
}

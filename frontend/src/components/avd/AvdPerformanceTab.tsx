import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

import type { AvdFilters, AvdPerformance } from "../../avd";
import { avdApi, bandwidth, count, duration, pct } from "../../avd";
import { axisTick, gridProps, tooltipProps, useChartColors } from "../../explore/chartTheme";

import { AvdTabState, ChartCard, Metric, NoRows, TableCard, TimingTrendChart, useAvdTab } from "./AvdShared";

function BandsChart({ data }: { data: AvdPerformance["timeToConnectBands"] }) {
  const colors = useChartColors();
  if (!data.some((row) => row.connections)) return <NoRows />;
  return (
    <ResponsiveContainer width="100%" height="100%">
      <BarChart data={data} margin={{ left: 4, right: 4, top: 4 }}>
        <CartesianGrid {...gridProps(colors)} />
        <XAxis dataKey="band" tick={axisTick(colors)} tickLine={false} axisLine={false} />
        <YAxis tick={axisTick(colors)} tickLine={false} axisLine={false} allowDecimals={false} />
        <Tooltip {...tooltipProps(colors)} formatter={(value) => count(Number(value))} />
        <Bar dataKey="connections" name="Connections" fill={colors.series[0]} radius={[3, 3, 0, 0]} />
      </BarChart>
    </ResponsiveContainer>
  );
}

function LogonBreakdown({ data }: { data: AvdPerformance["logon"] }) {
  const colors = useChartColors();
  const rows = [
    { phase: "Credential prompt", ms: data.credentialPromptP50Ms },
    { phase: "Profile load (FSLogix)", ms: data.profileLoadP50Ms },
    { phase: "Group Policy", ms: data.groupPolicyP50Ms },
    { phase: "Windows sign-in", ms: data.logonP50Ms },
    { phase: "Shell ready", ms: data.shellReadyP50Ms },
    { phase: "First frame", ms: data.firstFrameP50Ms },
    { phase: "Time to connect", ms: data.timeToConnectP50Ms },
  ].map((row) => ({ ...row, seconds: row.ms !== null ? row.ms / 1000 : null }));
  if (!rows.some((row) => row.seconds !== null)) return <NoRows />;
  return (
    <ResponsiveContainer width="100%" height="100%">
      <BarChart data={rows} layout="vertical" margin={{ left: 8, right: 16 }}>
        <CartesianGrid {...gridProps(colors)} horizontal={false} vertical />
        <XAxis type="number" tick={axisTick(colors)} tickLine={false} axisLine={false} unit=" s" />
        <YAxis type="category" dataKey="phase" width={160} tick={axisTick(colors)} tickLine={false} axisLine={false} />
        <Tooltip {...tooltipProps(colors)} formatter={(value) => duration(Number(value) * 1000)} />
        <Bar dataKey="seconds" name="Median" fill={colors.series[2]} radius={[0, 3, 3, 0]} />
      </BarChart>
    </ResponsiveContainer>
  );
}

export function AvdPerformanceTab({ filters }: { filters: AvdFilters }) {
  const request = useAvdTab(avdApi.performance, filters);
  return (
    <AvdTabState request={request} label="connection performance">
      {(data) => {
        const logon = data.logon;
        return (
          <>
            <div className="avd-metrics">
              <Metric label="Time to connect" value={duration(data.summary.timeToConnectP50Ms)} detail={`median; p95 ${duration(data.summary.timeToConnectP95Ms)}`} />
              <Metric label="Windows sign-in" value={duration(logon.logonP50Ms)} detail={`median; p95 ${duration(logon.logonP95Ms)} (${count(logon.logonSamples)} sign-ins)`} />
              <Metric label="Profile load" value={duration(logon.profileLoadP50Ms)} detail={`median FSLogix; p95 ${duration(logon.profileLoadP95Ms)}`} />
              <Metric label="Group Policy" value={duration(logon.groupPolicyP50Ms)} detail={`median share of sign-in; p95 ${duration(logon.groupPolicyP95Ms)}`} />
              <Metric label="Time to connect (new sessions)" value={duration(data.summary.timeToConnectNewP50Ms)} detail={`median over ${count(data.summary.newSessions)} full sign-ins`} />
              <Metric label="UDP share" value={pct(data.summary.shortpathShare)} detail={`median RTT ${duration(data.summary.rttP50Ms)}`} />
            </div>
            <div className="report-grid">
              <ChartCard title="Timing over time" description={`Per ${data.filters.bucket} (UTC).`}>
                <TimingTrendChart trend={data.trend} bucket={data.filters.bucket} />
              </ChartCard>
              <ChartCard title="Where the time goes" description="Median of each phase. Phases overlap; time to connect spans them.">
                <LogonBreakdown data={logon} />
              </ChartCard>
            </div>
            <div className="report-grid avd-gap">
              <ChartCard title="Time to connect distribution" description="Connections by time from Started to Connected.">
                <BandsChart data={data.timeToConnectBands} />
              </ChartCard>
              <TableCard title="Transport" description="UDP Shortpath is direct; TURN relays UDP; TCP falls back through the gateway.">
                {data.transport.length ? (
                  <table>
                    <thead><tr><th>Transport</th><th>Connections</th><th>Failed</th><th>RTT median</th><th>RTT p95</th></tr></thead>
                    <tbody>
                      {data.transport.map((row) => (
                        <tr key={row.transport}>
                          <td>{row.transport}</td>
                          <td className="num">{count(row.connections)}</td>
                          <td className="num">{count(row.failed)}</td>
                          <td className="num">{duration(row.rttP50Ms)}</td>
                          <td className="num">{duration(row.rttP95Ms)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : <NoRows />}
              </TableCard>
            </div>
            <div className="report-grid report-grid--single avd-gap">
              <TableCard title="By host pool" description="Slowest time to connect first.">
                {data.byHostPool.length ? (
                  <table>
                    <thead>
                      <tr><th>Host pool</th><th>Connections</th><th>Connect median</th><th>Connect p95</th><th>Sign-in</th><th>Group Policy</th><th>Profile load</th><th>Shell ready</th><th>RTT median</th><th>RTT p95</th><th>Bandwidth</th></tr>
                    </thead>
                    <tbody>
                      {data.byHostPool.map((row) => (
                        <tr key={row.id}>
                          <td>{row.name}</td>
                          <td className="num">{count(row.connections)}</td>
                          <td className="num">{duration(row.timeToConnectP50Ms)}</td>
                          <td className="num">{duration(row.timeToConnectP95Ms)}</td>
                          <td className="num">{duration(row.logonP50Ms)}</td>
                          <td className="num">{duration(row.groupPolicyP50Ms)}</td>
                          <td className="num">{duration(row.profileLoadP50Ms)}</td>
                          <td className="num">{duration(row.shellReadyP50Ms)}</td>
                          <td className="num">{duration(row.rttP50Ms)}</td>
                          <td className="num">{duration(row.rttP95Ms)}</td>
                          <td className="num">{bandwidth(row.bandwidthP50Kbps)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : <NoRows />}
              </TableCard>
            </div>
            <div className="report-grid report-grid--single avd-gap">
              <TableCard title="By gateway region" description="Round-trip time by the region the connection entered the service.">
                {data.byGatewayRegion.length ? (
                  <table>
                    <thead><tr><th>Gateway region</th><th>Connections</th><th>Users</th><th>RTT median</th><th>RTT p95</th><th>Connect median</th></tr></thead>
                    <tbody>
                      {data.byGatewayRegion.map((row) => (
                        <tr key={row.key}>
                          <td>{row.key}</td>
                          <td className="num">{count(row.connections)}</td>
                          <td className="num">{count(row.users)}</td>
                          <td className="num">{duration(row.rttP50Ms)}</td>
                          <td className="num">{duration(row.rttP95Ms)}</td>
                          <td className="num">{duration(row.timeToConnectP50Ms)}</td>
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

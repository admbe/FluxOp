import type { AvdFilters } from "../../avd";
import { avdApi, count, duration, pct, rateTone, sessionLength } from "../../avd";
import { absoluteTime } from "../../format";

import {
  AvdTabState,
  ChartCard,
  Metric,
  NoRows,
  RankedBars,
  RatePill,
  ReliabilityTrendChart,
  TableCard,
  TimingTrendChart,
  useAvdTab,
} from "./AvdShared";

export function AvdOverviewTab({ filters, onOpenPool }: { filters: AvdFilters; onOpenPool: (id: string) => void }) {
  const request = useAvdTab(avdApi.overview, filters);
  return (
    <AvdTabState request={request} label="the overview">
      {(data) => {
        const s = data.summary;
        const hosts = s.sessionHosts;
        return (
          <>
            <div className="avd-metrics">
              <Metric
                label="Connection success"
                value={pct(s.successRate)}
                tone={rateTone(s.successRate)}
                detail={`${count(s.failed)} failed of ${count(s.succeeded + s.failed)}`}
              />
              <Metric label="Users" value={count(s.users)} detail={`${count(s.connections)} connections, ${sessionLength((s.sessionHours ?? 0) * 3600)} connected`} />
              <Metric
                label="Time to connect"
                value={duration(s.timeToConnectP50Ms)}
                detail={`median; p95 ${duration(s.timeToConnectP95Ms)}; new sessions ${duration(s.timeToConnectNewP50Ms)}`}
              />
              <Metric
                label="Sign-in"
                value={duration(s.logonP50Ms)}
                detail={`median full sign-in (${count(s.newSessions)}); Group Policy ${duration(s.groupPolicyP50Ms)}`}
              />
              <Metric
                label="Sessions now"
                value={count(s.latestActiveSessions)}
                detail={s.peakActiveSessions !== null ? `peak ${count(s.peakActiveSessions)} at ${absoluteTime(s.peakAt)}` : "no host heartbeat in window"}
              />
              <Metric
                label="Session hosts"
                value={`${count(hosts.available)} / ${count(hosts.total)}`}
                detail={`available now; ${count(hosts.shutdown)} shut down, ${count(hosts.unavailable)} unavailable, ${count(hosts.drain)} draining`}
                tone={hosts.unavailable ? "warn" : "none"}
              />
              <Metric label="Round-trip time" value={duration(s.rttP50Ms)} detail={`median; ${pct(s.shortpathShare)} of sessions on UDP`} />
              <Metric label="Errors" value={count(s.errors)} detail={`${count(s.usersWithErrors)} users affected`} tone={s.errors ? "warn" : "none"} />
            </div>
            <div className="report-grid">
              <ChartCard title="Connections and success rate" description={`Succeeded and failed connections per ${data.filters.bucket} (UTC).`}>
                <ReliabilityTrendChart trend={data.trend} bucket={data.filters.bucket} />
              </ChartCard>
              <ChartCard title="Connection timing" description="Median and p95 time to connect, median sign-in.">
                <TimingTrendChart trend={data.trend} bucket={data.filters.bucket} />
              </ChartCard>
            </div>
            <div className="report-grid report-grid--single avd-gap">
              <TableCard title="Host pools" description="Every host pool in scope. Select a row to filter the page to it.">
                {data.hostPools.length ? (
                  <table>
                    <thead>
                      <tr>
                        <th>Host pool</th>
                        <th>Type</th>
                        <th>Connections</th>
                        <th>Users</th>
                        <th>Success</th>
                        <th>Time to connect</th>
                        <th>Sign-in</th>
                        <th>RTT</th>
                        <th>Connected time</th>
                      </tr>
                    </thead>
                    <tbody>
                      {data.hostPools.map((pool) => (
                        <tr key={pool.id} className="avd-row-link" onClick={() => onOpenPool(pool.id)}>
                          <td><strong>{pool.name}</strong><small className="avd-sub">{pool.location}</small></td>
                          <td>{pool.hostPoolType}{pool.loadBalancerType ? ` · ${pool.loadBalancerType}` : ""}</td>
                          <td className="num">{count(pool.connections)}</td>
                          <td className="num">{count(pool.users ?? 0)}</td>
                          <td className="num">{pool.connections ? <RatePill value={pool.successRate} /> : "–"}</td>
                          <td className="num">{duration(pool.timeToConnectP50Ms)}</td>
                          <td className="num">{duration(pool.logonP50Ms)}</td>
                          <td className="num">{duration(pool.rttP50Ms)}</td>
                          <td className="num">{pool.connections ? sessionLength((pool.sessionHours ?? 0) * 3600) : "–"}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : <NoRows />}
              </TableCard>
            </div>
            <div className="report-grid report-grid--single avd-gap">
              <ChartCard title="Top errors" description="Most frequent error codes in the window. Diagnostics has the detail.">
                <RankedBars data={data.topErrors as unknown as Record<string, unknown>[]} labelKey="codeSymbolic" valueKey="count" valueName="Errors" danger />
              </ChartCard>
            </div>
          </>
        );
      }}
    </AvdTabState>
  );
}

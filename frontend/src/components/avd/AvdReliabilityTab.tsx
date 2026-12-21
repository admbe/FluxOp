import type { AvdFilters, AvdGroupRow } from "../../avd";
import { avdApi, count, duration, pct, rateTone } from "../../avd";
import { relativeTime } from "../../format";

import {
  AvdTabState,
  ChartCard,
  Metric,
  NoRows,
  RankedBars,
  RatePill,
  ReliabilityTrendChart,
  TableCard,
  useAvdTab,
} from "./AvdShared";

function GroupTable({ rows, label }: { rows: AvdGroupRow[]; label: string }) {
  if (!rows.length) return <NoRows />;
  return (
    <table>
      <thead>
        <tr>
          <th>{label}</th>
          <th>Connections</th>
          <th>Failed</th>
          <th>Users</th>
          <th>Success</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((row) => (
          <tr key={row.key}>
            <td title={row.key}>{row.label ?? row.key}</td>
            <td className="num">{count(row.connections)}</td>
            <td className="num">{count(row.failed)}</td>
            <td className="num">{count(row.users)}</td>
            <td className="num"><RatePill value={row.successRate} /></td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

export function AvdReliabilityTab({ filters, onOpenUser }: { filters: AvdFilters; onOpenUser: (user: string) => void }) {
  const request = useAvdTab(avdApi.reliability, filters);
  return (
    <AvdTabState request={request} label="connection reliability">
      {(data) => {
        const s = data.summary;
        return (
          <>
            <div className="avd-metrics">
              <Metric label="Success rate" value={pct(s.successRate)} tone={rateTone(s.successRate)} detail="connections that reached Connected" />
              <Metric label="Failed connections" value={count(s.failed)} detail={`of ${count(s.succeeded + s.failed)} completed attempts`} tone={s.failed ? "warn" : "none"} />
              <Metric label="Users with a failure" value={count(s.usersWithFailures)} detail={`of ${count(s.users)} users in this window`} />
              <Metric label="Still connecting" value={count(s.inProgress)} detail="started under 30 minutes ago" />
            </div>
            <div className="report-grid">
              <ChartCard title="Reliability over time" description={`Per ${data.filters.bucket} (UTC).`}>
                <ReliabilityTrendChart trend={data.trend} bucket={data.filters.bucket} />
              </ChartCard>
              <ChartCard title="Why connections failed" description="The first error on each failed connection.">
                <RankedBars data={data.failureReasons.slice(0, 12) as unknown as Record<string, unknown>[]} labelKey="reason" valueKey="connections" valueName="Failed connections" danger />
              </ChartCard>
            </div>
            <div className="report-grid avd-gap">
              <TableCard title="By host pool" description="Lowest success rate first.">
                {data.byHostPool.length ? (
                  <table>
                    <thead>
                      <tr><th>Host pool</th><th>Connections</th><th>Failed</th><th>Users failing</th><th>Success</th></tr>
                    </thead>
                    <tbody>
                      {data.byHostPool.map((row) => (
                        <tr key={row.id}>
                          <td>{row.name}</td>
                          <td className="num">{count(row.connections)}</td>
                          <td className="num">{count(row.failed ?? 0)}</td>
                          <td className="num">{count(row.usersWithFailures ?? 0)}</td>
                          <td className="num"><RatePill value={row.successRate} /></td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : <NoRows />}
              </TableCard>
              <TableCard title="Users with the most failures" description="Select a user for their connection timeline.">
                {data.topFailingUsers.length ? (
                  <table>
                    <thead>
                      <tr><th>User</th><th>Failed</th><th>Connections</th><th>Last error</th><th>When</th></tr>
                    </thead>
                    <tbody>
                      {data.topFailingUsers.map((row) => (
                        <tr key={row.user} className="avd-row-link" onClick={() => onOpenUser(row.user)}>
                          <td>{row.user}</td>
                          <td className="num">{count(row.failed)}</td>
                          <td className="num">{count(row.connections)}</td>
                          <td>{row.lastError || "–"}</td>
                          <td>{relativeTime(row.lastFailure)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : <NoRows text="No failed connections in this window." />}
              </TableCard>
            </div>
            <div className="report-grid avd-gap">
              <TableCard title="By client"><GroupTable rows={data.byClient} label="Client" /></TableCard>
              <TableCard title="By gateway region" description="Where the connection entered the AVD service.">
                <GroupTable rows={data.byGatewayRegion} label="Gateway region" />
              </TableCard>
            </div>
            <div className="report-grid avd-gap">
              <TableCard title="How sessions ended" description="Disconnect reason on successful connections.">
                {data.disconnectReasons.length ? (
                  <table>
                    <thead><tr><th>Reason</th><th>Connections</th></tr></thead>
                    <tbody>
                      {data.disconnectReasons.map((row) => (
                        <tr key={row.reason}><td>{row.reason}</td><td className="num">{count(row.connections)}</td></tr>
                      ))}
                    </tbody>
                  </table>
                ) : <NoRows />}
              </TableCard>
              <TableCard title="Failure reasons" description="Service errors are on Microsoft's side; the rest are client, network or host.">
                {data.failureReasons.length ? (
                  <table>
                    <thead><tr><th>First error</th><th>Side</th><th>Failed</th><th>Users</th></tr></thead>
                    <tbody>
                      {data.failureReasons.map((row) => (
                        <tr key={row.reason}>
                          <td>{row.reason}</td>
                          <td>{row.serviceError ? <span className="pill pill--warning">Service</span> : <span className="pill pill--muted">Client / host</span>}</td>
                          <td className="num">{count(row.connections)}</td>
                          <td className="num">{count(row.users)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : <NoRows />}
              </TableCard>
            </div>
            <p className="avd-note">Median time to connect across these connections: {duration(s.timeToConnectP50Ms)}.</p>
          </>
        );
      }}
    </AvdTabState>
  );
}

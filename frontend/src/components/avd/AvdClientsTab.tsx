import { Cell, Pie, PieChart, ResponsiveContainer, Tooltip, Legend } from "recharts";

import type { AvdClients, AvdFilters } from "../../avd";
import { avdApi, count, duration } from "../../avd";
import { foldSeriesKeys, seriesColor, tooltipProps, useChartColors } from "../../explore/chartTheme";
import { relativeTime } from "../../format";

import { AvdTabState, ChartCard, Metric, NoRows, RatePill, TableCard, useAvdTab } from "./AvdShared";

function ClientMix({ data }: { data: AvdClients["byClient"] }) {
  const colors = useChartColors();
  const totals = new Map<string, number>();
  for (const row of data) totals.set(row.label ?? row.key, (totals.get(row.label ?? row.key) ?? 0) + row.connections);
  const keys = foldSeriesKeys(totals);
  const slices = keys.map((key) => ({
    name: key,
    value: key === "Other" ? [...totals.entries()].filter(([name]) => !keys.includes(name)).reduce((sum, [, value]) => sum + value, 0) : totals.get(key) ?? 0,
  }));
  if (!slices.length) return <NoRows />;
  return (
    <ResponsiveContainer width="100%" height="100%">
      <PieChart>
        <Pie data={slices} dataKey="value" nameKey="name" innerRadius="55%" outerRadius="85%" paddingAngle={1}>
          {slices.map((slice) => <Cell key={slice.name} fill={seriesColor(colors, keys, slice.name)} />)}
        </Pie>
        <Tooltip {...tooltipProps(colors)} formatter={(value) => count(Number(value))} />
        <Legend />
      </PieChart>
    </ResponsiveContainer>
  );
}

export function AvdClientsTab({ filters }: { filters: AvdFilters }) {
  const request = useAvdTab(avdApi.clients, filters);
  return (
    <AvdTabState request={request} label="clients">
      {(data) => (
        <>
          <div className="avd-metrics">
            <Metric label="Client types" value={count(data.summary.clientTypes)} />
            <Metric label="Users with a known client version" value={count(data.summary.usersWithClientVersion)} />
            <Metric
              label="Users not on the newest version seen"
              value={count(data.summary.usersNotOnLatestSeen)}
              detail="their latest connection used an older build of that client"
              tone={data.summary.usersNotOnLatestSeen ? "warn" : "none"}
            />
            <Metric label="Operating systems" value={count(data.byOs.length)} />
          </div>
          <div className="report-grid">
            <ChartCard title="Connections by client" description="Share of connections per client family.">
              <ClientMix data={data.byClient} />
            </ChartCard>
            <TableCard title="Clients" description="Success rate and connection time per client family.">
              {data.byClient.length ? (
                <table>
                  <thead><tr><th>Client</th><th>Connections</th><th>Users</th><th>Success</th><th>Connect</th></tr></thead>
                  <tbody>
                    {data.byClient.map((row) => (
                      <tr key={row.key}>
                        <td title={row.key}>{row.label}</td>
                        <td className="num">{count(row.connections)}</td>
                        <td className="num">{count(row.users)}</td>
                        <td className="num"><RatePill value={row.successRate} /></td>
                        <td className="num">{duration(row.timeToConnectP50Ms)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              ) : <NoRows />}
            </TableCard>
          </div>
          <div className="report-grid avd-gap">
            <TableCard title="Client versions" description="Newest first within each client. The newest build seen in the window is marked.">
              {data.versions.length ? (
                <table>
                  <thead><tr><th>Client</th><th>Version</th><th>Connections</th><th>Users</th><th>Success</th><th>Last seen</th></tr></thead>
                  <tbody>
                    {data.versions.map((row) => (
                      <tr key={`${row.clientType}-${row.version}`}>
                        <td>{row.label}</td>
                        <td>{row.version}{row.latestSeenForClient ? <span className="pill avd-pill-gap">Newest</span> : null}</td>
                        <td className="num">{count(row.connections)}</td>
                        <td className="num">{count(row.users)}</td>
                        <td className="num"><RatePill value={row.successRate} /></td>
                        <td>{relativeTime(row.lastSeen)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              ) : <NoRows />}
            </TableCard>
            <TableCard title="Client operating systems">
              {data.byOs.length ? (
                <table>
                  <thead><tr><th>OS</th><th>Connections</th><th>Users</th><th>Success</th></tr></thead>
                  <tbody>
                    {data.byOs.map((row) => (
                      <tr key={row.key}>
                        <td>{row.key}</td>
                        <td className="num">{count(row.connections)}</td>
                        <td className="num">{count(row.users)}</td>
                        <td className="num"><RatePill value={row.successRate} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              ) : <NoRows />}
            </TableCard>
          </div>
        </>
      )}
    </AvdTabState>
  );
}

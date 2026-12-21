import type { AvdFilters } from "../../avd";
import { avdApi, count } from "../../avd";
import { relativeTime } from "../../format";

import { AvdTabState, Metric, NoRows, TableCard, useAvdTab } from "./AvdShared";

const ACCESS_PILL: Record<string, [string, string]> = {
  ok: ["pill", "Collecting"],
  forbidden: ["pill pill--warning", "No access"],
  unresolved: ["pill pill--warning", "Not found"],
  pending: ["pill pill--muted", "Not collected yet"],
};

export function AvdCoverageTab({ filters }: { filters: AvdFilters }) {
  const request = useAvdTab(avdApi.coverage, filters);
  return (
    <AvdTabState request={request} label="health and coverage">
      {(data) => {
        const s = data.summary;
        return (
          <>
            <div className="avd-metrics">
              <Metric label="Host pools without diagnostics" value={count(s.hostPoolsWithoutDiagnostics)} tone={s.hostPoolsWithoutDiagnostics ? "bad" : "good"} detail={`of ${count(s.hostPools)} host pools`} />
              <Metric label="Workspaces Flux cannot read" value={count(s.workspacesForbidden)} tone={s.workspacesForbidden ? "bad" : "good"} detail="needs Log Analytics Reader" />
              <Metric label="Pooled pools without a scaling plan" value={count(s.pooledWithoutScalingPlan)} tone={s.pooledWithoutScalingPlan ? "warn" : "good"} />
              <Metric label="Hosts sending perf counters" value={`${count(s.hostsWithPerfCounters)} / ${count(s.sessionHosts)}`} detail="AVD Insights or baseline Azure Monitor Agent rule" tone={s.hostsWithPerfCounters < s.sessionHosts ? "warn" : "good"} />
              <Metric label="Scaled pools without autoscale logs" value={count(s.scaledPoolsWithoutAutoscaleLogs)} tone={s.scaledPoolsWithoutAutoscaleLogs ? "warn" : "good"} detail="host pool category AutoscaleEvaluationPooled" />
              <Metric label="Pools missing other categories" value={count(s.hostPoolsMissingCategories)} tone={s.hostPoolsMissingCategories ? "warn" : "good"} />
              <Metric label="Unhealthy session hosts" value={count(s.unhealthyHosts)} tone={s.unhealthyHosts ? "bad" : "good"} />
              <Metric label="Hosts behind the newest agent" value={count(s.hostsBehindLatestAgent)} detail={s.latestAgentVersion ? `newest ${s.latestAgentVersion}` : undefined} tone={s.hostsBehindLatestAgent ? "warn" : "good"} />
            </div>
            <div className="report-grid report-grid--single">
              <TableCard title="Host pools" description="Diagnostics destination and categories, scaling plan, and AVD Insights counters per pool.">
                <table>
                  <thead>
                    <tr><th>Host pool</th><th>Type</th><th>Hosts</th><th>Diagnostics</th><th>Missing categories</th><th>Scaling plan</th><th>Perf counters</th></tr>
                  </thead>
                  <tbody>
                    {data.hostPools.map((row) => (
                      <tr key={row.id}>
                        <td>{row.name}</td>
                        <td>{row.hostPoolType}</td>
                        <td className="num">{count(row.sessionHosts)}</td>
                        <td>
                          {!row.diagnosticsRead ? <span className="pill pill--muted">Not read</span>
                            : row.hasDiagnostics ? <>{row.workspaces.join(", ")}</>
                            : <span className="pill pill--warning">None</span>}
                        </td>
                        <td>{row.missingCategories.length ? row.missingCategories.join(", ") : row.hasDiagnostics ? "–" : ""}</td>
                        <td>
                          {row.scalingPlan ? `${row.scalingPlan.name}${row.scalingPlan.enabled ? "" : " (disabled)"}`
                            : row.needsScalingPlan ? <span className="pill pill--muted">None</span> : "–"}
                        </td>
                        <td className="num">{count(row.hostsWithPerfCounters)} / {count(row.sessionHosts)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </TableCard>
            </div>
            <div className="report-grid report-grid--single avd-gap">
              <TableCard title="Log Analytics workspaces" description="Discovered from the diagnostic settings. Each stream's checkpoint shows how far Flux has read.">
                {data.workspaces.length ? (
                  <table>
                    <thead><tr><th>Workspace</th><th>Access</th><th>Retention</th><th>Streams</th></tr></thead>
                    <tbody>
                      {data.workspaces.map((row) => {
                        const [pill, label] = ACCESS_PILL[row.access] ?? ACCESS_PILL.pending;
                        return (
                          <tr key={row.id}>
                            <td>{row.name}<small className="avd-sub">{row.perfOnly ? "Performance counters only" : row.resourceGroup}</small></td>
                            <td><span className={pill}>{label}</span></td>
                            <td className="num">{row.retentionInDays ? `${row.retentionInDays} days` : "–"}</td>
                            <td className="avd-streams">
                              {row.streams.length ? row.streams.map((stream) => (
                                <span key={stream.stream} title={stream.message} className={stream.status === "succeeded" ? "pill" : stream.status === "not_collected" ? "pill pill--muted" : "pill pill--warning"}>
                                  {stream.stream.replace("_", " ")}{stream.collectedThrough ? ` · ${relativeTime(stream.collectedThrough)}` : ""}
                                </span>
                              )) : "–"}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                ) : <NoRows text="No Log Analytics workspace was found in the host pools' diagnostic settings." />}
              </TableCard>
            </div>
            <div className="report-grid avd-gap">
              <TableCard title="Unhealthy session hosts" description="Unavailable, failing a health check, or a failed agent update.">
                {data.unhealthyHosts.length ? (
                  <table>
                    <thead><tr><th>Host</th><th>Host pool</th><th>Status</th><th>Problem</th><th>Heartbeat</th></tr></thead>
                    <tbody>
                      {data.unhealthyHosts.map((row) => (
                        <tr key={`${row.hostPool}-${row.name}`}>
                          <td>{row.name}</td>
                          <td>{row.hostPool}</td>
                          <td>{row.status}</td>
                          <td>{[...row.failedHealthChecks, row.updateState === "Failed" ? `Agent update failed${row.updateErrorMessage ? `: ${row.updateErrorMessage}` : ""}` : ""].filter(Boolean).join(" · ") || "–"}</td>
                          <td>{relativeTime(row.lastHeartBeat)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : <NoRows text="Every session host is healthy." />}
              </TableCard>
              <TableCard title="Scaling plans">
                {data.scalingPlans.length ? (
                  <table>
                    <thead><tr><th>Scaling plan</th><th>Host pools</th><th>Time zone</th></tr></thead>
                    <tbody>
                      {data.scalingPlans.map((row) => (
                        <tr key={row.id}><td>{row.name}</td><td>{row.hostPools.join(", ") || "–"}</td><td>{row.timeZone}</td></tr>
                      ))}
                    </tbody>
                  </table>
                ) : <NoRows text="No scaling plans." />}
              </TableCard>
            </div>
            <div className="report-grid avd-gap">
              <TableCard title="Agent versions">
                {data.agentVersions.length ? (
                  <table>
                    <thead><tr><th>Version</th><th>Hosts</th></tr></thead>
                    <tbody>{data.agentVersions.map((row) => <tr key={row.version}><td>{row.version}{row.latest ? <span className="pill avd-pill-gap">Newest</span> : null}</td><td className="num">{count(row.hosts)}</td></tr>)}</tbody>
                  </table>
                ) : <NoRows />}
              </TableCard>
              <TableCard title="Session host OS versions">
                {data.osVersions.length ? (
                  <table>
                    <thead><tr><th>OS build</th><th>Hosts</th></tr></thead>
                    <tbody>{data.osVersions.map((row) => <tr key={row.version}><td>{row.version}</td><td className="num">{count(row.hosts)}</td></tr>)}</tbody>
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

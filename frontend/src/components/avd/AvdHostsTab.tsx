import { Fragment, useMemo, useState } from "react";

import type { AvdFilters, AvdSessionHost } from "../../avd";
import { avdApi, count, duration, pct } from "../../avd";
import { relativeTime } from "../../format";

import { AvdTabState, Metric, NoRows, TableCard, useAvdTab } from "./AvdShared";

type HostFilter = "all" | "attention" | "draining" | "unavailable" | "running";

function statusPill(host: AvdSessionHost) {
  const status = host.status || "Unknown";
  const tone =
    status === "Available" ? "pill" : status === "Shutdown" ? "pill pill--muted" : "pill pill--warning";
  return <span className={tone}>{status}</span>;
}

function needsAttention(host: AvdSessionHost): boolean {
  return (
    host.failedHealthChecks.length > 0 ||
    host.status === "Unavailable" ||
    host.updateState === "Failed" ||
    (host.availabilityPercent !== null && host.availabilityPercent < 90 && host.hoursReporting > 0)
  );
}

function cpu(host: AvdSessionHost): string {
  if (host.perfCounters?.cpuP95 != null) return `${pct(host.perfCounters.cpuP95, 0)} p95`;
  if (host.vmTelemetry?.cpu?.p95 != null) return `${pct(host.vmTelemetry.cpu.p95, 0)} p95`;
  return "–";
}

function memory(host: AvdSessionHost): string {
  if (host.vmTelemetry?.memory?.p95 != null) return `${pct(host.vmTelemetry.memory.p95, 0)} p95`;
  if (host.perfCounters?.availableMbMin != null) return `${count(host.perfCounters.availableMbMin)} MB free min`;
  return "–";
}

export function AvdHostsTab({ filters }: { filters: AvdFilters }) {
  const request = useAvdTab(avdApi.hosts, filters);
  const [filter, setFilter] = useState<HostFilter>("all");
  const [search, setSearch] = useState("");
  const [expanded, setExpanded] = useState("");
  const rows = useMemo(() => {
    const data = request.data && request.data.status === "ok" ? request.data : null;
    const hosts = data && "hosts" in data ? data.hosts : [];
    const term = search.trim().toLowerCase();
    return hosts.filter((host) => {
      if (term && !host.name.includes(term) && !host.hostPool.toLowerCase().includes(term) && !host.assignedUser.toLowerCase().includes(term)) return false;
      if (filter === "attention") return needsAttention(host);
      if (filter === "draining") return host.allowNewSession === false;
      if (filter === "unavailable") return host.status === "Unavailable";
      if (filter === "running") return host.status === "Available";
      return true;
    });
  }, [request.data, filter, search]);
  return (
    <AvdTabState request={request} label="session hosts">
      {(data) => {
        const s = data.summary;
        return (
          <>
            <div className="avd-metrics">
              <Metric label="Session hosts" value={count(s.total)} detail={`${count(s.available)} available, ${count(s.shutdown)} shut down`} />
              <Metric label="Unavailable" value={count(s.unavailable)} tone={s.unavailable ? "bad" : "none"} detail={`${count(s.drain)} in drain mode`} />
              <Metric label="Failing health checks" value={count(s.failingHealthChecks)} tone={s.failingHealthChecks ? "warn" : "none"} />
              <Metric
                label="Agent version"
                value={s.latestAgentVersion || "–"}
                detail={`${count(s.behindLatestAgent)} hosts on an older agent`}
                tone={s.behindLatestAgent ? "warn" : "none"}
              />
            </div>
            <div className="report-grid report-grid--single">
              <TableCard
                title="Session hosts"
                description={`Health from the agent heartbeat over the window; CPU from the AVD Insights counters (${count(s.withPerfCounters)} hosts) or Flux's VM telemetry (${count(s.withVmTelemetry)} hosts). Select a row for detail.`}
                action={
                  <div className="avd-inline-filters">
                    <select value={filter} onChange={(event) => setFilter(event.target.value as HostFilter)} aria-label="Show hosts">
                      <option value="all">All hosts</option>
                      <option value="attention">Needs attention</option>
                      <option value="running">Available</option>
                      <option value="unavailable">Unavailable</option>
                      <option value="draining">Draining</option>
                    </select>
                    <input className="avd-search" type="search" placeholder="Host, pool or user" value={search} onChange={(event) => setSearch(event.target.value)} aria-label="Filter hosts" />
                  </div>
                }
              >
                {rows.length ? (
                  <table>
                    <thead>
                      <tr>
                        <th>Host</th><th>Host pool</th><th>Status</th><th>Sessions</th><th>Peak</th><th>Availability</th>
                        <th>Connections</th><th>Sign-in</th><th>CPU</th><th>Memory</th><th>VM size</th><th>Agent</th>
                      </tr>
                    </thead>
                    <tbody>
                      {rows.map((host) => (
                        <Fragment key={host.id}>
                          <tr className={`avd-row-link${needsAttention(host) ? " avd-row--attention" : ""}`} onClick={() => setExpanded(expanded === host.id ? "" : host.id)}>
                            <td><strong>{host.name}</strong>{host.assignedUser ? <small className="avd-sub">{host.assignedUser}</small> : null}</td>
                            <td>{host.hostPool}</td>
                            <td>{statusPill(host)}{host.allowNewSession === false ? <span className="pill pill--muted avd-pill-gap">Draining</span> : null}</td>
                            <td className="num">{count(host.sessions)}{host.maxSessionLimit && host.maxSessionLimit < 999999 ? ` / ${host.maxSessionLimit}` : ""}</td>
                            <td className="num">{count(host.peakSessions)}</td>
                            <td className="num">{pct(host.availabilityPercent)}</td>
                            <td className="num">{count(host.connections)}{host.failedConnections ? <small className="avd-sub">{count(host.failedConnections)} failed</small> : null}</td>
                            <td className="num">{duration(host.logonP50Ms)}</td>
                            <td className="num">{cpu(host)}</td>
                            <td className="num">{memory(host)}</td>
                            <td>{host.vmSize || "–"}</td>
                            <td>{host.agentVersion || "–"}</td>
                          </tr>
                          {expanded === host.id && (
                            <tr className="avd-detail-row">
                              <td colSpan={12}>
                                <dl className="avd-detail">
                                  <div><dt>Last heartbeat</dt><dd>{relativeTime(host.lastHeartBeat)}</dd></div>
                                  <div><dt>Power state</dt><dd>{host.powerState || "–"}</dd></div>
                                  <div><dt>OS version</dt><dd>{host.osVersion || "–"}</dd></div>
                                  <div><dt>Agent update</dt><dd>{host.updateState || "–"}</dd></div>
                                  <div><dt>Hours reporting</dt><dd>{count(host.hoursReporting)} ({count(host.hoursUnavailable)} with unavailable samples)</dd></div>
                                  <div><dt>Average sessions</dt><dd>{host.averageSessions ?? "–"}</dd></div>
                                  <div><dt>Users</dt><dd>{count(host.users)}</dd></div>
                                  <div><dt>Profile load</dt><dd>{duration(host.profileLoadP50Ms)}</dd></div>
                                  {host.perfCounters ? (
                                    <div><dt>Input delay (p95)</dt><dd>{duration(host.perfCounters.inputDelayP95Ms)}</dd></div>
                                  ) : null}
                                  <div className="avd-detail--wide">
                                    <dt>Health checks</dt>
                                    <dd>
                                      {host.failedHealthChecks.length || host.recentFailedChecks.length
                                        ? [...new Set([...host.failedHealthChecks, ...host.recentFailedChecks.map((check) => `${check.label}${check.message ? `: ${check.message}` : ""}`)])].join(" · ")
                                        : "All passing"}
                                    </dd>
                                  </div>
                                </dl>
                              </td>
                            </tr>
                          )}
                        </Fragment>
                      ))}
                    </tbody>
                  </table>
                ) : <NoRows text="No hosts match." />}
              </TableCard>
            </div>
            <div className="report-grid report-grid--single avd-gap">
              <TableCard title="Agent versions" description="The AVD agent updates itself; hosts left behind are usually shut down during the update window.">
                {data.agentVersions.length ? (
                  <table>
                    <thead><tr><th>Version</th><th>Hosts</th><th></th></tr></thead>
                    <tbody>
                      {data.agentVersions.map((row) => (
                        <tr key={row.version}>
                          <td>{row.version}</td>
                          <td className="num">{count(row.hosts)}</td>
                          <td>{row.latest ? <span className="pill">Latest seen</span> : null}</td>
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

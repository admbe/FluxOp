import { X } from "lucide-react";
import { useState } from "react";

import type { AvdFilters, AvdUserDetail } from "../../avd";
import { avdApi, bandwidth, count, duration, isCollected, sessionLength } from "../../avd";
import { absoluteTime, relativeTime } from "../../format";
import { useRequest } from "../../hooks/useRequest";
import { RequestState } from "../RequestState";

import { AvdTabState, Metric, NoRows, RatePill, TableCard, useAvdTab } from "./AvdShared";

const OUTCOME_PILL: Record<string, string> = {
  succeeded: "pill",
  failed: "pill pill--warning",
  in_progress: "pill pill--muted",
};

export function AvdUserTimeline({ filters, user, onClose }: { filters: AvdFilters; user: string; onClose: () => void }) {
  const request = useRequest((signal) => avdApi.userDetail(filters, user, signal), {
    deps: [user, filters.days, filters.hostPools.join(","), filters.subscriptions.join(",")],
  });
  return (
    <section className="card avd-card avd-user-detail" aria-label={`Connections for ${user}`}>
      <div className="chart-title">
        <div>
          <h2>{user}</h2>
          <p>Every connection and error in the window, newest first.</p>
        </div>
        <button type="button" className="button button--ghost" onClick={onClose} aria-label="Close user detail">
          <X size={15} aria-hidden="true" />
        </button>
      </div>
      <RequestState data={request.data} error={request.error} isFetching={request.isFetching} retry={request.retry} loadingLabel="Loading connections…">
        {(payload) => {
          if (!isCollected<AvdUserDetail>(payload)) return <NoRows text={payload.message} />;
          const s = payload.summary;
          return (
            <>
              <div className="avd-metrics avd-metrics--compact">
                <Metric label="Connections" value={count(s.connections)} />
                <Metric label="Success" value={s.successRate === null ? "–" : `${s.successRate.toFixed(1)}%`} />
                <Metric label="Failed" value={count(s.failed)} tone={s.failed ? "warn" : "none"} />
                <Metric label="Errors" value={count(s.errors)} />
              </div>
              <div className="report-table-wrap avd-table">
                {payload.connections.length ? (
                  <table>
                    <thead>
                      <tr>
                        <th>Started</th><th>Outcome</th><th>Host pool / host</th><th>Client</th><th>Transport</th>
                        <th>Connect</th><th>Sign-in</th><th>Profile</th><th>RTT</th><th>Bandwidth</th><th>Length</th><th>Error / ended</th>
                      </tr>
                    </thead>
                    <tbody>
                      {payload.connections.map((row) => (
                        <tr key={row.correlationId}>
                          <td title={row.correlationId}>{absoluteTime(row.startedAt)}</td>
                          <td>
                            <span className={OUTCOME_PILL[row.outcome] ?? "pill pill--muted"}>{row.outcome.replace("_", " ")}</span>
                            <small className="avd-sub">{row.newSession ? "new session" : "reconnect"}</small>
                          </td>
                          <td>{row.hostPool}<small className="avd-sub">{row.sessionHost || "–"}</small></td>
                          <td>{row.client}<small className="avd-sub">{row.clientVersion}</small></td>
                          <td>{row.udpType || row.transport || "–"}<small className="avd-sub">{row.gatewayRegion}</small></td>
                          <td className="num">{duration(row.timeToConnectMs)}</td>
                          <td className="num">{duration(row.logonMs)}</td>
                          <td className="num">{duration(row.profileLoadMs)}</td>
                          <td className="num">{duration(row.rttP50Ms)}</td>
                          <td className="num">{bandwidth(row.bandwidthP50Kbps)}</td>
                          <td className="num">{sessionLength(row.sessionSeconds)}</td>
                          <td>{row.firstError || row.disconnectReason || "–"}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : <NoRows />}
              </div>
              {payload.errors.length ? (
                <div className="report-table-wrap avd-table avd-gap">
                  <table>
                    <thead><tr><th>Time</th><th>Code</th><th>Host pool</th><th>Message</th></tr></thead>
                    <tbody>
                      {payload.errors.map((row, index) => (
                        <tr key={`${row.correlationId}-${index}`}>
                          <td>{absoluteTime(row.occurredAt)}</td>
                          <td>{row.codeSymbolic}</td>
                          <td>{row.hostPool || "–"}</td>
                          <td className="avd-message">{row.message}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : null}
            </>
          );
        }}
      </RequestState>
    </section>
  );
}

export function AvdUsersTab({ filters, selectedUser, onOpenUser }: { filters: AvdFilters; selectedUser: string; onOpenUser: (user: string) => void }) {
  const [search, setSearch] = useState("");
  const [term, setTerm] = useState("");
  const request = useAvdTab((value, signal) => avdApi.users(value, term, signal), filters, [term]);
  return (
    <>
      {selectedUser ? <AvdUserTimeline filters={filters} user={selectedUser} onClose={() => onOpenUser("")} /> : null}
      <AvdTabState request={request} label="users">
        {(data) => (
          <div className="report-grid report-grid--single">
            <TableCard
              title="Users"
              description={`${count(data.total)} users connected in the window${data.total > data.limit ? `; the ${data.limit} busiest are listed` : ""}. Select a user for their timeline.`}
              action={
                <form
                  className="avd-inline-filters"
                  onSubmit={(event) => {
                    event.preventDefault();
                    setTerm(search.trim());
                  }}
                >
                  <input className="avd-search" type="search" placeholder="Search by UPN" value={search} onChange={(event) => setSearch(event.target.value)} aria-label="Search users" />
                  <button type="submit" className="button button--ghost">Search</button>
                </form>
              }
            >
              {data.users.length ? (
                <table>
                  <thead>
                    <tr>
                      <th>User</th><th>Connections</th><th>Success</th><th>Host pools</th><th>Clients</th>
                      <th>Connect</th><th>Sign-in</th><th>RTT</th><th>Connected</th><th>Last connection</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.users.map((row) => (
                      <tr key={row.user} className={`avd-row-link${selectedUser === row.user ? " avd-row--selected" : ""}`} onClick={() => onOpenUser(row.user)}>
                        <td>{row.user}{row.lastFailure ? <small className="avd-sub">last failure: {row.lastFailure}</small> : null}</td>
                        <td className="num">{count(row.connections)}</td>
                        <td className="num"><RatePill value={row.successRate} /></td>
                        <td>{row.hostPools.join(", ") || "–"}</td>
                        <td>{row.clients.join(", ") || "–"}</td>
                        <td className="num">{duration(row.timeToConnectP50Ms)}</td>
                        <td className="num">{duration(row.logonP50Ms)}</td>
                        <td className="num">{duration(row.rttP50Ms)}</td>
                        <td className="num">{sessionLength((row.sessionHours ?? 0) * 3600)}</td>
                        <td>{relativeTime(row.lastConnection)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              ) : <NoRows text={term ? `No users match "${term}".` : undefined} />}
            </TableCard>
          </div>
        )}
      </AvdTabState>
    </>
  );
}

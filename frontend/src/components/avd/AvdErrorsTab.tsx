import { useMemo, useState } from "react";
import { Area, AreaChart, CartesianGrid, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

import type { AvdErrorCode, AvdErrors, AvdFilters } from "../../avd";
import { avdApi, bucketLabel, count, pct } from "../../avd";
import { axisTick, gridProps, seriesColor, tooltipProps, useChartColors } from "../../explore/chartTheme";
import { absoluteTime, relativeTime } from "../../format";

import { AvdTabState, ChartCard, Metric, NoRows, TableCard, useAvdTab } from "./AvdShared";

function ErrorTrend({ data }: { data: AvdErrors }) {
  const colors = useChartColors();
  const keys = [...data.trendCodes, ...(data.trend.some((point) => "Other" in point) ? ["Other"] : [])];
  const rows = data.trend.map((point) => ({ ...point, label: bucketLabel(String(point.bucket), data.filters.bucket) }));
  if (!rows.length) return <NoRows />;
  return (
    <ResponsiveContainer width="100%" height="100%">
      <AreaChart data={rows} margin={{ left: 4, right: 4, top: 4 }}>
        <CartesianGrid {...gridProps(colors)} />
        <XAxis dataKey="label" tick={axisTick(colors)} tickLine={false} axisLine={false} minTickGap={24} />
        <YAxis tick={axisTick(colors)} tickLine={false} axisLine={false} allowDecimals={false} />
        <Tooltip {...tooltipProps(colors)} />
        <Legend />
        {keys.map((key) => (
          <Area key={key} type="monotone" dataKey={key} stackId="e" stroke={seriesColor(colors, keys, key)} fill={seriesColor(colors, keys, key)} fillOpacity={0.35} />
        ))}
      </AreaChart>
    </ResponsiveContainer>
  );
}

function CodeGuidance({ row }: { row: AvdErrorCode }) {
  const guide = row.guidance;
  return (
    <div className="avd-guidance" role="region" aria-label={`Guidance for ${row.codeSymbolic}`}>
      <div className="avd-guidance__head">
        <strong>{row.codeSymbolic}</strong>
        <span className="pill pill--muted">{guide.categoryLabel}</span>
        {!guide.known ? <span className="pill pill--warning">No specific guidance yet</span> : null}
      </div>
      <dl className="avd-guidance__list">
        <dt>What it means</dt><dd>{guide.meaning}</dd>
        <dt>First check</dt><dd>{guide.action}</dd>
        <dt>Who fixes it</dt><dd>{guide.owner}</dd>
        <dt>Latest message</dt><dd className="avd-message">{row.message || "–"}</dd>
      </dl>
      <a href={guide.learnMore} target="_blank" rel="noreferrer">Microsoft Learn</a>
    </div>
  );
}

export function AvdErrorsTab({ filters, onOpenUser }: { filters: AvdFilters; onOpenUser: (user: string) => void }) {
  const request = useAvdTab(avdApi.errors, filters);
  const [code, setCode] = useState("");
  const [category, setCategory] = useState("");
  const [search, setSearch] = useState("");
  const categoryOf = useMemo(
    () => new Map((request.data && request.data.status === "ok" ? (request.data as AvdErrors).byCode : []).map((row) => [row.codeSymbolic, row.guidance.category])),
    [request.data],
  );
  const recent = useMemo(() => {
    const term = search.trim().toLowerCase();
    return (request.data && request.data.status === "ok" ? (request.data as AvdErrors).recent : []).filter(
      (row) =>
        (!code || row.codeSymbolic === code) &&
        (!category || categoryOf.get(row.codeSymbolic) === category) &&
        (!term || row.user.includes(term) || row.message.toLowerCase().includes(term) || row.hostPool.toLowerCase().includes(term)),
    );
  }, [request.data, code, category, categoryOf, search]);
  return (
    <AvdTabState request={request} label="diagnostics">
      {(data) => {
        const codes = category ? data.byCode.filter((row) => row.guidance.category === category) : data.byCode;
        const selected = data.byCode.find((row) => row.codeSymbolic === code);
        return (
        <>
          <div className="avd-metrics">
            <Metric label="Errors" value={count(data.summary.errors)} tone={data.summary.errors ? "warn" : "none"} />
            <Metric label="Users affected" value={count(data.summary.users)} />
            <Metric label="Distinct error codes" value={count(data.summary.codes)} />
            <Metric
              label="Service-side errors"
              value={count(data.byCode.filter((row) => row.serviceError).reduce((sum, row) => sum + row.count, 0))}
              detail="raised by the AVD service rather than the client, network or host"
            />
          </div>
          {data.byCategory.length ? (
            <div className="avd-categories" role="group" aria-label="Errors by category">
              {data.byCategory.map((item) => (
                <button
                  key={item.category}
                  type="button"
                  className={`avd-category${category === item.category ? " avd-category--selected" : ""}`}
                  aria-pressed={category === item.category}
                  onClick={() => { setCategory(category === item.category ? "" : item.category); setCode(""); }}
                >
                  <span className="avd-category__label">{item.label}</span>
                  <span className="avd-category__value">{pct(item.share)}</span>
                  <span className="avd-category__detail">{count(item.errors)} errors · {count(item.codes)} codes</span>
                  <span className="avd-category__detail">{item.owner}</span>
                </button>
              ))}
            </div>
          ) : null}
          <div className="report-grid report-grid--single">
            <ChartCard title="Errors over time" description={`Top error codes per ${data.filters.bucket} (UTC).`}>
              <ErrorTrend data={data} />
            </ChartCard>
          </div>
          <div className="report-grid report-grid--single avd-gap">
            <TableCard
              title="Errors by code"
              description={`What each code means and what to check first. Select a code for its detail and to filter the recent errors below${category ? "; filtered to one category" : ""}.`}
            >
              {codes.length ? (
                <table>
                  <thead>
                    <tr><th>Code</th><th>Category</th><th>Side</th><th>Errors</th><th>Users</th><th>Pools</th><th>Last seen</th><th>What it means</th></tr>
                  </thead>
                  <tbody>
                    {codes.map((row) => (
                      <tr
                        key={row.codeSymbolic}
                        className={`avd-row-link${code === row.codeSymbolic ? " avd-row--selected" : ""}`}
                        onClick={() => setCode(code === row.codeSymbolic ? "" : row.codeSymbolic)}
                      >
                        <td><strong>{row.codeSymbolic}</strong><small className="avd-sub">{row.activityType}{row.code ? ` · code ${row.code}` : ""}</small></td>
                        <td>{row.guidance.categoryLabel}</td>
                        <td>{row.serviceError ? <span className="pill pill--warning">Service</span> : <span className="pill pill--muted">{row.source || "Client / host"}</span>}</td>
                        <td className="num">{count(row.count)}</td>
                        <td className="num">{count(row.users)}</td>
                        <td className="num">{count(row.hostPools)}</td>
                        <td>{relativeTime(row.lastSeen)}</td>
                        <td className="avd-message">{row.guidance.meaning}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              ) : <NoRows text="No errors in this window." />}
              {selected ? <CodeGuidance row={selected} /> : null}
            </TableCard>
          </div>
          <div className="report-grid report-grid--single avd-gap">
            <TableCard
              title="Recent errors"
              description={`The ${data.recent.length} most recent errors${code ? `, filtered to ${code}` : ""}.`}
              action={
                <input
                  className="avd-search"
                  type="search"
                  placeholder="Filter by user, pool or message"
                  value={search}
                  onChange={(event) => setSearch(event.target.value)}
                  aria-label="Filter recent errors"
                />
              }
            >
              {recent.length ? (
                <table>
                  <thead>
                    <tr><th>Time</th><th>User</th><th>Host pool</th><th>Code</th><th>Message</th></tr>
                  </thead>
                  <tbody>
                    {recent.map((row, index) => (
                      <tr key={`${row.correlationId}-${index}`}>
                        <td title={row.occurredAt ?? ""}>{absoluteTime(row.occurredAt)}</td>
                        <td>{row.user ? <button type="button" className="avd-link" onClick={() => onOpenUser(row.user)}>{row.user}</button> : "–"}</td>
                        <td>{row.hostPool || "–"}</td>
                        <td>{row.codeSymbolic}</td>
                        <td className="avd-message">{row.message}</td>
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

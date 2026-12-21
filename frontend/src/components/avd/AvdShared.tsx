import type { ReactNode } from "react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  ComposedChart,
  Legend,
  Line,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import type { AvdFilters, AvdNotCollected, AvdTrendPoint } from "../../avd";
import { bucketLabel, count, duration, isCollected, pct, rateTone } from "../../avd";
import { axisTick, gridProps, tooltipProps, useChartColors } from "../../explore/chartTheme";
import { useRequest, type RequestResult } from "../../hooks/useRequest";
import { RequestState } from "../RequestState";
import { Card, EmptyState } from "../Ui";

/** Fetch one tab's payload for the current filters; aborts on change. */
export function useAvdTab<T extends { status: string }>(
  fetcher: (filters: AvdFilters, signal: AbortSignal) => Promise<T | AvdNotCollected>,
  filters: AvdFilters,
  extraDeps: unknown[] = [],
) {
  return useRequest((signal) => fetcher(filters, signal), {
    deps: [filters.days, filters.hostPools.join(","), filters.subscriptions.join(","), ...extraDeps],
    keepPreviousData: true,
  });
}

/** Standard loading / error / not-collected handling around a tab body. */
export function AvdTabState<T extends { status: string }>({
  request,
  children,
  label,
}: {
  request: RequestResult<T | AvdNotCollected>;
  children: (data: T) => ReactNode;
  label: string;
}) {
  return (
    <RequestState
      data={request.data}
      error={request.error}
      isFetching={request.isFetching}
      retry={request.retry}
      loadingLabel={`Loading ${label}…`}
    >
      {(data) =>
        isCollected<T>(data) ? (
          <div className={request.isFetching ? "avd-tab avd-tab--refreshing" : "avd-tab"}>{children(data)}</div>
        ) : (
          <Card>
            <EmptyState title="No Virtual Desktop data yet" description={(data as AvdNotCollected).message} />
          </Card>
        )
      }
    </RequestState>
  );
}

export function Metric({
  label,
  value,
  detail,
  tone,
}: {
  label: string;
  value: string;
  detail?: ReactNode;
  tone?: "good" | "warn" | "bad" | "none";
}) {
  return (
    <Card className={`avd-metric${tone && tone !== "none" ? ` avd-metric--${tone}` : ""}`}>
      <small>{label}</small>
      <strong>{value}</strong>
      {detail ? <em>{detail}</em> : null}
    </Card>
  );
}

export function RatePill({ value }: { value: number | null | undefined }) {
  const tone = rateTone(value);
  return <span className={`avd-rate avd-rate--${tone}`}>{pct(value)}</span>;
}

export function ChartCard({
  title,
  description,
  children,
  className = "",
  tall = false,
}: {
  title: string;
  description?: string;
  children: ReactNode;
  className?: string;
  tall?: boolean;
}) {
  return (
    <Card className={`avd-card ${className}`}>
      <div className="chart-title">
        <div>
          <h2>{title}</h2>
          {description ? <p>{description}</p> : null}
        </div>
      </div>
      <div className={tall ? "chart-area avd-chart--tall" : "chart-area"}>{children}</div>
    </Card>
  );
}

export function TableCard({
  title,
  description,
  children,
  action,
}: {
  title: string;
  description?: string;
  children: ReactNode;
  action?: ReactNode;
}) {
  return (
    <Card className="avd-card">
      <div className="chart-title">
        <div>
          <h2>{title}</h2>
          {description ? <p>{description}</p> : null}
        </div>
        {action}
      </div>
      <div className="report-table-wrap avd-table">{children}</div>
    </Card>
  );
}

export function NoRows({ text = "Nothing in this window." }: { text?: string }) {
  return <p className="avd-empty">{text}</p>;
}

/** Connections (bars) with success rate (line) over the window. */
export function ReliabilityTrendChart({ trend, bucket }: { trend: AvdTrendPoint[]; bucket: "hour" | "day" }) {
  const colors = useChartColors();
  const data = trend.map((point) => ({ ...point, label: bucketLabel(point.bucket, bucket) }));
  if (!data.length) return <NoRows />;
  return (
    <ResponsiveContainer width="100%" height="100%">
      <ComposedChart data={data} margin={{ left: 4, right: 4, top: 4 }}>
        <CartesianGrid {...gridProps(colors)} />
        <XAxis dataKey="label" tick={axisTick(colors)} tickLine={false} axisLine={false} minTickGap={24} />
        <YAxis yAxisId="count" tick={axisTick(colors)} tickLine={false} axisLine={false} allowDecimals={false} />
        <YAxis yAxisId="rate" orientation="right" domain={[0, 100]} tick={axisTick(colors)} tickLine={false} axisLine={false} unit="%" />
        <Tooltip {...tooltipProps(colors)} formatter={(value, name) => (name === "Success rate" ? pct(Number(value)) : count(Number(value)))} />
        <Legend />
        <Bar yAxisId="count" dataKey="succeeded" name="Succeeded" stackId="c" fill={colors.series[0]} />
        <Bar yAxisId="count" dataKey="failed" name="Failed" stackId="c" fill={colors.danger} radius={[3, 3, 0, 0]} />
        <Line yAxisId="rate" type="monotone" dataKey="successRate" name="Success rate" stroke={colors.warning} strokeWidth={2} dot={false} connectNulls />
      </ComposedChart>
    </ResponsiveContainer>
  );
}

/** Median and p95 time to connect, median sign-in, over the window. */
export function TimingTrendChart({ trend, bucket }: { trend: AvdTrendPoint[]; bucket: "hour" | "day" }) {
  const colors = useChartColors();
  const data = trend.map((point) => ({
    label: bucketLabel(point.bucket, bucket),
    p50: point.timeToConnectP50Ms !== null ? point.timeToConnectP50Ms / 1000 : null,
    p95: point.timeToConnectP95Ms !== null ? point.timeToConnectP95Ms / 1000 : null,
    logon: point.logonP50Ms !== null ? point.logonP50Ms / 1000 : null,
  }));
  if (!data.length) return <NoRows />;
  return (
    <ResponsiveContainer width="100%" height="100%">
      <ComposedChart data={data} margin={{ left: 4, right: 4, top: 4 }}>
        <CartesianGrid {...gridProps(colors)} />
        <XAxis dataKey="label" tick={axisTick(colors)} tickLine={false} axisLine={false} minTickGap={24} />
        <YAxis tick={axisTick(colors)} tickLine={false} axisLine={false} unit=" s" />
        <Tooltip {...tooltipProps(colors)} formatter={(value) => duration(Number(value) * 1000)} />
        <Legend />
        <Line type="monotone" dataKey="p50" name="Time to connect (median)" stroke={colors.series[0]} strokeWidth={2} dot={false} connectNulls />
        <Line type="monotone" dataKey="p95" name="Time to connect (p95)" stroke={colors.series[1]} strokeWidth={2} dot={false} connectNulls />
        <Line type="monotone" dataKey="logon" name="Sign-in (median)" stroke={colors.series[2]} strokeWidth={2} dot={false} connectNulls />
      </ComposedChart>
    </ResponsiveContainer>
  );
}

/** Horizontal bars for a ranked list (errors by code, failures by reason). */
export function RankedBars({
  data,
  labelKey,
  valueKey,
  valueName,
  danger = false,
}: {
  data: Record<string, unknown>[];
  labelKey: string;
  valueKey: string;
  valueName: string;
  danger?: boolean;
}) {
  const colors = useChartColors();
  if (!data.length) return <NoRows />;
  return (
    <ResponsiveContainer width="100%" height="100%">
      <BarChart data={data} layout="vertical" margin={{ left: 8, right: 16 }}>
        <CartesianGrid {...gridProps(colors)} horizontal={false} vertical />
        <XAxis type="number" tick={axisTick(colors)} tickLine={false} axisLine={false} allowDecimals={false} />
        <YAxis type="category" dataKey={labelKey} width={210} tick={axisTick(colors)} tickLine={false} axisLine={false} />
        <Tooltip {...tooltipProps(colors)} formatter={(value) => count(Number(value))} />
        <Bar dataKey={valueKey} name={valueName} fill={danger ? colors.danger : colors.series[0]} radius={[0, 3, 3, 0]} />
      </BarChart>
    </ResponsiveContainer>
  );
}

export function shortId(value: string): string {
  return value.split("/").pop() || value;
}

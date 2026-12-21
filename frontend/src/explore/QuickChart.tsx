import { useMemo, useState } from "react";
import type { ReactNode } from "react";
import {
  Bar, BarChart, CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis,
} from "recharts";

import { compactNumber } from "../format";

import { axisLine, axisTick, gridProps, tooltipProps, type ChartColors } from "./chartTheme";
import {
  formatterFor, isNumericType, isTimeType, sampleFor, shortDate, type SqlCell,
} from "./resultColumns";

type ChartMode = "auto" | "bar" | "line";

export type QuickChartResult = { columns: string[]; types: string[]; rows: SqlCell[][] };

const MAX_BARS = 30;
const MAX_POINTS = 2000;

const segmentStyle = (active: boolean, disabled: boolean) => ({
  padding: "4px 10px",
  border: 0,
  borderRadius: 7,
  fontSize: 12,
  cursor: disabled ? "not-allowed" : "pointer",
  opacity: disabled ? 0.5 : 1,
  background: active ? "rgb(var(--surface))" : "transparent",
  color: "rgb(var(--text))",
  fontWeight: active ? 600 : 400,
  boxShadow: active ? "0 1px 2px rgb(0 0 0 / 0.12)" : "none",
});

const selectStyle = {
  padding: "4px 8px",
  borderRadius: 7,
  border: "1px solid rgb(var(--border))",
  background: "rgb(var(--surface))",
  color: "rgb(var(--text))",
  fontSize: 12,
  maxWidth: 200,
};

/**
 * Chart controls over one result: the automatic encoding, or a bar or line
 * chart of two columns the user picks. Selections are held by column name, so
 * they survive re-running a query that still returns those columns.
 */
export function QuickChartPanel({
  result,
  colors,
  auto,
}: {
  result: QuickChartResult;
  colors: ChartColors;
  auto: ReactNode;
}) {
  const [mode, setMode] = useState<ChartMode>("auto");
  const [xName, setXName] = useState<string | null>(null);
  const [yName, setYName] = useState<string | null>(null);

  const numeric = useMemo(
    () => result.columns
      .map((name, i) => ({ name, i }))
      .filter(({ i }) => isNumericType(result.types[i], sampleFor(result.rows, i))),
    [result],
  );
  const numericNames = numeric.map((item) => item.name);
  const fallbackX = result.columns.find((name) => !numericNames.includes(name)) ?? result.columns[0] ?? "";
  const x = xName && result.columns.includes(xName) ? xName : fallbackX;
  const y = yName && numericNames.includes(yName) ? yName : (numeric.find((item) => item.name !== x)?.name ?? numericNames[0] ?? "");
  const xIdx = result.columns.indexOf(x);
  const yIdx = result.columns.indexOf(y);
  const canChart = numeric.length > 0 && result.columns.length > 1;

  const data = useMemo(() => {
    if (mode === "auto" || xIdx === -1 || yIdx === -1) return null;
    const xSample = sampleFor(result.rows, xIdx);
    const xIsTime = isTimeType(result.types[xIdx], x, xSample);
    const xIsNumeric = isNumericType(result.types[xIdx], xSample);
    const totals = new Map<string, number>();
    for (const row of result.rows) {
      const value = Number(row[yIdx]);
      if (row[yIdx] === null || !Number.isFinite(value)) continue;
      const key = row[xIdx] === null ? "—" : String(row[xIdx]);
      totals.set(key, (totals.get(key) ?? 0) + value);
    }
    const points = [...totals.entries()].map(([key, value]) => ({
      key,
      label: xIsTime ? shortDate(key) : key,
      value,
    }));
    const ordered = mode === "line" || xIsTime;
    if (ordered) {
      points.sort((a, b) => (xIsNumeric ? Number(a.key) - Number(b.key) : a.key.localeCompare(b.key)));
    } else {
      points.sort((a, b) => b.value - a.value);
    }
    const cap = ordered ? MAX_POINTS : MAX_BARS;
    return {
      points: points.slice(0, cap),
      omitted: Math.max(0, points.length - cap),
      summed: totals.size < result.rows.length,
      horizontal: mode === "bar" && !xIsTime,
    };
  }, [mode, result, x, xIdx, yIdx]);

  const grid = gridProps(colors);
  const tick = axisTick(colors);
  const tip = tooltipProps(colors);
  const fmt = formatterFor(y);

  return (
    <div style={{ marginTop: 10 }}>
      <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap", fontSize: 12, color: "rgb(var(--text-muted))" }}>
        <span role="group" aria-label="Chart type" style={{ display: "inline-flex", gap: 2, padding: 2, borderRadius: 9, background: "rgb(var(--surface-soft))" }}>
          {(["auto", "bar", "line"] as const).map((item) => {
            const disabled = item !== "auto" && !canChart;
            return (
              <button
                key={item}
                type="button"
                onClick={() => !disabled && setMode(item)}
                aria-pressed={mode === item}
                disabled={disabled}
                title={disabled ? "Needs a numeric column and at least two columns" : undefined}
                style={segmentStyle(mode === item, disabled)}
              >
                {item === "auto" ? "Auto" : item === "bar" ? "Bar" : "Line"}
              </button>
            );
          })}
        </span>
        {mode !== "auto" && canChart && (
          <>
            <label style={{ display: "inline-flex", alignItems: "center", gap: 5 }}>
              X
              <select aria-label="Chart X column" value={x} onChange={(e) => setXName(e.target.value)} style={selectStyle}>
                {result.columns.map((name) => <option key={name} value={name}>{name}</option>)}
              </select>
            </label>
            <label style={{ display: "inline-flex", alignItems: "center", gap: 5 }}>
              Y
              <select aria-label="Chart Y column" value={y} onChange={(e) => setYName(e.target.value)} style={selectStyle}>
                {numericNames.map((name) => <option key={name} value={name}>{name}</option>)}
              </select>
            </label>
          </>
        )}
      </div>

      {mode === "auto" && auto}

      {data && data.points.length === 0 && (
        <p style={{ fontSize: 12, color: "rgb(var(--text-muted))", margin: "10px 0 0" }}>
          No numeric values in {y} to chart.
        </p>
      )}

      {data && data.points.length > 0 && (
        <>
          <div style={{ width: "100%", height: data.horizontal ? Math.max(200, data.points.length * 26) : 260, marginTop: 10 }}>
            <ResponsiveContainer width="100%" height="100%">
              {mode === "line" ? (
                <LineChart data={data.points} margin={{ left: 4, right: 12, top: 6, bottom: 0 }}>
                  <CartesianGrid {...grid} />
                  <XAxis dataKey="label" tick={tick} axisLine={axisLine(colors)} tickLine={false} minTickGap={24} />
                  <YAxis tick={tick} axisLine={false} tickLine={false} tickFormatter={(v: number) => compactNumber(v)} width={56} />
                  <Tooltip {...tip} formatter={(v: unknown) => fmt(Number(v))} />
                  <Line type="monotone" dataKey="value" name={y} stroke={colors.series[0]} strokeWidth={2.1} dot={data.points.length <= 40} />
                </LineChart>
              ) : data.horizontal ? (
                <BarChart data={data.points} layout="vertical" margin={{ left: 8, right: 16 }}>
                  <CartesianGrid {...grid} vertical horizontal={false} />
                  <XAxis type="number" tick={tick} axisLine={false} tickLine={false} tickFormatter={(v: number) => compactNumber(v)} />
                  <YAxis type="category" dataKey="label" tick={tick} axisLine={false} tickLine={false} width={140} />
                  <Tooltip {...tip} formatter={(v: unknown) => fmt(Number(v))} />
                  <Bar dataKey="value" name={y} fill={colors.series[0]} radius={[0, 5, 5, 0]} maxBarSize={20} />
                </BarChart>
              ) : (
                <BarChart data={data.points} margin={{ left: 4, right: 12, top: 6, bottom: 0 }}>
                  <CartesianGrid {...grid} />
                  <XAxis dataKey="label" tick={tick} axisLine={axisLine(colors)} tickLine={false} minTickGap={16} />
                  <YAxis tick={tick} axisLine={false} tickLine={false} tickFormatter={(v: number) => compactNumber(v)} width={56} />
                  <Tooltip {...tip} formatter={(v: unknown) => fmt(Number(v))} />
                  <Bar dataKey="value" name={y} fill={colors.series[0]} radius={[5, 5, 0, 0]} maxBarSize={28} />
                </BarChart>
              )}
            </ResponsiveContainer>
          </div>
          {(data.summed || data.omitted > 0) && (
            <p style={{ fontSize: 11.5, color: "rgb(var(--text-muted))", margin: "6px 0 0" }}>
              {data.summed ? `${y} is summed per ${x}. ` : ""}
              {data.omitted > 0 ? `Showing the top ${data.points.length} of ${data.points.length + data.omitted}.` : ""}
            </p>
          )}
        </>
      )}
    </div>
  );
}

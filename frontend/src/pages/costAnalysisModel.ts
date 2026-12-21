import type { CostReport } from "../types";

export const GROUPS = { "": "None", service: "Service name", subscription: "Subscription", resourceGroup: "Resource group", region: "Location", resource: "Resource" };
export type Group = keyof typeof GROUPS;
export type AnalysisState = {
  scope: string; basis: string; from: string; to: string; currency: string;
  serviceName: string; resourceGroup: string; region: string; resourceId: string;
  group: Group; grain: "accumulated" | "daily"; chart: "area" | "bar" | "table";
};
export function monthRange(offset = 0) {
  const now = new Date();
  const start = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() + offset, 1));
  const end = new Date(Date.UTC(start.getUTCFullYear(), start.getUTCMonth() + 1, 0));
  return { from: start.toISOString().slice(0, 10), to: end.toISOString().slice(0, 10) };
}
export function readAnalysis(params: URLSearchParams): AnalysisState {
  const dates = monthRange();
  const iso = (value: string | null, fallback: string) => value && /^\d{4}-\d{2}-\d{2}$/.test(value) && !Number.isNaN(Date.parse(value)) ? value : fallback;
  return {
    scope: params.get("scope") ?? "", basis: params.get("basis") === "AmortizedCost" ? "AmortizedCost" : "ActualCost",
    from: iso(params.get("from"), dates.from), to: iso(params.get("to"), dates.to), currency: params.get("currency") ?? "",
    serviceName: params.get("serviceName") ?? "", resourceGroup: params.get("resourceGroup") ?? "", region: params.get("region") ?? "", resourceId: params.get("resourceId") ?? "",
    group: Object.hasOwn(GROUPS, params.get("group") ?? "") ? (params.get("group") ?? "") as Group : "",
    grain: params.get("grain") === "daily" ? "daily" : "accumulated",
    chart: params.get("chart") === "bar" ? "bar" : params.get("chart") === "table" ? "table" : "area",
  };
}
export function analysisQuery(state: AnalysisState) {
  const query = new URLSearchParams({ costType: state.basis, startDate: state.from, endDate: state.to, forecastDays: "60" });
  for (const id of state.scope.split(",").filter(Boolean)) query.append("subscriptionIds", id);
  for (const key of ["currency", "serviceName", "resourceGroup", "region", "resourceId"] as const) if (state[key]) query.set(key, state[key]);
  if (state.group) query.set("groupBy", state.group);
  return query;
}
export const PRESETS: { label: string; group: Group; grain: AnalysisState["grain"]; chart: AnalysisState["chart"] }[] = [
  { label: "Accumulated costs", group: "", grain: "accumulated", chart: "area" },
  { label: "Daily costs", group: "", grain: "daily", chart: "bar" },
  { label: "Cost by service", group: "service", grain: "daily", chart: "bar" },
  { label: "Cost by subscription", group: "subscription", grain: "daily", chart: "bar" },
  { label: "Cost by resource", group: "resource", grain: "daily", chart: "table" },
];
export type PlotRow = { date: string; [key: string]: string | number | null };
export function analysisMoney(value: number, currency: string) {
  if (!/^[A-Z]{3}$/.test(currency)) return `${new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(value)}${currency ? ` ${currency}` : ""}`;
  return new Intl.NumberFormat("en-US", { style: "currency", currency, minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(value);
}
export function costPlot(report: CostReport, state: AnalysisState) {
  const series = state.group ? [...new Map((report.groupedDaily ?? []).map(row => [row.id, { id: row.id, name: row.name }])).values()].sort((a, b) => Number(a.id === "__tail__") - Number(b.id === "__tail__")) : [{ id: "actual", name: state.basis === "ActualCost" ? "Actual cost" : "Amortized cost" }];
  const rows = new Map<string, PlotRow>();
  for (const point of report.daily) rows.set(point.date, { date: point.date, actual: state.grain === "accumulated" ? point.cumulative : point.amount });
  if (state.group) {
    for (const row of rows.values()) for (const item of series) row[item.id] = 0;
    for (const point of report.groupedDaily ?? []) {
      const row = rows.get(point.date);
      if (row) row[point.id] = Number(row[point.id] ?? 0) + point.amount;
    }
    if (state.grain === "accumulated") {
      const sums: Record<string, number> = {};
      for (const row of rows.values()) for (const item of series) { sums[item.id] = (sums[item.id] ?? 0) + Number(row[item.id]); row[item.id] = sums[item.id]; }
    }
  }
  const last = report.daily.at(-1);
  const future = report.forecast.status === "ready" && last ? report.forecast.points.filter(p => p.date > last.date && p.date <= state.to && p.date >= state.from) : [];
  // A period-end number is only meaningful when the forecast covers every
  // remaining day. Never present a truncated horizon as the month's total.
  const remainingDays = last ? Math.round((Date.parse(state.to) - Date.parse(last.date)) / 86400000) : 0;
  const projected = future.length > 0 && future.length === remainingDays ? report.summary.totalCost + future.reduce((sum, p) => sum + p.amount, 0) : null;
  if (!state.group && future.length && last) {
    let total = last.cumulative;
    if (state.grain === "accumulated") rows.get(last.date)!.forecast = total;
    for (const point of future) {
      total += point.amount;
      rows.set(point.date, { date: point.date, actual: null, forecast: state.grain === "accumulated" ? total : point.amount });
    }
  }
  return { rows: [...rows.values()], series, projected, hasForecast: !state.group && future.length > 0 };
}

export function downloadAnalysis(report: CostReport, state: AnalysisState) {
  const rows: (string | number)[][] = [["Date", "Group", "Cost basis", "Currency", "Amount"]];
  if (state.group === "resource" && state.chart === "table") {
    rows[0] = ["Resource ID", "Resource", "Resource group", "Subscription ID", "Location", "Cost basis", "Currency", "Amount", "Start", "End"];
    for (const resource of report.resources) rows.push([resource.resourceId, resource.resourceName, resource.resourceGroup, resource.subscriptionId, resource.region, state.basis, report.summary.currency, resource.cost, state.from, state.to]);
  }
  else if (state.group) for (const point of report.groupedDaily ?? []) rows.push([point.date, point.name, state.basis, report.summary.currency, point.amount]);
  else for (const point of report.daily) rows.push([point.date, "All selected", state.basis, report.summary.currency, point.amount]);
  const cell = (value: string | number) => `"${String(typeof value === "string" && /^[=+\-@\t\r]/.test(value) ? `'${value}` : value).replaceAll('"', '""')}"`;
  const blob = new Blob([rows.map(row => row.map(cell).join(",")).join("\r\n")], { type: "text/csv;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a"); link.href = url; link.download = `flux-cost-analysis-${state.from}-${state.to}.csv`; link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

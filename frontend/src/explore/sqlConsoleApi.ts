/**
 * explore/sqlConsoleApi.ts — SQL console endpoints beyond run and ask:
 * the examples gallery, schema browser columns and samples, review warnings,
 * and the governed CSV/XLSX export. Kept beside the console rather than in
 * api.ts; errors surface through the same ApiError the rest of the app uses.
 */
import { ApiError, formatApiError } from "../api";
import { trackBusy } from "../busy";

export type ConsoleExample = {
  id: string;
  title: string;
  category: string;
  description: string;
  question: string;
  sql: string;
  /** Also a worked example in the NL-to-SQL prompt. */
  worked: boolean;
};

/** Review finding on valid SQL that likely answers the wrong question. */
export type ConsoleWarning = { code: string; message: string };

export type ViewColumn = {
  name: string;
  type: string;
  description: string;
  role: "time" | "dimension" | "column";
};

export type ViewColumns = {
  view: string;
  model: string;
  available: boolean;
  partitionDimension: string | null;
  columns: ViewColumn[];
};

export type ColumnValues = {
  view: string;
  column: string;
  type: string;
  kind: "top" | "range";
  values: { value: string | number | boolean | null; rows: number }[];
  range: {
    minimum: string | number | null;
    maximum: string | number | null;
    nonNull: number;
    total: number;
  } | null;
  durationMs: number;
};

export type ExportFormat = "csv" | "xlsx";

/** Mirrors api/semantic_console.py EXPORT_ROW_LIMIT. */
export const EXPORT_ROW_LIMIT = 50_000;

async function failure(response: Response): Promise<ApiError> {
  const payload: unknown = await response.json().catch(() => null);
  return new ApiError(formatApiError(payload, `Request failed (${response.status})`), response.status);
}

function getJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  return trackBusy(async () => {
    const response = await fetch(`/api${path}`, { signal, headers: { "Content-Type": "application/json" } });
    if (!response.ok) throw await failure(response);
    return (await response.json()) as T;
  });
}

export function fetchConsoleExamples(signal?: AbortSignal): Promise<{ examples: ConsoleExample[] }> {
  return getJson("/semantic/examples", signal);
}

export function fetchViewColumns(view: string, signal?: AbortSignal): Promise<ViewColumns> {
  return getJson(`/semantic/columns?${new URLSearchParams({ view }).toString()}`, signal);
}

export function fetchColumnValues(view: string, column: string, signal?: AbortSignal): Promise<ColumnValues> {
  return getJson(`/semantic/columns/values?${new URLSearchParams({ view, column }).toString()}`, signal);
}

/** Re-runs the SQL server-side under the console validator with the export
 *  row cap and saves the file the governed export streams back. */
export async function downloadSqlExport(
  sql: string,
  format: ExportFormat,
): Promise<{ rows: number; truncated: boolean }> {
  const response = await trackBusy(() =>
    fetch("/api/semantic/sql/export", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sql, format }),
    }),
  );
  if (!response.ok) throw await failure(response);
  const blob = await response.blob();
  const disposition = response.headers.get("Content-Disposition") ?? "";
  const filename = disposition.match(/filename=([^;]+)/)?.[1]?.trim() || `flux-query.${format}`;
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  return {
    rows: Number(response.headers.get("X-Flux-Row-Count") ?? "0"),
    truncated: response.headers.get("X-Flux-Truncated") === "true",
  };
}

import { request } from "../../api";

import type {
  ApplyResult,
  ChangeSet,
  ConfigDryRun,
  ConfigSection,
  ExportFormat,
  ImportMode,
  OverridePage,
  RollbackResult,
} from "./model";

type QueryValue = string | number | boolean | null | undefined;

function query(params: Record<string, QueryValue>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== "" && value !== false) search.set(key, String(value));
  }
  return search.toString();
}

function contentType(format: string): string {
  if (format === "json") return "application/json";
  if (format === "csv") return "text/csv";
  return "application/octet-stream";
}

type UploadParams = { format: string; mode: ImportMode; fileName: string };

/** Admin-only virtual-tag editor and configuration transfer endpoints
 *  (api/virtual_tags_config_routes.py). Uploads travel as the raw body. */
export const virtualTagConfigApi = {
  /** Browser download (a navigation, like the showback CSV export). */
  exportUrl: (format: ExportFormat, section?: ConfigSection) =>
    `/api/virtual-tags/config/export?${query({ format, section })}`,
  dryRun: (body: BodyInit, params: UploadParams) =>
    request<ConfigDryRun>(`/virtual-tags/config/import/dry-run?${query(params)}`, {
      method: "POST",
      body,
      headers: { "Content-Type": contentType(params.format) },
    }),
  apply: (body: BodyInit, params: UploadParams & { baseFingerprint: string; planFingerprint: string }) =>
    request<ApplyResult>(`/virtual-tags/config/import/apply?${query(params)}`, {
      method: "POST",
      body,
      headers: { "Content-Type": contentType(params.format) },
    }),
  changeSets: (limit = 50, opts?: { signal?: AbortSignal }) =>
    request<{ changeSets: ChangeSet[] }>(`/virtual-tags/config/change-sets?${query({ limit })}`, { signal: opts?.signal }),
  rollback: (changeSetId: string, options: { dryRun?: boolean; allowPartial?: boolean } = {}) =>
    request<RollbackResult>(
      `/virtual-tags/config/change-sets/${encodeURIComponent(changeSetId)}/rollback?${query(options)}`,
      { method: "POST" },
    ),
  overrides: (
    params: { search?: string; tagKey?: string; source?: string; limit: number; offset: number },
    opts?: { signal?: AbortSignal },
  ) => request<OverridePage>(`/virtual-tags/overrides?${query(params)}`, { signal: opts?.signal }),
  saveOverride: (payload: { resourceId: string; tagKey: string; tagValue: string; source: string; note: string }) =>
    request<ApplyResult>("/virtual-tags/overrides", { method: "POST", body: JSON.stringify(payload) }),
  deleteOverride: (resourceId: string, tagKey: string) =>
    request<ApplyResult>(`/virtual-tags/overrides?${query({ resourceId, tagKey })}`, { method: "DELETE" }),
  reorderRules: (tagKey: string, ruleIds: string[]) =>
    request<ApplyResult>("/virtual-tags/rules/reorder", { method: "POST", body: JSON.stringify({ tagKey, ruleIds }) }),
  reorderDimensions: (keys: string[]) =>
    request<ApplyResult>("/virtual-tags/dimensions/reorder", { method: "POST", body: JSON.stringify({ keys }) }),
};

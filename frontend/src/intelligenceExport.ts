/**
 * Ask Flux answer export: copy a whole answer as Markdown, and download one
 * Markdown table or chart block as CSV/XLSX through the governed
 * POST /api/intelligence/export (formula escaping and the XLSX Metadata
 * sheet with request id, question, model, and generation time).
 */

import { formatApiError } from "./api";
import { trackBusy } from "./busy";
import type { IntelligenceChartBlock, IntelligenceResponse } from "./types";

export type AnswerExportFormat = "csv" | "xlsx";

export type AnswerExportBlock =
  | { kind: "table"; markdown: string; tableIndex?: number; title?: string }
  | {
      kind: "chart";
      title: string;
      xKey: string;
      yKeys: string[];
      data: IntelligenceChartBlock["data"];
    };

function escapeCell(value: unknown): string {
  return String(value ?? "").replace(/\|/g, "\\|").replace(/\r?\n/g, " ");
}

/** A chart block's rows as a GFM table: the category first, the series next. */
export function chartToMarkdownTable(block: IntelligenceChartBlock): string {
  const columns: string[] = [];
  for (const key of [block.xKey, ...block.yKeys]) {
    if (key && !columns.includes(key)) columns.push(key);
  }
  for (const row of block.data) {
    for (const key of Object.keys(row)) {
      if (!columns.includes(key)) columns.push(key);
    }
  }
  if (!columns.length || !block.data.length) return "";
  const lines = [
    `| ${columns.map(escapeCell).join(" | ")} |`,
    `| ${columns.map(() => "---").join(" | ")} |`,
    ...block.data.map((row) => `| ${columns.map((column) => escapeCell(row[column])).join(" | ")} |`),
  ];
  return lines.join("\n");
}

function list(title: string, items: string[]): string[] {
  if (!items.length) return [];
  return [`## ${title}`, "", ...items.map((item) => `- ${item}`), ""];
}

/**
 * The whole answer as Markdown: summary, Markdown blocks verbatim, charts as
 * tables, Mermaid as fenced blocks, then facts, interpretations,
 * limitations, and governed sources as lists. Follow-ups are omitted.
 */
export function answerToMarkdown(response: IntelligenceResponse, question = ""): string {
  const parts: string[] = [];
  if (question.trim()) parts.push(`**Question:** ${question.trim()}`, "");
  if (response.summary.trim()) parts.push(response.summary.trim(), "");
  for (const block of response.blocks) {
    if (block.type === "chart") {
      const table = chartToMarkdownTable(block);
      if (!table) continue;
      if (block.title) parts.push(`### ${block.title}`, "");
      parts.push(table, "");
    } else if (block.type === "mermaid") {
      if (block.title) parts.push(`### ${block.title}`, "");
      parts.push("```mermaid", block.content.trim(), "```", "");
    } else {
      const content = String(block.content || "").trim();
      if (content) parts.push(content, "");
    }
  }
  parts.push(...list("Retrieved facts", response.facts));
  parts.push(...list("Interpretation", response.interpretations));
  parts.push(...list("Limitations", response.limitations));
  parts.push(
    ...list(
      "Governed sources",
      response.sources.map((source) => `\`${source.tool}\` ${source.description}`.trim()),
    ),
  );
  return parts.join("\n").replace(/\n{3,}/g, "\n\n").trim() + "\n";
}

/** Clipboard API first; a hidden textarea + execCommand for browsers without it. */
export async function copyText(text: string): Promise<void> {
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch {
      // Fall through to the legacy path (insecure context, denied permission).
    }
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.select();
  let copied = false;
  try {
    copied = document.execCommand("copy");
  } finally {
    area.remove();
  }
  if (!copied) throw new Error("Copying is not available in this browser.");
}

/** Downloads one answer block through the governed export endpoint. */
export async function downloadAnswerExport(
  block: AnswerExportBlock,
  format: AnswerExportFormat,
  context: { requestId: string; question: string },
): Promise<void> {
  const payload =
    block.kind === "table"
      ? { kind: "table", markdown: block.markdown, tableIndex: block.tableIndex ?? 0, title: block.title ?? "" }
      : { kind: "chart", title: block.title, xKey: block.xKey, yKeys: block.yKeys, data: block.data };
  const response = await trackBusy(() =>
    fetch("/api/intelligence/export", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...payload, format, requestId: context.requestId, question: context.question }),
    }),
  );
  if (!response.ok) {
    let detail: unknown = null;
    try {
      detail = await response.json();
    } catch {
      detail = null;
    }
    throw new Error(formatApiError(detail, `Export failed (HTTP ${response.status}).`));
  }
  const blob = await response.blob();
  const disposition = response.headers.get("Content-Disposition") ?? "";
  const filename = disposition.match(/filename=([^;]+)/)?.[1]?.trim() || `flux-answer.${format}`;
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

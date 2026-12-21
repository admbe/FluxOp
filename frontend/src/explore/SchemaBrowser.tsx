import { ChevronDown, ChevronRight, Search } from "lucide-react";
import { useState } from "react";

import type { SemanticModelInfo } from "../types";

import {
  fetchColumnValues, fetchViewColumns, type ColumnValues, type ViewColumns,
} from "./sqlConsoleApi";
import { useSemanticCatalog } from "./useSemanticQuery";

type CatalogModel = SemanticModelInfo & {
  partitionDimension?: string | null;
  columns?: { name: string; description: string }[];
};

type Loadable<T> = { status: "loading" } | { status: "ok"; data: T } | { status: "error"; error: string };

function message(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

function starterQuery(model: CatalogModel): string {
  const view = `semantic_${model.name}`;
  const partition = model.partitionDimension ?? null;
  const dimension = model.dimensions.map((d) => d.name).find((name) => name !== partition);
  const groups = [partition, dimension].filter((name): name is string => Boolean(name));
  if (model.timeColumn) {
    const columns = [model.timeColumn, ...groups];
    return `SELECT ${columns.join(", ")}, COUNT(*) AS row_count\nFROM ${view}\nGROUP BY ${columns.map((_, i) => i + 1).join(", ")}\nORDER BY 1\nLIMIT 100`;
  }
  if (!groups.length) return `SELECT COUNT(*) AS row_count\nFROM ${view}`;
  return `SELECT ${groups.join(", ")}, COUNT(*) AS row_count\nFROM ${view}\nGROUP BY ${groups.map((_, i) => i + 1).join(", ")}\nORDER BY ${groups.length + 1} DESC\nLIMIT 100`;
}

function SampleValues({ state }: { state: Loadable<ColumnValues> }) {
  if (state.status === "loading") return <div style={{ color: "rgb(var(--text-muted))" }}>Sampling…</div>;
  if (state.status === "error") return <div style={{ color: "rgb(var(--text-muted))" }}>Sample unavailable: {state.error}</div>;
  const { data } = state;
  if (data.kind === "range" && data.range) {
    return (
      <div style={{ color: "rgb(var(--text-muted))" }}>
        {String(data.range.minimum ?? "—")} → {String(data.range.maximum ?? "—")} · {data.range.nonNull.toLocaleString()} of {data.range.total.toLocaleString()} rows set
      </div>
    );
  }
  if (!data.values.length) return <div style={{ color: "rgb(var(--text-muted))" }}>No rows.</div>;
  return (
    <div style={{ display: "flex", flexWrap: "wrap", gap: 4 }}>
      {data.values.map((item, i) => (
        <span key={i} style={{ padding: "1px 7px", borderRadius: 999, background: "rgb(var(--surface-soft))", fontFamily: "monospace", fontSize: 10.5 }}>
          {item.value === null ? "null" : String(item.value)} <span style={{ color: "rgb(var(--text-muted))" }}>· {item.rows.toLocaleString()}</span>
        </span>
      ))}
    </div>
  );
}

/**
 * The governed views, from the catalog the layer serves: availability, grain
 * notes, every served column with its type and description, and sample values
 * on demand.
 */
export function SchemaBrowser({ onInsert }: { onInsert: (sql: string) => void }) {
  const catalog = useSemanticCatalog(true);
  const [open, setOpen] = useState<string | null>(null);
  const [filter, setFilter] = useState("");
  const [columns, setColumns] = useState<Record<string, Loadable<ViewColumns>>>({});
  const [samples, setSamples] = useState<Record<string, Loadable<ColumnValues>>>({});

  const toggleModel = (name: string) => {
    const next = open === name ? null : name;
    setOpen(next);
    if (!next) return;
    const view = `semantic_${next}`;
    const current = columns[view];
    if (current && current.status !== "error") return;
    setColumns((all) => ({ ...all, [view]: { status: "loading" } }));
    fetchViewColumns(view)
      .then((data) => setColumns((all) => ({ ...all, [view]: { status: "ok", data } })))
      .catch((e: unknown) => setColumns((all) => ({ ...all, [view]: { status: "error", error: message(e) } })));
  };

  const toggleSample = (view: string, column: string) => {
    const key = `${view}.${column}`;
    if (samples[key] && samples[key].status !== "error") {
      setSamples((all) => {
        const next = { ...all };
        delete next[key];
        return next;
      });
      return;
    }
    setSamples((all) => ({ ...all, [key]: { status: "loading" } }));
    fetchColumnValues(view, column)
      .then((data) => setSamples((all) => ({ ...all, [key]: { status: "ok", data } })))
      .catch((e: unknown) => setSamples((all) => ({ ...all, [key]: { status: "error", error: message(e) } })));
  };

  if (catalog.status === "error") {
    return <p style={{ fontSize: 12, color: "rgb(var(--text-muted))" }}>Catalog unavailable: {catalog.error}</p>;
  }
  const models = (catalog.catalog?.models ?? []) as CatalogModel[];
  if (!models.length) {
    return <p style={{ fontSize: 12, color: "rgb(var(--text-muted))" }}>Loading the governed view catalog…</p>;
  }
  const needle = filter.trim().toLowerCase();
  const visible = needle
    ? models.filter((model) =>
        `semantic_${model.name} ${model.displayName} ${model.description}`.toLowerCase().includes(needle)
        || (model.columns ?? []).some((column) => column.name.toLowerCase().includes(needle)),
      )
    : models;

  return (
    <div style={{ display: "grid", gap: 2 }}>
      <label style={{ display: "flex", alignItems: "center", gap: 6, padding: "4px 8px", marginBottom: 4, borderRadius: 8, border: "1px solid rgb(var(--border))", background: "rgb(var(--surface))" }}>
        <Search size={12} style={{ color: "rgb(var(--text-muted))" }} />
        <input
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
          placeholder="Filter views or columns"
          aria-label="Filter governed views"
          style={{ flex: 1, minWidth: 0, border: 0, outline: 0, background: "transparent", color: "rgb(var(--text))", fontSize: 12 }}
        />
      </label>
      {visible.map((model) => {
        const view = `semantic_${model.name}`;
        const expanded = open === model.name;
        const served = columns[view];
        return (
          <div key={model.name}>
            <button
              type="button"
              onClick={() => toggleModel(model.name)}
              aria-expanded={expanded}
              style={{ width: "100%", display: "flex", alignItems: "center", gap: 6, padding: "6px 8px", borderRadius: 8, border: 0, background: expanded ? "rgb(var(--surface-soft))" : "transparent", cursor: "pointer", textAlign: "left", color: "rgb(var(--text))" }}
            >
              {expanded ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
              <span style={{ fontFamily: "monospace", fontSize: 12 }}>{view}</span>
              <span style={{ marginLeft: "auto", width: 7, height: 7, borderRadius: 999, background: model.available ? "rgb(var(--success))" : "rgb(var(--warning))" }} title={model.available ? "in the current snapshot" : "not in the current snapshot yet"} />
            </button>
            {expanded && (
              <div style={{ padding: "4px 8px 10px 27px", fontSize: 11.5, color: "rgb(var(--text-muted))", lineHeight: 1.5 }}>
                <p style={{ margin: "0 0 6px" }}>{model.description}</p>
                <p style={{ margin: "0 0 6px" }}>grain: {model.grain}</p>
                {model.timeColumn && (
                  <p style={{ margin: "0 0 6px" }}>
                    time: <code>{model.timeColumn}</code>
                    {model.completenessLagDays > 0 ? ` · trails ${model.completenessLagDays}d` : ""}
                    {model.dataThrough ? ` · data through ${model.dataThrough}` : ""}
                  </p>
                )}
                {model.partitionDimension && (
                  <p style={{ margin: "0 0 6px", color: "rgb(var(--text))" }}>
                    Rows repeat once per <code>{model.partitionDimension}</code>: filter or group by it, or totals multiply.
                  </p>
                )}
                <div style={{ margin: "6px 0 8px", display: "grid", gap: 2 }}>
                  {!served || served.status === "loading" ? (
                    <span>Loading columns…</span>
                  ) : served.status === "error" ? (
                    <span>Columns unavailable: {served.error}</span>
                  ) : !served.data.available ? (
                    <span>Not in the snapshot being served yet.</span>
                  ) : (
                    served.data.columns.map((column) => {
                      const key = `${view}.${column.name}`;
                      const sample = samples[key];
                      return (
                        <div key={column.name}>
                          <button
                            type="button"
                            onClick={() => toggleSample(view, column.name)}
                            aria-expanded={Boolean(sample)}
                            title="Show sample values"
                            style={{ width: "100%", display: "flex", gap: 6, alignItems: "baseline", padding: "3px 4px", border: 0, borderRadius: 6, background: sample ? "rgb(var(--surface-soft))" : "transparent", cursor: "pointer", textAlign: "left", color: "rgb(var(--text))" }}
                          >
                            <code style={{ fontSize: 11.5 }}>{column.name}</code>
                            <span style={{ fontSize: 10, color: "rgb(var(--text-muted))" }}>{column.type}{column.role !== "column" ? ` · ${column.role}` : ""}</span>
                          </button>
                          {column.description && <div style={{ padding: "0 4px 2px", fontSize: 11 }}>{column.description}</div>}
                          {sample && <div style={{ padding: "2px 4px 6px" }}><SampleValues state={sample} /></div>}
                        </div>
                      );
                    })
                  )}
                </div>
                <button
                  type="button"
                  className="button button--secondary"
                  style={{ fontSize: 12, padding: "4px 10px" }}
                  onClick={() => onInsert(starterQuery(model))}
                >
                  Insert starter query
                </button>
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}

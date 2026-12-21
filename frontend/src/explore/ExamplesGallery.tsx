import { Play } from "lucide-react";
import { useEffect, useMemo, useState } from "react";

import { isAbortError } from "../api";

import { fetchConsoleExamples, type ConsoleExample } from "./sqlConsoleApi";

/**
 * Curated starting points served by the API. The same examples are worked
 * examples in the NL-to-SQL prompt and run in the test suite, so what the
 * gallery offers is known to validate against the governed views.
 */
export function ExamplesGallery({
  activeSql,
  disabled,
  onLoad,
  onRun,
}: {
  activeSql: string;
  disabled: boolean;
  onLoad: (sql: string) => void;
  onRun: (sql: string) => void;
}) {
  const [examples, setExamples] = useState<ConsoleExample[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [category, setCategory] = useState<string>("All");

  useEffect(() => {
    const ac = new AbortController();
    fetchConsoleExamples(ac.signal)
      .then((body) => {
        if (!ac.signal.aborted) setExamples(body.examples);
      })
      .catch((e: unknown) => {
        if (ac.signal.aborted || isAbortError(e)) return;
        setError(e instanceof Error ? e.message : String(e));
      });
    return () => ac.abort();
  }, []);

  const categories = useMemo(
    () => ["All", ...new Set((examples ?? []).map((example) => example.category))],
    [examples],
  );
  const shown = (examples ?? []).filter((example) => category === "All" || example.category === category);

  if (error) {
    return <p style={{ fontSize: 12, color: "rgb(var(--text-muted))", margin: "10px 0 0" }}>Examples unavailable: {error}</p>;
  }
  if (!examples) {
    return <p style={{ fontSize: 12, color: "rgb(var(--text-muted))", margin: "10px 0 0" }}>Loading examples…</p>;
  }

  return (
    <div style={{ marginTop: 10 }}>
      <div role="group" aria-label="Example categories" style={{ display: "flex", gap: 6, flexWrap: "wrap", marginBottom: 8 }}>
        {categories.map((item) => (
          <button
            key={item}
            type="button"
            onClick={() => setCategory(item)}
            aria-pressed={category === item}
            style={{ padding: "4px 10px", borderRadius: 999, border: "1px solid rgb(var(--border))", background: category === item ? "rgb(var(--primary) / 0.12)" : "rgb(var(--surface))", cursor: "pointer", fontSize: 12, color: "rgb(var(--text))" }}
          >
            {item}
          </button>
        ))}
      </div>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(220px, 1fr))", gap: 8 }}>
        {shown.map((example) => {
          const active = activeSql.trim() === example.sql.trim();
          return (
            <div
              key={example.id}
              style={{ display: "flex", flexDirection: "column", gap: 4, padding: "10px 12px", borderRadius: 10, border: `1px solid ${active ? "rgb(var(--primary) / 0.5)" : "rgb(var(--border))"}`, background: active ? "rgb(var(--primary) / 0.06)" : "rgb(var(--surface))" }}
            >
              <span style={{ fontSize: 10.5, textTransform: "uppercase", letterSpacing: "0.04em", color: "rgb(var(--text-muted))" }}>{example.category}</span>
              <strong style={{ fontSize: 12.5 }}>{example.title}</strong>
              <span style={{ fontSize: 12, lineHeight: 1.45, color: "rgb(var(--text-muted))", flex: 1 }}>{example.description}</span>
              <div style={{ display: "flex", gap: 6, marginTop: 4 }}>
                <button
                  type="button"
                  onClick={() => onLoad(example.sql)}
                  style={{ padding: "4px 10px", borderRadius: 7, border: "1px solid rgb(var(--border))", background: "rgb(var(--surface))", cursor: "pointer", fontSize: 12, color: "rgb(var(--text))" }}
                >
                  Load
                </button>
                <button
                  type="button"
                  onClick={() => onRun(example.sql)}
                  disabled={disabled}
                  style={{ display: "inline-flex", alignItems: "center", gap: 5, padding: "4px 10px", borderRadius: 7, border: "1px solid rgb(var(--action))", background: "rgb(var(--action))", color: "rgb(var(--on-action))", cursor: disabled ? "wait" : "pointer", fontSize: 12, opacity: disabled ? 0.6 : 1 }}
                >
                  <Play size={12} /> Run
                </button>
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}

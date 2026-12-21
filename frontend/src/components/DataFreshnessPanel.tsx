import { useEffect, useId, useRef, useState } from "react";

import { absoluteTime, relativeTime } from "../format";
import type { Session, SourceFreshness } from "../types";

/**
 * The header "Data as of" chip, opening a per-source freshness panel.
 *
 * The chip alone said when the analytical snapshot was published, which is
 * not how current each source inside it is: a snapshot published an hour ago
 * can still carry cost data that stopped updating two days ago. The panel
 * lists every source with its age against its own schedule, and for a source
 * that is not current it says why (the last attempt's message) and whether
 * last-good data is being shown. Administrators get a link to the pipeline.
 */

const HEALTH_LABEL: Record<SourceFreshness["health"], string> = {
  healthy: "Current",
  stale: "Stale",
  degraded: "Degraded",
};

function hours(value: number): string {
  return value >= 48 && value % 24 === 0 ? `${value / 24} days` : `${value}h`;
}

function sourceDetail(source: SourceFreshness): string[] {
  const detail: string[] = [];
  if (source.health !== "healthy") {
    if (source.lastAttemptMessage) detail.push(source.lastAttemptMessage);
    else if (source.observedAt && source.ageHours !== null)
      detail.push(`No update for ${Math.floor(source.ageHours)}h; expected within ${hours(source.staleAfterHours)}.`);
    else if (!source.observedAt) detail.push("No data has been collected yet.");
    if (source.retainedLastGood) detail.push("Showing the last good data.");
  }
  if (source.scopeTotal) detail.push(`${source.scopeSucceeded ?? 0} of ${source.scopeTotal} scopes succeeded.`);
  if (source.nextExpectedAt) detail.push(`Next run expected ${relativeTime(source.nextExpectedAt)}.`);
  return detail;
}

export function DataFreshnessPanel({
  dataCurrency,
  sources,
  canManage,
  onOpenPipeline,
}: {
  dataCurrency: Session["dataCurrency"];
  sources: SourceFreshness[];
  canManage: boolean;
  onOpenPipeline: () => void;
}) {
  const [open, setOpen] = useState(false);
  const panelId = useId();
  const rootRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const snapshot = dataCurrency?.mode === "snapshot" && dataCurrency.generatedAt ? dataCurrency : null;
  const attention = sources.filter((source) => source.health !== "healthy").length;

  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      setOpen(false);
      buttonRef.current?.focus();
    };
    const onPointer = (event: PointerEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("pointerdown", onPointer);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("pointerdown", onPointer);
    };
  }, [open]);

  if (!snapshot && sources.length === 0) return null;
  const sorted = [...sources].sort(
    (a, b) => Number(a.health === "healthy") - Number(b.health === "healthy") || a.label.localeCompare(b.label),
  );

  return (
    <div className="data-freshness" ref={rootRef}>
      <button
        ref={buttonRef}
        type="button"
        className={`data-currency-chip${attention ? " data-currency-chip--attention" : ""}`}
        aria-expanded={open}
        aria-controls={panelId}
        title={snapshot ? `Analytical snapshot v${snapshot.snapshotVersion ?? "…"} — published ${new Date(snapshot.generatedAt!).toLocaleString()}` : undefined}
        onClick={() => setOpen((value) => !value)}
      >
        <span className={`status-dot${attention ? " status-dot--running-static" : ""}`} />
        {snapshot
          ? <>Data as of {absoluteTime(snapshot.generatedAt!)} ({relativeTime(snapshot.generatedAt!)})</>
          : <>Data sources</>}
        {attention > 0 && <span className="data-currency-chip__count">· {attention} need attention</span>}
      </button>
      {open && (
        <div className="data-freshness__panel" id={panelId} role="region" aria-label="Data sources">
          <div className="data-freshness__head">
            <strong>Data sources</strong>
            <span>
              {snapshot
                ? `Snapshot v${snapshot.snapshotVersion ?? "…"} published ${relativeTime(snapshot.generatedAt!)}. `
                : ""}
              {sources.length === 0
                ? "Source status is not available."
                : attention
                  ? `${attention} of ${sources.length} sources are not current.`
                  : `All ${sources.length} sources are current.`}
            </span>
          </div>
          {sources.length > 0 && (
            <ul className="data-freshness__list">
              {sorted.map((source) => {
                const detail = sourceDetail(source);
                return (
                  <li key={source.source}>
                    <div className="data-freshness__row">
                      <span className="data-freshness__label">{source.label}</span>
                      <span
                        className="data-freshness__age"
                        title={source.observedAt ? absoluteTime(source.observedAt) : undefined}
                      >
                        {source.observedAt ? `Updated ${relativeTime(source.observedAt)}` : "Never updated"}
                      </span>
                      <span className={`pill ${source.health === "healthy" ? "pill--muted" : "pill--warning"}`}>
                        {HEALTH_LABEL[source.health] ?? source.health}
                      </span>
                    </div>
                    <div className="data-freshness__meta">
                      {source.schedule ? `${source.schedule} · ` : ""}current within {hours(source.staleAfterHours)}
                    </div>
                    {detail.length > 0 && <div className="data-freshness__detail">{detail.join(" ")}</div>}
                  </li>
                );
              })}
            </ul>
          )}
          {canManage && (
            <button
              type="button"
              className="button button--ghost data-freshness__action"
              onClick={() => {
                setOpen(false);
                onOpenPipeline();
              }}
            >
              Open pipeline status
            </button>
          )}
        </div>
      )}
    </div>
  );
}

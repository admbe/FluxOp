import { X } from "lucide-react";

import { api } from "../api";
import { titleCase } from "../format";
import { useDialogFocus } from "../hooks/useDialog";
import { useRequest } from "../hooks/useRequest";
import type { KnowledgeEntityRef, KnowledgeExplanation } from "../types";

import { RequestState } from "./RequestState";

/**
 * "Why this relationship?" for one assertion: readable statement, subject and
 * object, confidence class, method version, source record, observation
 * times, reasons, evidence records, version history. Shared by the
 * Relationships page and the inventory resource panel so both show the same
 * provenance for the same claim (assessment/ux-redesign-spec.md §9, §10).
 */

export function confidenceClass(level: string): string {
  if (level === "exact" || level === "reviewed") return "pill";
  if (level === "deterministic_rule") return "pill pill--flux";
  return "pill pill--warning";
}

export function confidenceLabel(level: string): string {
  return { exact: "Exact", reviewed: "Reviewed", deterministic_rule: "Rule", heuristic: "Heuristic", unknown: "Unknown" }[level] ?? titleCase(level);
}

/** A readable name for an entity or a stub endpoint ({entityId} only): the
 *  display name, else the canonical id, else the bare entity id. */
export function entityLabel(entity: KnowledgeEntityRef | null | undefined): string {
  if (!entity) return "Unresolved";
  return entity.displayName || entity.canonicalId || entity.entityId || "Unresolved";
}

export function EvidenceInspector({ assertionId, onClose, onOpen }: { assertionId: string; onClose: () => void; onOpen?: (entityId: string) => void }) {
  const request = useRequest((signal) => api.knowledgeAssertion(assertionId, { signal }), { deps: [assertionId] });
  const panelRef = useDialogFocus<HTMLDivElement>(onClose);
  const link = (entity: KnowledgeEntityRef) =>
    onOpen && !entity.unresolved ? (
      <button type="button" className="link-button" onClick={() => onOpen(entity.entityId)}>{entityLabel(entity)}</button>
    ) : entity.unresolved ? <span className="muted">Not in inventory</span> : <span>{entityLabel(entity)}</span>;
  return (
    <>
      <div className="drawer-scrim" onClick={onClose} aria-hidden="true" />
      <div className="drawer" ref={panelRef} role="dialog" aria-modal="true" aria-label="Relationship evidence" tabIndex={-1}>
        <button type="button" className="drawer-close" onClick={onClose} aria-label="Close"><X size={18} /></button>
        <span className="eyebrow">Why this relationship?</span>
        <RequestState data={request.data} error={request.error} isFetching={request.isFetching} retry={request.retry} loadingLabel="Loading evidence…">
          {(view: KnowledgeExplanation) => (
            <>
              <h2>{view.readable}</h2>
              <dl className="facts knowledge-facts">
                <div><dt>Subject</dt><dd>{link(view.subject)}</dd></div>
                {view.object && <div><dt>Object</dt><dd>{link(view.object)}</dd></div>}
                <div><dt>Confidence</dt><dd><span className={confidenceClass(view.assertion.confidenceLevel)}>{confidenceLabel(view.assertion.confidenceLevel)}</span></dd></div>
                <div><dt>Kind</dt><dd>{titleCase(view.assertion.assertionKind)} · {titleCase(view.assertion.reviewStatus)}</dd></div>
                <div><dt>Method</dt><dd><code className="knowledge-id">{view.assertion.methodVersion}</code></dd></div>
                <div><dt>Source record</dt><dd><code className="knowledge-id">{view.assertion.sourceRecord}</code></dd></div>
                <div><dt>Source version</dt><dd>{view.assertion.sourceVersion}</dd></div>
                <div><dt>First observed</dt><dd>{view.assertion.firstObservedAt ? new Date(view.assertion.firstObservedAt).toLocaleString() : "—"}</dd></div>
                <div><dt>Last observed</dt><dd>{view.assertion.lastObservedAt ? new Date(view.assertion.lastObservedAt).toLocaleString() : "—"}</dd></div>
                {view.pinnedKnownAt && <div><dt>Pinned to</dt><dd>{new Date(view.pinnedKnownAt).toLocaleString()} (rolled-back generation)</dd></div>}
              </dl>
              <h3>Reasons</h3>
              {view.assertion.confidenceReasons.length ? (
                <ul>{view.assertion.confidenceReasons.map((reason) => <li key={reason}>{reason}</li>)}</ul>
              ) : <p className="muted">No reasons recorded.</p>}
              <h3>Evidence records</h3>
              {view.evidence.length ? (
                <ul className="knowledge-list">
                  {view.evidence.map((item) => (
                    <li key={item.evidenceId}>
                      <code className="knowledge-id">{item.sourceSystem}</code> <span className="muted">{item.locator}</span>
                      <span className="pill pill--muted">{item.sourceVersion}</span>
                    </li>
                  ))}
                </ul>
              ) : <p className="muted">No evidence record is attached to this assertion.</p>}
              {view.history.length > 1 && (
                <>
                  <h3>History</h3>
                  <ul className="knowledge-list">
                    {view.history.map((item) => (
                      <li key={`${item.assertionId}-${item.version}`}>
                        v{item.version} · {confidenceLabel(item.confidenceLevel)} · recorded {item.recordedFrom ? new Date(item.recordedFrom).toLocaleDateString() : "?"}
                        {item.recordedTo ? ` to ${new Date(item.recordedTo).toLocaleDateString()}` : " (current)"}
                      </li>
                    ))}
                  </ul>
                </>
              )}
            </>
          )}
        </RequestState>
      </div>
    </>
  );
}

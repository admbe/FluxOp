import { useEffect, useId, useRef, useState } from "react";

import { api } from "../api";
import { absoluteTime } from "../format";
import { useAction } from "../hooks/useRequest";
import { ACTIVE_BOARD_STORAGE_KEY } from "../rightsizingBoardStorage";
import type {
  Opportunity,
  OpportunityAcknowledgement,
  OpportunityAcknowledgementChange,
  OpportunityAcknowledgementCounts,
  OpportunityAcknowledgementFilter,
  OpportunityAcknowledgementHistoryEntry,
  OpportunityAcknowledgementResult,
  OpportunityAcknowledgementStatus,
  OpportunityCurrentPlan,
} from "../types";

import { InlineError } from "./RequestState";
import "./OpportunityAcknowledgement.css";

/** One dropdown covers status and snooze length. */
type Choice = "none" | "planned" | "accepted_risk" | "snoozed_30" | "snoozed_60";

const CHOICES: { value: Choice; label: string }[] = [
  { value: "none", label: "Not acknowledged" },
  { value: "planned", label: "Planned" },
  { value: "accepted_risk", label: "Accepted risk" },
  { value: "snoozed_30", label: "Snooze 30 days" },
  { value: "snoozed_60", label: "Snooze 60 days" },
];

export const ACKNOWLEDGEMENT_FILTERS: OpportunityAcknowledgementFilter[] = [
  "open", "acknowledged", "planned", "accepted_risk", "snoozed", "in_plan", "all",
];

const FILTER_LABELS: Record<OpportunityAcknowledgementFilter, string> = {
  open: "Status: open",
  acknowledged: "Status: any acknowledged",
  planned: "Status: planned",
  accepted_risk: "Status: accepted risk",
  snoozed: "Status: snoozed",
  in_plan: "Status: in right-sizing plan",
  all: "Status: all",
};

const FILTER_COUNTS: Partial<Record<OpportunityAcknowledgementFilter, keyof OpportunityAcknowledgementCounts>> = {
  open: "open",
  acknowledged: "acknowledged",
  planned: "planned",
  accepted_risk: "acceptedRisk",
  snoozed: "snoozed",
  in_plan: "inPlan",
};

const STATUS_WORDS: Record<OpportunityAcknowledgementStatus, string> = {
  none: "open",
  planned: "planned",
  accepted_risk: "accepted risk",
  snoozed: "snoozed",
};

const CHANGE_WORDS: Record<string, string> = { status: "status", note: "note", plan: "plan link" };

export function parseAcknowledgementFilter(value: string | null | undefined): OpportunityAcknowledgementFilter {
  return ACKNOWLEDGEMENT_FILTERS.find((item) => item === value) ?? "open";
}

function choiceOf(acknowledgement: OpportunityAcknowledgement | null): Choice {
  if (!acknowledgement) return "none";
  if (acknowledgement.status === "snoozed") {
    return acknowledgement.snoozeDays === 60 ? "snoozed_60" : "snoozed_30";
  }
  return acknowledgement.status;
}

function changeFor(choice: Choice): OpportunityAcknowledgementChange {
  if (choice === "snoozed_30") return { status: "snoozed", snoozeDays: 30 };
  if (choice === "snoozed_60") return { status: "snoozed", snoozeDays: 60 };
  return { status: choice, snoozeDays: null };
}

function dateOnly(value: string | null): string {
  if (!value) return "";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return "";
  return parsed.toLocaleDateString([], { month: "short", day: "numeric", year: "numeric" });
}

function errorText(reason: unknown): string {
  return reason instanceof Error ? reason.message : String(reason ?? "Unknown error");
}

function rememberBoard(boardId: string) {
  try {
    window.localStorage.setItem(ACTIVE_BOARD_STORAGE_KEY, boardId);
  } catch {
    // Storage unavailable: the plan page opens its last board instead.
  }
}

function statusLabel(acknowledgement: OpportunityAcknowledgement): string {
  if (acknowledgement.status === "planned") return "Planned";
  if (acknowledgement.status === "accepted_risk") return "Accepted risk";
  if (acknowledgement.status === "snoozed") return `Snoozed until ${dateOnly(acknowledgement.snoozeUntil)}`;
  return "";
}

function historyLine(entry: OpportunityAcknowledgementHistoryEntry): string {
  const changed = entry.changes.map((change) => CHANGE_WORDS[change] ?? change).join(", ") || "record";
  const state = entry.status === "snoozed" && entry.snoozeDays
    ? `snoozed ${entry.snoozeDays} days`
    : STATUS_WORDS[entry.status] ?? entry.status;
  const plan = entry.planBoardId ? ", linked to plan" : "";
  return `${absoluteTime(entry.occurredAt)} · ${entry.actor || "Unknown"} changed ${changed}: ${state}${plan}`;
}

export function AcknowledgementFilterSelect({
  value,
  counts,
  onChange,
}: {
  value: OpportunityAcknowledgementFilter;
  counts: OpportunityAcknowledgementCounts | null;
  onChange: (value: OpportunityAcknowledgementFilter) => void;
}) {
  return (
    <label className="select-field">
      <select
        value={value}
        onChange={(event) => onChange(parseAcknowledgementFilter(event.target.value))}
        aria-label="Acknowledgement status"
        title="Planned, accepted-risk, snoozed and plan-linked opportunities are hidden from the open view"
      >
        {ACKNOWLEDGEMENT_FILTERS.map((option) => {
          const key = FILTER_COUNTS[option];
          const count = key && counts ? ` (${counts[key].toLocaleString()})` : "";
          return <option key={option} value={option}>{FILTER_LABELS[option]}{count}</option>;
        })}
      </select>
    </label>
  );
}

export function OpportunityAcknowledgementPanel({
  opportunity,
  canManage,
  currentPlan,
  onUpdated,
}: {
  opportunity: Opportunity;
  canManage: boolean;
  currentPlan: OpportunityCurrentPlan | null;
  onUpdated: (results: OpportunityAcknowledgementResult[]) => void;
}) {
  const acknowledgement = opportunity.acknowledgement;
  const placement = opportunity.planPlacement;
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [noteOpen, setNoteOpen] = useState(false);
  const [draft, setDraft] = useState("");
  const [historyOpen, setHistoryOpen] = useState(false);
  const [history, setHistory] = useState<OpportunityAcknowledgementHistoryEntry[] | null>(null);
  const noteRef = useRef<HTMLTextAreaElement>(null);
  const noteButtonRef = useRef<HTMLButtonElement>(null);
  const baseId = useId();
  const name = opportunity.resourceName || opportunity.title;
  const linked = Boolean(acknowledgement?.planBoardId);
  const planName = currentPlan?.boardName || "current right-sizing plan";
  const isVm = opportunity.resourceType.toLowerCase() === "microsoft.compute/virtualmachines";

  useEffect(() => {
    if (noteOpen) noteRef.current?.focus();
  }, [noteOpen]);

  function loadHistory() {
    setHistory(null);
    api.opportunityAcknowledgement(opportunity.id)
      .then((detail) => setHistory(detail.history))
      .catch((reason: unknown) => setError(errorText(reason)));
  }

  // The save keeps its own error and Retry on this card; a failure here
  // never touches the other findings on the page.
  const saveAction = useAction(async (change: OpportunityAcknowledgementChange, done: string) => {
    setError("");
    setMessage("");
    const result = await api.setOpportunityAcknowledgement({ opportunityId: opportunity.id, ...change });
    onUpdated([result]);
    if (!result.changed) {
      setMessage("No change.");
    } else {
      const hidden = result.acknowledgement?.hidden ? " Leaves the open view on the next refresh." : "";
      setMessage(`${done}${hidden}`);
    }
    if (historyOpen) loadHistory();
  });
  const saving = saveAction.pending;

  function save(change: OpportunityAcknowledgementChange, done: string) {
    void saveAction.run(change, done);
  }

  function openNote() {
    setDraft(acknowledgement?.note ?? "");
    setNoteOpen(true);
  }

  function closeNote() {
    setNoteOpen(false);
    noteButtonRef.current?.focus();
  }

  function saveNote() {
    save({ note: draft }, "Note saved.");
    closeNote();
  }

  function toggleHistory() {
    const next = !historyOpen;
    setHistoryOpen(next);
    if (next) loadHistory();
  }

  let placementText = "";
  if (placement) {
    const decision = placement.decision ? ` (${placement.decision})` : "";
    placementText = linked
      ? `Placed in ${placement.label}${decision}`
      : `Already on ${placement.boardName || planName}: ${placement.label}${decision}`;
  } else if (linked && isVm) {
    placementText = "Not placed on this board yet";
  }
  const status = acknowledgement ? statusLabel(acknowledgement) : "";
  const expiredSnooze = acknowledgement?.snoozeExpired && acknowledgement.status === "none";
  const hasSummary = Boolean(status || expiredSnooze || linked || placementText);

  if (!canManage && !acknowledgement && !placementText) return null;

  return (
    <section className="ack" aria-label={`Acknowledgement for ${name}`}>
      {hasSummary && (
        <div className="ack__summary">
          {status && (
            <span className={`pill ${acknowledgement?.status === "accepted_risk" ? "pill--warning" : "pill--flux"}`}>{status}</span>
          )}
          {expiredSnooze && (
            <span className="pill pill--muted">Snooze ended {dateOnly(acknowledgement?.snoozeUntil ?? null)}</span>
          )}
          {linked && acknowledgement && (acknowledgement.planBoardMissing ? (
            <span className="pill pill--warning">Linked plan board was deleted</span>
          ) : (
            <a
              className="pill pill--flux ack__plan-link"
              href="#/rightsizing"
              onClick={() => rememberBoard(acknowledgement.planBoardId)}
            >
              In plan: {acknowledgement.planBoardName}
            </a>
          ))}
          {placementText && <span className="ack__placement">{placementText}</span>}
        </div>
      )}
      {acknowledgement?.note && !noteOpen && <p className="ack__note">{acknowledgement.note}</p>}
      {acknowledgement?.updatedAt && (
        <p className="ack__audit">
          Updated by {acknowledgement.updatedBy || "unknown"} · {absoluteTime(acknowledgement.updatedAt)}
          {acknowledgement.matchedBy === "resource_family" ? " · carried over from an earlier signal for this resource" : ""}
        </p>
      )}
      {(canManage || acknowledgement) && (
        <div className="ack__controls">
          {canManage && (
            <>
              <select
                className="lifecycle-select"
                value={choiceOf(acknowledgement)}
                disabled={saving}
                onChange={(event) => {
                  const choice = event.target.value as Choice;
                  save(changeFor(choice), choice === "none" ? "Acknowledgement cleared." : "Acknowledged.");
                }}
                aria-label={`Acknowledgement status for ${name}`}
              >
                {CHOICES.map((choice) => <option key={choice.value} value={choice.value}>{choice.label}</option>)}
              </select>
              <button
                ref={noteButtonRef}
                type="button"
                className="button button--ghost"
                aria-expanded={noteOpen}
                aria-controls={`${baseId}-note`}
                disabled={saving}
                onClick={() => (noteOpen ? closeNote() : openNote())}
              >
                {acknowledgement?.note ? "Edit note" : "Add note"}
              </button>
              <button
                type="button"
                className="button button--ghost"
                disabled={saving}
                title="Linked opportunities leave the open view; the plan board itself is not changed"
                onClick={() => (linked
                  ? save({ planAction: "remove" }, "Unlinked from the right-sizing plan.")
                  : save({ planAction: "associate", boardId: currentPlan?.boardId ?? "" }, `Linked to ${planName}.`))}
              >
                {linked ? "Unlink from plan" : `Link to ${planName}`}
              </button>
            </>
          )}
          {acknowledgement && (
            <button
              type="button"
              className="button button--ghost"
              aria-expanded={historyOpen}
              aria-controls={`${baseId}-history`}
              onClick={toggleHistory}
            >
              History
            </button>
          )}
        </div>
      )}
      {noteOpen && (
        <div className="ack__note-editor" id={`${baseId}-note`}>
          <label htmlFor={`${baseId}-note-text`}>Note</label>
          <textarea
            id={`${baseId}-note-text`}
            ref={noteRef}
            value={draft}
            maxLength={2000}
            rows={3}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Escape") {
                event.preventDefault();
                closeNote();
              } else if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
                event.preventDefault();
                saveNote();
              }
            }}
          />
          <div className="ack__note-actions">
            <button type="button" className="button button--secondary" disabled={saving} onClick={saveNote}>Save note</button>
            <button type="button" className="button button--ghost" onClick={closeNote}>Cancel</button>
            <small>Ctrl+Enter saves · Esc cancels</small>
          </div>
        </div>
      )}
      {historyOpen && (
        <div className="ack__history" id={`${baseId}-history`}>
          {history === null ? <span>Loading history…</span> : history.length ? (
            <ol>
              {history.map((entry, index) => (
                <li key={`${entry.occurredAt ?? ""}-${index}`}>
                  {historyLine(entry)}
                  {entry.note ? <q>{entry.note}</q> : null}
                </li>
              ))}
            </ol>
          ) : <span>No changes recorded.</span>}
        </div>
      )}
      <span className="ack__message" role="status" aria-live="polite">{message}</span>
      {error && <span className="ack__error" role="alert">{error}</span>}
      {saveAction.error && (
        <InlineError message={`The acknowledgement was not saved. ${saveAction.error.message}`} error={saveAction.error} onRetry={saveAction.retry} retrying={saving} />
      )}
    </section>
  );
}

export function BulkAcknowledgementBar({
  selectedIds,
  currentPlan,
  onUpdated,
  onClear,
}: {
  selectedIds: string[];
  currentPlan: OpportunityCurrentPlan | null;
  onUpdated: (results: OpportunityAcknowledgementResult[]) => void;
  onClear: () => void;
}) {
  const [choice, setChoice] = useState<Choice>("planned");
  const [message, setMessage] = useState("");
  const count = selectedIds.length;
  const planName = currentPlan?.boardName || "current right-sizing plan";

  const applyAction = useAction(async (change: OpportunityAcknowledgementChange, done: string) => {
    setMessage("");
    const result = await api.setOpportunityAcknowledgements({ opportunityIds: selectedIds, ...change });
    onUpdated(result.items);
    const missing = result.missing.length ? ` ${result.missing.length.toLocaleString()} no longer exist.` : "";
    setMessage(`${done} ${result.updated.toLocaleString()} of ${count.toLocaleString()} changed.${missing}`);
  });
  const saving = applyAction.pending;

  function apply(change: OpportunityAcknowledgementChange, done: string) {
    void applyAction.run(change, done);
  }

  return (
    <div className="ack-bulk" role="region" aria-label="Acknowledge selected opportunities">
      <strong>{count.toLocaleString()} selected</strong>
      <select
        className="lifecycle-select"
        value={choice}
        disabled={saving}
        onChange={(event) => setChoice(event.target.value as Choice)}
        aria-label="Acknowledgement status for selected opportunities"
      >
        {CHOICES.map((item) => <option key={item.value} value={item.value}>{item.label}</option>)}
      </select>
      <button type="button" className="button button--secondary" disabled={saving} onClick={() => apply(changeFor(choice), "Status applied.")}>
        Apply status
      </button>
      <button
        type="button"
        className="button button--ghost"
        disabled={saving}
        onClick={() => apply({ planAction: "associate", boardId: currentPlan?.boardId ?? "" }, `Linked to ${planName}.`)}
      >
        Link to {planName}
      </button>
      <button type="button" className="button button--ghost" disabled={saving} onClick={onClear}>Clear selection</button>
      <span className="ack__message" role="status" aria-live="polite">{message}</span>
      {applyAction.error && (
        <InlineError message={`The bulk acknowledgement was not saved. ${applyAction.error.message}`} error={applyAction.error} onRetry={applyAction.retry} retrying={saving} />
      )}
    </div>
  );
}

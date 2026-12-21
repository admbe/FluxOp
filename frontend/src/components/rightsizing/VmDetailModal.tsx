import { Clock, History, Sparkles, X } from "lucide-react";

import { absoluteTime, currency, relativeTime } from "../../format";
import type { PlanLogEntry, PlanVm, RightsizingPlanBoard } from "../../types";
import { Modal } from "../Ui";
import { WatchPinButton } from "../WatchPin";

import { actionLabel, columnLabel, DECISIONS, SPECIAL_COLUMNS } from "./rightsizingModel";

/** One VM: its evidence, its placement and decision, and its history on this board. */
export function VmDetailModal({ selected, setSelected, board, canEdit, modalTab, setModalTab, openVmHistory, modalBucket, setModalBucket, modalDecision, setModalDecision, modalNote, setModalNote, onAskFlux, askFluxAboutVm, saveModal, savingModal, effectiveBucket, log, vmHistory }: { selected: PlanVm; setSelected: (vm: PlanVm | null) => void; board: RightsizingPlanBoard; canEdit: boolean; modalTab: "details" | "history"; setModalTab: (tab: "details" | "history") => void; openVmHistory: () => void; modalBucket: string; setModalBucket: (value: string) => void; modalDecision: string; setModalDecision: (value: string) => void; modalNote: string; setModalNote: (value: string) => void; onAskFlux: ((question: string) => void) | undefined; askFluxAboutVm: (vm: PlanVm) => void; saveModal: () => void; savingModal: boolean; effectiveBucket: (vm: PlanVm) => string; log: PlanLogEntry[] | null; vmHistory: PlanLogEntry[] }) {
  return (
      <Modal label={`${selected.name} details`} onClose={() => setSelected(null)}>
          <div className="rz-modal__head">
            <div>
              <h2>{selected.name}</h2>
              <p className="muted">{selected.subscriptionName} · {selected.resourceGroup} · {selected.region}</p>
            </div>
            <button className="icon-button" onClick={() => setSelected(null)} aria-label="Close"><X size={16} /></button>
          </div>
          <div className="rz-tabswitch rz-modal__tabs" role="tablist" aria-label="VM detail views">
            <button role="tab" aria-selected={modalTab === "details"} className={modalTab === "details" ? "active" : ""} onClick={() => setModalTab("details")}>Details</button>
            <button role="tab" aria-selected={modalTab === "history"} className={modalTab === "history" ? "active" : ""} onClick={openVmHistory}><History size={12} />History</button>
          </div>
          {modalTab === "details" ? (
            <>
              <dl className="rz-modal__facts">
                <dt>Current SKU</dt><dd>{selected.sku || "—"}</dd>
                <dt>Monthly cost</dt><dd>{selected.estimatedMonthlyCost !== null ? currency(selected.estimatedMonthlyCost) : "—"}</dd>
                <dt>CPU p95</dt><dd>{selected.cpuP95 !== null ? `${selected.cpuP95.toFixed(1)}% over ${selected.windowDays ?? "?"}d (${selected.coveragePercent?.toFixed(0) ?? "?"}% coverage)` : "No telemetry"}</dd>
                <dt>Recommendation</dt><dd>{selected.action !== "none" ? `${actionLabel(selected.action)}${selected.targetSku ? ` → ${selected.targetSku}` : ""}` : "None"}</dd>
                {selected.reason && (<><dt>Evidence</dt><dd>{selected.reason}</dd></>)}
                {selected.estimatedMonthlySaving !== null && (<><dt>Est. saving</dt><dd>{currency(selected.estimatedMonthlySaving)}/mo</dd></>)}
                {board.assignments[selected.vmKey]?.refMonthlyPayg !== null && board.assignments[selected.vmKey]?.refMonthlyPayg !== undefined && (<><dt>Validated baseline</dt><dd>{currency(board.assignments[selected.vmKey].refMonthlyPayg ?? 0)}/mo</dd></>)}
                {board.assignments[selected.vmKey]?.refMonthlyCommitment !== null && board.assignments[selected.vmKey]?.refMonthlyCommitment !== undefined && (<><dt>Modeled commitment</dt><dd>{currency(board.assignments[selected.vmKey].refMonthlyCommitment ?? 0)}/mo</dd></>)}
                {board.assignments[selected.vmKey]?.refMonthlySavings !== null && board.assignments[selected.vmKey]?.refMonthlySavings !== undefined && (<><dt>Modeled plan saving</dt><dd>{currency(board.assignments[selected.vmKey].refMonthlySavings ?? 0)}/mo</dd></>)}
                {board.assignments[selected.vmKey]?.economicsStatus && (<><dt>Valuation status</dt><dd>{board.assignments[selected.vmKey].economicsStatus.replaceAll("-", " ")}</dd></>)}
                {board.assignments[selected.vmKey]?.updatedAt && (
                  <><dt>Last noted</dt><dd>{board.assignments[selected.vmKey].updatedBy || "someone"}, {relativeTime(board.assignments[selected.vmKey].updatedAt)}</dd></>
                )}
              </dl>
              {board.assignments[selected.vmKey]?.note && (
                <div className="rz-rationale">
                  <h3>Flux decision rationale</h3>
                  <p>{board.assignments[selected.vmKey].note}</p>
                </div>
              )}
              {canEdit ? (
                <>
                  <label>Move to bucket
                    <select aria-label="Move virtual machine to bucket" value={modalBucket} onChange={(event) => setModalBucket(event.target.value)}>
                      {SPECIAL_COLUMNS.map((column) => <option key={column.key} value={column.key}>{column.label}</option>)}
                      {board.buckets.map((bucket) => <option key={bucket.bucketKey} value={bucket.bucketKey}>{bucket.sku} — {bucket.region}</option>)}
                    </select>
                  </label>
                  <label>Decision
                    <select value={modalDecision} onChange={(event) => setModalDecision(event.target.value)}>
                      {DECISIONS.map((value) => <option key={value} value={value}>{value}</option>)}
                    </select>
                  </label>
                  <label>Note
                    <textarea value={modalNote} onChange={(event) => setModalNote(event.target.value)} maxLength={2000} placeholder="Why this placement?" />
                  </label>
                  <div className="rz-modal__actions">
                    {onAskFlux && (
                      <button
                        className="button button--secondary rz-modal__askflux"
                        onClick={() => { askFluxAboutVm(selected); }}
                        title="Ask Flux Intelligence to assess this VM and its placement"
                      >
                        <Sparkles size={14} />Ask Flux
                      </button>
                    )}
                    <WatchPinButton vmId={selected.vmKey} name={selected.name} />
                    <button className="button button--secondary" onClick={() => setSelected(null)}>Cancel</button>
                    <button className="button" onClick={saveModal} disabled={savingModal}>{savingModal ? "Saving…" : "Save decision"}</button>
                  </div>
                </>
              ) : (
                <>
                  <p className="muted">
                    Placement: {columnLabel(effectiveBucket(selected), board.buckets)}
                    {board.assignments[selected.vmKey]?.note ? ` — ${board.assignments[selected.vmKey].note}` : ""}
                  </p>
                  {onAskFlux && (
                    <div className="rz-modal__actions">
                      <button
                        className="button button--secondary"
                        onClick={() => { askFluxAboutVm(selected); }}
                        title="Ask Flux Intelligence to assess this VM and its placement"
                      >
                        <Sparkles size={14} />Ask Flux
                      </button>
                    </div>
                  )}
                </>
              )}
            </>
          ) : (
            <div className="rz-modal__history">
              {log === null && <p className="muted">Loading…</p>}
              {log !== null && vmHistory.length === 0 && <p className="muted">No decisions logged for this VM yet.</p>}
              {vmHistory.map((entry, index) => (
                <div className="rz-history-entry" key={index}>
                  <span className="rz-history-entry__when"><Clock size={11} />{entry.ts ? absoluteTime(entry.ts) : "—"}</span>
                  <span>{entry.actor || "—"} moved it {entry.fromLabel ? columnLabel(entry.fromLabel, board.buckets) : "—"} → {entry.toLabel ? columnLabel(entry.toLabel, board.buckets) : "—"}{entry.decision ? `, marked ${entry.decision}` : ""}</span>
                  {entry.note && <p className="rz-history-entry__note">{entry.note}</p>}
                </div>
              ))}
            </div>
          )}
      </Modal>
  );
}

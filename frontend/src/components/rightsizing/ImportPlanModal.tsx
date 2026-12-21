import { X } from "lucide-react";

import type { RightsizingBoard, RightsizingImportPreview, RightsizingPlanBoard } from "../../types";
import { Modal } from "../Ui";

import type { ImportTarget } from "./rightsizingModel";

/** Import a plan file: pick the target board, preview the diff (a dry run), then apply. */
export function ImportPlanModal({ board, boards, importFileName, importPreview, setImportPreview, importTarget, setImportTarget, importTargetBoardId, setImportTargetBoardId, importNewBoardName, setImportNewBoardName, importBusy, runImportPreview, applyImport, closeImportFlow }: { board: RightsizingPlanBoard; boards: RightsizingBoard[] | null; importFileName: string; importPreview: RightsizingImportPreview | null; setImportPreview: (preview: RightsizingImportPreview | null) => void; importTarget: ImportTarget; setImportTarget: (target: ImportTarget) => void; importTargetBoardId: string; setImportTargetBoardId: (id: string) => void; importNewBoardName: string; setImportNewBoardName: (name: string) => void; importBusy: boolean; runImportPreview: () => void; applyImport: () => void; closeImportFlow: () => void }) {
  return (
      <Modal label="Import plan" onClose={closeImportFlow} className="rz-modal--import">
          <div className="rz-modal__head">
            <div><h2>Import {importFileName}</h2><p className="muted">Preview what this file would change before applying it.</p></div>
            <button className="icon-button" onClick={closeImportFlow} aria-label="Close"><X size={16} /></button>
          </div>

          {!importPreview ? (
            <>
              <div className="rz-import-target" role="radiogroup" aria-label="Import target">
                <label className="rz-import-target__option">
                  <input type="radio" checked={importTarget === "current"} onChange={() => setImportTarget("current")} />
                  Current board ({board.boardName})
                </label>
                <label className="rz-import-target__option">
                  <input type="radio" checked={importTarget === "existing"} onChange={() => setImportTarget("existing")} />
                  Another existing board
                  {importTarget === "existing" && (
                    <select value={importTargetBoardId} onChange={(event) => setImportTargetBoardId(event.target.value)}>
                      {(boards ?? []).map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
                    </select>
                  )}
                </label>
                <label className="rz-import-target__option">
                  <input type="radio" checked={importTarget === "new"} onChange={() => setImportTarget("new")} />
                  A new board
                  {importTarget === "new" && (
                    <input value={importNewBoardName} onChange={(event) => setImportNewBoardName(event.target.value)} placeholder="Board name" />
                  )}
                </label>
              </div>
              <div className="rz-modal__actions">
                <button className="button button--secondary" onClick={closeImportFlow}>Cancel</button>
                <button
                  className="button"
                  onClick={runImportPreview}
                  disabled={importBusy || (importTarget === "new" && !importNewBoardName.trim()) || (importTarget === "existing" && !importTargetBoardId)}
                >
                  {importBusy ? "Comparing…" : "Preview changes"}
                </button>
              </div>
            </>
          ) : (
            <>
              <div className="rz-import-summary">
                <span><strong>{importPreview.buckets.added.length}</strong> bucket{importPreview.buckets.added.length === 1 ? "" : "s"} added</span>
                <span><strong>{importPreview.buckets.changed.length}</strong> changed</span>
                <span><strong>{importPreview.buckets.unchanged}</strong> unchanged</span>
                {importPreview.buckets.skipped > 0 && <span><strong>{importPreview.buckets.skipped}</strong> skipped</span>}
              </div>
              <div className="rz-import-summary">
                <span><strong>{importPreview.assignments.added.length}</strong> placement{importPreview.assignments.added.length === 1 ? "" : "s"} added</span>
                <span><strong>{importPreview.assignments.changed.length}</strong> changed</span>
                <span><strong>{importPreview.assignments.unchanged}</strong> unchanged</span>
              </div>
              {importPreview.unmatched > 0 && (
                <p className="inline-alert inline-alert--error">
                  {importPreview.unmatched} VM{importPreview.unmatched === 1 ? "" : "s"} in the file did not match live inventory by name and will be preserved as historical only.
                </p>
              )}
              <div className="rz-import-diff">
                {importPreview.buckets.added.map((entry) => (
                  <div className="rz-import-diff__row rz-import-diff__row--add" key={`bucket-add-${entry.region}-${entry.sku}`}>
                    <span className="rz-diff-tag rz-diff-tag--add">New bucket</span>{entry.label}
                  </div>
                ))}
                {importPreview.buckets.changed.map((entry) => (
                  <div className="rz-import-diff__row rz-import-diff__row--change" key={`bucket-change-${entry.region}-${entry.sku}`}>
                    <span className="rz-diff-tag rz-diff-tag--change">Bucket change</span>
                    {entry.label}: {entry.fields?.map((f) => `${f.field} ${f.before ?? "—"} → ${f.after ?? "—"}`).join(", ")}
                  </div>
                ))}
                {importPreview.assignments.added.map((entry) => (
                  <div className="rz-import-diff__row rz-import-diff__row--add" key={`assign-add-${entry.vmKey}`}>
                    <span className="rz-diff-tag rz-diff-tag--add">New placement</span>
                    {entry.vmName || entry.vmKey} → {entry.bucketLabel}
                    {!entry.resolved && <em className="rz-diff-note"> (not matched to live inventory)</em>}
                  </div>
                ))}
                {importPreview.assignments.changed.map((entry) => (
                  <div className="rz-import-diff__row rz-import-diff__row--change" key={`assign-change-${entry.vmKey}`}>
                    <span className="rz-diff-tag rz-diff-tag--change">Placement change</span>
                    {entry.vmName || entry.vmKey}: {entry.before.bucketLabel} → {entry.after.bucketLabel}
                    {entry.before.note !== entry.after.note && <em className="rz-diff-note"> · note updated</em>}
                    {entry.before.decision !== entry.after.decision && <em className="rz-diff-note"> · decision {entry.before.decision || "—"} → {entry.after.decision || "—"}</em>}
                  </div>
                ))}
                {!importPreview.buckets.added.length && !importPreview.buckets.changed.length
                  && !importPreview.assignments.added.length && !importPreview.assignments.changed.length && (
                  <p className="muted">This file matches the target board exactly — nothing would change.</p>
                )}
              </div>
              <p className="muted rz-import-log-note">
                {importPreview.logEntriesIncoming} imported log entr{importPreview.logEntriesIncoming === 1 ? "y" : "ies"} would replace {importPreview.logEntriesReplaced} currently on this board.
              </p>
              <div className="rz-modal__actions">
                <button className="button button--secondary" onClick={() => setImportPreview(null)} disabled={importBusy}>Back</button>
                <button className="button" onClick={applyImport} disabled={importBusy}>
                  {importBusy ? "Applying…" : "Apply import"}
                </button>
              </div>
            </>
          )}
      </Modal>
  );
}

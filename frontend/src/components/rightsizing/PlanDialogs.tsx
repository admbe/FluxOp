import { Copy, Pencil, Plus, Sparkles, Star, Trash2, X } from "lucide-react";

import type { RightsizingBoard } from "../../types";
import { Modal } from "../Ui";

import type { BoardFormState, BucketFormState } from "./rightsizingModel";

/** Create a region + SKU commitment bucket, or edit one's strategy and reference figures. */
export function BucketFormModal({ bucketForm, setBucketForm, saveBucketForm, savingBucket }: { bucketForm: BucketFormState; setBucketForm: (form: BucketFormState | null) => void; saveBucketForm: () => void; savingBucket: boolean }) {
  return (
      <Modal label={bucketForm.mode === "new" ? "New bucket" : "Edit bucket"} onClose={() => setBucketForm(null)}>
          <div className="rz-modal__head">
            <div>
              <h2>{bucketForm.mode === "new" ? "New commitment bucket" : `${bucketForm.sku} — ${bucketForm.region}`}</h2>
              <p className="muted">{bucketForm.mode === "new" ? "One bucket per region and SKU pair." : "Region and SKU are fixed once a bucket exists."}</p>
            </div>
            <button className="icon-button" onClick={() => setBucketForm(null)} aria-label="Close"><X size={16} /></button>
          </div>
          {bucketForm.mode === "new" ? (
            <>
              <label>Region<input value={bucketForm.region} onChange={(event) => setBucketForm({ ...bucketForm, region: event.target.value })} placeholder="westus3" /></label>
              <label>SKU<input value={bucketForm.sku} onChange={(event) => setBucketForm({ ...bucketForm, sku: event.target.value })} placeholder="Standard_D4s_v5" /></label>
            </>
          ) : null}
          <label>Strategy
            <select value={bucketForm.strategy} onChange={(event) => setBucketForm({ ...bucketForm, strategy: event.target.value })}>
              <option>1-year reservation</option>
              <option>3-year reservation</option>
              <option>Savings plan</option>
              <option>Keep on demand</option>
            </select>
          </label>
          <div className="rz-form-grid">
            <label>Planned quantity<input value={bucketForm.refQuantity} onChange={(event) => setBucketForm({ ...bucketForm, refQuantity: event.target.value })} inputMode="numeric" placeholder="Optional" /></label>
            <label>Monthly savings<input value={bucketForm.refMonthlySavings} onChange={(event) => setBucketForm({ ...bucketForm, refMonthlySavings: event.target.value })} inputMode="decimal" placeholder="0.00" /></label>
            <label>Pay-as-you-go baseline<input value={bucketForm.refMonthlyPayg} onChange={(event) => setBucketForm({ ...bucketForm, refMonthlyPayg: event.target.value })} inputMode="decimal" placeholder="Optional" /></label>
            <label>1-year RI monthly<input value={bucketForm.refMonthlyRi1y} onChange={(event) => setBucketForm({ ...bucketForm, refMonthlyRi1y: event.target.value })} inputMode="decimal" placeholder="Optional" /></label>
            <label>1-year RI upfront<input value={bucketForm.refRi1yUpfront} onChange={(event) => setBucketForm({ ...bucketForm, refRi1yUpfront: event.target.value })} inputMode="decimal" placeholder="Optional" /></label>
            <label>1-year savings plan monthly<input value={bucketForm.refMonthlySp1y} onChange={(event) => setBucketForm({ ...bucketForm, refMonthlySp1y: event.target.value })} inputMode="decimal" placeholder="Optional" /></label>
          </div>
          <label>Existing reservation check<input value={bucketForm.refReservationCheck} onChange={(event) => setBucketForm({ ...bucketForm, refReservationCheck: event.target.value })} placeholder="Optional" /></label>
          <label>Note<textarea value={bucketForm.note} onChange={(event) => setBucketForm({ ...bucketForm, note: event.target.value })} maxLength={2000} placeholder="Why this bucket, this strategy?" /></label>
          <div className="rz-modal__actions">
            <button className="button button--secondary" onClick={() => setBucketForm(null)}>Cancel</button>
            <button
              className="button"
              onClick={saveBucketForm}
              disabled={savingBucket || !bucketForm.region.trim() || !bucketForm.sku.trim()}
            >
              {savingBucket ? "Saving…" : bucketForm.mode === "new" ? "Create bucket" : "Save changes"}
            </button>
          </div>
      </Modal>
  );
}

/** List boards; make one primary, copy the Flux proposal, rename or delete the rest. */
export function BoardManagerModal({ boards, setBoardManagerOpen, copyProposal, boardBusy, setPrimaryBoard, setBoardForm, setConfirmDeleteBoard }: { boards: RightsizingBoard[] | null; setBoardManagerOpen: (open: boolean) => void; copyProposal: (board: RightsizingBoard) => void; boardBusy: boolean; setPrimaryBoard: (board: RightsizingBoard) => void; setBoardForm: (form: BoardFormState) => void; setConfirmDeleteBoard: (board: RightsizingBoard) => void }) {
  return (
      <Modal label="Manage boards" onClose={() => setBoardManagerOpen(false)} className="rz-modal--boards">
          <div className="rz-modal__head">
            <div><h2>Manage boards</h2><p className="muted">Separate boards for separate plans — a migration wave, a team's proposal, a scratch exploration. Only the primary board counts toward the fiscal outlook.</p></div>
            <button className="icon-button" onClick={() => setBoardManagerOpen(false)} aria-label="Close"><X size={16} /></button>
          </div>
          <div className="rz-board-list">
            {(boards ?? []).map((item) => (
              <div className="rz-board-row" key={item.id}>
                <div className="rz-board-row__name">
                  <strong>{item.name}</strong>
                  {item.isPrimary && <span className="rz-primary-pill"><Star size={11} />Primary</span>}
                  {item.createdBy === "flux" && <span className="rz-primary-pill"><Sparkles size={11} />System proposal</span>}
                  <small>{item.bucketCount} bucket{item.bucketCount === 1 ? "" : "s"} · {item.assignedCount} planned</small>
                  {item.description && <small className="muted">{item.description}</small>}
                </div>
                <div className="rz-board-row__actions">
                  {item.createdBy === "flux" ? (
                    <button className="button--ghost button" onClick={() => copyProposal(item)} disabled={boardBusy}>
                      <Copy size={13} />Copy
                    </button>
                  ) : !item.isPrimary && (
                    <button className="button--ghost button" onClick={() => setPrimaryBoard(item)} disabled={boardBusy} title="Make this the primary board">
                      <Star size={13} />Make primary
                    </button>
                  )}
                  {item.createdBy !== "flux" && (
                    <>
                      <button className="icon-button" onClick={() => setBoardForm({ mode: "edit", id: item.id, name: item.name, description: item.description })} aria-label={`Rename ${item.name}`}>
                        <Pencil size={14} />
                      </button>
                      <button
                        className="icon-button"
                        onClick={() => setConfirmDeleteBoard(item)}
                        disabled={item.isPrimary}
                        title={item.isPrimary ? "Set another board as primary before deleting this one" : "Delete this board"}
                        aria-label={`Delete ${item.name}`}
                      >
                        <Trash2 size={14} />
                      </button>
                    </>
                  )}
                </div>
              </div>
            ))}
          </div>
          <div className="rz-modal__actions">
            <button className="button button--secondary" onClick={() => setBoardForm({ mode: "new", name: "", description: "" })}>
              <Plus size={14} />New board
            </button>
          </div>
      </Modal>
  );
}

/** Name (or rename) a board. */
export function BoardFormModal({ boardForm, setBoardForm, saveBoardForm, boardBusy }: { boardForm: BoardFormState; setBoardForm: (form: BoardFormState | null) => void; saveBoardForm: () => void; boardBusy: boolean }) {
  return (
      <Modal label={boardForm.mode === "new" ? "New board" : "Rename board"} onClose={() => setBoardForm(null)}>
          <div className="rz-modal__head">
            <h2>{boardForm.mode === "new" ? "New board" : "Rename board"}</h2>
            <button className="icon-button" onClick={() => setBoardForm(null)} aria-label="Close"><X size={16} /></button>
          </div>
          <label>Name<input value={boardForm.name} onChange={(event) => setBoardForm({ ...boardForm, name: event.target.value })} placeholder="Q3 migration candidates" autoFocus /></label>
          <label>Description (optional)<textarea value={boardForm.description} onChange={(event) => setBoardForm({ ...boardForm, description: event.target.value })} maxLength={500} placeholder="What is this board for?" /></label>
          <div className="rz-modal__actions">
            <button className="button button--secondary" onClick={() => setBoardForm(null)}>Cancel</button>
            <button className="button" onClick={saveBoardForm} disabled={boardBusy || !boardForm.name.trim()}>
              {boardBusy ? "Saving…" : boardForm.mode === "new" ? "Create board" : "Save name"}
            </button>
          </div>
      </Modal>
  );
}

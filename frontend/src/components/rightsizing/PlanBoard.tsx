import { Cpu, Trash2 } from "lucide-react";
import type { Dispatch, SetStateAction } from "react";

import { absoluteTime, currency, relativeTime } from "../../format";
import type { PlanBucket, PlanLogEntry, PlanVm, RightsizingPlanBoard } from "../../types";
import { Card } from "../Ui";

import {
  actionLabel, bucketToForm, columnLabel, SPECIAL_COLUMNS, strategyClass, type BucketFormState,
} from "./rightsizingModel";

/** The kanban board: one column per special lane and per bucket; drag or open a card to move it. */
export function PlanBoardColumns({ columns, byColumn, board, canEdit, dragOver, setDragOver, effectiveBucket, move, setBucketForm, requestDeleteBucket, openVm }: { columns: { key: string; bucket?: PlanBucket }[]; byColumn: Map<string, PlanVm[]>; board: RightsizingPlanBoard; canEdit: boolean; dragOver: string; setDragOver: Dispatch<SetStateAction<string>>; effectiveBucket: (vm: PlanVm) => string; move: (vm: PlanVm, bucketKey: string) => void; setBucketForm: (form: BucketFormState) => void; requestDeleteBucket: (bucket: PlanBucket) => void; openVm: (vm: PlanVm) => void }) {
  return (
      <div className="rz-board" role="list" aria-label="Plan board">
        {columns.map(({ key, bucket }) => {
          const special = SPECIAL_COLUMNS.find((column) => column.key === key);
          const members = byColumn.get(key) ?? [];
          const memberSavings = members.reduce((sum, vm) => sum + (vm.estimatedMonthlySaving ?? 0), 0);
          return (
            <section
              key={key}
              className={`rz-col ${special?.cls ?? ""} ${dragOver === key ? "rz-col--dragover" : ""}`}
              onDragOver={(event) => { if (canEdit) { event.preventDefault(); setDragOver(key); } }}
              onDragLeave={() => setDragOver((current) => (current === key ? "" : current))}
              onDrop={(event) => {
                event.preventDefault();
                setDragOver("");
                const vmKey = event.dataTransfer.getData("text/plain");
                const vm = board.vms.find((item) => item.vmKey === vmKey);
                if (vm && effectiveBucket(vm) !== key) move(vm, key);
              }}
            >
              <header
                className={`rz-col__head ${bucket && canEdit ? "rz-col__head--editable" : ""}`}
                onClick={() => bucket && canEdit && setBucketForm(bucketToForm(bucket))}
                title={bucket && canEdit ? "Click to edit this bucket" : undefined}
              >
                <div className="rz-col__title">
                  <strong>{special ? special.label : `${bucket?.sku}`}</strong>
                  <span
                    className={`rz-count${bucket?.refQuantity && members.length > bucket.refQuantity ? " rz-count--over" : ""}`}
                    title={bucket?.refQuantity && members.length > bucket.refQuantity ? "More members than the planned commitment quantity" : undefined}
                  >
                    {members.length}{bucket?.refQuantity ? ` / ${bucket.refQuantity}` : ""}
                  </span>
                </div>
                {special && <small>{special.hint}</small>}
                {bucket && (
                  <>
                    <small>
                      {bucket.region}
                      {bucket.source === "import" && <span className="rz-source-pill" title="Created by a plan import">imported</span>}
                    </small>
                    {bucket.strategy && <span className={`rz-chip ${strategyClass(bucket.strategy)}`}>{bucket.strategy}</span>}
                    <div className="rz-col__fin">
                      {bucket.refMonthlySavings !== null && <span>Saves {currency(bucket.refMonthlySavings)}/mo</span>}
                      {bucket.refMonthlyRi1y !== null && <span>RI {currency(bucket.refMonthlyRi1y)}/mo</span>}
                      {bucket.refRi1yUpfront !== null && <span>Upfront {currency(bucket.refRi1yUpfront)}</span>}
                      {memberSavings > 0 && <span title="Sum of governed per-VM saving estimates for members">Evidence {currency(memberSavings)}/mo</span>}
                    </div>
                    {bucket.note && <p className="rz-col__note" title={bucket.note}>{bucket.note}</p>}
                    {canEdit && (
                      <button
                        className="icon-button rz-col__remove"
                        onClick={(event) => { event.stopPropagation(); requestDeleteBucket(bucket); }}
                        aria-label={`Remove bucket ${bucket.sku} ${bucket.region}`}
                      >
                        <Trash2 size={13} />
                      </button>
                    )}
                  </>
                )}
              </header>
              <div className="rz-col__body" role="list" aria-label={`${columnLabel(key, board.buckets)} members`}>
                {members.map((vm) => (
                  <button
                    key={vm.vmKey}
                    className="rz-card"
                    draggable={canEdit}
                    aria-grabbed={canEdit ? undefined : false}
                    title={canEdit ? `${vm.name} — drag to move, or open for the Move-to selector` : vm.name}
                    onDragStart={(event) => event.dataTransfer.setData("text/plain", vm.vmKey)}
                    onClick={() => openVm(vm)}
                  >
                    <span className="rz-card__name">{vm.name}</span>
                    <span className="rz-card__meta">{vm.sku || "unknown SKU"} · {vm.region}</span>
                    <span className="rz-card__badges">
                      {vm.action !== "none" && <em className={`rz-badge rz-badge--${vm.action}`}>{actionLabel(vm.action)}</em>}
                      {vm.cpuP95 !== null && <em className="rz-badge rz-badge--cpu"><Cpu size={10} /> p95 {vm.cpuP95.toFixed(1)}%</em>}
                      {vm.noData && <em className="rz-badge rz-badge--nodata">no telemetry</em>}
                      {board.assignments[vm.vmKey]?.note && <em className="rz-badge rz-badge--note">note</em>}
                    </span>
                  </button>
                ))}
                {!members.length && <p className="rz-empty">Drop VMs here</p>}
              </div>
            </section>
          );
        })}
      </div>
  );
}

/** Every move, decision and note on the board, newest first. */
export function PlanDecisionLog({ board, log, logLimit, loadMoreLog }: { board: RightsizingPlanBoard; log: PlanLogEntry[] | null; logLimit: number; loadMoreLog: () => void }) {
  return (
      <Card className="rz-log">
        <div className="section-heading"><div><h2>Decision log</h2><p>Every move, decision, and note on "{board.boardName}" — including entries imported from the standalone planning board.</p></div></div>
        {log === null && <p className="muted">Loading…</p>}
        {log !== null && !log.length && <p className="muted">No decisions logged yet.</p>}
        {log !== null && log.length > 0 && (
          <div className="rz-log__table">
            <div className="rz-log__row rz-log__row--head"><span>When</span><span>Who</span><span>VM</span><span>Move</span><span>Decision</span><span>Note</span></div>
            {log.map((entry, index) => (
              <div className="rz-log__row" key={index}>
                <span title={entry.ts ? absoluteTime(entry.ts) : ""}>{entry.ts ? relativeTime(entry.ts) : "—"}</span>
                <span>{entry.actor || "—"}</span>
                <span>{entry.vmName || "—"}</span>
                <span>{entry.fromLabel ? columnLabel(entry.fromLabel, board.buckets) : "—"} → {entry.toLabel ? columnLabel(entry.toLabel, board.buckets) : "—"}</span>
                <span>{entry.decision || "—"}</span>
                <span className="rz-log__note">{entry.note || ""}</span>
              </div>
            ))}
          </div>
        )}
        {log !== null && log.length >= logLimit && (
          <button className="button button--secondary rz-log__more" onClick={loadMoreLog}>Load more</button>
        )}
      </Card>
  );
}

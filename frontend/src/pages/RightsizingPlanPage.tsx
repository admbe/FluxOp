import {
  Archive, ClipboardList, Copy, Download, LayoutGrid, Maximize2, Minimize2,
  Plus, Settings2, Sparkles, Star, Upload, X,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { api, ApiError } from "../api";
import { Card, ConfirmDialog, ErrorPanel, Loading, PageHeader } from "../components/Ui";
import { ImportPlanModal } from "../components/rightsizing/ImportPlanModal";
import { PlanBoardColumns, PlanDecisionLog } from "../components/rightsizing/PlanBoard";
import { BoardFormModal, BoardManagerModal, BucketFormModal } from "../components/rightsizing/PlanDialogs";
import { VmDetailModal } from "../components/rightsizing/VmDetailModal";
import {
  actionLabel, BLANK_BUCKET_FORM, buildPlanExport, columnLabel, NODATA, SPECIAL_COLUMNS, toNumberOrNull, UNASSIGNED,
  type BoardFormState, type BucketFormState, type ImportTarget,
} from "../components/rightsizing/rightsizingModel";
import { currency } from "../format";
import { useDialogFocus } from "../hooks/useDialog";
import { ACTIVE_BOARD_STORAGE_KEY } from "../rightsizingBoardStorage";
import type {
  PlanBucket, PlanLogEntry, PlanVm, RightsizingBoard,
  RightsizingImportPreview, RightsizingPlanBoard,
} from "../types";


export function RightsizingPlanPage({
  canManage,
  onAskFlux,
}: {
  canManage: boolean;
  onAskFlux?: (question: string) => void;
}) {
  const [boards, setBoards] = useState<RightsizingBoard[] | null>(null);
  const [activeBoardId, setActiveBoardId] = useState(() => {
    try {
      return window.localStorage.getItem(ACTIVE_BOARD_STORAGE_KEY) ?? "";
    } catch {
      return "";
    }
  });
  const [board, setBoard] = useState<RightsizingPlanBoard | null>(null);
  const [error, setError] = useState("");
  const [boardRequestId, setBoardRequestId] = useState<string | null>(null);
  const [boardLoading, setBoardLoading] = useState(true);
  const [notice, setNotice] = useState("");
  const [tab, setTab] = useState<"board" | "log">("board");
  const [log, setLog] = useState<PlanLogEntry[] | null>(null);
  const [logLimit, setLogLimit] = useState(250);
  const [search, setSearch] = useState("");
  const [subscription, setSubscription] = useState("");
  const [action, setAction] = useState("");
  const [selected, setSelected] = useState<PlanVm | null>(null);
  const [modalTab, setModalTab] = useState<"details" | "history">("details");
  const [modalBucket, setModalBucket] = useState("");
  const [modalDecision, setModalDecision] = useState("Pending");
  const [modalNote, setModalNote] = useState("");
  const [savingModal, setSavingModal] = useState(false);
  const [bucketForm, setBucketForm] = useState<BucketFormState | null>(null);
  const [savingBucket, setSavingBucket] = useState(false);
  const [confirmDeleteBucket, setConfirmDeleteBucket] = useState<PlanBucket | null>(null);
  const [deletingBucket, setDeletingBucket] = useState(false);
  const [dragOver, setDragOver] = useState("");
  const [showImported, setShowImported] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const importInputRef = useRef<HTMLInputElement>(null);

  // Board management
  const [boardManagerOpen, setBoardManagerOpen] = useState(false);
  const [boardForm, setBoardForm] = useState<BoardFormState | null>(null);
  const [boardBusy, setBoardBusy] = useState(false);
  const [confirmDeleteBoard, setConfirmDeleteBoard] = useState<RightsizingBoard | null>(null);

  // Import: file -> target picker -> dry-run preview -> apply
  const [importPayload, setImportPayload] = useState<Record<string, unknown> | null>(null);
  const [importFileName, setImportFileName] = useState("");
  const [importTarget, setImportTarget] = useState<ImportTarget>("current");
  const [importTargetBoardId, setImportTargetBoardId] = useState("");
  const [importNewBoardName, setImportNewBoardName] = useState("");
  const [importPreview, setImportPreview] = useState<RightsizingImportPreview | null>(null);
  const [importBusy, setImportBusy] = useState(false);

  // The expanded board covers the whole window, so it behaves like every other
  // overlay (hooks/useDialog): Tab stays inside it, Escape exits only when no
  // dialog is open on top of it, and focus returns to the Expand button.
  const expandedRef = useDialogFocus<HTMLDivElement>(() => setExpanded(false), { active: expanded });
  useEffect(() => {
    if (!expanded) return;
    // The overlay owns scrolling while expanded; lock the page behind it.
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.body.style.overflow = previousOverflow;
    };
  }, [expanded]);

  const loadBoards = useCallback(() => {
    api.rightsizingBoards().then((value) => setBoards(value.boards)).catch((e: unknown) => {
      const msg = e instanceof Error ? e.message : String(e ?? "Unknown error");
      setError(`Rightsizing boards unavailable: ${msg}`);
      void api.postClientError("rightsizing-boards", e);
    });
  }, []);
  useEffect(loadBoards, [loadBoards]);

  const load = useCallback(() => {
    setBoardLoading(true);
    api.rightsizingPlan(activeBoardId)
      .then((value) => {
        setBoard(value);
        setError("");
        setBoardRequestId(null);
        // A blank id resolves server-side to the primary board; adopt the
        // resolved id so the switcher and persisted choice reflect reality.
        if (value.boardId && value.boardId !== activeBoardId) {
          setActiveBoardId(value.boardId);
        }
      })
      .catch((reason) => {
        setError(reason instanceof Error ? reason.message : "The right-sizing plan could not load.");
        setBoardRequestId(reason instanceof ApiError ? reason.requestId : null);
      })
      .finally(() => setBoardLoading(false));
  }, [activeBoardId]);
  useEffect(load, [load]);

  useEffect(() => {
    try {
      if (activeBoardId) window.localStorage.setItem(ACTIVE_BOARD_STORAGE_KEY, activeBoardId);
    } catch {
      // Private browsing or storage disabled: the board still loads, it
      // just won't be remembered next visit.
    }
  }, [activeBoardId]);

  // A board switch invalidates any cached decision log and VM selection.
  function switchBoard(nextBoardId: string) {
    setActiveBoardId(nextBoardId);
    setBoard(null);
    setLog(null);
    setSelected(null);
    setTab("board");
  }

  function ensureLogLoaded(limit = logLimit) {
    api.rightsizingPlanLog(activeBoardId, limit)
      .then((value) => setLog(value.entries))
      .catch(() => setLog([]));
  }
  useEffect(() => {
    if (tab === "log" && log === null) ensureLogLoaded();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab, log, activeBoardId]);

  function loadMoreLog() {
    const next = logLimit + 250;
    setLogLimit(next);
    ensureLogLoaded(next);
  }

  const vmHistory = useMemo(() => {
    if (!selected || !log) return [];
    return log.filter((entry) => entry.vmKey === selected.vmKey);
  }, [selected, log]);

  function openVmHistory() {
    setModalTab("history");
    if (log === null) ensureLogLoaded();
  }

  async function importPlanFile(file: File) {
    setError("");
    try {
      const payload = JSON.parse(await file.text()) as Record<string, unknown>;
      if (!payload || typeof payload !== "object" || !payload.assignments) {
        throw new Error(
          "This file does not look like a plan export: an 'assignments' section is required.",
        );
      }
      setImportPayload(payload);
      setImportFileName(file.name);
      setImportTarget("current");
      setImportTargetBoardId(activeBoardId);
      setImportNewBoardName(file.name.replace(/\.json$/i, "") || "Imported board");
      setImportPreview(null);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "The plan file could not be read.");
    } finally {
      if (importInputRef.current) importInputRef.current.value = "";
    }
  }

  function closeImportFlow() {
    setImportPayload(null);
    setImportPreview(null);
    setImportBusy(false);
  }

  function importOptions(dryRun: boolean) {
    if (importTarget === "new") {
      return { newBoardName: importNewBoardName.trim(), dryRun };
    }
    if (importTarget === "existing") {
      return { boardId: importTargetBoardId, dryRun };
    }
    return { boardId: activeBoardId, dryRun };
  }

  function runImportPreview() {
    if (!importPayload) return;
    setImportBusy(true);
    setError("");
    api.importRightsizingPlan(importPayload, importOptions(true))
      .then((result) => setImportPreview(result as RightsizingImportPreview))
      .catch((reason) => setError(reason instanceof Error ? reason.message : "The plan could not be previewed."))
      .finally(() => setImportBusy(false));
  }

  function applyImport() {
    if (!importPayload) return;
    setImportBusy(true);
    setError("");
    api.importRightsizingPlan(importPayload, importOptions(false))
      .then((report) => {
        if (report.dryRun) return;
        let message =
          `Imported ${report.bucketsImported} bucket${report.bucketsImported === 1 ? "" : "s"} and `
          + `${report.assignmentsImported} placement${report.assignmentsImported === 1 ? "" : "s"} `
          + `(${report.matched} matched to live inventory, ${report.unmatched} preserved as historical), `
          + `plus ${report.logImported} log entries.`;
        if (report.matched === 0 && report.unmatched > 0) {
          const fileNames = (report.unmatchedSamples ?? []).join(", ");
          const inventoryNames = (report.inventorySample ?? []).join(", ");
          message +=
            ` No file names matched the ${report.inventoryVmCount ?? "known"} inventory VMs.`
            + (fileNames ? ` File examples: ${fileNames}.` : "")
            + (inventoryNames ? ` Inventory examples: ${inventoryNames}.` : "");
        }
        setNotice(message);
        closeImportFlow();
        loadBoards();
        if (report.boardId !== activeBoardId) {
          switchBoard(report.boardId);
        } else {
          setLog(null);
          load();
        }
      })
      .catch((reason) => setError(reason instanceof Error ? reason.message : "The plan could not be imported."))
      .finally(() => setImportBusy(false));
  }

  function askFluxAboutVm(vm: PlanVm) {
    if (!onAskFlux || !board) return;
    const assignment = board.assignments[vm.vmKey];
    const column = columnLabel(effectiveBucket(vm), board.buckets);
    const decision = assignment?.decision || "Pending";
    const note = assignment?.note || "";
    setSelected(null);
    onAskFlux(
      `Perform a deep right-sizing review of the virtual machine "${vm.name}" `
      + `(resource ID ${vm.vmKey}, subscription ${vm.subscriptionName}). `
      + `It currently sits in the "${column}" column of the "${board.boardName}" purchase plan with `
      + `decision "${decision}"`
      + (note ? ` and note "${note}"` : "")
      + ". Retrieve its governed evidence dossier and assess: historical CPU, "
      + "memory, disk, and network utilization and their coverage windows; "
      + "visible usage patterns or seasonality in the trends; current SKU "
      + "versus the recommended target and their retail prices in this VM's "
      + "region; existing reservation or savings-plan coverage of its "
      + "charges and how a resize would interact with it; performance risk "
      + "of the change; estimated monthly and annual savings; and the "
      + "governed confidence with its factors. Conclude whether the plan "
      + "placement is right, wrong, or premature, citing the specific "
      + "evidence, and state what additional evidence would raise "
      + "confidence. Note anything the dossier cannot see, such as "
      + "application dependencies or resiliency requirements.",
    );
  }

  async function exportPlan() {
    if (!board) return;
    try {
      const fullLog = (await api.rightsizingPlanLog(activeBoardId, 2000)).entries;
      const payload = buildPlanExport(board, fullLog);
      const blob = new Blob([JSON.stringify(payload, null, 1)], { type: "application/json" });
      const link = document.createElement("a");
      link.href = URL.createObjectURL(blob);
      const boardSlug = board.boardName.toLowerCase().replaceAll(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
      link.download = `flux-rightsizing-${boardSlug || "plan"}-${new Date().toISOString().slice(0, 10)}.json`;
      link.click();
      URL.revokeObjectURL(link.href);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "The plan could not be exported.");
    }
  }

  const effectiveBucket = useCallback(
    (vm: PlanVm): string => {
      const assigned = board?.assignments[vm.vmKey]?.bucketKey;
      if (assigned && assigned !== UNASSIGNED) return assigned;
      if (assigned === UNASSIGNED) return UNASSIGNED;
      return vm.noData ? NODATA : UNASSIGNED;
    },
    [board],
  );

  const subscriptions = useMemo(
    () => Array.from(new Set((board?.vms ?? []).map((vm) => vm.subscriptionName).filter(Boolean))).sort(),
    [board],
  );
  const actions = useMemo(
    () => Array.from(new Set((board?.vms ?? []).map((vm) => vm.action).filter((a) => a && a !== "none"))).sort(),
    [board],
  );

  const visible = useMemo(() => {
    if (!board) return [];
    const token = search.trim().toLowerCase();
    return board.vms.filter((vm) => {
      if (token && !`${vm.name} ${vm.sku} ${vm.region} ${vm.resourceGroup}`.toLowerCase().includes(token)) return false;
      if (subscription && vm.subscriptionName !== subscription) return false;
      if (action && vm.action !== action) return false;
      return true;
    });
  }, [board, search, subscription, action]);

  const byColumn = useMemo(() => {
    const map = new Map<string, PlanVm[]>();
    for (const vm of visible) {
      const key = effectiveBucket(vm);
      map.set(key, [...(map.get(key) ?? []), vm]);
    }
    return map;
  }, [visible, effectiveBucket]);

  // Derived live so the strip tracks optimistic moves instead of going
  // stale until the next full reload.
  const assignedCount = useMemo(
    () =>
      (board?.vms ?? []).filter((vm) => {
        const key = effectiveBucket(vm);
        return key !== UNASSIGNED && key !== NODATA;
      }).length,
    [board, effectiveBucket],
  );
  const activeBoard = boards?.find((item) => item.id === board?.boardId);
  const isFluxProposal = activeBoard?.createdBy === "flux";
  const canEdit = canManage && !isFluxProposal;

  function move(vm: PlanVm, bucketKey: string, decision?: string, note?: string) {
    if (!board || !canEdit) return;
    const previous = board.assignments[vm.vmKey];
    // The server keeps a VM's modeled figures while it stays in the same lane
    // or bucket and clears them when it moves elsewhere. Mirror that here so
    // the page never shows figures modeled for a placement the VM has left.
    const samePlacement = previous?.bucketKey === bucketKey;
    const clearsFigures =
      !samePlacement
      && previous !== undefined
      && (previous.refMonthlyPayg !== null
        || previous.refMonthlyCommitment !== null
        || previous.refMonthlySavings !== null
        || Boolean(previous.economicsStatus));
    const optimistic = {
      ...board,
      assignments: {
        ...board.assignments,
        [vm.vmKey]: {
          bucketKey,
          decision: decision ?? previous?.decision ?? "Pending",
          note: note ?? previous?.note ?? "",
          refMonthlyPayg: samePlacement ? previous?.refMonthlyPayg ?? null : null,
          refMonthlyCommitment: samePlacement ? previous?.refMonthlyCommitment ?? null : null,
          refMonthlySavings: samePlacement ? previous?.refMonthlySavings ?? null : null,
          economicsStatus: samePlacement ? previous?.economicsStatus ?? "" : "",
          updatedBy: "you",
          updatedAt: new Date().toISOString(),
        },
      },
    };
    setBoard(optimistic);
    setLog(null);
    api.moveRightsizingVms(board.boardId, [
      {
        vmKey: vm.vmKey,
        vmName: vm.name,
        subscriptionName: vm.subscriptionName,
        bucketKey,
        decision: decision ?? null,
        note: note ?? null,
      },
    ])
      .then(() => {
        setNotice(`${vm.name} → ${columnLabel(bucketKey, board.buckets)}`);
        // The board's savings totals counted the figures the move cleared;
        // reload them from the server rather than show stale totals.
        if (clearsFigures) load();
      })
      .catch((reason) => {
        setError(reason.message);
        load();
      });
  }

  function openVm(vm: PlanVm) {
    setSelected(vm);
    setModalTab("details");
    const assignment = board?.assignments[vm.vmKey];
    setModalBucket(assignment?.bucketKey ?? effectiveBucket(vm));
    setModalDecision(assignment?.decision || "Pending");
    setModalNote(assignment?.note ?? "");
  }

  function saveModal() {
    if (!selected) return;
    setSavingModal(true);
    move(selected, modalBucket, modalDecision, modalNote);
    setSelected(null);
    setSavingModal(false);
  }

  function saveBucketForm() {
    if (!bucketForm || !board) return;
    setSavingBucket(true);
    api.saveRightsizingBucket({
      boardId: board.boardId,
      region: bucketForm.region.trim(),
      sku: bucketForm.sku.trim(),
      strategy: bucketForm.strategy,
      refQuantity: bucketForm.refQuantity.trim() ? Math.round(Number(bucketForm.refQuantity)) : null,
      refMonthlyPayg: toNumberOrNull(bucketForm.refMonthlyPayg),
      refMonthlyRi1y: toNumberOrNull(bucketForm.refMonthlyRi1y),
      refRi1yUpfront: toNumberOrNull(bucketForm.refRi1yUpfront),
      refMonthlySp1y: toNumberOrNull(bucketForm.refMonthlySp1y),
      refMonthlySavings: toNumberOrNull(bucketForm.refMonthlySavings),
      refReservationCheck: bucketForm.refReservationCheck.trim(),
      note: bucketForm.note,
    })
      .then(() => {
        setBucketForm(null);
        load();
      })
      .catch((reason) => setError(reason.message))
      .finally(() => setSavingBucket(false));
  }

  function requestDeleteBucket(bucket: PlanBucket) {
    setConfirmDeleteBucket(bucket);
  }

  function confirmBucketDeletion() {
    if (!confirmDeleteBucket) return;
    setDeletingBucket(true);
    api.deleteRightsizingBucket(confirmDeleteBucket.bucketKey)
      .then(() => {
        setConfirmDeleteBucket(null);
        setLog(null);
        load();
      })
      .catch((reason) => setError(reason.message))
      .finally(() => setDeletingBucket(false));
  }

  // ---- Board management ----
  function saveBoardForm() {
    if (!boardForm) return;
    const name = boardForm.name.trim();
    if (!name) return;
    setBoardBusy(true);
    const request = boardForm.mode === "new"
      ? api.createRightsizingBoard(name, boardForm.description.trim())
      : api.renameRightsizingBoard(boardForm.id!, name, boardForm.description.trim());
    request
      .then((result) => {
        setBoardForm(null);
        loadBoards();
        if (boardForm.mode === "new" && "id" in result) {
          switchBoard(result.id);
        } else if (board && boardForm.id === board.boardId) {
          load();
        }
      })
      .catch((reason) => setError(reason.message))
      .finally(() => setBoardBusy(false));
  }

  function setPrimaryBoard(target: RightsizingBoard) {
    setBoardBusy(true);
    api.setPrimaryRightsizingBoard(target.id)
      .then(() => loadBoards())
      .catch((reason) => setError(reason.message))
      .finally(() => setBoardBusy(false));
  }

  function copyProposal(target: RightsizingBoard) {
    const stamp = new Date().toISOString().slice(0, 10);
    setBoardBusy(true);
    api.duplicateRightsizingBoard(target.id, `Flux proposal copy — ${stamp}`)
      .then((copy) => {
        setBoardManagerOpen(false);
        setNotice("Editable copy created. Flux will continue refreshing only its proposal.");
        loadBoards();
        switchBoard(copy.id);
      })
      .catch((reason) => setError(reason.message))
      .finally(() => setBoardBusy(false));
  }

  function confirmBoardDeletion() {
    if (!confirmDeleteBoard) return;
    setBoardBusy(true);
    api.deleteRightsizingBoard(confirmDeleteBoard.id)
      .then(() => {
        const wasActive = confirmDeleteBoard.id === activeBoardId;
        setConfirmDeleteBoard(null);
        loadBoards();
        if (wasActive) switchBoard("");
      })
      .catch((reason) => setError(reason.message))
      .finally(() => setBoardBusy(false));
  }

  if (error && !board) return <ErrorPanel message={error} requestId={boardRequestId} onRetry={load} retrying={boardLoading} />;
  if (!board) return <Loading />;

  const columns: { key: string; bucket?: PlanBucket }[] = [
    ...SPECIAL_COLUMNS.map((column) => ({ key: column.key })),
    ...board.buckets.map((bucket) => ({ key: bucket.bucketKey, bucket })),
  ];

  return (
    <>
      <PageHeader
        eyebrow="FinOps"
        title="Right-sizing plan"
        description="Group virtual machines into commitment buckets by region and SKU, backed by governed telemetry evidence. Decisions are shared and logged."
        docsUrl="https://doc.fluxop.ai/features/rightsizing"
        action={(
          <div className="rz-header-actions">
            {!canManage && (
              <span className="rz-readonly-hint">
                Read-only — the Flux.Admin role is required to edit the plan
              </span>
            )}
            {isFluxProposal && (
              <span className="rz-readonly-hint">
                Flux proposal — read-only and regenerated every 3 days
              </span>
            )}
            <button
              className="button button--secondary"
              onClick={() => void exportPlan()}
              title="Download the current plan as JSON (re-importable backup)"
            >
              <Download size={16} />Export
            </button>
            {canEdit && (
              <>
                <input
                  ref={importInputRef}
                  type="file"
                  accept="application/json,.json"
                  hidden
                  onChange={(event) => {
                    const file = event.target.files?.[0];
                    if (file) void importPlanFile(file);
                  }}
                />
                <button
                  className="button button--secondary"
                  onClick={() => importInputRef.current?.click()}
                  title="Import a plan export (JSON) from the standalone right-sizing tool"
                >
                  <Upload size={16} />Import plan
                </button>
                <button className="button" onClick={() => setBucketForm({ mode: "new", ...BLANK_BUCKET_FORM })}>
                  <Plus size={16} />New bucket
                </button>
              </>
            )}
            {canManage && activeBoard && isFluxProposal && (
              <button className="button" onClick={() => copyProposal(activeBoard)} disabled={boardBusy}>
                <Copy size={16} />{boardBusy ? "Copying…" : "Copy to editable board"}
              </button>
            )}
          </div>
        )}
      />
      {error && <div className="inline-alert inline-alert--error">{error}<button className="icon-button" onClick={() => setError("")} aria-label="Dismiss"><X size={13} /></button></div>}
      {notice && <div className="inline-alert">{notice}<button className="icon-button" onClick={() => setNotice("")} aria-label="Dismiss"><X size={13} /></button></div>}

      <div className="rz-board-switcher">
        <label className="select-field rz-board-select">
          <LayoutGrid size={14} />
          <select
            value={board.boardId}
            onChange={(event) => switchBoard(event.target.value)}
            aria-label="Active board"
          >
            {(boards ?? []).map((item) => (
              <option key={item.id} value={item.id}>
                {item.name}{item.isPrimary ? " (Primary)" : ""} · {item.bucketCount} bucket{item.bucketCount === 1 ? "" : "s"}
              </option>
            ))}
          </select>
        </label>
        {canManage && (
          <>
            <button className="button--ghost button" onClick={() => setBoardForm({ mode: "new", name: "", description: "" })}>
              <Plus size={13} />New board
            </button>
            <button className="button--ghost button" onClick={() => setBoardManagerOpen(true)}>
              <Settings2 size={13} />Manage boards
            </button>
          </>
        )}
        {board.boardId && boards?.find((b) => b.id === board.boardId)?.isPrimary && (
          <span className="rz-primary-pill" title="The fiscal outlook and AI evidence dossiers always track the primary board">
            <Star size={11} />Primary
          </span>
        )}
      </div>

      {board.boardDescription && (
        <details className="rz-method">
          <summary><Sparkles size={14} /><strong>Flux strategy and valuation method</strong><span>Why these placements and savings are defensible</span></summary>
          <p>{board.boardDescription}</p>
        </details>
      )}

      <div className="metrics-grid rz-summary">
        <Card className="metric-card"><span>Virtual machines</span><strong>{board.summary.totalVms.toLocaleString()}</strong><small>{board.summary.noData.toLocaleString()} without telemetry</small></Card>
        <Card className="metric-card"><span>Planned</span><strong>{assignedCount.toLocaleString()}</strong><small>{board.summary.totalVms ? Math.round((assignedCount / board.summary.totalVms) * 100) : 0}% of fleet placed</small></Card>
        <Card className="metric-card"><span>Buckets</span><strong>{board.summary.bucketCount.toLocaleString()}</strong><small>Region + SKU commitments</small></Card>
        <Card className="metric-card"><span>Modeled monthly savings</span><strong>{currency(board.summary.plannedMonthlySavings)}</strong><small>
          {currency(board.summary.reservationMonthlySavings)} reservations
          {" · "}{currency(board.summary.savingsPlanMonthlySavings)} savings plan
          {" · "}{currency(board.summary.decommissionMonthlySavings)} decommission
          <br />
          {board.summary.modeledReservationBuckets}/{board.summary.reservationBucketCount} reservation
          {" + "}{board.summary.modeledSavingsPlanBuckets}/{board.summary.savingsPlanBucketCount} savings-plan buckets priced
          {board.summary.unmatchedMonthlySavings > 0 ? ` · includes ${currency(board.summary.unmatchedMonthlySavings)} on VMs no longer in inventory` : ""}
        </small></Card>
      </div>

      <div
        ref={expandedRef}
        className={expanded ? "rz-wrap rz-wrap--expanded" : "rz-wrap"}
        {...(expanded ? { role: "dialog", "aria-modal": true, "aria-label": "Right-sizing board, full width", tabIndex: -1 } : {})}
      >
      <Card className="opportunity-filter-card rz-filters">
        <div className="filters filters--wrap">
          <input value={search} onChange={(event) => setSearch(event.target.value)} placeholder="Search name, SKU, region…" aria-label="Search virtual machines" />
          <label className="select-field"><select aria-label="Subscription filter" value={subscription} onChange={(event) => setSubscription(event.target.value)}><option value="">All subscriptions</option>{subscriptions.map((value) => <option key={value} value={value}>{value}</option>)}</select></label>
          <label className="select-field"><select aria-label="Recommendation filter" value={action} onChange={(event) => setAction(event.target.value)}><option value="">All recommendations</option>{actions.map((value) => <option key={value} value={value}>{actionLabel(value)}</option>)}</select></label>
          <div className="rz-tabswitch" role="tablist" aria-label="Plan views">
            <button role="tab" aria-selected={tab === "board"} className={tab === "board" ? "active" : ""} onClick={() => setTab("board")}>Board</button>
            <button role="tab" aria-selected={tab === "log"} className={tab === "log" ? "active" : ""} onClick={() => setTab("log")}><ClipboardList size={13} /> Decision log</button>
          </div>
          {onAskFlux && (
            <button
              className="button button--secondary rz-askflux"
              onClick={() => onAskFlux(
                `Perform a deep review of the current right-sizing purchase plan ("${board.boardName}"). `
                + "Approach: call get_rightsizing_plan once (it returns every "
                + "bucket with its members' telemetry, recommendation, "
                + "commitment coverage, and decision, plus the unassigned "
                + "lane); use get_fleet_telemetry with names for any members "
                + "that need more metrics; and pull the per-VM dossier only "
                + "for the top three contested placements, never per VM. "
                + "Compare each bucket's member count against its "
                + "planned quantity; flag members whose governed telemetry, "
                + "recommendation, or commitment coverage disagrees with "
                + "their bucket's SKU or strategy; identify unassigned VMs "
                + "that appear to fit an existing bucket. Weigh savings "
                + "against performance risk and evidence coverage, and "
                + "present everything as prioritized suggestions for the "
                + "planners with the supporting evidence and confidence.",
              )}
              title="Ask Flux Intelligence for a read-only review of the plan"
            >
              <Sparkles size={14} />Review with Flux
            </button>
          )}
          <button
            className="button button--secondary rz-expand"
            onClick={() => setExpanded((current) => !current)}
            title={expanded ? "Exit the full-width board (Esc)" : "Expand the board to the full window"}
          >
            {expanded ? <><Minimize2 size={14} />Exit full width</> : <><Maximize2 size={14} />Expand</>}
          </button>
        </div>
      </Card>

      {tab === "board" && (
        <PlanBoardColumns
          columns={columns}
          byColumn={byColumn}
          board={board}
          canEdit={canEdit}
          dragOver={dragOver}
          setDragOver={setDragOver}
          effectiveBucket={effectiveBucket}
          move={move}
          setBucketForm={setBucketForm}
          requestDeleteBucket={requestDeleteBucket}
          openVm={openVm}
        />
      )}

      {tab === "log" && (
        <PlanDecisionLog
          board={board}
          log={log}
          logLimit={logLimit}
          loadMoreLog={loadMoreLog}
        />
      )}
      </div>

      {board.importedUnmatched.length > 0 && (
        <Card className="rz-imported">
          <button className="rz-imported__toggle" onClick={() => setShowImported((value) => !value)}>
            <Archive size={14} />
            {board.importedUnmatched.length} imported decision{board.importedUnmatched.length === 1 ? "" : "s"} reference VMs no longer in inventory
            <span className="muted">{showImported ? "Hide" : "Show"}</span>
          </button>
          {showImported && (
            <div className="rz-imported__list">
              {board.importedUnmatched.map((item) => (
                <div key={item.vmKey}>
                  <strong>{item.vmName || item.vmKey}</strong>
                  <span>{columnLabel(item.bucketKey, board.buckets)} · {item.decision}{item.note ? ` · ${item.note}` : ""}</span>
                </div>
              ))}
            </div>
          )}
        </Card>
      )}

      {selected && (
        <VmDetailModal
          selected={selected}
          setSelected={setSelected}
          board={board}
          canEdit={canEdit}
          modalTab={modalTab}
          setModalTab={setModalTab}
          openVmHistory={openVmHistory}
          modalBucket={modalBucket}
          setModalBucket={setModalBucket}
          modalDecision={modalDecision}
          setModalDecision={setModalDecision}
          modalNote={modalNote}
          setModalNote={setModalNote}
          onAskFlux={onAskFlux}
          askFluxAboutVm={askFluxAboutVm}
          saveModal={saveModal}
          savingModal={savingModal}
          effectiveBucket={effectiveBucket}
          log={log}
          vmHistory={vmHistory}
        />
      )}

      {bucketForm && canEdit && (
        <BucketFormModal
          bucketForm={bucketForm}
          setBucketForm={setBucketForm}
          saveBucketForm={saveBucketForm}
          savingBucket={savingBucket}
        />
      )}

      {confirmDeleteBucket && (
        <ConfirmDialog
          title="Remove this bucket?"
          description={<>Removing <strong>{confirmDeleteBucket.sku} — {confirmDeleteBucket.region}</strong> returns its VMs to Unassigned and removes its {confirmDeleteBucket.refMonthlySavings ? `${currency(confirmDeleteBucket.refMonthlySavings)}/mo of ` : ""}planned savings from the fiscal outlook.</>}
          confirmLabel="Remove bucket"
          danger
          busy={deletingBucket}
          onConfirm={confirmBucketDeletion}
          onCancel={() => setConfirmDeleteBucket(null)}
        />
      )}

      {boardManagerOpen && (
        <BoardManagerModal
          boards={boards}
          setBoardManagerOpen={setBoardManagerOpen}
          copyProposal={copyProposal}
          boardBusy={boardBusy}
          setPrimaryBoard={setPrimaryBoard}
          setBoardForm={setBoardForm}
          setConfirmDeleteBoard={setConfirmDeleteBoard}
        />
      )}

      {boardForm && (
        <BoardFormModal
          boardForm={boardForm}
          setBoardForm={setBoardForm}
          saveBoardForm={saveBoardForm}
          boardBusy={boardBusy}
        />
      )}

      {confirmDeleteBoard && (
        <ConfirmDialog
          title="Delete this board?"
          description={<>Deleting <strong>{confirmDeleteBoard.name}</strong> permanently removes its {confirmDeleteBoard.bucketCount} bucket{confirmDeleteBoard.bucketCount === 1 ? "" : "s"} and every placement, decision, and note recorded on it.</>}
          confirmLabel="Delete board"
          danger
          busy={boardBusy}
          onConfirm={confirmBoardDeletion}
          onCancel={() => setConfirmDeleteBoard(null)}
        />
      )}

      {importPayload && (
        <ImportPlanModal
          board={board}
          boards={boards}
          importFileName={importFileName}
          importPreview={importPreview}
          setImportPreview={setImportPreview}
          importTarget={importTarget}
          setImportTarget={setImportTarget}
          importTargetBoardId={importTargetBoardId}
          setImportTargetBoardId={setImportTargetBoardId}
          importNewBoardName={importNewBoardName}
          setImportNewBoardName={setImportNewBoardName}
          importBusy={importBusy}
          runImportPreview={runImportPreview}
          applyImport={applyImport}
          closeImportFlow={closeImportFlow}
        />
      )}
    </>
  );
}

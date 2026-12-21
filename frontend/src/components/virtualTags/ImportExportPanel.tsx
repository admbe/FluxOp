import { AlertTriangle, Check, FileJson, FileSpreadsheet, RotateCcw, Upload } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { ApiError, isAbortError } from "../../api";
import { absoluteTime, currency, relativeTime } from "../../format";
import { SqlWorkloadSeedCard } from "../SqlWorkloadSeedCard";
import { Card, ConfirmDialog } from "../Ui";

import { virtualTagConfigApi } from "./configApi";
import {
  CONFIG_SECTIONS,
  type ChangeSet,
  type ConfigDryRun,
  type ConfigProblem,
  type ConfigSection,
  type DiffEntry,
  type ImportMode,
  type RollbackResult,
  type SectionDiff,
  detectFormat,
  errorMessage,
  formatBytes,
  summarizeConditions,
  summaryText,
} from "./model";
import { Counts, Stat, TagValue } from "./shared";

const SECTION_TITLES: Record<ConfigSection, string> = { dimensions: "Dimensions", rules: "Rules", overrides: "Overrides" };
const KIND_LABELS: Record<string, string> = { import: "Import", override: "Override edit", reorder: "Reorder", rollback: "Rollback" };
const SUPPORTED_FORMATS = ["json", "csv", "xlsx"];

export function ImportExportPanel({ onApplied }: { onApplied: () => Promise<void> }) {
  const [historyToken, setHistoryToken] = useState(0);
  const changed = async () => {
    setHistoryToken((value) => value + 1);
    await onApplied();
  };
  return (
    <div className="vt-card-stack">
      <Card className="vt-panel">
        <div className="section-heading">
          <div>
            <h2>Shipped configurations</h2>
            <p>Configurations Flux ships as files under <code>config/virtual-tags/</code>, applied through the same import as an upload.</p>
          </div>
        </div>
        <SqlWorkloadSeedCard onApplied={changed} />
      </Card>
      <ExportCard />
      <ImportCard onApplied={changed} />
      <HistoryCard reloadToken={historyToken} onRolledBack={changed} />
    </div>
  );
}

function ExportCard() {
  const links: { format: "json" | "xlsx" | "csv"; section?: ConfigSection; title: string; detail: string }[] = [
    { format: "json", title: "Full configuration", detail: "JSON · lossless, with schema version" },
    { format: "xlsx", title: "Workbook", detail: "XLSX · Dimensions, Rules and Overrides sheets" },
    { format: "csv", section: "rules", title: "Rules", detail: "CSV · for bulk editing" },
    { format: "csv", section: "overrides", title: "Overrides", detail: "CSV · for bulk editing" },
    { format: "csv", section: "dimensions", title: "Dimensions", detail: "CSV · for bulk editing" },
  ];
  return (
    <Card className="vt-panel">
      <div className="section-heading">
        <div>
          <h2>Export</h2>
          <p>
            The JSON file holds every dimension, rule (priority is the evaluation order) and override, and imports back exactly. Spreadsheets
            carry the same fields for bulk editing; rule conditions stay as JSON in their own column.
          </p>
        </div>
      </div>
      <div className="vt-export-grid">
        {links.map((link) => (
          <a key={`${link.format}-${link.section ?? "all"}`} className="vt-export" href={virtualTagConfigApi.exportUrl(link.format, link.section)}>
            {link.format === "json" ? <FileJson size={18} /> : <FileSpreadsheet size={18} />}
            <span>
              <strong>{link.title}</strong>
              <small>{link.detail}</small>
            </span>
          </a>
        ))}
      </div>
    </Card>
  );
}

function ImportCard({ onApplied }: { onApplied: () => Promise<void> }) {
  const inputRef = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const [mode, setMode] = useState<ImportMode>("merge");
  const [dragging, setDragging] = useState(false);
  const [result, setResult] = useState<ConfigDryRun | null>(null);
  const [busy, setBusy] = useState<"" | "dry-run" | "apply">("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [confirming, setConfirming] = useState(false);
  const format = file ? detectFormat(file.name) : "";
  const supported = SUPPORTED_FORMATS.includes(format);
  const removals = result ? Object.values(result.summary).reduce((total, counts) => total + (counts?.removed ?? 0), 0) : 0;

  function choose(next: File | null) {
    setFile(next);
    setResult(null);
    setError("");
    setNotice("");
    if (inputRef.current) inputRef.current.value = "";
  }

  async function dryRun() {
    if (!file) return;
    setBusy("dry-run");
    setError("");
    setNotice("");
    setResult(null);
    try {
      setResult(await virtualTagConfigApi.dryRun(file, { format, mode, fileName: file.name }));
    } catch (reason) {
      setError(errorMessage(reason, "The file could not be checked."));
    } finally {
      setBusy("");
    }
  }

  async function apply() {
    if (!file || !result?.baseFingerprint || !result.planFingerprint) return;
    setBusy("apply");
    setError("");
    try {
      const applied = await virtualTagConfigApi.apply(file, {
        format,
        mode,
        fileName: file.name,
        baseFingerprint: result.baseFingerprint,
        planFingerprint: result.planFingerprint,
      });
      setConfirming(false);
      setNotice(
        applied.applied
          ? `Applied ${file.name} (${summaryText(applied.summary)}). The change set is in the history below and can be rolled back.`
          : `Nothing to apply: the configuration already matches ${file.name}.`,
      );
      setFile(null);
      setResult(null);
      await onApplied();
    } catch (reason) {
      setConfirming(false);
      if (reason instanceof ApiError && reason.status === 409) {
        setResult(null);
        setError(`${reason.message} The dry run was cleared.`);
      } else {
        setError(errorMessage(reason, "The import could not be applied."));
      }
    } finally {
      setBusy("");
    }
  }

  return (
    <Card className="vt-panel integration-form">
      <div className="section-heading">
        <div>
          <h2>Import</h2>
          <p>
            Upload a JSON configuration, or a CSV or XLSX export you edited. Flux validates it and shows a dry run of what would be added, changed
            and removed, and which resources would change value. Nothing changes until you apply, and applying is all or nothing.
          </p>
        </div>
      </div>
      {error && <div className="inline-alert inline-alert--error" role="alert">{error}</div>}
      {notice && (
        <div className="inline-alert" role="status">
          <Check size={15} />
          {notice}
        </div>
      )}
      <div
        className={`vt-dropzone${dragging ? " vt-dropzone--active" : ""}`}
        onDragOver={(event) => {
          event.preventDefault();
          setDragging(true);
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={(event) => {
          event.preventDefault();
          setDragging(false);
          choose(event.dataTransfer.files?.[0] ?? null);
        }}
      >
        <input
          ref={inputRef}
          type="file"
          accept=".json,.csv,.xlsx,application/json,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
          hidden
          onChange={(event) => choose(event.target.files?.[0] ?? null)}
        />
        <button type="button" className="button button--secondary" onClick={() => inputRef.current?.click()} disabled={!!busy}>
          <Upload size={15} />Choose file
        </button>
        {file ? (
          <span className="vt-dropzone__file">
            <strong>{file.name}</strong>
            <small>
              {format ? format.toUpperCase() : "Unknown type"} · {formatBytes(file.size)}
              {!supported && " · use .json, .csv or .xlsx"}
            </small>
          </span>
        ) : (
          <span className="muted">or drop a .json, .csv or .xlsx file here</span>
        )}
      </div>
      <fieldset className="vt-modes">
        <legend className="vt-section-title">Mode</legend>
        <label className={`vt-mode${mode === "merge" ? " vt-mode--active" : ""}`}>
          <input
            type="radio"
            name="vt-import-mode"
            checked={mode === "merge"}
            onChange={() => {
              setMode("merge");
              setResult(null);
            }}
          />
          <span>
            <strong>Merge</strong>
            <small>Add and update what the file contains. Nothing is removed.</small>
          </span>
        </label>
        <label className={`vt-mode${mode === "replace" ? " vt-mode--active" : ""}`}>
          <input
            type="radio"
            name="vt-import-mode"
            checked={mode === "replace"}
            onChange={() => {
              setMode("replace");
              setResult(null);
            }}
          />
          <span>
            <strong>Replace</strong>
            <small>Also remove what a section in the file leaves out: rules and dimensions become inactive, overrides are deleted. Sections not in the file stay as they are.</small>
          </span>
        </label>
      </fieldset>
      <div className="vt-toolbar vt-toolbar--end">
        <button type="button" className="button button--secondary" disabled={!file || !supported || !!busy} onClick={() => void dryRun()}>
          {busy === "dry-run" ? "Checking…" : "Validate and dry run"}
        </button>
        <button
          type="button"
          className={removals ? "button button--danger" : "button"}
          disabled={!result?.valid || !result.hasChanges || !!busy}
          onClick={() => setConfirming(true)}
        >
          {busy === "apply" ? "Applying…" : "Apply"}
        </button>
      </div>
      {result && <DryRunReport result={result} />}
      {confirming && result && (
        <ConfirmDialog
          title="Apply this import?"
          description={`${summaryText(result.summary)}.${
            result.impact?.inventoryAvailable ? ` ${result.impact.resourcesChanged.toLocaleString()} resource(s) change an effective value.` : ""
          } It is applied in one transaction, recorded with your name, and can be rolled back from the history.`}
          confirmLabel={removals ? "Apply, including removals" : "Apply"}
          danger={removals > 0}
          busy={busy === "apply"}
          onConfirm={() => void apply()}
          onCancel={() => setConfirming(false)}
        />
      )}
    </Card>
  );
}

function ProblemTable({ problems, total }: { problems: ConfigProblem[]; total: number }) {
  return (
    <div className="report-table-wrap">
      <table>
        <thead>
          <tr><th>Where</th><th>Field</th><th className="vt-left">Problem</th></tr>
        </thead>
        <tbody>
          {problems.map((problem, index) => (
            <tr key={index}>
              <td className="vt-nowrap">
                {problem.location.startsWith(problem.section) || problem.section === "file"
                  ? problem.location || "file"
                  : [problem.section, problem.location].filter(Boolean).join(" · ")}
              </td>
              <td>{problem.field || "—"}</td>
              <td className="vt-left">{problem.message}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {total > problems.length && <p className="vt-hint">Showing {problems.length} of {total.toLocaleString()}.</p>}
    </div>
  );
}

function displayValue(field: string, value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (field === "conditions") return summarizeConditions(value);
  return String(value);
}

function describeItem(section: ConfigSection, item: Record<string, unknown> | null): string {
  if (!item) return "";
  if (section === "rules") {
    const assignment = item.effect === "exclude" ? `exclude ${item.tagValue ? `"${String(item.tagValue)}"` : "any rule value"}` : `= ${String(item.tagValue)}`;
    return `${assignment} · priority ${String(item.priority)} · ${String(item.status)} · ${summarizeConditions(item.conditions)}`;
  }
  if (section === "overrides") return `${String(item.tagValue)} (${String(item.source)})${item.note ? ` · ${String(item.note)}` : ""}`;
  return `${String(item.name)} · ${String(item.status)}${item.position ? ` · position ${String(item.position)}` : ""}`;
}

function EntryDetails({ section, entry }: { section: ConfigSection; entry: DiffEntry<Record<string, unknown>> }) {
  const matched =
    section === "rules" && (entry.matchedBefore != null || entry.matchedAfter != null) ? (
      <small className="muted">
        matches {entry.matchedBefore ?? "—"} → {entry.matchedAfter ?? "—"} resources
      </small>
    ) : null;
  if (entry.before && entry.after) {
    return (
      <span className="vt-change">
        {entry.fields.map((field) => (
          <span key={field}>
            <strong>{field}</strong>: <del>{displayValue(field, entry.before?.[field])}</del> → <ins>{displayValue(field, entry.after?.[field])}</ins>
          </span>
        ))}
        {matched}
      </span>
    );
  }
  return (
    <span className="vt-change">
      <span>{describeItem(section, entry.after ?? entry.before)}</span>
      {matched}
    </span>
  );
}

function DiffDetails({ section, diff }: { section: ConfigSection; diff: SectionDiff<Record<string, unknown>> }) {
  const total = diff.counts.added + diff.counts.changed + diff.counts.removed;
  if (!total) return null;
  const removedLabel = section === "overrides" ? "deleted" : "deactivated";
  const rows = (["added", "changed", "removed"] as const).flatMap((status) => diff[status].map((entry) => ({ status, entry })));
  return (
    <details className="vt-details">
      <summary>
        {SECTION_TITLES[section]}: <Counts counts={diff.counts} />
      </summary>
      <div className="report-table-wrap">
        <table>
          <thead>
            <tr><th>Change</th><th>Item</th><th className="vt-left">Details</th></tr>
          </thead>
          <tbody>
            {rows.map(({ status, entry }, index) => (
              <tr key={`${status}-${index}`}>
                <td>
                  <span className={`pill${status === "added" ? "" : status === "changed" ? " vt-pill--info" : " vt-pill--danger"}`}>
                    {status === "removed" ? removedLabel : status}
                  </span>
                </td>
                <td>{entry.label}</td>
                <td className="vt-left">
                  <EntryDetails section={section} entry={entry} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {diff.truncated && <p className="vt-hint">Only the first 200 items of each kind are listed; the counts are complete.</p>}
    </details>
  );
}

function DryRunReport({ result }: { result: ConfigDryRun }) {
  const impact = result.impact;
  return (
    <div className="vt-preview" aria-live="polite">
      {result.valid ? (
        <div className="inline-alert" role="status">
          <Check size={15} />
          {result.hasChanges ? `Valid. Applying would make these changes: ${summaryText(result.summary)}.` : "Valid. The configuration already matches this file, so nothing would change."}
        </div>
      ) : (
        <div className="inline-alert inline-alert--error" role="alert">
          <AlertTriangle size={15} />
          {result.errorCount.toLocaleString()} problem{result.errorCount === 1 ? "" : "s"} block this import. Fix the file and run the dry run again.
        </div>
      )}
      {result.errors.length > 0 && <ProblemTable problems={result.errors} total={result.errorCount} />}
      {result.warnings.length > 0 && (
        <details className="vt-details">
          <summary>
            {result.warningCount.toLocaleString()} warning{result.warningCount === 1 ? "" : "s"}
          </summary>
          <ProblemTable problems={result.warnings} total={result.warningCount} />
        </details>
      )}
      {Object.keys(result.summary).length > 0 && (
        <div className="vt-stats">
          {CONFIG_SECTIONS.filter((section) => result.sections.includes(section)).map((section) => (
            <Stat key={section} label={SECTION_TITLES[section]} value={<Counts counts={result.summary[section]} />} />
          ))}
        </div>
      )}
      {impact && (
        <>
          <h4 className="vt-section-title">Matched-resource impact</h4>
          {!impact.inventoryAvailable ? (
            <p className="vt-hint">Inventory is unavailable, so resource impact could not be computed. The plan itself is still valid.</p>
          ) : (
            <div className="vt-stats">
              <Stat label="Resources that change value" value={impact.resourcesChanged.toLocaleString()} hint={`of ${impact.inventoryResources.toLocaleString()} in inventory`} />
              <Stat label="Their monthly cost" value={currency(impact.changedMonthlyCost, "USD")} hint={`current ActualCost${impact.changedWithoutCost ? `; ${impact.changedWithoutCost.toLocaleString()} without cost data, not counted` : ""}`} />
              <Stat label="Overrides outside inventory" value={impact.overridesOutsideInventory.toLocaleString()} hint="resource not in current inventory" />
            </div>
          )}
          {impact.byDimension.length > 0 && (
            <div className="report-table-wrap">
              <table>
                <thead>
                  <tr><th>Dimension</th><th>Resources</th><th>Gain a value</th><th>Lose their value</th><th>Value changes</th></tr>
                </thead>
                <tbody>
                  {impact.byDimension.map((item) => (
                    <tr key={item.tagKey}>
                      <td>{item.tagKey}</td>
                      <td>{item.resources.toLocaleString()}</td>
                      <td>{item.gained.toLocaleString()}</td>
                      <td>{item.lost.toLocaleString()}</td>
                      <td>{item.valueChanged.toLocaleString()}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {impact.sample.length > 0 && (
            <details className="vt-details">
              <summary>Sample of resources that change ({impact.sample.length})</summary>
              <div className="report-table-wrap">
                <table>
                  <thead>
                    <tr><th>Resource</th><th>Dimension</th><th>Before</th><th>After</th></tr>
                  </thead>
                  <tbody>
                    {impact.sample.map((item) => (
                      <tr key={`${item.resourceId}-${item.tagKey}`}>
                        <td title={item.resourceId}>{item.name || item.resourceId}</td>
                        <td>{item.tagKey}</td>
                        <td><TagValue value={item.before} /></td>
                        <td><TagValue value={item.after} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </details>
          )}
        </>
      )}
      {CONFIG_SECTIONS.map((section) => {
        const diff = result.diff[section] as SectionDiff<Record<string, unknown>> | undefined;
        return diff ? <DiffDetails key={section} section={section} diff={diff} /> : null;
      })}
    </div>
  );
}

function HistoryCard({ reloadToken, onRolledBack }: { reloadToken: number; onRolledBack: () => Promise<void> }) {
  const [items, setItems] = useState<ChangeSet[] | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [pending, setPending] = useState<{ set: ChangeSet; check: RollbackResult } | null>(null);
  const [busy, setBusy] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    virtualTagConfigApi
      .changeSets(50, { signal: controller.signal })
      .then((result) => {
        setItems(result.changeSets);
        setError("");
      })
      .catch((reason: unknown) => {
        if (!isAbortError(reason)) setError(errorMessage(reason, "The history could not be loaded."));
      });
    return () => controller.abort();
  }, [reloadToken]);

  async function check(set: ChangeSet) {
    setBusy(set.changeSetId);
    setError("");
    setNotice("");
    try {
      const result = await virtualTagConfigApi.rollback(set.changeSetId, { dryRun: true });
      if (result.restorable === 0) {
        setError(`Nothing can be rolled back: all ${result.conflictCount.toLocaleString()} item(s) were edited after this change.`);
      } else {
        setPending({ set, check: result });
      }
    } catch (reason) {
      setError(errorMessage(reason, "The rollback check failed."));
    } finally {
      setBusy("");
    }
  }

  async function confirm() {
    if (!pending) return;
    setBusy(pending.set.changeSetId);
    try {
      const result = await virtualTagConfigApi.rollback(pending.set.changeSetId, { allowPartial: pending.check.conflictCount > 0 });
      setPending(null);
      setNotice(
        `Rolled back ${(result.restored ?? 0).toLocaleString()} item(s)${
          result.conflictCount ? `; kept ${result.conflictCount.toLocaleString()} later edit(s)` : ""
        }.`,
      );
      await onRolledBack();
    } catch (reason) {
      setPending(null);
      setError(errorMessage(reason, "The rollback failed."));
    } finally {
      setBusy("");
    }
  }

  const conflictNames = pending?.check.conflicts.slice(0, 5).map((item) => item.label).join("; ") ?? "";

  return (
    <Card className="vt-panel">
      <div className="section-heading">
        <div>
          <h2>History</h2>
          <p>Imports, reorders, override edits and rollbacks, with who applied them and when. Rule saves are also versioned in each rule's audit trail.</p>
        </div>
      </div>
      {error && <div className="inline-alert inline-alert--error" role="alert">{error}</div>}
      {notice && (
        <div className="inline-alert" role="status">
          <Check size={15} />
          {notice}
        </div>
      )}
      <div className="report-table-wrap">
        <table>
          <thead>
            <tr><th>When</th><th>Who</th><th>Change</th><th>Summary</th><th>Status</th><th /></tr>
          </thead>
          <tbody>
            {items === null ? (
              <tr><td colSpan={6} className="vt-left muted">Loading…</td></tr>
            ) : items.length === 0 ? (
              <tr><td colSpan={6} className="vt-left muted">No changes recorded yet.</td></tr>
            ) : (
              items.map((set) => (
                <tr key={set.changeSetId}>
                  <td className="vt-nowrap" title={absoluteTime(set.createdAt)}>{relativeTime(set.createdAt)}</td>
                  <td>{set.actor || "—"}</td>
                  <td>
                    <strong>{KIND_LABELS[set.kind] ?? set.kind}</strong>
                    <br />
                    <small className="muted">{[set.sourceName, set.mode ? `${set.mode} mode` : ""].filter(Boolean).join(" · ")}</small>
                  </td>
                  <td>{summaryText(set.summary)}</td>
                  <td>
                    {set.status === "rolled_back" ? (
                      <span className="pill vt-pill--muted" title={`${set.rolledBackBy} · ${absoluteTime(set.rolledBackAt)}`}>rolled back</span>
                    ) : (
                      <span className="pill">applied</span>
                    )}
                  </td>
                  <td className="vt-nowrap">
                    {set.status === "applied" && (
                      <button type="button" className="button button--ghost" disabled={!!busy} onClick={() => void check(set)}>
                        <RotateCcw size={14} />
                        {busy === set.changeSetId ? "Checking…" : "Roll back"}
                      </button>
                    )}
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
      {pending && (
        <ConfirmDialog
          title="Roll back this change?"
          description={`Restores ${pending.check.restorable.toLocaleString()} of ${pending.check.total.toLocaleString()} item(s) to their state before this ${(
            KIND_LABELS[pending.set.kind] ?? pending.set.kind
          ).toLowerCase()}.${
            pending.check.conflictCount
              ? ` ${pending.check.conflictCount.toLocaleString()} item(s) were edited afterwards and stay as they are: ${conflictNames}${pending.check.conflictCount > 5 ? "; …" : ""}.`
              : ""
          } The rollback is recorded as its own change.`}
          confirmLabel={pending.check.conflictCount ? "Restore the rest" : "Roll back"}
          danger
          busy={!!busy}
          onConfirm={() => void confirm()}
          onCancel={() => setPending(null)}
        />
      )}
    </Card>
  );
}

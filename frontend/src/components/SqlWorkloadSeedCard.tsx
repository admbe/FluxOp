import { Check, Tags } from "lucide-react";
import { useState } from "react";

import { isAbortError } from "../api";
import { seedSqlWorkloadTag, type SqlSeedResult } from "../sqlWorkloads";

import { ConfirmDialog } from "./Ui";

/** "Create the SQL workload tag": dry run first (counts and diff shown),
 *  then the audited apply. Admin only: the endpoint requires Flux.Admin, so
 *  callers render this only when the session can manage. Used on
 *  Administration > Virtual tags and on Reports > SQL. */
export function SqlWorkloadSeedCard({
  compact = false,
  onApplied,
}: {
  compact?: boolean;
  onApplied?: () => void | Promise<void>;
}) {
  const [dryRun, setDryRun] = useState<SqlSeedResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  async function runDry() {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const result = await seedSqlWorkloadTag(false);
      setDryRun(result);
      if (!result.dryRun.hasChanges) setNotice("The SQL workload tag is already up to date. Nothing to apply.");
    } catch (reason) {
      if (!isAbortError(reason)) setError(reason instanceof Error ? reason.message : "The dry run failed.");
    } finally {
      setBusy(false);
    }
  }

  async function apply() {
    setBusy(true);
    setError("");
    try {
      const result = await seedSqlWorkloadTag(true);
      setDryRun(result);
      setConfirming(false);
      setNotice(
        result.applied
          ? `Applied as change set ${result.changeSetId ?? ""}: ${summaryLine(result.applySummary)}.`
          : "Nothing changed: the configuration already matched.",
      );
      if (result.applied && onApplied) await onApplied();
    } catch (reason) {
      if (!isAbortError(reason)) setError(reason instanceof Error ? reason.message : "The apply failed.");
    } finally {
      setBusy(false);
    }
  }

  const counts = dryRun?.classified;
  const hasErrors = Boolean(dryRun && dryRun.dryRun.errors.length);
  return (
    <div className={compact ? "sqlw-seed sqlw-seed--compact" : "sqlw-seed"}>
      <div className="sqlw-seed__head">
        <Tags size={16} />
        <div>
          <strong>Create the SQL workload tag</strong>
          {!compact && (
            <p className="muted">
              Adds the <code>workload = SQL</code> dimension and rules from the shipped configuration and writes imported
              overrides for the SQL VMs the rules cannot see (registration- or image-only) and their disks and NICs, plus
              <code>sql-edition</code> and <code>sql-licence</code>. Dry run first; apply is an audited merge import.
            </p>
          )}
        </div>
      </div>
      <div className="sqlw-seed__actions">
        <button type="button" className="button button--secondary" onClick={runDry} disabled={busy}>
          {busy && !confirming ? "Working…" : dryRun ? "Run the dry run again" : "Dry run"}
        </button>
        <button
          type="button"
          className="button"
          onClick={() => setConfirming(true)}
          disabled={busy || !dryRun || !dryRun.dryRun.valid || !dryRun.dryRun.hasChanges}
        >
          Apply
        </button>
      </div>
      {error && <div className="inline-alert inline-alert--error" role="alert">{error}</div>}
      {notice && (
        <div className="inline-alert" role="status">
          <Check size={15} /> {notice}
        </div>
      )}
      {counts && (
        <dl className="sqlw-seed__counts">
          <div><dt>SQL resources classified</dt><dd>{counts.total}</dd></div>
          <div><dt>Tagged by rules</dt><dd>{counts.ruleCovered}</dd></div>
          <div><dt>Tagged by seed overrides</dt><dd>{counts.overrideCovered}</dd></div>
          <div>
            <dt>SQL VMs</dt>
            <dd>
              {counts.sqlVms.total} ({counts.sqlVms.byRule} by the *sql* name rule, {counts.sqlVms.byOverride} by override)
            </dd>
          </div>
          <div><dt>Edition / licence overrides</dt><dd>{counts.overrides.edition} / {counts.overrides.licence}</dd></div>
          {counts.overrides.manualKept > 0 && (
            <div><dt>Manual overrides left alone</dt><dd>{counts.overrides.manualKept}</dd></div>
          )}
          <div><dt>Import diff</dt><dd>{summaryLine(dryRun.dryRun.summary)}</dd></div>
        </dl>
      )}
      {hasErrors && (
        <ul className="sqlw-seed__errors">
          {dryRun!.dryRun.errors.map((problem, index) => (
            <li key={index}>{problem.section} {problem.location}: {problem.message}</li>
          ))}
        </ul>
      )}
      {confirming && dryRun && (
        <ConfirmDialog
          title="Apply the SQL workload tag?"
          description={`This imports ${summaryLine(dryRun.dryRun.summary)} in merge mode as an audited change set you can roll back.`}
          confirmLabel="Apply"
          busy={busy}
          onConfirm={apply}
          onCancel={() => setConfirming(false)}
        />
      )}
    </div>
  );
}

function summaryLine(summary: Record<string, { added: number; changed: number; removed: number; unchanged: number }>): string {
  const parts = Object.entries(summary)
    .filter(([, counts]) => counts.added || counts.changed || counts.removed)
    .map(([section, counts]) => `${section}: +${counts.added} ~${counts.changed} -${counts.removed}`);
  return parts.length ? parts.join(", ") : "no changes";
}

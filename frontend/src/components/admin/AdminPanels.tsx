/** Self-contained Administration panels (appearance, database health, job
 *  control, right-sizing proposal, retention, audit), used by
 *  pages/IntegrationsPage.tsx. */
import { Check, Database, History, Palette, Play, RefreshCw, ShieldCheck, Sparkles } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { api } from "../../api";
import { absoluteTime, currency, relativeTime, titleCase } from "../../format";
import { themeVariants, useTheme, type ThemeVariant } from "../../theme";
import type { AdminJob, AuditEntry, DatabaseHealth, RetentionPolicy, RightsizingProposalStatus } from "../../types";
import { Card } from "../Ui";

// Keyed by variant, so adding one to theme.ts without a line here fails the
// build instead of rendering a blank description.
const variantDescriptions: Record<ThemeVariant, string> = {
  "slit-scan": "The default. Flat instrument styling: square edges, hairline grids and mono figures, in light and dark.",
  "graphite-deep": "The original Flux palette: rounded cards and soft depth, in light and dark.",
};

/** A per-browser display preference, not platform configuration: it writes
 *  the same localStorage keys as the header theme selectors, and useTheme
 *  keeps both in step. Nothing here is saved server-side. */
export function AppearancePanel() {
  const { variant, setVariant } = useTheme();

  return (
    <Card className="integration-form">
      <div className="section-heading">
        <div>
          <span className="eyebrow">Display preference</span>
          <h2>Theme variant</h2>
          <p>Applies at once and is stored in this browser only, in the same setting as the theme picker in the header. Light or dark mode stays on the header toggle.</p>
        </div>
        <Palette size={18} />
      </div>
      <div className="form-grid">
        <label>
          <span>Variant</span>
          <select
            value={variant}
            onChange={(event) => setVariant(event.target.value as ThemeVariant)}
            aria-describedby="appearance-variant-note"
          >
            {themeVariants.map((option) => (
              <option key={option.id} value={option.id}>{option.label}</option>
            ))}
          </select>
        </label>
        <p className="muted full" id="appearance-variant-note" style={{ margin: 0 }}>
          {variantDescriptions[variant]}
        </p>
      </div>
    </Card>
  );
}

function formatBytes(bytes: number): string {
  if (!bytes) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const exponent = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
  return `${(bytes / 1024 ** exponent).toFixed(exponent ? 1 : 0)} ${units[exponent]}`;
}

/** Both storage engines at a glance. The analytical row is filesystem-only
 *  by design; opening the mutable DuckDB file from the web process is what
 *  caused the 2026-07-29 outage. */
export function DatabaseHealthPanel() {
  const [health, setHealth] = useState<DatabaseHealth | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    api.databaseHealth().then(setHealth).catch(() => setFailed(true));
  }, []);

  return (
    <Card className="operations-health-card">
      <div className="section-heading">
        <div>
          <span className="eyebrow">Storage engines</span>
          <h2>Database health</h2>
          <p>
            The PostgreSQL control plane holds operational state; DuckDB holds the
            analytical estate. Analytical figures are read from filesystem metadata
            only, never by opening the mutable database.
          </p>
        </div>
        <Database size={18} />
      </div>
      {failed && <p className="muted">Database health is unavailable right now.</p>}
      {!failed && !health && <p className="muted">Loading…</p>}
      {health && (
        <div className="db-health-grid">
          <div className="db-health-item">
            <h3>Control plane</h3>
            <span className={`pill pill--${health.controlPlane.reachable ? "flux" : "danger"}`}>
              {health.controlPlane.reachable ? "Reachable" : "Unreachable"}
            </span>
            <dl>
              <dt>Engine</dt><dd>{titleCase(health.controlPlane.engine)}</dd>
              <dt>Round trip</dt>
              <dd>{health.controlPlane.latencyMs === null ? "—" : `${health.controlPlane.latencyMs} ms`}</dd>
              {health.controlPlane.error && (<><dt>Error</dt><dd>{health.controlPlane.error}</dd></>)}
            </dl>
          </div>
          <div className="db-health-item">
            <h3>Analytical store</h3>
            <span className={`pill pill--${health.analytical.exists ? "flux" : "danger"}`}>
              {health.analytical.exists ? "Present" : "Missing"}
            </span>
            <dl>
              <dt>Engine</dt><dd>{titleCase(health.analytical.engine)}</dd>
              <dt>Size</dt><dd>{formatBytes(health.analytical.sizeBytes)}</dd>
              <dt>Last written</dt>
              <dd>{health.analytical.modifiedAt ? relativeTime(health.analytical.modifiedAt) : "—"}</dd>
              <dt>Writer lease</dt>
              <dd>{health.analytical.writerLeaseHeld === null ? "Unknown" : health.analytical.writerLeaseHeld ? "Held" : "Free"}</dd>
              {health.analytical.error && (<><dt>Error</dt><dd>{health.analytical.error}</dd></>)}
            </dl>
          </div>
        </div>
      )}
    </Card>
  );
}

/** Collector schedules, last outcome, and on-demand runs for the sources the
 *  in-app queue can drive. Scheduled WebJob collectors are shown read-only
 *  rather than granting this process Kudu access to trigger itself. */
export function JobControlPanel() {
  const [jobs, setJobs] = useState<AdminJob[] | null>(null);
  const [busySource, setBusySource] = useState("");
  const [message, setMessage] = useState("");
  const [failure, setFailure] = useState("");

  const load = useCallback(() => {
    api.adminJobs().then((value) => setJobs(value.jobs)).catch(() => setJobs([]));
  }, []);
  useEffect(load, [load]);

  function run(job: AdminJob) {
    setBusySource(job.triggerSource);
    setMessage("");
    setFailure("");
    api.runAdminJob(job.triggerSource)
      .then(() => {
        setMessage(`${job.label} queued. The worker picks it up within a minute.`);
        load();
      })
      .catch((reason) => setFailure(reason.message))
      .finally(() => setBusySource(""));
  }

  return (
    <Card className="operations-health-card">
      <div className="section-heading">
        <div>
          <span className="eyebrow">Collection schedule</span>
          <h2>Jobs</h2>
          <p>
            Every collector, its cadence, and its last outcome. Azure metadata
            sources can be queued on demand; cost and telemetry collectors run on
            their own paced schedules to protect API quota.
          </p>
        </div>
        <RefreshCw size={18} />
      </div>
      {message && <div className="inline-alert"><Check size={16} />{message}</div>}
      {failure && <div className="inline-alert inline-alert--error">{failure}</div>}
      {!jobs && <p className="muted">Loading…</p>}
      {jobs && (
        <div className="job-table">
          <div className="job-row job-row--header">
            <span>Collector</span><span>Cadence</span><span>Last run</span><span />
          </div>
          {jobs.map((job) => (
            <div className="job-row" key={job.source}>
              <span>
                <strong>{job.label}</strong>
                {job.lastAttemptStatus === "failed" && job.lastAttemptMessage && (
                  <small title={job.lastAttemptMessage}>{job.lastAttemptMessage}</small>
                )}
              </span>
              <span>{job.schedule || "—"}</span>
              <span>
                {job.observedAt ? relativeTime(job.observedAt) : "Never"}
                <small>
                  {job.rowCount.toLocaleString()} rows
                  {job.health && job.health !== "healthy" ? ` · ${titleCase(job.health)}` : ""}
                </small>
              </span>
              {job.triggerSource ? (
                <button
                  className="button button--ghost"
                  onClick={() => run(job)}
                  disabled={Boolean(busySource)}
                >
                  <Play size={13} />{busySource === job.triggerSource ? "Queuing…" : "Run now"}
                </button>
              ) : (
                <span className="muted" title="Runs on its own schedule to protect API quota.">
                  Scheduled
                </span>
              )}
            </div>
          ))}
        </div>
      )}
    </Card>
  );
}

export function RightsizingProposalControl() {
  const [status, setStatus] = useState<RightsizingProposalStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [failure, setFailure] = useState("");

  const load = useCallback(() => {
    api.rightsizingProposalStatus().then(setStatus).catch(() => setStatus(null));
  }, []);
  useEffect(load, [load]);

  function refresh() {
    setBusy(true);
    setMessage("");
    setFailure("");
    api.refreshRightsizingProposal()
      .then((result) => {
        setMessage(
          `Flux proposal refreshed: ${result.bucketCount ?? 0} commitment buckets, `
          + `${result.waste ?? 0} waste exclusions, ${result.provisional ?? 0} provisional placements, `
          + `${result.review ?? 0} kept on demand for technical review, `
          + `${result.savingsPlan ?? 0} Savings Plan candidates, and `
          + `${currency(result.modeledMonthlySavings ?? 0)}/month retail-reconciled savings.`,
        );
        load();
      })
      .catch((reason) => setFailure(reason.message))
      .finally(() => setBusy(false));
  }

  return (
    <Card className="integration-form">
      <div className="section-heading">
        <div>
          <span className="eyebrow">Optimization planning</span>
          <h2>Flux right-sizing proposal</h2>
          <p>
            Regenerated every three days from governed telemetry, waste findings,
            reservation coverage, Advisor recommendations, and retail pricing. The
            system board is read-only; planners work from an editable copy.
          </p>
        </div>
        <Sparkles size={18} />
      </div>
      {message && <div className="inline-alert"><Check size={16} />{message}</div>}
      {failure && <div className="inline-alert inline-alert--error">{failure}</div>}
      <dl className="integration-detail-list">
        <div><dt>Board</dt><dd>{status?.board?.name ?? "Not generated yet"}</dd></div>
        <div><dt>Last refreshed</dt><dd>{status?.lastRefreshedAt ? absoluteTime(status.lastRefreshedAt) : "Never"}</dd></div>
        <div><dt>Next scheduled refresh</dt><dd>{status?.nextRefreshAt ? absoluteTime(status.nextRefreshAt) : "Pending"}</dd></div>
      </dl>
      <div className="form-actions">
        <button className="button" onClick={refresh} disabled={busy}>
          <RefreshCw className={busy ? "spin" : ""} size={16} />
          {busy ? "Building proposal…" : "Refresh proposal now"}
        </button>
      </div>
    </Card>
  );
}

/** Retention windows are environment-driven and were previously invisible.
 *  Read-only: changing them is a deployment concern, not a runtime toggle. */
export function RetentionPanel() {
  const [policies, setPolicies] = useState<RetentionPolicy[] | null>(null);

  useEffect(() => {
    api.retentionPolicies().then((value) => setPolicies(value.policies)).catch(() => setPolicies([]));
  }, []);

  return (
    <Card className="integration-form">
      <div className="section-heading">
        <div>
          <span className="eyebrow">Data governance</span>
          <h2>Retention</h2>
          <p>How long each class of retained data is kept. Set at deployment time; shown here for audit and review.</p>
        </div>
        <ShieldCheck size={18} />
      </div>
      {!policies && <p className="muted">Loading…</p>}
      {policies && (
        <div className="retention-list">
          {policies.map((policy) => (
            <div key={policy.name}>
              <strong>{policy.name}</strong>
              <span className="retention-days">{policy.days === null ? "Tiered" : `${policy.days} days`}</span>
              <small>{policy.note} · <code>{policy.setting}</code></small>
            </div>
          ))}
        </div>
      )}
    </Card>
  );
}

/** Who last changed each governed configuration surface. */
export function AuditPanel() {
  const [entries, setEntries] = useState<AuditEntry[] | null>(null);

  useEffect(() => {
    api.configurationAudit().then((value) => setEntries(value.entries)).catch(() => setEntries([]));
  }, []);

  return (
    <Card className="integration-form">
      <div className="section-heading">
        <div>
          <span className="eyebrow">Change history</span>
          <h2>Configuration audit</h2>
          <p>Most recent change to each governed configuration surface.</p>
        </div>
        <History size={18} />
      </div>
      {!entries && <p className="muted">Loading…</p>}
      {entries && !entries.length && (
        <p className="muted">No configuration changes recorded yet.</p>
      )}
      {entries && entries.length > 0 && (
        <div className="audit-list">
          {entries.map((entry, index) => (
            <div key={`${entry.surface}-${entry.scope}-${index}`}>
              <span>
                <strong>{entry.surface}</strong>
                {entry.scope ? ` · ${entry.scope}` : ""}
              </span>
              <span className="muted">
                {entry.updatedBy} · {entry.updatedAt ? absoluteTime(entry.updatedAt) : "—"}
              </span>
            </div>
          ))}
        </div>
      )}
    </Card>
  );
}

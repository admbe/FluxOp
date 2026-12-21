import { AlertTriangle, CircleDollarSign, Database, Download, HardDrive, ShieldCheck } from "lucide-react";
import { useEffect, useMemo, useState } from "react";

import { isAbortError, request } from "../api";
import { absoluteTime } from "../format";

import { Card, EmptyState, ErrorPanel, Loading, Tabs } from "./Ui";

/** One classified resource, with the evidence behind its verdict. */
export interface StorageAuditFinding {
  resourceId: string;
  name: string;
  resourceType: string;
  status: "dormant" | "suspect" | "live";
  subscriptionName: string;
  resourceGroup: string;
  region: string;
  sku: string;
  sizeGiB: number | null;
  cost30: number | null;
  costAnnualized: number | null;
  evidence: string;
  missingEvidence: string;
  action: string;
}

interface StorageAuditPayload {
  status: "ok" | "not_collected";
  message?: string;
  run?: {
    runId: string;
    completedAt: string | null;
    status: string;
    message: string;
    resources: number;
    dormant: number;
    suspect: number;
    dormantCost30d: number | null;
    currency: string;
  };
  summary?: {
    cost30: number;
    dormantCost30d: number;
    dormantCostAnnualized: number;
    byStatus: Record<string, { count: number; cost30: number }>;
    byType: Record<string, { count: number; cost30: number }>;
  };
  findings?: StorageAuditFinding[];
  method?: Record<string, string>;
}

const TYPE_LABELS: Record<string, string> = {
  "microsoft.storage/storageaccounts": "Storage account",
  "microsoft.compute/disks": "Disk",
  "microsoft.compute/snapshots": "Snapshot",
  "microsoft.compute/restorepointcollections": "Restore points",
  "microsoft.recoveryservices/vaults": "Backup vault",
  "microsoft.operationalinsights/workspaces": "Log Analytics",
};

type View = "dormant" | "suspect" | "live";

function money(value: number | null | undefined, code: string): string {
  if (value === null || value === undefined) return "n/a";
  return new Intl.NumberFormat("en-US", { style: "currency", currency: code || "USD", maximumFractionDigits: 0 }).format(value);
}

function statusPill(status: string): string {
  if (status === "dormant") return "pill pill--warning";
  if (status === "suspect") return "pill pill--muted";
  return "pill";
}

export function StorageAuditReport({ active }: { active: boolean }) {
  const [data, setData] = useState<StorageAuditPayload | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [view, setView] = useState<View>("dormant");

  useEffect(() => {
    if (!active) return;
    const ac = new AbortController();
    setLoading(true);
    request<StorageAuditPayload>("/reports/storage-audit", { signal: ac.signal })
      .then((value) => {
        if (ac.signal.aborted) return;
        setData(value);
        setError("");
      })
      .catch((reason) => {
        if (isAbortError(reason)) return;
        setError(reason instanceof Error ? reason.message : "The storage audit could not be loaded.");
      })
      .finally(() => {
        if (!ac.signal.aborted) setLoading(false);
      });
    return () => ac.abort();
  }, [active]);

  const rows = useMemo(
    () => (data?.findings ?? []).filter((item) => item.status === view),
    [data, view],
  );

  if (error) return <ErrorPanel title="Storage audit unavailable" message={error} />;
  if (!data) return loading ? <Loading label="Reading the storage audit…" /> : null;
  if (data.status !== "ok" || !data.run || !data.summary) {
    return (
      <EmptyState
        title="No storage audit yet"
        description={data.message ?? "Run the flux-storage-audit WebJob to classify the estate's storage."}
      />
    );
  }

  const { run, summary } = data;
  const currency = run.currency || "USD";

  return (
    <div className="sqlw">
      <div className="report-section-heading">
        <div>
          <span>Estate hygiene</span>
          <h2>Dormant storage</h2>
          <p>
            Every storage account, unattached disk and backup vault in the estate, classified on positive evidence:
            capacity in <strong>all four</strong> storage services (blob, table, queue and file), transactions over 14 days,
            and what still references it. Collected {run.completedAt ? absoluteTime(run.completedAt) : "—"}.
          </p>
        </div>
        <div className="sqlw__toolbar">
          {loading && <span className="muted">Refreshing…</span>}
          <a className="button button--ghost" href={`/api/reports/storage-audit/export?status=${view}`}>
            <Download size={16} /> CSV
          </a>
          <a className="button button--secondary" href={`/api/reports/storage-audit/export?format=xlsx`}>
            <Download size={16} /> Excel
          </a>
        </div>
      </div>

      <div className="sqlw__metrics">
        <Card className="report-metric">
          <AlertTriangle size={18} />
          <span>Dormant</span>
          <strong>{run.dormant.toLocaleString("en-US")}</strong>
          <small>{money(summary.dormantCost30d, currency)} per 30 days</small>
        </Card>
        <Card className="report-metric">
          <CircleDollarSign size={18} />
          <span>Annualized waste</span>
          <strong>{money(summary.dormantCostAnnualized, currency)}</strong>
          <small>if nothing changes</small>
        </Card>
        <Card className="report-metric">
          <Database size={18} />
          <span>Suspect</span>
          <strong>{run.suspect.toLocaleString("en-US")}</strong>
          <small>evidence incomplete — named per row</small>
        </Card>
        <Card className="report-metric">
          <ShieldCheck size={18} />
          <span>Classified</span>
          <strong>{run.resources.toLocaleString("en-US")}</strong>
          <small>{money(summary.cost30, currency)} of storage in the window</small>
        </Card>
      </div>

      <Tabs<View>
        label="Storage audit views"
        panels={[]}
        active={view}
        onChange={setView}
        tabs={[
          { id: "dormant", label: "Dormant", badge: run.dormant || undefined },
          { id: "suspect", label: "Suspect", badge: run.suspect || undefined },
          { id: "live", label: "Live" },
        ]}
      />

      <Card>
        {rows.length === 0 ? (
          <EmptyState title="Nothing in this category" description="The audit found no resources with this verdict." />
        ) : (
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Resource</th>
                  <th>Type</th>
                  <th>Where</th>
                  <th className="numeric">Size (GiB)</th>
                  <th className="numeric">30 days</th>
                  <th className="numeric">Per year</th>
                  <th>Evidence</th>
                  <th>{view === "suspect" ? "Missing evidence" : "Proposed action"}</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((item) => (
                  <tr key={item.resourceId}>
                    <td>
                      <strong>{item.name}</strong>
                      <br />
                      <span className={statusPill(item.status)}>{item.status}</span> <small className="muted">{item.sku}</small>
                    </td>
                    <td>{TYPE_LABELS[item.resourceType] ?? item.resourceType}</td>
                    <td>
                      {item.subscriptionName || "—"}
                      <br />
                      <small className="muted">{item.resourceGroup} · {item.region}</small>
                    </td>
                    <td className="numeric">{item.sizeGiB === null ? "—" : item.sizeGiB.toLocaleString("en-US")}</td>
                    <td className="numeric">{money(item.cost30, currency)}</td>
                    <td className="numeric">{money(item.costAnnualized, currency)}</td>
                    <td>{item.evidence}</td>
                    <td>{view === "suspect" ? item.missingEvidence || "—" : item.action}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      <Card className="sqlw__method">
        <h3>
          <HardDrive size={16} /> How a verdict is reached
        </h3>
        <ul>
          <li><strong>Dormant</strong> — {data.method?.dormant}</li>
          <li><strong>Suspect</strong> — {data.method?.suspect}</li>
          <li><strong>Live</strong> — {data.method?.live}</li>
          <li><strong>Caveats</strong> — {data.method?.caveats}</li>
          <li>The audit never deletes anything. Every row is a proposal for a person to review.</li>
        </ul>
      </Card>
    </div>
  );
}

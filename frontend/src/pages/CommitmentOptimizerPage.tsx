import { PlayCircle, Download, ShieldCheck, ShieldAlert, ShieldQuestion, GitCompareArrows } from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Area,
  AreaChart,
  CartesianGrid,
  Legend,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { api } from "../api";
import { Card, EmptyState, ErrorPanel, Loading, PageHeader, Tabs } from "../components/Ui";
import { absoluteTime, currency, percent, titleCase } from "../format";
import type {
  CommitmentOptimizerHour,
  CommitmentOptimizerRun,
  CommitmentOptimizerRunDetail,
  CommitmentOptimizerStatus,
  CommitmentRunComparison,
} from "../types";

const COMMITMENT_OPTIMIZER_GUIDE_URL = "https://doc.fluxop.ai/features/commitment-optimizer";

const PORTFOLIO_LABELS: Record<string, string> = {
  payg: "PAYG baseline",
  existing_commitments: "Existing commitments",
  ri_only: "Reservation only",
  sp_only: "Savings Plan only",
  blended: "Blended RI + SP",
};

const READINESS_ICONS: Record<string, typeof ShieldCheck> = {
  PURCHASE_READY: ShieldCheck,
  REVIEW_REQUIRED: ShieldQuestion,
  DIRECTIONAL_ONLY: ShieldQuestion,
  BLOCKED: ShieldAlert,
};

export function CommitmentOptimizerPage({ canManage }: { canManage: boolean }) {
  const [status, setStatus] = useState<CommitmentOptimizerStatus | null>(null);
  const [detail, setDetail] = useState<CommitmentOptimizerRunDetail | null>(null);
  const [hours, setHours] = useState<CommitmentOptimizerHour[]>([]);
  const [runs, setRuns] = useState<CommitmentOptimizerRun[]>([]);
  // A run opened from Run history and shown read only. null: the page shows
  // the newest completed run.
  const [viewRunId, setViewRunId] = useState<string | null>(null);
  const [comparison, setComparison] = useState<CommitmentRunComparison | null>(null);
  const [compareBase, setCompareBase] = useState("");
  const [compareTarget, setCompareTarget] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [tab, setTab] = useState<"summary" | "scenarios" | "hourly" | "gates" | "runs">("summary");
  const [lookbackDays, setLookbackDays] = useState(30);
  const [riskProfile, setRiskProfile] = useState<"conservative" | "balanced" | "aggressive">("balanced");
  const [term, setTerm] = useState<"P1Y" | "P3Y">("P1Y");

  const loadRun = useCallback(
    (runId: string) =>
      Promise.all([api.commitmentOptimizerRun(runId), api.commitmentOptimizerHourly(runId)]).then(
        ([run, hourly]) => {
          setDetail(run);
          setHours(hourly.hours);
        },
      ),
    [],
  );

  // Status, run history, and the newest COMPLETED run. A newer run that
  // failed or is still running gets a notice instead of hiding the last good
  // result behind an empty one.
  const load = useCallback(
    () =>
      Promise.all([api.commitmentOptimizerStatus(), api.commitmentOptimizerRuns(50)])
        .then(([value, list]) => {
          setStatus(value);
          setRuns(list.runs);
          setViewRunId(null);
          if (value.latestCompletedRun) return loadRun(value.latestCompletedRun.runId);
          setDetail(null);
          setHours([]);
        })
        .catch((reason) => setError(reason.message)),
    [loadRun],
  );

  useEffect(() => {
    load();
  }, [load]);

  function runOptimizer() {
    setBusy(true);
    setError("");
    api
      .startCommitmentOptimizerRun({ lookbackDays, riskProfile, term })
      // Refresh the whole page from the server: tiles, gates, chart, run
      // history, and the notice about any newer unfinished run.
      .then(() => load())
      .catch((reason) => {
        setError(reason.message);
        // A failed run is still recorded; reload so its notice and history
        // row appear alongside the error.
        return load();
      })
      .finally(() => setBusy(false));
  }

  function openRun(runId: string) {
    setError("");
    const isLatestCompleted = runId === status?.latestCompletedRun?.runId;
    loadRun(runId)
      .then(() => {
        setViewRunId(isLatestCompleted ? null : runId);
        setTab("summary");
      })
      .catch((reason) => setError(reason.message));
  }

  function backToLatest() {
    setError("");
    load();
  }

  function decide(recommendationId: string, decision: "approved" | "rejected") {
    const runId = detail?.run?.runId;
    api
      .decideCommitmentRecommendation(recommendationId, decision)
      .then(() => (runId ? api.commitmentOptimizerRun(runId).then(setDetail) : undefined))
      .catch((reason) => setError(reason.message));
  }

  function compareRuns() {
    if (!compareBase || !compareTarget) return;
    api
      .compareCommitmentOptimizerRuns(compareBase, compareTarget)
      .then(setComparison)
      .catch((reason) => setError(reason.message));
  }

  // The run-start response can come back without a run at all (the
  // author already guards value.run?.runId on that path), so every read
  // through detail.run has to tolerate its absence -- otherwise the
  // first render after clicking Run optimizer throws and the error
  // boundary replaces the whole page.
  const summary = detail?.run?.summary;
  const portfolios = summary?.portfolios ?? {};
  const recommended = summary?.recommendedPortfolio ?? "";
  const runCurrency = detail?.run?.currency || summary?.currency || "USD";
  const readiness = detail?.run?.readiness || "";
  const ReadinessIcon = READINESS_ICONS[readiness] ?? ShieldQuestion;
  const reviewEvents = summary?.reviewEvents ?? [];
  const backtest = summary?.backtest ?? null;
  const readOnly = viewRunId !== null;
  const runCompleted = detail?.run?.status === "completed";
  // Decisions and manifests belong to the run the page opens by default; a
  // run opened from history is read only.
  const canAct = canManage && !readOnly && runCompleted;
  const latestCompletedRun = status?.latestCompletedRun ?? null;
  // The newest run when it did not complete: it failed, or is still running.
  const newerUnfinishedRun =
    status?.latestRun
    && status.latestRun.status !== "completed"
    && status.latestRun.runId !== latestCompletedRun?.runId
      ? status.latestRun
      : null;
  const runStarted = (run: { startedAt: string | null; runId: string }) =>
    run.startedAt ? absoluteTime(run.startedAt) : run.runId;

  const chartData = useMemo(
    () =>
      hours.map((hour) => ({
        hour: hour.hour.slice(5, 16).replace("T", " "),
        riCovered: Number(hour.riCoveredCost.toFixed(2)),
        spCovered: Number(hour.spCoveredCost.toFixed(2)),
        payg: Number(hour.paygCost.toFixed(2)),
        waste: Number(hour.spWaste.toFixed(2)),
      })),
    [hours],
  );

  if (error && !status) return <ErrorPanel message={error} />;
  if (!status) return <Loading />;

  if (!status.enabled) {
    return (
      <div>
        <PageHeader
          eyebrow="FinOps"
          title="Commitment optimizer"
          description="Hourly Reservation and Savings Plan portfolio optimization over governed FOCUS evidence."
          docsUrl={COMMITMENT_OPTIMIZER_GUIDE_URL}
        />
        <Card>
          <EmptyState
            title="Optimizer disabled"
            description="Set FLUX_COMMITMENT_OPTIMIZER_ENABLED=true to enable the Azure Commitment Purchase Optimizer. Until then the right-sizing plan keeps producing directional candidates only."
          />
        </Card>
      </div>
    );
  }

  return (
    <div>
      <PageHeader
        eyebrow="FinOps"
        title="Commitment optimizer"
        description="Exact, explainable Reservation and Savings Plan purchase portfolios simulated hour by hour from governed FOCUS evidence. Flux never purchases commitments automatically."
        docsUrl={COMMITMENT_OPTIMIZER_GUIDE_URL}
        action={
          canManage ? (
            <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
              <select
                className="input"
                value={lookbackDays}
                onChange={(event) => setLookbackDays(Number(event.target.value))}
                aria-label="Lookback days"
              >
                <option value={7}>7-day lookback</option>
                <option value={30}>30-day lookback</option>
                <option value={60}>60-day lookback</option>
              </select>
              <select
                className="input"
                value={riskProfile}
                onChange={(event) => setRiskProfile(event.target.value as typeof riskProfile)}
                aria-label="Risk profile"
              >
                <option value="conservative">Conservative</option>
                <option value="balanced">Balanced</option>
                <option value="aggressive">Aggressive</option>
              </select>
              <select
                className="input"
                value={term}
                onChange={(event) => setTerm(event.target.value as typeof term)}
                aria-label="Term"
              >
                <option value="P1Y">1-year term</option>
                <option value="P3Y">3-year term</option>
              </select>
              <button className="button" onClick={runOptimizer} disabled={busy}>
                <PlayCircle size={15} /> {busy ? "Optimizing…" : "Run optimizer"}
              </button>
              {detail?.run?.runId && canAct && readiness !== "BLOCKED" && readiness !== "DIRECTIONAL_ONLY" && (
                <a
                  className="button button--secondary"
                  href={api.commitmentOptimizerManifestUrl(detail.run!.runId, "csv")}
                >
                  <Download size={15} /> Manifest CSV
                </a>
              )}
            </div>
          ) : undefined
        }
      />

      {error ? <ErrorPanel message={error} /> : null}

      {newerUnfinishedRun && !readOnly ? (
        <Card className="report-lineage-card" style={{ marginBottom: "var(--space-4)" }}>
          <strong>
            {newerUnfinishedRun.status === "failed" ? "The newest run failed" : "A newer run has not finished"}
          </strong>
          <span>
            {newerUnfinishedRun.status === "failed"
              ? `The run started ${runStarted(newerUnfinishedRun)} failed${newerUnfinishedRun.error ? `: ${newerUnfinishedRun.error}` : "."}`
              : `The run started ${runStarted(newerUnfinishedRun)} is still ${newerUnfinishedRun.status}. If it stays that way, it stopped without finishing.`}
          </span>
          <small>
            {latestCompletedRun
              ? `Showing the most recent completed run, started ${runStarted(latestCompletedRun)}. Open the newer run from Run history.`
              : "No run has completed yet."}
          </small>
        </Card>
      ) : null}

      {readOnly && detail?.run ? (
        <Card className="report-lineage-card" style={{ marginBottom: "var(--space-4)" }}>
          <span>
            Viewing the run started {runStarted(detail.run)} ({detail.run.status}), read only. Decisions and the
            manifest are available on the latest completed run.
          </span>
          <div>
            <button className="button button--secondary" onClick={backToLatest}>
              Back to the latest completed run
            </button>
          </div>
        </Card>
      ) : null}

      {!detail ? (
        <Card className="co-status">
          <EmptyState
            title={newerUnfinishedRun ? "No completed optimization run yet" : "No optimization run yet"}
            description="Run the optimizer to build purchase-ready portfolios from the latest governed FOCUS evidence, negotiated price sheet, and commitment inventory."
          />
        </Card>
      ) : (
        <>
          {/* Reports' summary, lineage, chart-title and table classes. Nothing
              in styles.css sizes a bare h2, p, strong or li, so without them
              this page fell back to browser defaults (24px headings, 16px
              bold figures) and read larger and heavier than every other page. */}
          <div className="report-metrics-grid co-status">
            <Card>
              <small>Purchase readiness</small>
              <strong style={{ display: "flex", alignItems: "center", gap: 6 }}>
                <ReadinessIcon size={16} /> {readiness.replaceAll("_", " ")}
              </strong>
            </Card>
            <Card>
              <small>Recommended portfolio</small>
              <strong>{PORTFOLIO_LABELS[recommended] ?? recommended}</strong>
            </Card>
            <Card>
              <small>Annual cost (PAYG)</small>
              <strong>{currency(portfolios.payg?.annualizedCost ?? null, runCurrency)}</strong>
            </Card>
            <Card>
              <small>Annual cost (recommended)</small>
              <strong>{currency(portfolios[recommended]?.annualizedCost ?? null, runCurrency)}</strong>
            </Card>
            <Card>
              <small>Annual savings</small>
              <strong>{currency(portfolios[recommended]?.annualizedSavings ?? null, runCurrency)}</strong>
            </Card>
            <Card>
              <small>Contracted ESR</small>
              <strong>{percent((portfolios[recommended]?.contractedEsr ?? 0) * 100)}</strong>
            </Card>
            <Card>
              <small>Coverage</small>
              <strong>{percent((portfolios[recommended]?.coverage ?? 0) * 100)}</strong>
            </Card>
            <Card>
              <small>Commitment waste</small>
              <strong>{currency(portfolios[recommended]?.waste ?? null, runCurrency)}</strong>
            </Card>
          </div>

          {summary?.directionalPricing || detail.run?.error || backtest || reviewEvents.length > 0 ? (
            <Card className="report-lineage-card" style={{ marginBottom: "var(--space-4)" }}>
              {summary?.directionalPricing ? (
                <span>
                  Directional pricing in use: some usage or commitments had no negotiated rate for this term, so
                  their figures use retail or substitute rates and are reference only. The manifest follows
                  purchase readiness, not this note: it is offered for Purchase ready and Review required runs,
                  so confirm those lines&apos; prices before purchasing.
                </span>
              ) : null}
              {detail.run?.error ? <span>{detail.run?.error}</span> : null}
              {backtest ? (
                <span>
                  Backtest (train {backtest.trainHours}h / holdout {backtest.holdoutHours}h): in-sample
                  savings {currency(backtest.inSampleSavings, runCurrency)}, holdout savings{" "}
                  {currency(backtest.holdoutSavings, runCurrency)}, holdout waste{" "}
                  {currency(backtest.holdoutWaste, runCurrency)} —{" "}
                  {backtest.stable
                    ? "stable across windows."
                    : "holdout performance degrades materially; treat savings as upper-bound."}
                </span>
              ) : null}
              {reviewEvents.length > 0 ? (
                <>
                  <strong>Review events</strong>
                  {reviewEvents.map((event, index) => (
                    <small key={`${event.type}-${index}`}>
                      {titleCase(event.type)}: {event.detail}
                    </small>
                  ))}
                </>
              ) : null}
            </Card>
          ) : null}

          <Tabs
            panels={[]}
            tabs={[
              { id: "summary", label: "Purchase plan" },
              { id: "scenarios", label: "Portfolios", badge: detail.scenarios.length },
              { id: "hourly", label: "Hourly evidence", badge: hours.length },
              { id: "gates", label: "Data-quality gates" },
              { id: "runs", label: "Run history", badge: runs.length },
            ]}
            active={tab}
            onChange={setTab}
            label="Commitment optimizer views"
          />

          {tab === "summary" && (
            <Card className="report-table-card co-recommendations">
              <div className="chart-title"><div><h2>Exact purchase recommendations</h2></div></div>
              {detail.recommendations.length === 0 ? (
                <EmptyState title="No recommendations" description="This run produced no commitment recommendations." />
              ) : (
                <div className="report-table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>Action</th>
                        <th>Type</th>
                        <th>SKU / commitment</th>
                        <th>Region</th>
                        <th>Qty</th>
                        <th>Term</th>
                        <th>Expected cost</th>
                        <th>Expected savings</th>
                        <th>Status</th>
                        {canAct ? <th>Decision</th> : null}
                      </tr>
                    </thead>
                    <tbody>
                      {detail.recommendations.map((rec) => (
                        <tr key={rec.recommendationId}>
                          <td>{titleCase(rec.action)}</td>
                          <td>{rec.commitmentType.replaceAll("_", " ")}</td>
                          <td>
                            {rec.commitmentType === "savings_plan"
                              ? `${currency(rec.hourlyCommitment, runCurrency)}/hour`
                              : rec.sku || "—"}
                          </td>
                          <td>{rec.region || "—"}</td>
                          <td>{rec.quantity || "—"}</td>
                          <td>{rec.term || "—"}</td>
                          <td>{currency(rec.expectedCost, runCurrency)}</td>
                          <td>{currency(rec.expectedSavings, runCurrency)}</td>
                          <td>{rec.status}</td>
                          {canAct ? (
                            <td>
                              {rec.decisionBy ? (
                                <span>{rec.status} by {rec.decisionBy}</span>
                              ) : rec.action === "buy_now" || rec.action === "review" ? (
                                <div style={{ display: "flex", gap: 6, justifyContent: "flex-end" }}>
                                  <button className="button button--secondary" onClick={() => decide(rec.recommendationId, "approved")}>
                                    Approve
                                  </button>
                                  <button className="button button--secondary" onClick={() => decide(rec.recommendationId, "rejected")}>
                                    Reject
                                  </button>
                                </div>
                              ) : (
                                <span>—</span>
                              )}
                            </td>
                          ) : null}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
              <p className="chart-method-note" style={{ margin: "8px 0 0" }}>
                The purchase manifest lists this run&apos;s buy_now and review Reservation and Savings Plan lines,
                leaving out any an administrator rejected.
              </p>
            </Card>
          )}

          {tab === "scenarios" && (
            <Card className="report-table-card co-portfolios">
              <div className="chart-title"><div><h2>Portfolio comparison</h2></div></div>
              <div className="report-table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>Portfolio</th>
                      <th>Total cost</th>
                      <th>Savings</th>
                      <th>Contracted ESR</th>
                      <th>Coverage</th>
                      <th>RI utilization</th>
                      <th>SP utilization</th>
                      <th>Waste</th>
                      <th>Downside savings</th>
                    </tr>
                  </thead>
                  <tbody>
                    {Object.entries(portfolios).map(([name, p]) => (
                      <tr key={name} style={name === recommended ? { fontWeight: 600 } : undefined}>
                        <td>{PORTFOLIO_LABELS[name] ?? name}{name === recommended ? " (recommended)" : ""}</td>
                        <td>{currency(p.totalCost, runCurrency)}</td>
                        <td>{currency(p.savings, runCurrency)}</td>
                        <td>{percent(p.contractedEsr * 100)}</td>
                        <td>{percent(p.coverage * 100)}</td>
                        <td>{percent(p.riUtilization * 100)}</td>
                        <td>{percent(p.spUtilization * 100)}</td>
                        <td>{currency(p.waste, runCurrency)}</td>
                        <td>{currency(p.downsideSavings, runCurrency)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </Card>
          )}

          {tab === "hourly" && (
            <Card className="chart-card co-hourly">
              <div className="chart-title"><div><h2>Hourly benefit waterfall</h2></div></div>
              {hours.length === 0 ? (
                <EmptyState title="No hourly evidence" description="This run has no stored hourly evidence." />
              ) : (
                <ResponsiveContainer width="100%" height={320}>
                  <AreaChart data={chartData}>
                    <CartesianGrid strokeDasharray="3 3" stroke="rgb(var(--border))" />
                    <XAxis dataKey="hour" tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 10 }} minTickGap={40} />
                    <YAxis tick={{ fill: "rgb(var(--text-muted))", fontSize: 10 }} tickFormatter={(value) => currency(Number(value), runCurrency)} />
                    <Tooltip formatter={(value) => currency(Number(value), runCurrency)} />
                    <Legend />
                    <Area type="monotone" dataKey="riCovered" name="RI covered" stackId="1" stroke="#0f9d8c" fill="#0f9d8c" fillOpacity={0.5} />
                    <Area type="monotone" dataKey="spCovered" name="SP covered" stackId="1" stroke="#4f8ef7" fill="#4f8ef7" fillOpacity={0.5} />
                    <Area type="monotone" dataKey="payg" name="PAYG remainder" stackId="1" stroke="#f7b84f" fill="#f7b84f" fillOpacity={0.5} />
                    <Area type="monotone" dataKey="waste" name="SP waste" stackId="1" stroke="#e05d5d" fill="#e05d5d" fillOpacity={0.35} />
                  </AreaChart>
                </ResponsiveContainer>
              )}
            </Card>
          )}

          {tab === "gates" && (
            <Card className="report-table-card co-gates">
              <div className="chart-title"><div><h2>Data-quality gates</h2></div></div>
              <div className="report-table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>Gate</th>
                      <th>Severity</th>
                      <th>Result</th>
                      <th>Detail</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(detail.run?.gates ?? []).map((gate) => (
                      <tr key={gate.name}>
                        <td>{gate.name.replaceAll("_", " ")}</td>
                        <td>{gate.severity}</td>
                        <td>{gate.passed ? "pass" : "fail"}</td>
                        <td>{gate.detail}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </Card>
          )}

          {tab === "runs" && (
            <Card className="report-table-card co-runs">
              <div className="chart-title"><div><h2>Run history and comparison</h2></div></div>
              {runs.length === 0 ? (
                <EmptyState title="No runs yet" description="Run the optimizer to create the first versioned run." />
              ) : (
                <>
                  <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap", marginBottom: 12 }}>
                    <select className="input" value={compareBase} onChange={(e) => setCompareBase(e.target.value)} aria-label="Base run">
                      <option value="">Base run…</option>
                      {runs.map((run) => (
                        <option key={run.runId} value={run.runId}>
                          {run.startedAt ?? run.runId} — {run.readiness || run.status}
                        </option>
                      ))}
                    </select>
                    <select className="input" value={compareTarget} onChange={(e) => setCompareTarget(e.target.value)} aria-label="Comparison run">
                      <option value="">Compare with…</option>
                      {runs.map((run) => (
                        <option key={run.runId} value={run.runId}>
                          {run.startedAt ?? run.runId} — {run.readiness || run.status}
                        </option>
                      ))}
                    </select>
                    <button
                      className="button button--secondary"
                      onClick={compareRuns}
                      disabled={!compareBase || !compareTarget || compareBase === compareTarget}
                    >
                      <GitCompareArrows size={15} /> Compare
                    </button>
                  </div>
                  {comparison ? (
                    <>
                      <div className="report-table-wrap">
                        <table>
                          <thead>
                            <tr>
                              <th>Metric</th>
                              <th>Base</th>
                              <th>Compare</th>
                              <th>Delta</th>
                            </tr>
                          </thead>
                          <tbody>
                            <tr>
                              <td>Recommended portfolio</td>
                              <td>{PORTFOLIO_LABELS[comparison.base.recommendedPortfolio] ?? comparison.base.recommendedPortfolio}</td>
                              <td>{PORTFOLIO_LABELS[comparison.compare.recommendedPortfolio] ?? comparison.compare.recommendedPortfolio}</td>
                              <td>{comparison.recommendationChanged ? "changed" : "unchanged"}</td>
                            </tr>
                            <tr>
                              <td>Annualized cost</td>
                              <td>{currency(comparison.base.annualizedCost, comparison.base.currency)}</td>
                              <td>{currency(comparison.compare.annualizedCost, comparison.compare.currency)}</td>
                              <td>{currency(comparison.deltas.annualizedCost, comparison.compare.currency)}</td>
                            </tr>
                            <tr>
                              <td>Annualized savings</td>
                              <td>{currency(comparison.base.annualizedSavings, comparison.base.currency)}</td>
                              <td>{currency(comparison.compare.annualizedSavings, comparison.compare.currency)}</td>
                              <td>{currency(comparison.deltas.annualizedSavings, comparison.compare.currency)}</td>
                            </tr>
                            <tr>
                              <td>Contracted ESR</td>
                              <td>{percent(comparison.base.contractedEsr * 100)}</td>
                              <td>{percent(comparison.compare.contractedEsr * 100)}</td>
                              <td>{percent(comparison.deltas.contractedEsr * 100)}</td>
                            </tr>
                            <tr>
                              <td>Coverage</td>
                              <td>{percent(comparison.base.coverage * 100)}</td>
                              <td>{percent(comparison.compare.coverage * 100)}</td>
                              <td>{percent(comparison.deltas.coverage * 100)}</td>
                            </tr>
                            <tr>
                              <td>Purchase lines</td>
                              <td>{comparison.base.purchaseLines}</td>
                              <td>{comparison.compare.purchaseLines}</td>
                              <td>{comparison.deltas.purchaseLines}</td>
                            </tr>
                          </tbody>
                        </table>
                      </div>
                      <p className="chart-method-note" style={{ margin: "8px 0 12px" }}>
                        Savings drift {comparison.savingsDriftPercent}% against a{" "}
                        {comparison.materialityThresholdPercent}% materiality threshold —{" "}
                        {comparison.materialChange ? "material change; review the newer run." : "no material change."}
                      </p>
                    </>
                  ) : null}
                  <div className="report-table-wrap">
                    <table>
                      <thead>
                        <tr>
                          <th>Started</th>
                          <th>Readiness</th>
                          <th>Portfolio</th>
                          <th>Risk profile</th>
                          <th>Term</th>
                          <th>Lookback</th>
                          <th>Algorithm</th>
                          <th>Open</th>
                        </tr>
                      </thead>
                      <tbody>
                        {runs.map((run) => (
                          <tr key={run.runId} style={run.runId === detail?.run?.runId ? { fontWeight: 600 } : undefined}>
                            <td>{run.startedAt ?? "—"}</td>
                            <td>
                              {(run.readiness || run.status).replaceAll("_", " ")}
                              {run.status !== "completed" ? ` (${run.status})` : ""}
                            </td>
                            <td>{PORTFOLIO_LABELS[run.recommendedPortfolio] ?? run.recommendedPortfolio ?? "—"}</td>
                            <td>{titleCase(run.riskProfile)}</td>
                            <td>{run.term}</td>
                            <td>{run.lookbackDays}d</td>
                            <td>{run.algorithmVersion}</td>
                            <td>
                              {run.runId === detail?.run?.runId ? (
                                <span>Showing</span>
                              ) : (
                                <button
                                  className="button button--secondary"
                                  onClick={() => openRun(run.runId)}
                                  aria-label={`View the run started ${runStarted(run)}`}
                                >
                                  View
                                </button>
                              )}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </>
              )}
            </Card>
          )}
        </>
      )}
    </div>
  );
}

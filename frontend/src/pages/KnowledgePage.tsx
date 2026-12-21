import { ArrowLeft, Link2, MessageSquare, Save, Search, Trash2 } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";

import { api } from "../api";
import { confidenceClass, confidenceLabel, entityLabel, EvidenceInspector } from "../components/EvidenceInspector";
import { GraphCanvas, type GraphLayout } from "../components/GraphCanvas";
import { InlineError, RequestState } from "../components/RequestState";
import { Card, EmptyState, PageHeader, PromptDialog, Tabs } from "../components/Ui";
import { useContextEnvelope } from "../context";
import { currency, shortType, titleCase } from "../format";
import { useRequest } from "../hooks/useRequest";
import type { KnowledgeCost, KnowledgeEdge, KnowledgeEntityRef, KnowledgeGraphSpec, KnowledgeRecommendationContext, KnowledgeSavedView } from "../types";
import { hashParams, navigateWithParams } from "../viewState";

/**
 * Investigation workspace (assessment/ux-redesign-spec.md §6, §7): one
 * entity as root, a Table and a Graph view of the same authorized result,
 * a purpose selector that sets predicates and direction, a context side
 * slot (Detail | Evidence), and saved views. Selection is shared: a node
 * picked in the graph is the row highlighted in the table and the entity
 * the assistant is grounded on.
 */

const PREDICATE_OPTIONS = ["ATTACHED_TO", "REGISTERS", "MEMBER_OF", "USES", "CONTAINS"] as const;
type Purpose = KnowledgeGraphSpec["mode"];
type Direction = "both" | "in" | "out";
type ResultView = "table" | "graph";
const PURPOSES: { id: Purpose; label: string }[] = [
  { id: "neighborhood", label: "Relationships" },
  { id: "dependencies", label: "Dependencies" },
  { id: "ownership", label: "Ownership" },
  { id: "cost", label: "Cost attribution" },
];

/**
 * Purpose presets, mirroring PURPOSES in api/knowledge/graph.py. The graph
 * endpoint applies them server-side; the one-hop neighbours endpoint takes
 * plain predicates and a direction, so the Table sends the preset itself.
 * "Relationships" stays unfiltered in the Table so classification and
 * containment rows remain listed, as they were before purposes existed.
 */
const PURPOSE_PRESETS: Record<Purpose, { predicates: string[]; direction: Direction }> = {
  neighborhood: { predicates: [], direction: "both" },
  dependencies: { predicates: ["ATTACHED_TO", "MEMBER_OF", "USES"], direction: "in" },
  ownership: { predicates: ["CONTAINS", "MEMBER_OF"], direction: "both" },
  cost: { predicates: ["ATTACHED_TO", "MEMBER_OF", "USES"], direction: "in" },
};

const MAX_DEPTH = 4;

/** URL values are untrusted: anything unknown falls back to the default. */
function parsePurpose(value: string | null): Purpose {
  return PURPOSES.find((item) => item.id === value)?.id ?? "neighborhood";
}

function parseView(value: string | null): ResultView {
  return value === "graph" ? "graph" : "table";
}

function parseDepth(value: string | null): number {
  if (!value) return 2;
  const depth = Math.round(Number(value));
  if (!Number.isFinite(depth)) return 2;
  return Math.min(MAX_DEPTH, Math.max(1, depth));
}

function entityKind(entity: KnowledgeEntityRef | null | undefined): string {
  // Unresolved endpoints and member stubs arrive as {entityId} only.
  if (!entity || entity.unresolved) return "";
  const resourceType = typeof entity.properties?.resourceType === "string" ? entity.properties.resourceType : "";
  if (resourceType) return shortType(resourceType);
  return entity.entityType ? titleCase(entity.entityType) : "";
}

export function KnowledgePage({ canManage = false, onAskFlux }: { canManage?: boolean; onAskFlux?: () => void }) {
  const initial = hashParams();
  const [id, setId] = useState(initial.get("id") ?? "");
  const [report, setReport] = useState(initial.get("report") ?? "");
  const [search, setSearch] = useState("");
  const [predicates, setPredicates] = useState<string[]>([]);
  const [direction, setDirection] = useState<Direction>("both");
  const [purpose, setPurpose] = useState<Purpose>(() => parsePurpose(initial.get("purpose")));
  const [depth, setDepth] = useState(() => parseDepth(initial.get("depth")));
  const [tab, setTab] = useState<ResultView>(() => parseView(initial.get("view")));
  const [layout, setLayout] = useState<GraphLayout>("grouped");
  const [selected, setSelected] = useState<string | null>(null);
  const [evidence, setEvidence] = useState<string | null>(null);
  const [slot, setSlot] = useState<"detail" | "evidence">("detail");
  const [pendingReview, setPendingReview] = useState<{ assertionId: string; version: number; decision: "confirmed" | "rejected"; value: string } | null>(null);
  const [reviewError, setReviewError] = useState("");
  const [reviewBusy, setReviewBusy] = useState(false);
  const [saveOpen, setSaveOpen] = useState(false);
  const [saveError, setSaveError] = useState("");
  const { envelope, update } = useContextEnvelope();

  useEffect(() => {
    const onHash = () => {
      const params = hashParams();
      setId(params.get("id") ?? "");
      setReport(params.get("report") ?? "");
      setTab(parseView(params.get("view")));
      setPurpose(parsePurpose(params.get("purpose")));
      setDepth(parseDepth(params.get("depth")));
    };
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  // A new root (including Back/Forward, which only changes the hash) must
  // not keep the previous root's focused node or open evidence: they belong
  // to a result that is no longer on screen.
  const shownRoot = useRef(id);
  useEffect(() => {
    if (shownRoot.current === id) return;
    shownRoot.current = id;
    setSelected(null);
    setEvidence(null);
    setSlot("detail");
  }, [id]);

  // Opening a root grounds the assistant on it once; clearing the chip
  // afterwards must stick, so this reacts to the root changing, not to the
  // selection becoming empty.
  const groundedRoot = useRef("");
  useEffect(() => {
    if (id && groundedRoot.current !== id) {
      groundedRoot.current = id;
      if (!envelope.selectedEntityIds.length) update({ selectedEntityIds: [id] });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);

  const open = (nextId: string) => {
    setSelected(null);
    setEvidence(null);
    navigateWithParams("knowledge", { id: nextId, view: tab, purpose, depth: String(depth), sel: nextId });
  };
  const select = (entityId: string | null) => {
    setSelected(entityId);
    setSlot("detail");
    update({ selectedEntityIds: entityId ? [entityId] : id ? [id] : [] });
  };

  const entity = useRequest((signal) => api.knowledgeEntity(id, { signal }), { deps: [id], enabled: Boolean(id) });
  // Explicit kind filters win; otherwise the purpose's preset applies, with
  // a direction the user picked taking precedence over the preset's.
  const neighborParams = useMemo(() => {
    if (predicates.length) return { predicates, direction, limit: 100 };
    const preset = PURPOSE_PRESETS[purpose];
    return { predicates: preset.predicates, direction: direction !== "both" ? direction : preset.direction, limit: 100 };
  }, [predicates, direction, purpose]);
  const neighbors = useRequest(
    (signal) => api.knowledgeNeighbors(id, neighborParams, { signal }),
    { deps: [id, neighborParams], enabled: Boolean(id), keepPreviousData: true },
  );
  const spec = useMemo<KnowledgeGraphSpec>(
    () => ({ roots: [id], mode: purpose, depth, predicates: predicates.length ? predicates : undefined, direction: predicates.length || direction !== "both" ? direction : undefined }),
    [id, purpose, depth, predicates, direction],
  );
  const graph = useRequest((signal) => api.knowledgeView(spec, { signal }), { deps: [spec, tab], enabled: Boolean(id) && tab === "graph", keepPreviousData: true });
  const entityType = entity.data?.entity.entityType;
  const costEnabled = Boolean(id) && (entityType === "vm" || entityType === "host_pool");
  const cost = useRequest((signal) => api.knowledgeCost(id, 30, { signal }), { deps: [id, entityType], enabled: costEnabled });
  const results = useRequest((signal) => api.knowledgeSearch(search, { signal }), { deps: [search], enabled: search.trim().length >= 2, debounceMs: 220 });
  const savedViews = useRequest((signal) => api.knowledgeViews({ signal }), { deps: [id] });
  const focusOther = Boolean(selected && selected !== id);
  const selectedEntity = useRequest((signal) => api.knowledgeEntity(selected ?? "", { signal }), { deps: [selected], enabled: focusOther });
  const detailRequest = focusOther ? selectedEntity : entity;
  const detailId = focusOther ? selected ?? "" : id;
  const recommendation = useRequest((signal) => api.knowledgeRecommendation(detailId, { signal }), { deps: [detailId], enabled: Boolean(detailId) });

  const switchTab = (next: ResultView) => {
    setTab(next);
    // The envelope (including a multi-entity selection) is carried by
    // navigateWithParams; only an empty selection falls back to the root.
    navigateWithParams("knowledge", { id, view: next, purpose, depth: String(depth), ...(envelope.selectedEntityIds.length ? {} : { sel: id }) });
  };

  const applySavedView = (view: KnowledgeSavedView) => {
    setPurpose(view.spec.mode);
    setDepth(view.spec.depth);
    setPredicates(view.spec.predicates ?? []);
    if (view.spec.direction) setDirection(view.spec.direction);
    navigateWithParams("knowledge", { id: view.spec.roots[0], view: "graph", purpose: view.spec.mode, depth: String(view.spec.depth), sel: view.spec.roots[0] });
  };

  if (report === "avd-unattributed") {
    return <UnattributedReport onOpen={open} onEvidence={(assertionId) => setEvidence(assertionId)} />;
  }

  return (
    <div className="page knowledge-page">
      <PageHeader
        eyebrow="Investigation"
        title={entity.data ? entityLabel(entity.data.entity) : "Find an entity"}
        description="Typed relationships with the source record, method and observation time behind each one. Inferred links are labelled; nothing here is a runtime dependency map."
        action={
          id ? (
            <span className="knowledge-actions">
              <button type="button" className="button button--secondary" onClick={() => setSaveOpen(true)}><Save size={15} /> Save view</button>
              {onAskFlux && <button type="button" className="button button--secondary" onClick={onAskFlux}><MessageSquare size={15} /> Ask about selection</button>}
              <button type="button" className="button button--secondary" onClick={() => navigateWithParams("knowledge", {})}><ArrowLeft size={15} /> Search</button>
            </span>
          ) : null
        }
      />

      {!id && (
        <>
          <Card>
            <div className="filters">
              <button type="button" className="button button--ghost" onClick={() => navigateWithParams("knowledge", { report: "avd-unattributed" })}>Unattributed AVD spend</button>
              <label className="search-field">
                <Search size={17} />
                <input value={search} onChange={(event) => setSearch(event.target.value)} placeholder="Search by name or resource id…" aria-label="Search entities" autoFocus />
              </label>
            </div>
            {search.trim().length >= 2 && (
              <RequestState data={results.data} error={results.error} isFetching={results.isFetching} retry={results.retry} loadingLabel="Searching…"
                isEmpty={(value) => value.items.length === 0}
                empty={<EmptyState title="No entities match" description="Only entities within your accessible scope are listed. The knowledge store is rebuilt from each approved publication." />}>
                {(data) => (
                  <div className="table-wrap">
                    <table>
                      <thead><tr><th>Entity</th><th>Kind</th><th>Resource group</th><th>Region</th></tr></thead>
                      <tbody>
                        {data.items.map((item) => (
                          <tr key={item.entityId}>
                            <td><button type="button" className="link-button row-link" onClick={() => open(item.entityId)}>{entityLabel(item)}</button></td>
                            <td>{entityKind(item)}</td><td>{item.resourceGroup}</td><td>{item.region}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                    {data.truncated && <p className="muted">More matches exist; narrow the search.</p>}
                  </div>
                )}
              </RequestState>
            )}
          </Card>
          <Card>
            <h3 className="knowledge-card-title">Saved views</h3>
            <RequestState data={savedViews.data} error={savedViews.error} isFetching={savedViews.isFetching} retry={savedViews.retry} loadingLabel="Loading saved views…"
              isEmpty={(value) => value.items.length === 0} empty={<EmptyState title="No saved views yet" description="Open an entity, choose a purpose and depth, then Save view." />}>
              {(data) => (
                <ul className="knowledge-list knowledge-saved">
                  {data.items.map((view) => (
                    <li key={view.viewId}>
                      <button type="button" className="link-button" onClick={() => applySavedView(view)}>{view.name}</button>
                      <span className="muted">{PURPOSES.find((p) => p.id === view.spec.mode)?.label ?? view.spec.mode} · depth {view.spec.depth} · {view.shared ? "shared" : "private"} · {view.owner}</span>
                      <button type="button" className="button button--ghost" aria-label={`Delete ${view.name}`} onClick={async () => {
                        setSaveError("");
                        try {
                          await api.knowledgeDeleteView(view.viewId);
                        } catch (error) {
                          setSaveError(`Could not delete "${view.name}": ${error instanceof Error ? error.message : String(error)}`);
                        }
                        // Refresh either way so the list shows what the server holds.
                        await savedViews.refetch();
                      }}><Trash2 size={13} /></button>
                    </li>
                  ))}
                </ul>
              )}
            </RequestState>
          </Card>
        </>
      )}

      {id && (
        <div className="workspace workspace--with-slot">
          <div className="workspace__main">
            <Card>
              <div className="workspace__bar" role="group" aria-label="View controls">
                <Tabs<ResultView> label="Result view" active={tab} onChange={switchTab} tabs={[{ id: "table", label: "Table" }, { id: "graph", label: "Graph" }]} />
                <label className="select-field">
                  <select value={purpose} onChange={(event) => setPurpose(event.target.value as Purpose)} aria-label="Purpose">
                    {PURPOSES.map((item) => <option key={item.id} value={item.id}>{item.label}</option>)}
                  </select>
                </label>
                {tab === "graph" && (
                  <>
                    <label className="select-field">
                      <select value={depth} onChange={(event) => setDepth(Number(event.target.value))} aria-label="Depth">
                        {[1, 2, 3, 4].map((value) => <option key={value} value={value}>Depth {value}</option>)}
                      </select>
                    </label>
                    <label className="select-field">
                      <select value={layout} onChange={(event) => setLayout(event.target.value as GraphLayout)} aria-label="Layout">
                        <option value="grouped">Grouped layout</option>
                        <option value="force">Force layout</option>
                      </select>
                    </label>
                  </>
                )}
              </div>
              <div className="filters filters--wrap" role="group" aria-label="Relationship filters">
                <span className="muted">Kinds:</span>
                {!predicates.length && PURPOSE_PRESETS[purpose].predicates.length > 0 && (
                  <span className="muted" data-testid="purpose-preset">
                    {PURPOSES.find((item) => item.id === purpose)?.label} preset: {PURPOSE_PRESETS[purpose].predicates.map((item) => titleCase(item.toLowerCase())).join(", ")}
                  </span>
                )}
                {PREDICATE_OPTIONS.map((predicate) => {
                  const active = predicates.includes(predicate);
                  return (
                    <button key={predicate} type="button" className={`button button--ghost${active ? " button--ghost-active" : ""}`} aria-pressed={active}
                      onClick={() => setPredicates((current) => (active ? current.filter((item) => item !== predicate) : [...current, predicate]))}>
                      {titleCase(predicate.toLowerCase())}
                    </button>
                  );
                })}
                <label className="select-field">
                  <select value={direction} onChange={(event) => setDirection(event.target.value as Direction)} aria-label="Direction">
                    <option value="both">Both directions</option><option value="out">Outgoing only</option><option value="in">Incoming only</option>
                  </select>
                </label>
              </div>

              {tab === "table" && (
                <div role="tabpanel" id="tabpanel-table" aria-labelledby="tab-table">
                <RequestState data={neighbors.data} error={neighbors.error} isFetching={neighbors.isFetching} retry={neighbors.retry} loadingLabel="Loading relationships…"
                  isEmpty={(value) => value.edges.length === 0}
                  empty={<EmptyState title="No observed relationships in this view" description="No links of the selected kinds are recorded in the accessible dataset. Absence of an observed link is not evidence that nothing depends on this entity." />}>
                  {(view) => (
                    <>
                      <p className="muted knowledge-status" role="status">
                        {view.returned} of {view.total} shown{view.hiddenByScope ? `, ${view.hiddenByScope} outside your scope` : ""}{view.truncated ? "; more accessible results exist" : ""}.
                        {" "}Coverage: attachments {view.coverage.attachments}; dependencies: {view.coverage.dependencies}.
                      </p>
                      <div className="table-wrap">
                        <table>
                          <thead><tr><th>Relationship</th><th>Other entity</th><th>Kind</th><th>Confidence</th><th>Source</th><th>Last observed</th><th aria-label="Evidence" /></tr></thead>
                          <tbody>
                            {view.edges.map((edge: KnowledgeEdge) => {
                              const otherId = edge.other?.entityId;
                              const isSelected = Boolean(otherId && otherId === selected);
                              return (
                                <tr key={edge.assertionId} className={`${edge.assertionKind === "inferred" ? "knowledge-row--inferred" : ""}${isSelected ? " knowledge-row--selected" : ""}`} aria-selected={isSelected}
                                  onClick={() => otherId && !edge.other?.unresolved && select(otherId)}>
                                  <td>{edge.readable}</td>
                                  <td>{edge.value ? <span className="muted">—</span> : edge.other && !edge.other.unresolved ? (
                                    <button type="button" className="link-button row-link" onClick={(event) => { event.stopPropagation(); open(edge.other!.entityId); }}>{entityLabel(edge.other)}</button>
                                  ) : <span className="muted">Not in inventory</span>}</td>
                                  <td>{edge.value ? "Classification" : entityKind(edge.other)}</td>
                                  <td><span className={confidenceClass(edge.confidenceLevel)}>{confidenceLabel(edge.confidenceLevel)}</span>{edge.assertionKind === "inferred" && <em className="tag-provenance tag-provenance--rule">inferred</em>}</td>
                                  <td><code className="knowledge-id">{edge.sourceSystem}</code></td>
                                  <td>{edge.lastObservedAt ? new Date(edge.lastObservedAt).toLocaleDateString() : "—"}</td>
                                  <td><button type="button" className="button button--ghost" onClick={(event) => { event.stopPropagation(); setEvidence(edge.assertionId); setSlot("evidence"); }}><Link2 size={13} /> Evidence</button></td>
                                </tr>
                              );
                            })}
                          </tbody>
                        </table>
                      </div>
                    </>
                  )}
                </RequestState>
                </div>
              )}

              {tab === "graph" && (
                <div role="tabpanel" id="tabpanel-graph" aria-labelledby="tab-graph">
                <RequestState data={graph.data} error={graph.error} isFetching={graph.isFetching} retry={graph.retry} loadingLabel="Building the view…"
                  isEmpty={(value) => value.nodes.length <= 1 && value.edges.length === 0}
                  empty={<EmptyState title="No observed relationships in this view" description="Nothing of the selected kinds links to this entity within the depth. Absence of an observed link is not evidence of independence." />}>
                  {(view) => (
                    <>
                      {view.pinnedKnownAt && <InlineError message={`Rolled-back generation: this view is as Flux knew it at ${new Date(view.pinnedKnownAt).toLocaleString()}.`} />}
                      <GraphCanvas view={view} layout={layout} selected={selected} onSelect={select} onOpen={open} />
                      <details className="graph-list">
                        <summary>{view.nodes.length} entities as a list</summary>
                        <ul className="knowledge-list">
                          {view.nodes.map((node) => (
                            <li key={node.entityId}>
                              <button type="button" className="link-button" aria-pressed={node.entityId === selected} onClick={() => select(node.entityId)}>{node.displayName}</button>
                              <span className="muted">{entityKind(node)} · depth {node.depth}</span>
                              {node.classifications.map((item) => <span key={item.assertionId} className={confidenceClass(item.confidenceLevel)}>{item.value}</span>)}
                            </li>
                          ))}
                        </ul>
                      </details>
                    </>
                  )}
                </RequestState>
                </div>
              )}
            </Card>

            {costEnabled && (
              <Card>
                <h3 className="knowledge-card-title">Cost context (last 30 days)</h3>
                <RequestState data={cost.data} error={cost.error} isFetching={cost.isFetching} retry={cost.retry} loadingLabel="Loading cost context…">
                  {(view) => <CostContext view={view} onSelect={(assertionId) => { setEvidence(assertionId); setSlot("evidence"); }} onOpen={open} />}
                </RequestState>
              </Card>
            )}
          </div>

          <aside className="workspace__slot" aria-label="Context">
            <Card>
              <Tabs<"detail" | "evidence"> label="Context slot" active={slot} onChange={setSlot} tabs={[{ id: "detail", label: "Detail" }, { id: "evidence", label: "Evidence" }]} />
              {slot === "detail" && (
                <div className="knowledge-entity" role="tabpanel" id="tabpanel-detail" aria-labelledby="tab-detail">
                  <RequestState data={detailRequest.data} error={detailRequest.error} isFetching={detailRequest.isFetching} retry={detailRequest.retry} loadingLabel="Loading entity…">
                    {(view) => (
                      <>
                        {view.pinnedKnownAt && <InlineError message={`Rolled back: as Flux knew it at ${new Date(view.pinnedKnownAt).toLocaleString()}.`} />}
                        <h3 className="knowledge-card-title">
                          {entityLabel(view.entity)}
                          {view.entity.entityId !== id && <button type="button" className="link-button knowledge-focus" onClick={() => open(view.entity.entityId)}>Focus here</button>}
                        </h3>
                        <dl className="knowledge-facts">
                          <div><dt>Kind</dt><dd>{entityKind(view.entity)}</dd></div>
                          <div><dt>Canonical id</dt><dd><code className="knowledge-id">{view.entity.canonicalId}</code></dd></div>
                          <div><dt>Subscription</dt><dd>{view.entity.subscriptionId || "—"}</dd></div>
                          <div><dt>Resource group</dt><dd>{view.entity.resourceGroup || "—"}</dd></div>
                          <div><dt>Region</dt><dd>{view.entity.region || "—"}</dd></div>
                          <div><dt>Generation</dt><dd>{view.generation ? `${view.generation.slice(0, 8)} · ${view.publication ?? ""}` : "none"}</dd></div>
                        </dl>
                        <h4>Classifications</h4>
                        {reviewError && <InlineError message={reviewError} onRetry={() => setReviewError("")} />}
                        {view.classifications.length ? (
                          <ul className="knowledge-classifications">
                            {view.classifications.map((item) => (
                              <li key={item.assertionId}>
                                <strong>{item.value}</strong>
                                <span className={confidenceClass(item.confidenceLevel)}>{confidenceLabel(item.confidenceLevel)}</span>
                                {item.review ? (
                                  <span className={`pill ${item.review.decision === "confirmed" ? "" : "pill--warning"}`} title={item.review.rationale}>
                                    {titleCase(item.review.decision)} by {item.review.actor}
                                    {item.review.applied === "override_written" ? " · manual tag written" : item.review.applied.startsWith("override_failed") ? " · tag write failed" : ""}
                                  </span>
                                ) : <span className="pill pill--muted">{titleCase(item.reviewStatus)}</span>}
                                <button type="button" className="link-button" onClick={() => { setEvidence(item.assertionId); setSlot("evidence"); }}>Why?</button>
                                {canManage && !item.review && (
                                  <>
                                    <button type="button" className="button button--ghost" disabled={reviewBusy} onClick={() => setPendingReview({ assertionId: item.assertionId, version: item.version, decision: "confirmed", value: item.value ?? "" })}>Confirm</button>
                                    <button type="button" className="button button--ghost" disabled={reviewBusy} onClick={() => setPendingReview({ assertionId: item.assertionId, version: item.version, decision: "rejected", value: item.value ?? "" })}>Reject</button>
                                  </>
                                )}
                              </li>
                            ))}
                          </ul>
                        ) : <p className="muted">No classifications asserted.</p>}
                        {recommendation.data && <RecommendationPanel context={recommendation.data} onOpen={open} onEvidence={(assertionId) => { setEvidence(assertionId); setSlot("evidence"); }} />}
                        {view.entity.entityId !== id && <p><button type="button" className="link-button" onClick={() => select(null)}>Back to {entityLabel(entity.data?.entity)}</button></p>}
                      </>
                    )}
                  </RequestState>
                </div>
              )}
              {slot === "evidence" && (
                <div className="knowledge-entity" role="tabpanel" id="tabpanel-evidence" aria-labelledby="tab-evidence">
                  {evidence ? <EvidenceInline assertionId={evidence} onOpen={open} /> : <p className="muted">Pick "Evidence" on a relationship or "Why?" on a classification.</p>}
                </div>
              )}
            </Card>
          </aside>
        </div>
      )}

      {evidence && slot !== "evidence" && <EvidenceInspector assertionId={evidence} onClose={() => setEvidence(null)} onOpen={open} />}
      {pendingReview && (
        <PromptDialog
          title={pendingReview.decision === "confirmed" ? `Confirm ${pendingReview.value}` : `Reject ${pendingReview.value}`}
          description={pendingReview.decision === "confirmed"
            ? "A confirmation writes a dated manual virtual-tag override through the tag service, so the effective value changes by the established path. Say why."
            : "A rejection is recorded against this assertion and shown beside it; the inferred value stays visible, labelled rejected. Say why."}
          label="Rationale"
          maxLength={2000}
          confirmLabel={pendingReview.decision === "confirmed" ? "Confirm and write tag" : "Record rejection"}
          onCancel={() => setPendingReview(null)}
          onConfirm={async (rationale) => {
            const review = pendingReview;
            setPendingReview(null);
            if (!rationale.trim()) { setReviewError("A rationale is required."); return; }
            setReviewBusy(true);
            setReviewError("");
            try {
              await api.knowledgeReview({ assertionId: review.assertionId, decision: review.decision, rationale: rationale.trim(), expectedVersion: review.version });
              await entity.refetch();
              if (focusOther) await selectedEntity.refetch();
            } catch (error) {
              setReviewError(error instanceof Error ? error.message : String(error));
            } finally {
              setReviewBusy(false);
            }
          }}
        />
      )}
      {saveOpen && (
        <PromptDialog
          title="Save this view"
          description={`${PURPOSES.find((p) => p.id === purpose)?.label} · depth ${depth} · root ${entityLabel(entity.data?.entity)}. Saved views are private unless shared; they store the view specification, never the data.`}
          label="Name"
          maxLength={120}
          confirmLabel="Save"
          onCancel={() => setSaveOpen(false)}
          onConfirm={async (name) => {
            setSaveOpen(false);
            setSaveError("");
            try {
              await api.knowledgeSaveView({ name: name.trim() || entityLabel(entity.data?.entity), spec });
              await savedViews.refetch();
            } catch (error) {
              setSaveError(error instanceof Error ? error.message : String(error));
            }
          }}
        />
      )}
      {saveError && <InlineError message={saveError} onRetry={() => setSaveError("")} />}
    </div>
  );
}

/** The inspector's content without the drawer chrome, for the side slot. */
function EvidenceInline({ assertionId, onOpen }: { assertionId: string; onOpen: (entityId: string) => void }) {
  const request = useRequest((signal) => api.knowledgeAssertion(assertionId, { signal }), { deps: [assertionId] });
  return (
    <RequestState data={request.data} error={request.error} isFetching={request.isFetching} retry={request.retry} loadingLabel="Loading evidence…">
      {(view) => (
        <>
          <h3 className="knowledge-card-title">{view.readable}</h3>
          <dl className="knowledge-facts">
            <div><dt>Subject</dt><dd><button type="button" className="link-button" onClick={() => onOpen(view.subject.entityId)}>{entityLabel(view.subject)}</button></dd></div>
            {view.object && <div><dt>Object</dt><dd>{view.object.unresolved ? <span className="muted">Not in inventory</span> : <button type="button" className="link-button" onClick={() => onOpen(view.object!.entityId)}>{entityLabel(view.object)}</button>}</dd></div>}
            <div><dt>Confidence</dt><dd><span className={confidenceClass(view.assertion.confidenceLevel)}>{confidenceLabel(view.assertion.confidenceLevel)}</span></dd></div>
            <div><dt>Method</dt><dd><code className="knowledge-id">{view.assertion.methodVersion}</code></dd></div>
            <div><dt>Source record</dt><dd><code className="knowledge-id">{view.assertion.sourceRecord}</code></dd></div>
            <div><dt>Observed</dt><dd>{view.assertion.firstObservedAt ? new Date(view.assertion.firstObservedAt).toLocaleDateString() : "—"} to {view.assertion.lastObservedAt ? new Date(view.assertion.lastObservedAt).toLocaleDateString() : "—"}</dd></div>
          </dl>
          <h4>Reasons</h4>
          {view.assertion.confidenceReasons.length ? <ul>{view.assertion.confidenceReasons.map((reason) => <li key={reason}>{reason}</li>)}</ul> : <p className="muted">No reasons recorded.</p>}
          <h4>Evidence records</h4>
          {view.evidence.length ? (
            <ul className="knowledge-list">{view.evidence.map((item) => <li key={item.evidenceId}><code className="knowledge-id">{item.sourceSystem}</code> <span className="muted">{item.locator}</span></li>)}</ul>
          ) : <p className="muted">No evidence record attached.</p>}
        </>
      )}
    </RequestState>
  );
}

function CostContext({ view, onSelect, onOpen }: { view: KnowledgeCost; onSelect: (id: string) => void; onOpen: (id: string) => void }) {
  const money = (value: number | null | undefined, unit?: string) => (value === null || value === undefined ? "Unavailable" : currency(value, unit));
  return (
    <div className="knowledge-cost">
      {view.warnings.map((warning) => <InlineError key={warning} message={warning} className="knowledge-warning" />)}
      {view.cost && "amortized" in view.cost && (
        <dl className="knowledge-facts">
          <div><dt>Amortized</dt><dd>{money(view.cost.amortized, view.cost.currency)}</dd></div>
          <div><dt>Actual</dt><dd>{money(view.cost.actual, view.cost.currency)}</dd></div>
          <div><dt>Storage</dt><dd>{money(view.cost.storage, view.cost.currency)}</dd></div>
          <div><dt>Window</dt><dd>{view.window?.start} to {view.window?.endInclusive}</dd></div>
          <div><dt>Financial coverage</dt><dd>{String(view.coverage.financial)}</dd></div>
          <div><dt>Membership basis</dt><dd>{String(view.coverage.membership ?? "")}</dd></div>
        </dl>
      )}
      {view.cost && "byType" in view.cost && (
        <dl className="knowledge-facts">
          {(view.cost.byType ?? []).map((item) => <div key={`${item.costType}-${item.currency}`}><dt>{item.costType} ({item.currency})</dt><dd>{currency(item.amount, item.currency)}</dd></div>)}
          {!(view.cost.byType ?? []).length && <div><dt>Amount</dt><dd>Unavailable</dd></div>}
          <div><dt>Financial coverage</dt><dd>{String(view.coverage.financial)}</dd></div>
        </dl>
      )}
      {view.cost?.basisNote && <p className="muted">{view.cost.basisNote}</p>}
      {view.members && (
        <>
          <h4>Members: {view.members.registered} registered, {view.members.priced} priced</h4>
          <ul className="knowledge-list">
            {view.members.items.map((item) => (
              <li key={item.assertionId}>
                <button type="button" className="link-button" onClick={() => onOpen(item.entity.entityId)}>{entityLabel(item.entity)}</button>
                <span className={confidenceClass(item.confidenceLevel)}>{confidenceLabel(item.confidenceLevel)}</span>
                <button type="button" className="link-button" onClick={() => onSelect(item.assertionId)}>Why?</button>
              </li>
            ))}
          </ul>
        </>
      )}
      {view.profileStorage && (
        <>
          <h4>Profile storage</h4>
          {view.profileStorage.length ? (
            <ul className="knowledge-list">
              {view.profileStorage.map((item) => (
                <li key={item.assertionId}>
                  <button type="button" className="link-button" onClick={() => onOpen(item.entity.entityId)}>{entityLabel(item.entity)}</button>
                  <span className={confidenceClass(item.confidenceLevel)}>{confidenceLabel(item.confidenceLevel)}</span>
                  <span className="muted">{item.reasons.join("; ")}</span>
                  <button type="button" className="link-button" onClick={() => onSelect(item.assertionId)}>Why?</button>
                </li>
              ))}
            </ul>
          ) : <p className="muted">No profile storage attributed to this pool.</p>}
        </>
      )}
      {view.included && (
        <>
          <h4>Included assets{view.hiddenByScope ? ` (${view.hiddenByScope} outside your scope)` : ""}</h4>
          <ul className="knowledge-list">
            {view.included.map((item) => (
              <li key={item.assertionId}>
                <button type="button" className="link-button" onClick={() => onOpen(item.entity.entityId)}>{entityLabel(item.entity)}</button>
                <span className={confidenceClass(item.confidenceLevel)}>{confidenceLabel(item.confidenceLevel)}</span>
                <span className="muted">{Object.entries(item.amounts).map(([type, amount]) => `${type} ${currency(amount)}`).join(" · ") || "no charges matched"}</span>
                <button type="button" className="link-button" onClick={() => onSelect(item.assertionId)}>Why?</button>
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}

/** Decisions and execution are separate axes; a decision never means the change happened. */
function RecommendationPanel({ context, onOpen, onEvidence }: { context: KnowledgeRecommendationContext; onOpen: (id: string) => void; onEvidence: (assertionId: string) => void }) {
  if (context.recommendations) {
    if (!context.recommendations.length) return null;
    return (
      <>
        <h4>Recommendations targeting this entity</h4>
        <ul className="knowledge-list">
          {context.recommendations.map((item) => (
            <li key={item.entityId}>
              <button type="button" className="link-button" onClick={() => onOpen(item.entityId)}>{item.displayName}</button>
              <span className="muted">{String(item.properties?.source ?? "")} · {String(item.properties?.lifecycleStatus ?? "")}{item.properties?.planPlacement ? ` · in plan ${String(item.properties.planPlacement)}` : ""}</span>
            </li>
          ))}
        </ul>
      </>
    );
  }
  if (!context.recommendation) return null;
  const axes = context.axes ?? { decision: "none", execution: "not_scheduled" };
  const execution = (context.execution ?? {}) as Record<string, unknown>;
  return (
    <>
      <h4>Recommendation</h4>
      <dl className="knowledge-facts">
        <div><dt>Decision</dt><dd><span className={`pill ${axes.decision === "none" ? "pill--muted" : ""}`}>{titleCase(String(axes.decision).replace(/_/g, " "))}</span></dd></div>
        <div><dt>Execution</dt><dd><span className={`pill ${axes.execution === "not_scheduled" ? "pill--muted" : "pill--flux"}`}>{titleCase(String(axes.execution).replace(/_/g, " "))}</span>{execution.taskNumber ? <span className="muted"> {String(execution.taskNumber)}</span> : null}</dd></div>
        <div><dt>Savings</dt><dd>{typeof context.recommendation.properties?.estimatedMonthlySavings === "number" ? `${currency(context.recommendation.properties.estimatedMonthlySavings as number, String(context.recommendation.properties?.savingsCurrency ?? "USD"))}/month` : "Unavailable"}</dd></div>
        <div><dt>Source</dt><dd>{String(context.recommendation.properties?.source ?? "")} · {String(context.recommendation.properties?.kind ?? "")}</dd></div>
      </dl>
      {context.recommendation.properties?.reason ? <p className="muted">{String(context.recommendation.properties.reason)}</p> : null}
      <h4>Targets</h4>
      <ul className="knowledge-list">
        {(context.targets ?? []).map((item) => (
          <li key={item.assertionId}>
            <button type="button" className="link-button" onClick={() => onOpen(item.entity.entityId)}>{entityLabel(item.entity)}</button>
            <button type="button" className="link-button" onClick={() => onEvidence(item.assertionId)}>Why?</button>
          </li>
        ))}
      </ul>
      <h4>Decisions</h4>
      {(context.decisions ?? []).length ? (
        <ul className="knowledge-list">
          {(context.decisions ?? []).map((item) => (
            <li key={item.assertionId}>
              <strong>{String(item.entity.properties?.status ?? "")}</strong>
              <span className="muted">{String(item.entity.properties?.actor ?? "unknown")}{item.entity.properties?.at ? ` · ${new Date(String(item.entity.properties.at)).toLocaleDateString()}` : ""}{item.entity.properties?.note ? ` · ${String(item.entity.properties.note)}` : ""}</span>
              <button type="button" className="link-button" onClick={() => onEvidence(item.assertionId)}>Why?</button>
            </li>
          ))}
        </ul>
      ) : <p className="muted">No decision recorded. Absence of a decision is not approval.</p>}
      {((context.requires ?? []).length > 0 || (context.requiredBy ?? []).length > 0) && (
        <>
          <h4>Sequence</h4>
          <ul className="knowledge-list">
            {(context.requires ?? []).map((item) => <li key={item.assertionId}>Requires first: <button type="button" className="link-button" onClick={() => onOpen(item.entity.entityId)}>{entityLabel(item.entity)}</button><span className="muted">{item.reasons.join("; ")}</span></li>)}
            {(context.requiredBy ?? []).map((item) => <li key={item.assertionId}>Required by: <button type="button" className="link-button" onClick={() => onOpen(item.entity.entityId)}>{entityLabel(item.entity)}</button></li>)}
          </ul>
        </>
      )}
    </>
  );
}

/** Estate spend the AVD cost service could not attribute to a pool, with the graph's reason and remedy per resource. */
function UnattributedReport({ onOpen, onEvidence }: { onOpen: (id: string) => void; onEvidence: (assertionId: string) => void }) {
  void onEvidence;
  const [days, setDays] = useState(30);
  const request = useRequest((signal) => api.knowledgeAvdUnattributed(days, { signal }), { deps: [days], keepPreviousData: true });
  return (
    <div className="page knowledge-page">
      <PageHeader
        eyebrow="Investigation"
        title="Unattributed AVD spend"
        description="What the AVD cost service could not attribute to any host pool, and why, from the knowledge graph. Amounts come from the estate service; nothing is recalculated here."
        action={<button type="button" className="button button--secondary" onClick={() => navigateWithParams("knowledge", {})}><ArrowLeft size={15} /> Search</button>}
      />
      <Card>
        <div className="filters">
          <label className="select-field">
            <select value={days} onChange={(event) => setDays(Number(event.target.value))} aria-label="Window">
              {[7, 30, 60, 90].map((value) => <option key={value} value={value}>Last {value} days</option>)}
            </select>
          </label>
        </div>
        <RequestState data={request.data} error={request.error} isFetching={request.isFetching} retry={request.retry} loadingLabel="Loading unattributed spend…"
          isEmpty={(value) => value.items.length === 0 && !value.warnings.length}
          empty={<EmptyState title="Nothing unattributed" description="Every billed AVD resource in the window was attributed to a pool." />}>
          {(view) => (
            <>
              {view.warnings.map((warning) => <InlineError key={warning} message={warning} className="knowledge-warning" />)}
              {/* When the estate service is unavailable the backend returns only
                  {coverage, warnings, items: []}: no summary, no buckets. */}
              <dl className="knowledge-facts knowledge-entity">
                {view.summary && (
                  <>
                    <div><dt>Unattributed (shared)</dt><dd>{view.summary.shared == null ? "Unavailable" : currency(view.summary.shared, view.currency)}</dd></div>
                    <div><dt>Attributed to pools</dt><dd>{view.summary.pools == null ? "Unavailable" : currency(view.summary.pools, view.currency)}</dd></div>
                    <div><dt>Resources</dt><dd>{view.summary.listed} listed of {view.summary.sharedResources}{view.summary.hiddenByScope ? `, ${view.summary.hiddenByScope} outside your scope` : ""}</dd></div>
                  </>
                )}
                {view.coverage?.profileStorage !== undefined && <div><dt>Profile storage source</dt><dd>{String(view.coverage.profileStorage)}</dd></div>}
              </dl>
              <ul className="knowledge-list knowledge-entity">
                {(view.byBucket ?? []).map((bucket) => <li key={bucket.bucket}><strong>{titleCase(bucket.bucket)}</strong><span className="muted">{bucket.count} resources · {currency(bucket.cost, view.currency)}</span></li>)}
              </ul>
              <div className="table-wrap">
                <table>
                  <thead><tr><th>Resource</th><th>Bucket</th><th>Cost (window)</th><th>Why unattributed</th><th>What would attribute it</th></tr></thead>
                  <tbody>
                    {view.items.map((item) => (
                      <tr key={item.resourceId}>
                        <td>{item.entityId ? <button type="button" className="link-button row-link" onClick={() => onOpen(item.entityId!)}>{item.name}</button> : <span>{item.name} <span className="pill pill--muted">not in inventory</span></span>}<br /><span className="muted">{item.resourceGroup}</span></td>
                        <td>{titleCase(item.bucket)}</td>
                        <td>{currency(item.cost, view.currency)}</td>
                        <td>{item.reason}</td>
                        <td className="muted">{item.remedy}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
        </RequestState>
      </Card>
    </div>
  );
}


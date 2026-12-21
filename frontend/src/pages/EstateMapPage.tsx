import { ChevronDown, Download, ExternalLink, Link2, Maximize2, MessageSquare, RefreshCw, Search, Table2, X } from "lucide-react";
import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";

import { api } from "../api";
import { EstateMapCanvas, type EstateMapHandle, type MapSelection } from "../components/EstateMapCanvas";
import { EvidenceInspector } from "../components/EvidenceInspector";
import { RequestState } from "../components/RequestState";
import { Card, EmptyState, PageHeader } from "../components/Ui";
import { useContextEnvelope } from "../context";
import {
  COLOR_BYS,
  DEFAULT_FILTERS,
  FLAG_LABELS,
  GROUP_BYS,
  HIGHLIGHTS,
  KIND_LABELS,
  KIND_SHAPES,
  TABLE_COLUMNS,
  buildModel,
  coloring,
  computeVisibility,
  count,
  defaultMinFlows,
  downloadText,
  estateMapHash,
  filterOptions,
  filtersFromParams,
  filtersKey,
  flowSteps,
  highlightMatches,
  humanBytes,
  money,
  nearestStep,
  nodesCsv,
  sanitizeFilters,
  topPeers,
  type ColorBy,
  type GroupBy,
  type Highlight,
  type MapFilters,
  type Model,
  type ModelNode,
  type Option,
} from "../estateMap";
import { useRequest } from "../hooks/useRequest";
import type { EstateMap } from "../types";
import { hashParams, navigateWithParams } from "../viewState";
import "./EstateMapPage.css";

/**
 * Estate map (docs/ESTATE-MAP.md §3): every VM, host pool, storage account,
 * SQL registration, Log Analytics workspace and external traffic group in
 * scope, joined by membership and VNet flow-log traffic. The payload is
 * fetched once; filtering is client-side over an in-memory model (see
 * estateMap.ts) and the canvas only shows or hides elements. The filter
 * state lives in the URL hash beside the context envelope, so links from
 * Ask Flux and Back/Forward reproduce the same view.
 */
export function EstateMapPage({ onAskFlux }: { onAskFlux?: () => void }) {
  const request = useRequest((signal) => api.knowledgeEstateMap({ signal }));
  return (
    <div className="page estate-map-page">
      <PageHeader
        eyebrow="Knowledge"
        title="Estate map"
        description="Virtual machines, host pools, storage, SQL registrations and workspaces in your scope, joined by membership and the traffic seen in VNet flow logs. Read-only and precomputed per knowledge generation."
      />
      <RequestState
        data={request.data}
        error={request.error}
        isFetching={request.isFetching}
        retry={request.retry}
        loadingLabel="Loading the estate map…"
        isEmpty={(value) => !value.nodes?.length}
        empty={
          <Card>
            <EmptyState
              title={request.data?.generationId ? "Nothing in your scope" : "No estate map yet"}
              description={request.data?.generationId
                ? "The current knowledge generation has no resources within the subscriptions you can read."
                : "The knowledge service has not built a generation from an approved publication yet. The map appears after the next knowledge build."}
            />
          </Card>
        }
      >
        {(payload) => <EstateMapView payload={payload} onAskFlux={onAskFlux} />}
      </RequestState>
    </div>
  );
}

type WriteMode = "push" | "replace";

function useThemeRevision(): number {
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const update = () => setRevision((value) => value + 1);
    window.addEventListener("flux-theme-change", update);
    return () => window.removeEventListener("flux-theme-change", update);
  }, []);
  return revision;
}

function EstateMapView({ payload, onAskFlux }: { payload: EstateMap; onAskFlux?: () => void }) {
  const model = useMemo(() => buildModel(payload), [payload]);
  const options = useMemo(() => filterOptions(model), [model]);
  const steps = useMemo(() => flowSteps(model.maxFlows), [model]);
  const defaultMin = useMemo(() => defaultMinFlows(model), [model]);
  const { update: updateEnvelope } = useContextEnvelope();
  const canvas = useRef<EstateMapHandle>(null);

  const [filters, setFiltersState] = useState<MapFilters>(() => filtersFromParams());
  const [searchText, setSearchText] = useState(filters.q);
  const [selection, setSelection] = useState<MapSelection | null>(() => (filters.focus ? { type: "node", id: filters.focus } : null));
  const [evidence, setEvidence] = useState<string | null>(null);
  const filtersRef = useRef(filters);
  filtersRef.current = filters;

  // ── URL sync ──────────────────────────────────────────────────────────
  // Filter changes add one history entry per settled change (debounced, so
  // a slider drag is one entry); search text and the focused node replace
  // the current entry. Back/Forward re-reads the hash.
  const pending = useRef<{ timer: number; mode: WriteMode } | null>(null);
  const flush = useCallback(() => {
    const job = pending.current;
    if (!job) return;
    window.clearTimeout(job.timer);
    pending.current = null;
    if (!window.location.hash.startsWith("#/estate-map")) return;
    if (filtersKey(filtersFromParams()) === filtersKey(filtersRef.current)) return;
    const target = estateMapHash(filtersRef.current);
    if (job.mode === "push") window.location.hash = target.slice(1);
    else window.history.replaceState(null, "", target);
  }, []);
  const scheduleWrite = useCallback((mode: WriteMode) => {
    const previous = pending.current;
    if (previous) window.clearTimeout(previous.timer);
    const nextMode: WriteMode = previous?.mode === "push" || mode === "push" ? "push" : "replace";
    pending.current = { mode: nextMode, timer: window.setTimeout(flush, 250) };
  }, [flush]);

  const setFilters = useCallback((patch: Partial<MapFilters>, mode: WriteMode = "push") => {
    const next = { ...filtersRef.current, ...patch };
    filtersRef.current = next;
    setFiltersState(next);
    scheduleWrite(mode);
  }, [scheduleWrite]);

  useEffect(() => {
    const onHash = () => {
      if (!window.location.hash.startsWith("#/estate-map")) return;
      const parsed = filtersFromParams(hashParams());
      if (pending.current) {
        window.clearTimeout(pending.current.timer);
        pending.current = null;
      }
      if (filtersKey(parsed) === filtersKey(filtersRef.current)) return;
      filtersRef.current = parsed;
      setFiltersState(parsed);
      setSearchText(parsed.q);
      setSelection(parsed.focus ? { type: "node", id: parsed.focus } : null);
      if (parsed.focus) window.setTimeout(() => canvas.current?.center(parsed.focus), 0);
    };
    window.addEventListener("hashchange", onHash);
    return () => {
      window.removeEventListener("hashchange", onHash);
      // Leaving the page must not write a stale estate-map hash afterwards.
      if (pending.current) window.clearTimeout(pending.current.timer);
      pending.current = null;
    };
  }, []);

  // Search: debounced 200 ms into the filters.
  useEffect(() => {
    if (searchText === filtersRef.current.q) return;
    const timer = window.setTimeout(() => setFilters({ q: searchText }, "replace"), 200);
    return () => window.clearTimeout(timer);
  }, [searchText, setFilters]);

  // Center on a node focused by the link that opened the page.
  useEffect(() => {
    if (filters.focus) canvas.current?.center(filters.focus);
    // Only on first show; later focus changes center where they happen.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // ── Derived state ─────────────────────────────────────────────────────
  const effective = useMemo(() => {
    const clean = sanitizeFilters(filters, options);
    if (clean.focus && !model.byId.has(clean.focus)) clean.focus = "";
    return clean;
  }, [filters, options, model]);
  const minFlows = effective.minFlows ?? defaultMin;
  const visibility = useMemo(() => computeVisibility(model, effective, minFlows), [model, effective, minFlows]);
  const themeRevision = useThemeRevision();
  const colors = useMemo(
    () => coloring(model, effective.color),
    // themeRevision re-reads the tokens after a theme change.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [model, effective.color, themeRevision],
  );
  const selectedNode = selection?.type === "node" ? model.byId.get(selection.id) ?? null : null;
  const selectedEdge = selection?.type === "edge" ? model.edges.find((edge) => edge.id === selection.id) ?? null : null;

  const summaryText = `${count(visibility.counts.vms)} of ${count(model.vmTotal)} VMs · ${count(visibility.counts.edges)} of ${count(model.edges.length)} links shown`;
  const fullSummary = `${summaryText} · ${count(visibility.counts.nodes)} of ${count(model.nodes.length)} nodes`;

  const selectNode = useCallback((id: string, center = false) => {
    setSelection({ type: "node", id });
    setFilters({ focus: id }, "replace");
    if (center) window.setTimeout(() => canvas.current?.center(id), 0);
  }, [setFilters]);

  const onCanvasSelect = useCallback((next: MapSelection | null) => {
    setSelection(next);
    const focus = next?.type === "node" ? next.id : "";
    if (focus !== filtersRef.current.focus) setFilters({ focus }, "replace");
  }, [setFilters]);

  const clearFilters = () => {
    setSearchText("");
    setFilters({ ...DEFAULT_FILTERS, color: filters.color, group: filters.group, view: filters.view });
  };
  const filtered = filters.q || filters.hl || filters.minFlows !== null || filters.sub.length || filters.rg.length || filters.region.length
    || filters.env.length || filters.kind.length || filters.workload.length || filters.ext !== DEFAULT_FILTERS.ext
    || filters.avd !== DEFAULT_FILTERS.avd || filters.storage !== DEFAULT_FILTERS.storage || filters.isolated !== DEFAULT_FILTERS.isolated;

  const askFlux = (node: ModelNode) => {
    updateEnvelope({ selectedEntityIds: [node.canonicalId || node.id] });
    onAskFlux?.();
  };

  const visibleNodes = useMemo(() => model.nodes.filter((node) => visibility.nodes.has(node.id)), [model, visibility]);
  const warnings = payload.warnings ?? [];
  const truncated = payload.truncated;

  return (
    <>
      <Card className="estate-map__controls">
        <div className="estate-map__bar" role="toolbar" aria-label="Map controls">
          <label className="search-field estate-map__search">
            <Search size={16} aria-hidden="true" />
            <input
              type="search"
              value={searchText}
              onChange={(event) => setSearchText(event.target.value)}
              placeholder="Find by name or resource id…"
              aria-label="Search the map"
            />
          </label>
          <LabeledSelect label="Colour by" value={effective.color} onChange={(value) => setFilters({ color: value as ColorBy })} options={COLOR_BYS.map((item) => ({ value: item.id, label: item.label }))} />
          <LabeledSelect label="Highlight" value={effective.hl} onChange={(value) => setFilters({ hl: value as Highlight })} options={[{ value: "", label: "Nothing" }, ...HIGHLIGHTS.map((item) => ({ value: item.id, label: item.label }))]} />
          <LabeledSelect label="Group by" value={effective.group} onChange={(value) => setFilters({ group: value as GroupBy })} options={GROUP_BYS.map((item) => ({ value: item.id, label: item.label }))} />
          <span className="estate-map__actions">
            <button type="button" className="button button--secondary" onClick={() => canvas.current?.fit()} disabled={filters.view === "table"}><Maximize2 size={14} aria-hidden="true" /> Fit</button>
            <button type="button" className="button button--secondary" onClick={() => canvas.current?.relayout()} disabled={filters.view === "table"}><RefreshCw size={14} aria-hidden="true" /> Re-arrange</button>
            <button type="button" className={`button button--secondary${filters.view === "table" ? " button--ghost-active" : ""}`} aria-pressed={filters.view === "table"} onClick={() => setFilters({ view: filters.view === "table" ? "map" : "table" })}>
              <Table2 size={14} aria-hidden="true" /> Table
            </button>
          </span>
        </div>
        <div className="estate-map__bar estate-map__bar--filters" role="group" aria-label="Filters">
          <MultiSelect label="Subscription" options={options.sub} value={effective.sub} onChange={(value) => setFilters({ sub: value })} />
          <MultiSelect label="Resource group" options={options.rg} value={effective.rg} onChange={(value) => setFilters({ rg: value })} />
          <MultiSelect label="Region" options={options.region} value={effective.region} onChange={(value) => setFilters({ region: value })} />
          <MultiSelect label="Environment" options={options.env} value={effective.env} onChange={(value) => setFilters({ env: value })} />
          <MultiSelect label="Kind" options={options.kind} value={effective.kind} onChange={(value) => setFilters({ kind: value })} />
          <MultiSelect label="Workload" options={options.workload} value={effective.workload} onChange={(value) => setFilters({ workload: value })} />
          <label className="estate-map__slider">
            <span>Min flows</span>
            <input
              type="range"
              min={0}
              max={Math.max(0, steps.length - 1)}
              step={1}
              value={nearestStep(steps, minFlows)}
              onChange={(event) => setFilters({ minFlows: steps[Number(event.target.value)] ?? 0 })}
              aria-label="Minimum flows per link"
              aria-valuetext={`${count(minFlows)} flows`}
            />
            <output aria-live="off">{count(minFlows)}+</output>
          </label>
          <Toggle label="External groups" checked={effective.ext} onChange={(value) => setFilters({ ext: value })} />
          <Toggle label="AVD hosts" checked={effective.avd} onChange={(value) => setFilters({ avd: value })} />
          <Toggle label="Storage" checked={effective.storage} onChange={(value) => setFilters({ storage: value })} />
          <Toggle label="Isolated nodes" checked={effective.isolated} onChange={(value) => setFilters({ isolated: value })} />
        </div>
        <div className="estate-map__status">
          <p role="status" aria-live="polite" data-testid="estate-map-counts">
            <strong>{summaryText}</strong>
            <span className="muted"> · {count(visibility.counts.nodes)} of {count(model.nodes.length)} nodes · links under {count(minFlows)} flows hidden</span>
          </p>
          {filtered ? <button type="button" className="button button--ghost" onClick={clearFilters}><X size={13} aria-hidden="true" /> Clear filters</button> : null}
          <span className="muted estate-map__meta">
            {payload.window?.flowDays ?? 30}-day flows · {payload.window?.costDays ?? 30}-day cost{payload.publicationId ? ` · ${payload.publicationId}` : ""}
            {payload.totals?.hiddenByScope ? ` · ${count(payload.totals.hiddenByScope)} outside your scope` : ""}
          </span>
        </div>
        {truncated?.edges && (
          <div className="inline-alert estate-map__notice" role="note">
            The map was trimmed to its limit of {count(payload.limits?.maxEdges)} links: {count(truncated.droppedEdges)} of the quietest traffic links (under {count(truncated.minFlowsApplied)} flows) were left out. Membership links are never dropped.
          </div>
        )}
        {truncated?.nodes && (
          <div className="inline-alert estate-map__notice" role="note">
            The map was trimmed to its limit of {count(payload.limits?.maxNodes)} nodes.
          </div>
        )}
        {warnings.length > 0 && (
          <details className="estate-map__warnings">
            <summary>{warnings.length} data {warnings.length === 1 ? "warning" : "warnings"}</summary>
            <ul>{warnings.map((warning) => <li key={warning}>{warning}</li>)}</ul>
          </details>
        )}
      </Card>

      <div className="workspace workspace--with-slot estate-map__workspace">
        <Card className="estate-map__main">
          <div className="estate-map__viewport">
            <div className={filters.view === "table" ? "estate-map__canvas-wrap is-covered" : "estate-map__canvas-wrap"} aria-hidden={filters.view === "table" || undefined} inert={filters.view === "table" || undefined}>
              <EstateMapCanvas
                handleRef={canvas}
                model={model}
                visibility={visibility}
                colorOf={colors.colorOf}
                highlight={effective.hl}
                group={effective.group}
                selection={selection}
                onSelect={onCanvasSelect}
                summary={`${fullSummary}.${effective.hl ? ` Highlighting ${HIGHLIGHTS.find((item) => item.id === effective.hl)?.label.toLowerCase()}.` : ""}`}
              />
              <Legend legend={colors.legend} colorBy={effective.color} highlight={effective.hl} flowDays={payload.window?.flowDays ?? 30} />
            </div>
            {filters.view === "table" && (
              <NodeTable
                nodes={visibleNodes}
                selectedId={selectedNode?.id ?? ""}
                highlight={effective.hl}
                onSelect={(id) => selectNode(id)}
              />
            )}
          </div>
        </Card>

        <aside className="workspace__slot estate-map__panel" aria-label="Details" aria-live="polite">
          <Card>
            {selectedNode ? (
              <NodePanel
                model={model}
                node={selectedNode}
                hidden={!visibility.nodes.has(selectedNode.id)}
                onSelect={(id) => selectNode(id, filters.view === "map")}
                onAsk={() => askFlux(selectedNode)}
                onClose={() => onCanvasSelect(null)}
              />
            ) : selectedEdge ? (
              <EdgePanel
                model={model}
                edge={selectedEdge}
                onSelect={(id) => selectNode(id, filters.view === "map")}
                onEvidence={() => setEvidence(selectedEdge.id)}
                onClose={() => onCanvasSelect(null)}
              />
            ) : (
              <div className="estate-map__panel-body">
                <h3>How to read this</h3>
                <p>Each shape is a resource or a group of external addresses; solid lines are traffic seen in VNet flow logs over {payload.window?.flowDays ?? 30} days, dashed lines are host-pool membership and profile-storage use.</p>
                <p>Click a node for its cost, recommendations and busiest peers, or a line for its flows and ports. Search matches names and resource ids.</p>
                <p className="muted">AVD session hosts and nodes without shown links are hidden by default; switch them on above. Absence of an observed link is not evidence that nothing depends on a resource.</p>
              </div>
            )}
          </Card>
        </aside>
      </div>
      {evidence && <EvidenceInspector assertionId={evidence} onClose={() => setEvidence(null)} onOpen={(id) => navigateWithParams("knowledge", { id })} />}
    </>
  );
}

// ── Controls ──────────────────────────────────────────────────────────────

function LabeledSelect({ label, value, onChange, options }: { label: string; value: string; onChange: (value: string) => void; options: { value: string; label: string }[] }) {
  const id = useId();
  return (
    <span className="estate-map__select">
      <label htmlFor={id}>{label}</label>
      <span className="select-field">
        <select id={id} value={value} onChange={(event) => onChange(event.target.value)}>
          {options.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
        </select>
      </span>
    </span>
  );
}

function Toggle({ label, checked, onChange }: { label: string; checked: boolean; onChange: (value: boolean) => void }) {
  return (
    <label className="estate-map__toggle">
      <input type="checkbox" checked={checked} onChange={(event) => onChange(event.target.checked)} />
      {label}
    </label>
  );
}

/** A compact multi-select: a button that opens a checkbox list, with a filter box for long lists. */
function MultiSelect({ label, options, value, onChange }: { label: string; options: Option[]; value: string[]; onChange: (value: string[]) => void }) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const panelId = useId();
  const root = useRef<HTMLDivElement>(null);
  const selected = new Set(value);

  useEffect(() => {
    if (!open) return;
    const onPointer = (event: PointerEvent) => {
      if (root.current && !root.current.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("pointerdown", onPointer);
    return () => document.removeEventListener("pointerdown", onPointer);
  }, [open]);

  const shown = query ? options.filter((option) => option.label.toLowerCase().includes(query.toLowerCase())) : options;
  const summary = !value.length ? "All" : value.length === 1 ? options.find((option) => option.value === value[0])?.label ?? value[0] : `${value.length} selected`;

  return (
    <div
      className="estate-multi"
      ref={root}
      onKeyDown={(event) => {
        if (event.key === "Escape" && open) {
          event.stopPropagation();
          setOpen(false);
          root.current?.querySelector("button")?.focus();
        }
      }}
    >
      <button
        type="button"
        className={`button button--ghost estate-multi__trigger${value.length ? " button--ghost-active" : ""}`}
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen((current) => !current)}
        disabled={!options.length}
      >
        <span>{label}:</span> <strong>{summary}</strong> <ChevronDown size={13} aria-hidden="true" />
      </button>
      {open && (
        <div className="estate-multi__panel" id={panelId} role="group" aria-label={label}>
          {options.length > 8 && (
            <input className="estate-multi__filter" type="search" value={query} onChange={(event) => setQuery(event.target.value)} placeholder={`Filter ${label.toLowerCase()}…`} aria-label={`Filter ${label.toLowerCase()} options`} autoFocus />
          )}
          <ul>
            {shown.map((option) => (
              <li key={option.value}>
                <label>
                  <input
                    type="checkbox"
                    checked={selected.has(option.value)}
                    onChange={(event) => onChange(event.target.checked ? [...value, option.value] : value.filter((item) => item !== option.value))}
                  />
                  <span className="estate-multi__label">{option.label}</span>
                  <span className="muted">{count(option.count)}</span>
                </label>
              </li>
            ))}
            {!shown.length && <li className="muted">No matches</li>}
          </ul>
          {value.length > 0 && <button type="button" className="link-button estate-multi__clear" onClick={() => onChange([])}>Clear {label.toLowerCase()}</button>}
        </div>
      )}
    </div>
  );
}

const SHAPE_SVG: Record<string, string> = {
  ellipse: "M7 1a6 6 0 1 1 0 12A6 6 0 1 1 7 1z",
  hexagon: "M4 1h6l3 6-3 6H4L1 7z",
  "round-rectangle": "M3 3h8a2 2 0 0 1 2 2v4a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z",
  diamond: "M7 0l7 7-7 7-7-7z",
  triangle: "M7 1l6 12H1z",
  star: "M7 0.5l1.8 4.3 4.6.4-3.5 3 1.1 4.5L7 10.3 3 12.7l1.1-4.5-3.5-3 4.6-.4z",
};

function Legend({ legend, colorBy, highlight, flowDays }: { legend: { label: string; color: string }[]; colorBy: ColorBy; highlight: Highlight; flowDays: number }) {
  return (
    <details className="estate-map__legend" open>
      <summary>Legend</summary>
      <div>
        <h4>{COLOR_BYS.find((item) => item.id === colorBy)?.label}</h4>
        <ul>
          {legend.map((item) => (
            <li key={item.label}><span className="estate-map__swatch" style={{ background: item.color }} aria-hidden="true" />{item.label}</li>
          ))}
        </ul>
      </div>
      <div>
        <h4>Kind (shape)</h4>
        <ul>
          {Object.entries(KIND_SHAPES).map(([kind, shape]) => (
            <li key={kind}>
              <svg viewBox="0 0 14 14" width="14" height="14" aria-hidden="true"><path d={SHAPE_SVG[shape]} fill="none" stroke="currentColor" strokeWidth="1.3" /></svg>
              {KIND_LABELS[kind]}
            </li>
          ))}
        </ul>
      </div>
      {highlight && <p className="muted">Highlight: {HIGHLIGHTS.find((item) => item.id === highlight)?.label}; everything else is dimmed.</p>}
      <p className="muted">Size shows monthly cost; line width shows flows over {flowDays} days; dashed lines are membership.</p>
    </details>
  );
}

// ── Side panel ────────────────────────────────────────────────────────────

const EXTERNAL_TEXT: Record<string, string> = {
  internet: "Public internet addresses (Traffic Analytics ExternalPublic).",
  "azure-services": "Azure platform service addresses (AzurePublic).",
  "private-unknown": "Private addresses that are not Azure VMs in scope: on-premises or unmapped ranges (UnknownPrivate).",
  malicious: "Addresses Traffic Analytics flags as malicious (MaliciousFlow).",
};

function workspaceHref(node: ModelNode): string {
  return `#/knowledge?id=${encodeURIComponent(node.canonicalId || node.id)}`;
}

function NodePanel({ model, node, hidden, onSelect, onAsk, onClose }: { model: Model; node: ModelNode; hidden: boolean; onSelect: (id: string) => void; onAsk: () => void; onClose: () => void }) {
  const peers = useMemo(() => topPeers(model, node, 12), [model, node]);
  const pool = node.hostPool ? model.byId.get(node.hostPool) : null;
  const external = node.kind === "external";
  const group = node.canonicalId?.startsWith("external:") ? node.canonicalId.slice("external:".length) : node.label;
  return (
    <div className="estate-map__panel-body" data-testid="estate-map-node-panel">
      <div className="estate-map__panel-head">
        <h3>{node.label}</h3>
        <button type="button" className="icon-button" onClick={onClose} aria-label="Close details"><X size={15} /></button>
      </div>
      <p className="estate-map__pills">
        <span className="pill pill--muted">{KIND_LABELS[node.kind] ?? node.kind}</span>
        {node.status && <span className={`pill${node.status === "live" ? "" : " pill--warning"}`}>{node.status}</span>}
        {(node.flags ?? []).map((flag) => <span key={flag} className="pill pill--warning">{FLAG_LABELS[flag] ?? flag}</span>)}
        {hidden && <span className="pill pill--muted">Hidden by the filters</span>}
      </p>
      {external ? (
        <p className="muted">{EXTERNAL_TEXT[group] ?? "Traffic between VMs and addresses that are not Azure VMs, grouped by flow type."}</p>
      ) : (
        <dl className="knowledge-facts estate-map__facts">
          <div><dt>Monthly cost</dt><dd data-testid="estate-map-cost">{node.monthlyCost === null || node.monthlyCost === undefined ? "Unknown" : `${money(node.monthlyCost)} a month`}</dd></div>
          <div><dt>Recommendations</dt><dd>{node.recommendations?.open ? `${count(node.recommendations.open)} open${node.recommendations.monthlySavings ? ` · ${money(node.recommendations.monthlySavings)}/mo counted savings` : ""}` : "None open"}</dd></div>
          <div><dt>Subscription</dt><dd>{node.subscriptionName || node.subscriptionId || "—"}</dd></div>
          <div><dt>Resource group</dt><dd>{node.resourceGroup || "—"}</dd></div>
          <div><dt>Region</dt><dd>{node.region || "—"}</dd></div>
          <div><dt>Environment</dt><dd>{node.env || "—"}</dd></div>
          <div><dt>Workload</dt><dd>{node.workload || "—"}</dd></div>
          {pool && <div><dt>Host pool</dt><dd><button type="button" className="link-button" onClick={() => onSelect(pool.id)}>{pool.label}</button></dd></div>}
          {node.attached && (node.attached.disks || node.attached.nics) ? <div><dt>Attached</dt><dd>{count(node.attached.disks)} disks · {count(node.attached.nics)} NICs</dd></div> : null}
          <div><dt>Traffic</dt><dd>{node.traffic ? `${count(node.traffic.flows)} flows · ${count(node.traffic.peers)} peers` : "—"}</dd></div>
        </dl>
      )}
      <div className="estate-map__panel-actions">
        {!external && (
          <a className="button button--secondary" href={workspaceHref(node)} onClick={(event) => {
            event.preventDefault();
            navigateWithParams("knowledge", { id: node.canonicalId || node.id });
          }}>
            <ExternalLink size={14} aria-hidden="true" /> Open in workspace
          </a>
        )}
        <button type="button" className="button button--secondary" onClick={onAsk}><MessageSquare size={14} aria-hidden="true" /> Ask Flux about this</button>
      </div>
      <h4>Top peers by flows</h4>
      {peers.length ? (
        <div className="table-wrap estate-map__peers">
          <table>
            <thead><tr><th scope="col">Peer</th><th scope="col" className="is-numeric">Flows</th><th scope="col">Ports</th></tr></thead>
            <tbody>
              {peers.map((peer) => (
                <tr key={peer.edge.id}>
                  <td>
                    <span aria-label={peer.outbound ? "to" : "from"} title={peer.outbound ? "Traffic started here" : "Traffic started by the peer"}>{peer.outbound ? "→" : "←"}</span>{" "}
                    <button type="button" className="link-button" onClick={() => onSelect(peer.node.id)}>{peer.node.label}</button>
                  </td>
                  <td className="is-numeric">{count(peer.edge.flows)}</td>
                  <td>{(peer.edge.ports ?? []).slice(0, 3).join(", ") || "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : <p className="muted">No traffic recorded in the flow window.</p>}
      {node.canonicalId && <p className="estate-map__canonical"><code className="knowledge-id">{node.canonicalId}</code></p>}
    </div>
  );
}

function EdgePanel({ model, edge, onSelect, onEvidence, onClose }: { model: Model; edge: EstateMap["edges"][number]; onSelect: (id: string) => void; onEvidence: () => void; onClose: () => void }) {
  const source = model.byId.get(edge.source);
  const target = model.byId.get(edge.target);
  const kindLabel = edge.kind === "talks_to" ? "Traffic" : edge.kind === "member_of" ? "Host-pool membership" : edge.kind === "uses" ? "Profile storage use" : edge.kind;
  return (
    <div className="estate-map__panel-body" data-testid="estate-map-edge-panel">
      <div className="estate-map__panel-head">
        <h3>{source?.label ?? edge.source} → {target?.label ?? edge.target}</h3>
        <button type="button" className="icon-button" onClick={onClose} aria-label="Close details"><X size={15} /></button>
      </div>
      <dl className="knowledge-facts estate-map__facts">
        <div><dt>Kind</dt><dd>{kindLabel}</dd></div>
        {edge.kind === "talks_to" && (
          <>
            <div><dt>Flows</dt><dd>{count(edge.flows)}</dd></div>
            <div><dt>Bytes</dt><dd>{humanBytes(edge.bytes)}</dd></div>
            <div><dt>Ports</dt><dd>{(edge.ports ?? []).join(", ") || "—"}</dd></div>
            <div><dt>Last seen</dt><dd>{edge.lastSeen ? new Date(edge.lastSeen).toLocaleString() : "—"}</dd></div>
          </>
        )}
      </dl>
      <div className="estate-map__panel-actions">
        {source && <button type="button" className="button button--secondary" onClick={() => onSelect(source.id)}>Select {source.label}</button>}
        {target && <button type="button" className="button button--secondary" onClick={() => onSelect(target.id)}>Select {target.label}</button>}
        <button type="button" className="button button--ghost" onClick={onEvidence}><Link2 size={13} aria-hidden="true" /> Evidence</button>
      </div>
      <p className="estate-map__canonical muted">Assertion <code className="knowledge-id">{edge.id}</code></p>
    </div>
  );
}

// ── Table view ────────────────────────────────────────────────────────────

const TABLE_PAGE = 500;

function NodeTable({ nodes, selectedId, highlight, onSelect }: { nodes: ModelNode[]; selectedId: string; highlight: Highlight; onSelect: (id: string) => void }) {
  const [sort, setSort] = useState<{ key: string; direction: "asc" | "desc" }>({ key: "monthlyCost", direction: "desc" });
  const [limit, setLimit] = useState(TABLE_PAGE);
  const sorted = useMemo(() => {
    const column = TABLE_COLUMNS.find((item) => item.key === sort.key) ?? TABLE_COLUMNS[0];
    const factor = sort.direction === "asc" ? 1 : -1;
    return nodes.slice().sort((a, b) => {
      const left = column.value(a);
      const right = column.value(b);
      if (left === null || left === "") return right === null || right === "" ? 0 : 1;
      if (right === null || right === "") return -1;
      if (typeof left === "number" && typeof right === "number") return (left - right) * factor;
      return String(left).localeCompare(String(right)) * factor;
    });
  }, [nodes, sort]);

  const toggleSort = (key: string, numeric?: boolean) => {
    setSort((current) => (current.key === key ? { key, direction: current.direction === "asc" ? "desc" : "asc" } : { key, direction: numeric ? "desc" : "asc" }));
  };

  return (
    <div className="estate-map__table" role="region" aria-label="Estate map as a table">
      <div className="estate-map__table-bar">
        <span className="muted">{count(nodes.length)} nodes with the current filters{nodes.length > limit ? `; showing the first ${count(limit)}` : ""}.</span>
        <button type="button" className="button button--secondary" onClick={() => downloadText(`flux-estate-map-${new Date().toISOString().slice(0, 10)}.csv`, "text/csv", nodesCsv(sorted))}>
          <Download size={14} aria-hidden="true" /> Export CSV
        </button>
      </div>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              {TABLE_COLUMNS.map((column) => (
                <th key={column.key} scope="col" className={column.numeric ? "is-numeric" : undefined} aria-sort={sort.key === column.key ? (sort.direction === "asc" ? "ascending" : "descending") : "none"}>
                  <button type="button" onClick={() => toggleSort(column.key, column.numeric)}>
                    {column.label}
                    <span aria-hidden="true">{sort.key === column.key ? (sort.direction === "asc" ? " ▲" : " ▼") : ""}</span>
                  </button>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {sorted.slice(0, limit).map((node) => (
              <tr key={node.id} aria-selected={node.id === selectedId} className={`${node.id === selectedId ? "is-selected" : ""}${highlight && !highlightMatches(node, highlight) ? " is-dim" : ""}`} onClick={() => onSelect(node.id)}>
                {TABLE_COLUMNS.map((column, index) => (
                  <td key={column.key} className={column.numeric ? "is-numeric" : undefined}>
                    {index === 0
                      ? <button type="button" className="link-button" onClick={(event) => { event.stopPropagation(); onSelect(node.id); }}>{node.label}</button>
                      : column.display ? column.display(node) : (column.value(node) ?? "") || "—"}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {nodes.length > limit && (
        <p><button type="button" className="button button--ghost" onClick={() => setLimit((value) => value + TABLE_PAGE)}>Show {count(Math.min(TABLE_PAGE, nodes.length - limit))} more</button></p>
      )}
    </div>
  );
}

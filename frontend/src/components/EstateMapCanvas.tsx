import cytoscape from "cytoscape";
import type { CollectionReturnValue, Core, ElementDefinition, LayoutOptions, NodeSingular, StylesheetJson } from "cytoscape";
import fcose from "cytoscape-fcose";
import { useEffect, useImperativeHandle, useRef, type KeyboardEvent, type Ref } from "react";

import {
  KIND_LABELS,
  KIND_SHAPES,
  changeRatio,
  count,
  edgeWidth,
  highlightMatches,
  money,
  nodeSize,
  tokenColor,
  type GroupBy,
  type Highlight,
  type Model,
  type ModelNode,
  type Visibility,
} from "../estateMap";

/**
 * Cytoscape renderer for the estate map. The graph is built once per payload;
 * everything after that (filters, colour, highlight, selection) is a class or
 * data change inside cy.batch(), so a filter change never rebuilds elements
 * or re-runs the layout. fcose runs only on first show, on Re-arrange, on a
 * group-by change, or when the visible set changes by more than 30% since the
 * last layout. Starting positions are seeded deterministically (clusters by
 * group, sunflower spiral inside). A fresh layout (first show, Re-arrange,
 * group-by) runs fcose's spectral start under a fixed Math.random seed; a
 * layout triggered by a large filter change runs with randomize: false from
 * the current positions. Either way the same data and filters give the same
 * picture.
 */

let registered = false;
function ensureFcose() {
  if (registered) return;
  cytoscape.use(fcose);
  registered = true;
}

export type MapSelection = { type: "node" | "edge"; id: string };

export type EstateMapHandle = {
  fit: () => void;
  relayout: () => void;
  center: (id: string) => void;
};

const RELAYOUT_RATIO = 0.3;
const GROUP_PREFIX = "group:";

function groupKey(node: ModelNode, group: GroupBy): string {
  if (group === "subscription") return node.subscriptionId || "(no subscription)";
  if (group === "resourceGroup") return node.subscriptionId && node.rgKey ? `${node.subscriptionId}/${node.rgKey}` : "(no resource group)";
  return "";
}

function groupLabel(node: ModelNode, group: GroupBy): string {
  if (group === "subscription") return node.subscriptionName || node.subscriptionId || "No subscription";
  return node.resourceGroup || "No resource group";
}

function hash(text: string): number {
  let value = 2166136261;
  for (let index = 0; index < text.length; index += 1) {
    value ^= text.charCodeAt(index);
    value = Math.imul(value, 16777619);
  }
  return value >>> 0;
}

/** Deterministic starting positions: one cluster per group key (subscription
 *  when ungrouped), clusters on a ring, members on a sunflower spiral. */
function seedPositions(cy: Core, model: Model, group: GroupBy) {
  const clusters = new Map<string, ModelNode[]>();
  for (const node of model.nodes) {
    const key = node.kind === "external" ? "~external" : groupKey(node, group === "none" ? "subscription" : group);
    const list = clusters.get(key) ?? [];
    list.push(node);
    clusters.set(key, list);
  }
  const keys = [...clusters.keys()].sort();
  const ringRadius = keys.length > 1 ? 180 * Math.sqrt(model.nodes.length) / Math.PI + 200 : 0;
  const golden = Math.PI * (3 - Math.sqrt(5));
  cy.batch(() => {
    keys.forEach((key, clusterIndex) => {
      const angle = (2 * Math.PI * clusterIndex) / keys.length;
      const cx = ringRadius * Math.cos(angle);
      const cyy = ringRadius * Math.sin(angle);
      const members = clusters.get(key)!.slice().sort((a, b) => hash(a.id) - hash(b.id) || a.id.localeCompare(b.id));
      members.forEach((node, index) => {
        const r = 28 * Math.sqrt(index);
        cy.getElementById(node.id).position({ x: Math.round(cx + r * Math.cos(index * golden)), y: Math.round(cyy + r * Math.sin(index * golden)) });
      });
    });
  });
}

function buildStyle(): StylesheetJson {
  const text = tokenColor("--text");
  const surface = tokenColor("--surface");
  const edge = tokenColor("--text-muted");
  const accent = tokenColor("--action");
  const warning = tokenColor("--warning");
  const style: StylesheetJson = [
    {
      selector: "node",
      style: {
        width: "data(size)",
        height: "data(size)",
        "background-color": "data(color)",
        "border-width": 1,
        "border-color": surface,
        label: "data(label)",
        color: text,
        "font-size": 10,
        "min-zoomed-font-size": 16,
        "text-valign": "bottom",
        "text-margin-y": 3,
        "text-background-color": surface,
        "text-background-opacity": 0.75,
        "text-background-padding": "1px",
      },
    },
    ...Object.entries(KIND_SHAPES).map(([kind, shape]) => ({ selector: `node[kind = "${kind}"]`, style: { shape } }) as StylesheetJson[number]),
    { selector: "node.major", style: { "min-zoomed-font-size": 6, "font-size": 12, "font-weight": 600 } },
    { selector: 'node[kind = "external"]', style: { "font-size": 12, "font-weight": 600, "min-zoomed-font-size": 3 } },
    {
      selector: ":parent",
      style: {
        shape: "round-rectangle",
        "background-color": edge,
        "background-opacity": 0.05,
        "border-width": 1,
        "border-style": "dashed",
        "border-color": edge,
        label: "data(label)",
        "text-valign": "top",
        "text-halign": "center",
        "font-size": 14,
        "font-weight": 600,
        "min-zoomed-font-size": 4,
        padding: "16px",
      },
    },
    { selector: "edge", style: { width: "data(width)", "line-color": edge, opacity: 0.25, "curve-style": "haystack", "haystack-radius": 0 } },
    { selector: 'edge[kind != "talks_to"]', style: { "line-style": "dashed", opacity: 0.35 } },
    { selector: ".dim", style: { opacity: 0.12, "text-opacity": 0 } },
    { selector: "edge.dim", style: { opacity: 0.04 } },
    { selector: "node.match", style: { "border-width": 3, "border-color": warning, "min-zoomed-font-size": 0 } },
    { selector: ".faded", style: { opacity: 0.08, "text-opacity": 0 } },
    { selector: "edge.hl", style: { "line-color": accent, opacity: 0.9, "z-index": 9 } },
    { selector: "node.hl", style: { opacity: 1, "text-opacity": 1, "border-width": 2, "border-color": accent, "z-index": 9, "min-zoomed-font-size": 0 } },
    { selector: "node:selected", style: { "border-width": 4, "border-color": accent, "min-zoomed-font-size": 0 } },
    { selector: ".hidden", style: { display: "none" } },
  ];
  return style;
}

const FCOSE_OPTIONS = {
  name: "fcose",
  quality: "default",
  animate: false,
  fit: true,
  padding: 30,
  nodeDimensionsIncludeLabels: false,
  packComponents: true,
  nodeRepulsion: () => 6500,
  idealEdgeLength: () => 90,
  edgeElasticity: () => 0.3,
  nestingFactor: 0.1,
  gravity: 0.25,
  gravityRange: 3.8,
  gravityCompound: 1.0,
  gravityRangeCompound: 1.5,
  numIter: 2500,
  tile: true,
  tilingPaddingVertical: 12,
  tilingPaddingHorizontal: 12,
} as unknown as LayoutOptions;

/**
 * Elements the force layout runs on. fcose iterates at least 5 × nodes times
 * and a dense traffic hairball never settles early, so above a few hundred
 * links it lays out a backbone instead: membership links plus each node's
 * busiest traffic link. Busy pairs still land together; every shown link is
 * still drawn. (1,500 nodes / 6,500 links: ~15 s on the full set, ~1 s on
 * the backbone.)
 */
function layoutElements(cy: Core): CollectionReturnValue {
  const eles = cy.elements().not(".hidden");
  const nodes = eles.nodes();
  const edges = eles.edges();
  if (edges.length <= Math.max(300, nodes.length * 1.2)) return eles;
  const keep = new Set<string>();
  edges.forEach((edge) => {
    if (edge.data("kind") !== "talks_to") keep.add(edge.id());
  });
  nodes.forEach((node) => {
    let best = "";
    let bestFlows = -1;
    node.connectedEdges().forEach((edge) => {
      if (edge.hasClass("hidden") || edge.data("kind") !== "talks_to") return;
      const flows = Number(edge.data("flows") ?? 0);
      if (flows > bestFlows) {
        bestFlows = flows;
        best = edge.id();
      }
    });
    if (best) keep.add(best);
  });
  return nodes.union(edges.filter((edge) => keep.has(edge.id())));
}

/** fcose's spectral step samples with Math.random; a fixed seed keeps a fresh layout reproducible. */
function withSeededRandom<T>(seed: number, run: () => T): T {
  const original = Math.random;
  let state = seed >>> 0 || 1;
  Math.random = () => {
    state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
    return state / 4294967296;
  };
  try {
    return run();
  } finally {
    Math.random = original;
  }
}

function prefersReducedMotion(): boolean {
  return typeof window.matchMedia === "function" && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

export function EstateMapCanvas({
  model,
  visibility,
  colorOf,
  highlight,
  group,
  selection,
  onSelect,
  summary,
  handleRef,
}: {
  model: Model;
  visibility: Visibility;
  colorOf: (node: ModelNode) => string;
  highlight: Highlight;
  group: GroupBy;
  selection: MapSelection | null;
  onSelect: (selection: MapSelection | null) => void;
  /** Text alternative for the canvas: the shown/total counts. */
  summary: string;
  handleRef?: Ref<EstateMapHandle>;
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const tooltipRef = useRef<HTMLDivElement>(null);
  const overlayRef = useRef<HTMLDivElement>(null);
  const cyRef = useRef<Core | null>(null);
  const onSelectRef = useRef(onSelect);
  onSelectRef.current = onSelect;
  const layoutNeeded = useRef(true);
  const lastLayoutNodes = useRef<Set<string>>(new Set());
  const shown = useRef<{ nodes: Set<string>; edges: Set<string> } | null>(null);
  const layoutTimer = useRef<number | null>(null);
  const pendingCenter = useRef("");

  /** "fresh": spectral start from a fixed seed (first show, Re-arrange,
   *  group-by). "incremental": randomize: false from the current positions,
   *  so a large filter change keeps the picture recognisable. */
  function runLayout(mode: "fresh" | "incremental" = "fresh") {
    const cy = cyRef.current;
    if (!cy) return;
    layoutNeeded.current = false;
    if (layoutTimer.current !== null) window.clearTimeout(layoutTimer.current);
    if (overlayRef.current) overlayRef.current.hidden = false;
    // Let the "Arranging" overlay paint before the synchronous layout runs.
    layoutTimer.current = window.setTimeout(() => {
      layoutTimer.current = null;
      if (cyRef.current !== cy || cy.destroyed()) return;
      const eles = layoutElements(cy);
      lastLayoutNodes.current = new Set(shown.current?.nodes ?? []);
      const done = () => {
        if (overlayRef.current) overlayRef.current.hidden = true;
        const focus = pendingCenter.current;
        pendingCenter.current = "";
        if (focus) centerOn(focus);
      };
      if (!eles.nodes().length) {
        done();
        return;
      }
      try {
        const layout = eles.layout({ ...FCOSE_OPTIONS, randomize: mode === "fresh" } as LayoutOptions);
        layout.one("layoutstop", done);
        // animate: false makes run() synchronous, so the seed covers it all.
        withSeededRandom(hash(`${model.payload.generationId ?? ""}:${eles.nodes().length}`), () => layout.run());
      } catch {
        // A layout failure must not take the page down; seeded positions stay.
        cy.fit(cy.elements().not(".hidden"), 30);
        done();
      }
    }, 30);
  }

  function centerOn(id: string) {
    const cy = cyRef.current;
    const node = cy?.getElementById(id);
    if (!cy || !node || node.empty()) return;
    cy.animate({ center: { eles: node }, zoom: Math.max(cy.zoom(), 1.1) }, { duration: prefersReducedMotion() ? 0 : 300 });
  }

  useImperativeHandle(handleRef, () => ({
    fit: () => {
      const cy = cyRef.current;
      if (cy) cy.fit(cy.elements().not(".hidden"), 30);
    },
    relayout: () => runLayout("fresh"),
    center: (id: string) => {
      // A layout in flight ends with a fit; center once it is done instead.
      if (layoutTimer.current !== null) pendingCenter.current = id;
      else centerOn(id);
    },
  }));

  // Build once per payload.
  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    ensureFcose();
    const elements: ElementDefinition[] = [
      ...model.nodes.map((node) => ({
        group: "nodes" as const,
        data: { id: node.id, label: node.label || node.id, kind: node.kind, size: nodeSize(node), color: "#888" },
        classes: "hidden",
      })),
      ...model.edges.map((edge) => ({
        group: "edges" as const,
        data: { id: edge.id, source: edge.source, target: edge.target, kind: edge.kind, flows: edge.flows ?? 0, width: edgeWidth(edge) },
        classes: "hidden",
      })),
    ];
    const cy = cytoscape({
      container,
      elements,
      style: buildStyle(),
      layout: { name: "preset" },
      minZoom: 0.03,
      maxZoom: 5,
      boxSelectionEnabled: false,
      selectionType: "single",
      wheelSensitivity: 0.3,
      textureOnViewport: model.edges.length > 3000,
      hideEdgesOnViewport: model.edges.length > 6000,
      pixelRatio: model.nodes.length > 1000 ? 1 : "auto",
    });
    cyRef.current = cy;
    shown.current = { nodes: new Set(), edges: new Set() };
    layoutNeeded.current = true;
    seedPositions(cy, model, "none");
    if (import.meta.env.DEV) (window as unknown as { __estateMapCy?: Core }).__estateMapCy = cy;

    const tip = tooltipRef.current;
    const hideTip = () => { if (tip) tip.hidden = true; };
    const showTip = (html: string, event: MouseEvent | undefined) => {
      if (!tip || !event) return;
      tip.innerHTML = html;
      tip.hidden = false;
      const box = container.getBoundingClientRect();
      tip.style.left = `${Math.min(event.clientX - box.left + 14, box.width - 260)}px`;
      tip.style.top = `${event.clientY - box.top + 14}px`;
    };
    const escape = (value: string) => value.replace(/[&<>"']/g, (ch) => `&#${ch.charCodeAt(0)};`);
    cy.on("mouseover", "node", (event) => {
      const node = model.byId.get(event.target.id());
      if (!node) return;
      showTip(`<strong>${escape(node.label)}</strong><span>${escape(KIND_LABELS[node.kind] ?? node.kind)} · ${money(node.monthlyCost)}/mo${node.traffic ? ` · ${count(node.traffic.peers)} peers` : ""}</span>`, event.originalEvent as MouseEvent);
    });
    cy.on("mouseover", "edge", (event) => {
      const data = event.target.data();
      const edge = model.edges.find((item) => item.id === data.id);
      if (!edge) return;
      const a = model.byId.get(edge.source)?.label ?? edge.source;
      const b = model.byId.get(edge.target)?.label ?? edge.target;
      showTip(`<strong>${escape(a)} → ${escape(b)}</strong><span>${edge.kind === "talks_to" ? `${count(edge.flows)} flows${edge.ports?.length ? ` · ${escape(edge.ports.slice(0, 3).join(", "))}` : ""}` : escape(edge.kind.replace("_", " "))}</span>`, event.originalEvent as MouseEvent);
    });
    cy.on("mouseout", "node, edge", hideTip);
    cy.on("viewport", hideTip);
    cy.on("tap", "node", (event) => {
      const target = event.target as NodeSingular;
      if (target.isParent()) return;
      onSelectRef.current({ type: "node", id: target.id() });
    });
    cy.on("tap", "edge", (event) => onSelectRef.current({ type: "edge", id: event.target.id() }));
    cy.on("tap", (event) => {
      if (event.target === cy) onSelectRef.current(null);
    });

    // Until the user pans or zooms, a container resize (sidebar, window, the
    // detail slot) refits the map; otherwise the first layout stayed drawn at
    // the size the canvas had when it ran, in a corner of the final canvas.
    let userMoved = false;
    cy.on("scrollzoom dragpan pinchzoom", () => {
      userMoved = true;
    });
    let resizeTimer: number | null = null;
    const observer = typeof ResizeObserver === "function" ? new ResizeObserver(() => {
      if (resizeTimer !== null) window.clearTimeout(resizeTimer);
      resizeTimer = window.setTimeout(() => {
        cy.resize();
        if (!userMoved) cy.fit(cy.elements().not(".hidden"), 30);
      }, 120);
    }) : null;
    observer?.observe(container);
    const retheme = () => cy.style(buildStyle());
    window.addEventListener("flux-theme-change", retheme);

    return () => {
      window.removeEventListener("flux-theme-change", retheme);
      observer?.disconnect();
      if (resizeTimer !== null) window.clearTimeout(resizeTimer);
      if (layoutTimer.current !== null) window.clearTimeout(layoutTimer.current);
      layoutTimer.current = null;
      if (import.meta.env.DEV && (window as unknown as { __estateMapCy?: Core }).__estateMapCy === cy) delete (window as unknown as { __estateMapCy?: Core }).__estateMapCy;
      cy.destroy();
      cyRef.current = null;
    };
  }, [model]);

  // Group-by: compound parent nodes, then a fresh seeded layout.
  const appliedGroup = useRef<GroupBy>("none");
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy) return;
    const previous = appliedGroup.current;
    appliedGroup.current = group;
    cy.batch(() => {
      const parents = cy.nodes(`[id ^= "${GROUP_PREFIX}"]`);
      if (parents.nonempty()) {
        cy.nodes().filter((node) => !node.id().startsWith(GROUP_PREFIX) && node.isChild()).move({ parent: null });
        parents.remove();
      }
      if (group === "none") return;
      const labels = new Map<string, string>();
      for (const node of model.nodes) {
        if (node.kind === "external") continue;
        const key = groupKey(node, group);
        if (!labels.has(key)) labels.set(key, groupLabel(node, group));
      }
      cy.add([...labels.entries()].map(([key, label]) => ({ group: "nodes" as const, data: { id: `${GROUP_PREFIX}${key}`, label, kind: "group" }, classes: "hidden" })));
      for (const node of model.nodes) {
        if (node.kind === "external") continue;
        cy.getElementById(node.id).move({ parent: `${GROUP_PREFIX}${groupKey(node, group)}` });
      }
    });
    if (previous !== group) {
      seedPositions(cy, model, group);
      layoutNeeded.current = true;
    }
    // Moving nodes re-creates them; the next effects re-apply every class.
    if (shown.current) shown.current = { nodes: new Set(), edges: new Set() };
  }, [model, group]);

  // Visibility: toggle only what changed, then decide whether to re-arrange.
  useEffect(() => {
    const cy = cyRef.current;
    const previous = shown.current;
    if (!cy || !previous) return;
    const fresh = !previous.nodes.size && !previous.edges.size;
    cy.batch(() => {
      for (const node of model.nodes) {
        const visible = visibility.nodes.has(node.id);
        if (fresh || visible !== previous.nodes.has(node.id)) cy.getElementById(node.id).toggleClass("hidden", !visible);
      }
      for (const edge of model.edges) {
        const visible = visibility.edges.has(edge.id);
        if (fresh || visible !== previous.edges.has(edge.id)) cy.getElementById(edge.id).toggleClass("hidden", !visible);
      }
      cy.nodes(":parent, [kind = 'group']").forEach((parent) => {
        parent.toggleClass("hidden", parent.children().not(".hidden").empty());
      });
      // Label the most expensive visible nodes at every zoom; the rest appear when zoomed in.
      const visibleNodes = model.nodes.filter((node) => visibility.nodes.has(node.id));
      const costs = visibleNodes.map((node) => node.monthlyCost ?? 0).sort((a, b) => b - a);
      const cut = costs[Math.min(costs.length - 1, 24)] ?? 0;
      for (const node of visibleNodes) {
        cy.getElementById(node.id).toggleClass("major", node.kind === "external" || ((node.monthlyCost ?? 0) >= cut && (node.monthlyCost ?? 0) > 0));
      }
    });
    shown.current = { nodes: visibility.nodes, edges: visibility.edges };
    if (layoutNeeded.current) runLayout("fresh");
    else if (changeRatio(lastLayoutNodes.current, visibility.nodes) > RELAYOUT_RATIO) runLayout("incremental");
    // runLayout only reads refs.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [model, visibility, group]);

  // Colour-by and theme.
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy) return;
    cy.batch(() => {
      for (const node of model.nodes) cy.getElementById(node.id).data("color", colorOf(node));
    });
  }, [model, colorOf, group]);

  // Highlight dims what does not match; search hits get a ring.
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy) return;
    cy.batch(() => {
      const matching = new Set<string>();
      for (const node of model.nodes) {
        const hit = highlightMatches(node, highlight);
        if (hit) matching.add(node.id);
        const element = cy.getElementById(node.id);
        element.toggleClass("dim", !hit);
        element.toggleClass("match", visibility.matches.has(node.id));
      }
      for (const edge of model.edges) {
        cy.getElementById(edge.id).toggleClass("dim", Boolean(highlight) && !matching.has(edge.source) && !matching.has(edge.target));
      }
    });
  }, [model, highlight, visibility, group]);

  // Selection: the neighbourhood stays bright, the rest fades.
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy) return;
    cy.batch(() => {
      cy.elements().removeClass("faded hl").unselect();
      if (!selection) return;
      const target = cy.getElementById(selection.id);
      if (target.empty()) return;
      if (selection.type === "node") {
        target.select();
        const hood = target.closedNeighborhood().not(".hidden");
        cy.elements().not(hood).not(":parent").addClass("faded");
        hood.addClass("hl");
      } else {
        const ends = target.connectedNodes();
        cy.elements().not(target).not(ends).not(":parent").addClass("faded");
        target.addClass("hl");
        ends.addClass("hl");
      }
    });
  }, [model, selection, visibility, group]);

  function onKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    const cy = cyRef.current;
    if (!cy || event.target !== event.currentTarget) return;
    const step = 80;
    const pan: Record<string, { x: number; y: number }> = { ArrowLeft: { x: step, y: 0 }, ArrowRight: { x: -step, y: 0 }, ArrowUp: { x: 0, y: step }, ArrowDown: { x: 0, y: -step } };
    if (event.key === "Escape") onSelectRef.current(null);
    else if (event.key === "+" || event.key === "=") cy.zoom({ level: cy.zoom() * 1.25, renderedPosition: { x: cy.width() / 2, y: cy.height() / 2 } });
    else if (event.key === "-") cy.zoom({ level: cy.zoom() / 1.25, renderedPosition: { x: cy.width() / 2, y: cy.height() / 2 } });
    else if (event.key === "0") cy.fit(cy.elements().not(".hidden"), 30);
    else if (pan[event.key]) cy.panBy(pan[event.key]);
    else return;
    event.preventDefault();
  }

  return (
    <div className="estate-map__stage">
      <div
        ref={containerRef}
        className="estate-map__canvas"
        tabIndex={0}
        role="application"
        aria-roledescription="network map"
        aria-label="Estate map"
        aria-describedby="estate-map-summary estate-map-keys"
        onKeyDown={onKeyDown}
        data-testid="estate-map-canvas"
      />
      <p id="estate-map-summary" className="visually-hidden">{summary}</p>
      <p id="estate-map-keys" className="visually-hidden">
        Arrow keys pan, plus and minus zoom, 0 fits, Escape clears the selection. The Table view lists the same nodes.
      </p>
      <div ref={tooltipRef} className="estate-map__tooltip" hidden role="presentation" />
      <div ref={overlayRef} className="estate-map__arranging" hidden role="status">Arranging the map…</div>
    </div>
  );
}

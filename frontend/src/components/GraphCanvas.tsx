import { forceCenter, forceCollide, forceLink, forceManyBody, forceSimulation, type SimulationNodeDatum } from "d3-force";
import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";

import { shortType, titleCase } from "../format";
import type { KnowledgeGraphView } from "../types";

/**
 * Bounded graph renderer (assessment/ux-redesign-spec.md §7). The server has
 * already authorized, truncated and grouped; this only lays out and draws.
 *
 * Layouts: "grouped" is deterministic (root centre, one ring per depth,
 * nodes ordered by type then name) and costs under a millisecond at the
 * 100-node bound; "force" runs d3-force for a fixed tick count, so it is
 * reproducible too, and is offered for small mixed neighbourhoods. Neither
 * animates: reduced motion is the default, not an option.
 *
 * Accessibility: every node is a focusable button in the SVG; arrow keys
 * move between nodes, Enter selects, Escape clears. A text list of the same
 * nodes sits beside the canvas for screen readers and narrow screens.
 */

export type GraphLayout = "grouped" | "force";

type Point = { x: number; y: number };

const TYPE_COLORS: Record<string, string> = {
  vm: "var(--graph-vm)",
  disk: "var(--graph-disk)",
  nic: "var(--graph-nic)",
  host_pool: "var(--graph-pool)",
  storage_account: "var(--graph-storage)",
  sql_vm_registration: "var(--graph-sql)",
  scope: "var(--graph-scope)",
  resource: "var(--graph-other)",
};

function colorFor(type: string): string {
  return TYPE_COLORS[type] ?? TYPE_COLORS.resource;
}

function groupedLayout(view: KnowledgeGraphView): Map<string, Point> {
  const byDepth = new Map<number, KnowledgeGraphView["nodes"]>();
  for (const node of view.nodes) {
    const list = byDepth.get(node.depth) ?? [];
    list.push(node);
    byDepth.set(node.depth, list);
  }
  const positions = new Map<string, Point>();
  for (const [depth, group] of byDepth) {
    group.sort((a, b) => a.entityType.localeCompare(b.entityType) || a.displayName.localeCompare(b.displayName) || a.entityId.localeCompare(b.entityId));
    const radius = depth === 0 ? 0 : 150 + (depth - 1) * 130 + Math.max(0, group.length - 24) * 2;
    group.forEach((node, index) => {
      const angle = (2 * Math.PI * index) / group.length - Math.PI / 2;
      positions.set(node.entityId, { x: Math.round(radius * Math.cos(angle)), y: Math.round(radius * Math.sin(angle)) });
    });
  }
  return positions;
}

type SimNode = SimulationNodeDatum & { id: string; depth: number };

function forceLayout(view: KnowledgeGraphView): Map<string, Point> {
  const nodes: SimNode[] = view.nodes.map((node) => ({ id: node.entityId, depth: node.depth, x: 0, y: 0 }));
  const links = view.edges.map((edge) => ({ source: edge.source, target: edge.target }));
  const simulation = forceSimulation<SimNode>(nodes)
    .force("link", forceLink<SimNode, { source: string; target: string }>(links).id((d) => d.id).distance(70))
    .force("charge", forceManyBody().strength(-160))
    .force("center", forceCenter(0, 0))
    .force("collide", forceCollide(18))
    .stop();
  for (let i = 0; i < 300; i += 1) simulation.tick();
  return new Map(nodes.map((node) => [node.id, { x: Math.round(node.x ?? 0), y: Math.round(node.y ?? 0) }]));
}

export function GraphCanvas({
  view,
  layout,
  selected,
  onSelect,
  onOpen,
}: {
  view: KnowledgeGraphView;
  layout: GraphLayout;
  selected: string | null;
  onSelect: (entityId: string | null) => void;
  onOpen: (entityId: string) => void;
}) {
  const positions = useMemo(() => (layout === "force" ? forceLayout(view) : groupedLayout(view)), [view, layout]);
  const bounds = useMemo(() => {
    let minX = 0, minY = 0, maxX = 0, maxY = 0;
    for (const point of positions.values()) {
      minX = Math.min(minX, point.x); maxX = Math.max(maxX, point.x);
      minY = Math.min(minY, point.y); maxY = Math.max(maxY, point.y);
    }
    const pad = 70;
    return { x: minX - pad, y: minY - pad, w: maxX - minX + 2 * pad, h: maxY - minY + 2 * pad };
  }, [positions]);
  const [zoom, setZoom] = useState(1);
  const svgRef = useRef<SVGSVGElement | null>(null);
  const nodeRefs = useRef<Map<string, SVGGElement>>(new Map());
  const order = useMemo(() => view.nodes.map((node) => node.entityId), [view]);
  const neighbours = useMemo(() => {
    const map = new Map<string, Set<string>>();
    for (const edge of view.edges) {
      (map.get(edge.source) ?? map.set(edge.source, new Set()).get(edge.source)!).add(edge.target);
      (map.get(edge.target) ?? map.set(edge.target, new Set()).get(edge.target)!).add(edge.source);
    }
    return map;
  }, [view]);

  useEffect(() => { setZoom(1); }, [view.viewHash]);

  function onKey(event: KeyboardEvent<SVGGElement>, entityId: string) {
    const index = order.indexOf(entityId);
    let next: string | null = null;
    if (event.key === "ArrowRight" || event.key === "ArrowDown") next = order[(index + 1) % order.length];
    if (event.key === "ArrowLeft" || event.key === "ArrowUp") next = order[(index - 1 + order.length) % order.length];
    if (event.key === "Home") next = order[0];
    if (event.key === "End") next = order[order.length - 1];
    if (event.key === "Enter" || event.key === " ") { event.preventDefault(); onSelect(entityId); return; }
    if (event.key === "o" || event.key === "O") { event.preventDefault(); onOpen(entityId); return; }
    if (event.key === "Escape") { event.preventDefault(); onSelect(null); return; }
    if (next) { event.preventDefault(); nodeRefs.current.get(next)?.focus(); }
  }

  const viewBox = `${bounds.x + (bounds.w * (1 - 1 / zoom)) / 2} ${bounds.y + (bounds.h * (1 - 1 / zoom)) / 2} ${bounds.w / zoom} ${bounds.h / zoom}`;
  const connected = selected ? neighbours.get(selected) ?? new Set<string>() : null;

  return (
    <div className="graph-canvas">
      <div className="graph-canvas__toolbar" role="toolbar" aria-label="Graph controls">
        <button type="button" className="button button--ghost" onClick={() => setZoom((z) => Math.min(4, z * 1.25))} aria-label="Zoom in">+</button>
        <button type="button" className="button button--ghost" onClick={() => setZoom((z) => Math.max(0.5, z / 1.25))} aria-label="Zoom out">−</button>
        <button type="button" className="button button--ghost" onClick={() => setZoom(1)}>Fit</button>
        <span className="muted graph-canvas__status" role="status">
          {view.counts.nodes} nodes, {view.counts.edges} edges shown
          {view.truncated ? `; more exist (${view.truncatedBy.filter((r) => !r.startsWith("hub:")).join(", ") || "hub fan-out"} limit)` : "; complete for this view"}
          {view.counts.hiddenByScope ? `; ${view.counts.hiddenByScope} outside your scope` : ""}
        </span>
      </div>
      <div className="graph-canvas__body">
        <svg ref={svgRef} viewBox={viewBox} className="graph-canvas__svg" role="group" aria-label="Relationship graph">
          <defs>
            <marker id="graph-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
              <path d="M 0 0 L 10 5 L 0 10 z" fill="var(--graph-edge)" />
            </marker>
          </defs>
          {view.edges.map((edge) => {
            const a = positions.get(edge.source);
            const b = positions.get(edge.target);
            if (!a || !b) return null;
            const dim = connected && !(edge.source === selected || edge.target === selected);
            return (
              <line
                key={edge.assertionId}
                x1={a.x} y1={a.y} x2={b.x} y2={b.y}
                className={`graph-edge${edge.assertionKind === "inferred" ? " graph-edge--inferred" : ""}${dim ? " graph-edge--dim" : ""}`}
                markerEnd="url(#graph-arrow)"
              >
                <title>{edge.readable ?? `${edge.predicate}`} ({edge.confidenceLevel})</title>
              </line>
            );
          })}
          {view.nodes.map((node) => {
            const point = positions.get(node.entityId);
            if (!point) return null;
            const isSelected = node.entityId === selected;
            const dim = connected && !isSelected && !connected.has(node.entityId);
            const isRoot = view.roots.includes(node.entityId);
            return (
              <g
                key={node.entityId}
                ref={(element) => { if (element) nodeRefs.current.set(node.entityId, element); else nodeRefs.current.delete(node.entityId); }}
                transform={`translate(${point.x}, ${point.y})`}
                className={`graph-node${isSelected ? " graph-node--selected" : ""}${dim ? " graph-node--dim" : ""}`}
                role="button"
                tabIndex={0}
                aria-label={`${node.displayName}, ${shortType(String(node.properties?.resourceType ?? node.entityType))}${isRoot ? ", root" : ""}`}
                aria-pressed={isSelected}
                onClick={() => onSelect(node.entityId)}
                onDoubleClick={() => onOpen(node.entityId)}
                onKeyDown={(event) => onKey(event, node.entityId)}
              >
                <circle r={isRoot ? 16 : 11} fill={colorFor(node.entityType)} />
                {node.classifications.length > 0 && <circle r={4} cx={9} cy={-9} className="graph-node__badge" />}
                <text y={isRoot ? 30 : 24} textAnchor="middle" className="graph-node__label">{node.displayName.length > 22 ? `${node.displayName.slice(0, 21)}…` : node.displayName}</text>
              </g>
            );
          })}
          {view.groups.map((group, index) => (
            <g key={group.entityType} transform={`translate(${bounds.x + bounds.w - 90}, ${bounds.y + 30 + index * 34})`} className="graph-group" role="note" aria-label={`${group.count} more ${group.entityType} not drawn`}>
              <rect x={-12} y={-12} width={24} height={24} rx={4} fill="var(--graph-group)" />
              <text x={18} y={4} className="graph-node__label">{group.count} more {titleCase(group.entityType)}</text>
            </g>
          ))}
        </svg>
        <div className="graph-canvas__legend" aria-label="Legend">
          {Array.from(new Set(view.nodes.map((node) => node.entityType))).sort().map((type) => (
            <span key={type} className="graph-canvas__legend-item"><i style={{ background: colorFor(type) }} />{titleCase(type.replace(/_/g, " "))}</span>
          ))}
          <span className="graph-canvas__legend-item"><i className="graph-canvas__legend-dashed" />Inferred</span>
          <span className="graph-canvas__legend-item"><i className="graph-canvas__legend-badge" />Classified</span>
        </div>
      </div>
    </div>
  );
}

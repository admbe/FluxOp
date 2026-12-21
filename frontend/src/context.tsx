import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";

import { hashParams } from "./viewState";

/**
 * ContextEnvelope v1 (assessment/ux-redesign-spec.md §4): the investigation
 * context that must survive navigation. Non-sensitive dimensions live in the
 * URL hash so a link reproduces the same view; authorized scope is always
 * resolved by the server and is never carried here.
 *
 * Hash keys: sel (selected entity ids, comma-joined), basis, from, to,
 * scope (subscription ids), gen (knowledge generation), inv (investigation).
 */
export type ContextEnvelope = {
  selectedEntityIds: string[];
  costBasis: "ActualCost" | "AmortizedCost";
  dateRange: { from: string; to: string } | null;
  scopeIds: string[];
  generation: string;
  investigationId: string;
};

export const EMPTY_CONTEXT: ContextEnvelope = {
  selectedEntityIds: [],
  costBasis: "AmortizedCost",
  dateRange: null,
  scopeIds: [],
  generation: "",
  investigationId: "",
};

// Keep in step with ENVELOPE_HASH_KEYS in viewState.tsx, which carries these
// keys across navigation.
const KEYS = { sel: "sel", basis: "basis", from: "from", to: "to", scope: "scope", gen: "gen", inv: "inv" } as const;

export function envelopeFromHash(params: URLSearchParams = hashParams()): ContextEnvelope {
  const list = (key: string) => (params.get(key) ?? "").split(",").map((item) => item.trim()).filter(Boolean);
  const basis = params.get(KEYS.basis);
  const from = params.get(KEYS.from) ?? "";
  const to = params.get(KEYS.to) ?? "";
  return {
    selectedEntityIds: list(KEYS.sel),
    costBasis: basis === "ActualCost" ? "ActualCost" : "AmortizedCost",
    dateRange: from && to ? { from, to } : null,
    scopeIds: list(KEYS.scope),
    generation: params.get(KEYS.gen) ?? "",
    investigationId: params.get(KEYS.inv) ?? "",
  };
}

/** The hash parameters that carry the envelope, merged into ``params``. */
export function envelopeToParams(envelope: ContextEnvelope, params: Record<string, string> = {}): Record<string, string> {
  return {
    ...params,
    [KEYS.sel]: envelope.selectedEntityIds.join(","),
    [KEYS.basis]: envelope.costBasis === "AmortizedCost" ? "" : envelope.costBasis,
    [KEYS.from]: envelope.dateRange?.from ?? "",
    [KEYS.to]: envelope.dateRange?.to ?? "",
    [KEYS.scope]: envelope.scopeIds.join(","),
    [KEYS.gen]: envelope.generation,
    [KEYS.inv]: envelope.investigationId,
  };
}

/** What the assistant receives: the existing context contract, filled from the envelope. */
export function envelopeToAssistantContext(envelope: ContextEnvelope): { selectedResourceId?: string; filters: Record<string, string> } {
  const filters: Record<string, string> = {};
  if (envelope.costBasis !== "AmortizedCost") filters.costBasis = envelope.costBasis;
  if (envelope.dateRange) filters.dateRange = `${envelope.dateRange.from}..${envelope.dateRange.to}`;
  if (envelope.scopeIds.length) filters.scope = envelope.scopeIds.join(",");
  if (envelope.generation) filters.knowledgeGeneration = envelope.generation;
  if (envelope.selectedEntityIds.length > 1) filters.selectedEntities = envelope.selectedEntityIds.slice(0, 10).join(",");
  return { selectedResourceId: envelope.selectedEntityIds[0], filters };
}

/** Human-readable chips for the envelope; empty when nothing is set. */
export function envelopeChips(envelope: ContextEnvelope): { key: keyof ContextEnvelope; label: string }[] {
  const chips: { key: keyof ContextEnvelope; label: string }[] = [];
  if (envelope.selectedEntityIds.length) {
    const first = envelope.selectedEntityIds[0];
    const name = first.includes("/") ? first.slice(first.lastIndexOf("/") + 1) : first;
    chips.push({ key: "selectedEntityIds", label: envelope.selectedEntityIds.length > 1 ? `${name} +${envelope.selectedEntityIds.length - 1}` : name });
  }
  if (envelope.dateRange) chips.push({ key: "dateRange", label: `${envelope.dateRange.from} to ${envelope.dateRange.to}` });
  if (envelope.costBasis !== "AmortizedCost") chips.push({ key: "costBasis", label: envelope.costBasis });
  if (envelope.scopeIds.length) chips.push({ key: "scopeIds", label: `Scope: ${envelope.scopeIds.length} subscription${envelope.scopeIds.length === 1 ? "" : "s"}` });
  if (envelope.generation) chips.push({ key: "generation", label: `Generation ${envelope.generation.slice(0, 8)}` });
  return chips;
}

type ContextValue = {
  envelope: ContextEnvelope;
  update: (patch: Partial<ContextEnvelope>) => void;
  clear: (key: keyof ContextEnvelope) => void;
};

const ContextEnvelopeContext = createContext<ContextValue>({ envelope: EMPTY_CONTEXT, update: () => undefined, clear: () => undefined });

/** Keeps the envelope in step with the URL hash: reads on every hash change,
 *  writes by rewriting only the envelope keys so page filters survive. */
export function ContextEnvelopeProvider({ children }: { children: ReactNode }) {
  const [envelope, setEnvelope] = useState<ContextEnvelope>(() => envelopeFromHash());

  useEffect(() => {
    const onHash = () => setEnvelope(envelopeFromHash());
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  const write = useCallback((next: ContextEnvelope) => {
    const hash = window.location.hash;
    const page = hash.replace("#/", "").split("?")[0];
    const params = hashParams();
    for (const [key, value] of Object.entries(envelopeToParams(next))) {
      if (value) params.set(key, value);
      else params.delete(key);
    }
    const suffix = params.toString();
    const target = `/${page}${suffix ? `?${suffix}` : ""}`;
    if (window.location.hash !== `#${target}`) {
      // replaceState keeps context changes out of the back stack; only page
      // navigation should add history entries.
      window.history.replaceState(null, "", `#${target}`);
    }
    setEnvelope(next);
  }, []);

  const update = useCallback((patch: Partial<ContextEnvelope>) => write({ ...envelopeFromHash(), ...patch }), [write]);
  const clear = useCallback((key: keyof ContextEnvelope) => write({ ...envelopeFromHash(), [key]: EMPTY_CONTEXT[key] }), [write]);

  const value = useMemo(() => ({ envelope, update, clear }), [envelope, update, clear]);
  return <ContextEnvelopeContext.Provider value={value}>{children}</ContextEnvelopeContext.Provider>;
}

export function useContextEnvelope(): ContextValue {
  return useContext(ContextEnvelopeContext);
}

import { useCallback, useEffect, useMemo, useState } from "react";

import { PromptDialog } from "./components/Ui";
import type { Page } from "./types";

/** Longest saved-view name accepted. */
export const SAVED_VIEW_NAME_LIMIT = 80;

/** Parameters carried in the location hash after the page id: #/inventory?resourceType=... */
export function hashParams(): URLSearchParams {
  const hash = window.location.hash;
  const query = hash.includes("?") ? hash.slice(hash.indexOf("?") + 1) : "";
  return new URLSearchParams(query);
}

/**
 * Hash keys that carry the ContextEnvelope (see context.tsx: sel, basis,
 * from, to, scope, gen, inv). Listed here rather than imported so this
 * module stays free of a circular import with context.tsx.
 */
export const ENVELOPE_HASH_KEYS = ["sel", "basis", "from", "to", "scope", "gen", "inv"] as const;

/** The envelope parameters currently in the hash, for carrying across navigation. */
export function currentEnvelopeParams(): Record<string, string> {
  const current = hashParams();
  const carried: Record<string, string> = {};
  for (const key of ENVELOPE_HASH_KEYS) {
    const value = current.get(key);
    if (value) carried[key] = value;
  }
  return carried;
}

/**
 * Navigate to a page carrying deep-link filter parameters.
 *
 * The investigation context (selection, cost basis, date range, scope,
 * generation, investigation) survives navigation by default, per the
 * ContextEnvelope design (assessment/ux-redesign-spec.md §4): the current
 * envelope keys are merged under ``params``. A caller overrides a key by
 * passing it, clears one by passing it as "", or drops the whole envelope
 * with ``{ context: "clear" }``.
 */
export function navigateWithParams(
  page: Page,
  params: Record<string, string>,
  options: { context?: "keep" | "clear" } = {},
) {
  const merged = { ...(options.context === "clear" ? {} : currentEnvelopeParams()), ...params };
  const value = new URLSearchParams();
  for (const [key, item] of Object.entries(merged)) {
    if (item) value.set(key, item);
  }
  const suffix = value.toString();
  window.location.hash = `/${page}${suffix ? `?${suffix}` : ""}`;
}

/**
 * Keep the page's filters in the location hash as they change, so the
 * address bar always names the view on screen and can be copied or shared.
 *
 * ``params`` maps each hash key this page owns to its value: ``null`` drops
 * the key (the page's default), a string (even "") writes it. Keys the page
 * does not own -- the ContextEnvelope, a deep-linked resourceId -- are kept.
 * history.replaceState changes the URL without a hashchange event, so the
 * app does not re-route and the back button is not flooded with entries.
 */
export function useHashSync(page: Page, params: Record<string, string | null>) {
  const serialized = JSON.stringify(params);
  useEffect(() => {
    const hash = window.location.hash;
    // Only while this page owns the hash: never rewrite another page's URL.
    const rest = hash.slice(`#/${page}`.length);
    if (!hash.startsWith(`#/${page}`) || (rest !== "" && !rest.startsWith("?"))) return;
    const current = hashParams();
    for (const [key, value] of Object.entries(JSON.parse(serialized) as Record<string, string | null>)) {
      if (value === null) current.delete(key);
      else current.set(key, value);
    }
    const suffix = current.toString();
    const next = `#/${page}${suffix ? `?${suffix}` : ""}`;
    if (next !== hash) window.history.replaceState(window.history.state, "", next);
  }, [page, serialized]);
}

export type SavedView = { name: string; params: Record<string, string> };

function storageKey(page: string) {
  return `flux-saved-views:${page}`;
}

export function loadSavedViews(page: string): SavedView[] {
  try {
    const raw = window.localStorage.getItem(storageKey(page));
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

export function persistSavedViews(page: string, views: SavedView[]) {
  try {
    window.localStorage.setItem(storageKey(page), JSON.stringify(views));
  } catch {
    // Storage may be unavailable (private browsing); saved views degrade.
  }
}

/**
 * Saved filter presets for a page. `current` supplies the filters to persist
 * when the user saves; `onApply` receives a stored preset's filters.
 */
export function SavedViews({
  page,
  current,
  onApply,
}: {
  page: string;
  current: () => Record<string, string>;
  onApply: (params: Record<string, string>) => void;
}) {
  const [views, setViews] = useState<SavedView[]>(() => loadSavedViews(page));
  const [selected, setSelected] = useState("");
  const [naming, setNaming] = useState(false);
  const closeNaming = useCallback(() => setNaming(false), []);
  const hasFilters = useMemo(
    () => Object.values(current()).some((value) => value),
    [current],
  );

  /** Names are unique per page, compared case-insensitively so "Prod" and
   *  "prod" cannot coexist as two presets. */
  function duplicateName(name: string): string | null {
    const wanted = name.toLowerCase();
    return views.some((view) => view.name.toLowerCase() === wanted)
      ? `A view named "${name}" already exists. Choose another name, or select it and delete it first.`
      : null;
  }

  function saveAs(name: string) {
    const next = [
      ...views.filter((view) => view.name !== name),
      { name, params: current() },
    ].slice(-12);
    setViews(next);
    persistSavedViews(page, next);
    setSelected(name);
    setNaming(false);
  }

  function apply(name: string) {
    setSelected(name);
    const view = views.find((item) => item.name === name);
    if (view) onApply(view.params);
  }

  function remove() {
    if (!selected) return;
    const next = views.filter((view) => view.name !== selected);
    setViews(next);
    persistSavedViews(page, next);
    setSelected("");
  }

  if (!views.length && !hasFilters) return null;
  return (
    <>
      <span className="saved-views">
        <select
          value={selected}
          onChange={(event) => apply(event.target.value)}
          aria-label="Saved views"
        >
          <option value="">Saved views…</option>
          {views.map((view) => (
            <option key={view.name} value={view.name}>{view.name}</option>
          ))}
        </select>
        <button type="button" className="button button--secondary" onClick={() => setNaming(true)}>
          Save view
        </button>
        {selected && (
          <button type="button" className="button button--secondary" onClick={remove}>
            Delete
          </button>
        )}
      </span>
      {naming && (
        <PromptDialog
          title="Save view"
          description="Keeps the current filters as a preset for this page, in this browser."
          label="View name"
          placeholder="e.g. Prod VMs over $500"
          confirmLabel="Save view"
          maxLength={SAVED_VIEW_NAME_LIMIT}
          validate={duplicateName}
          onConfirm={saveAs}
          onCancel={closeNaming}
        />
      )}
    </>
  );
}

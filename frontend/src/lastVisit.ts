/**
 * "Since your last visit" bookkeeping. A per-browser convenience, never
 * shared state: localStorage keeps when this browser last started a Flux
 * session, and the first read in each browser session moves that into
 * sessionStorage as the "previous visit" so it stays stable while the user
 * moves around. Storage may be unavailable (private windows, blocked site
 * data); every access is guarded and the feature simply hides.
 */

const LAST_SEEN_KEY = "flux-last-seen";
const PREVIOUS_KEY = "flux-previous-visit";

/** Change and anomaly pages offer these windows (days; 0 = all retained). */
export const WINDOW_OPTIONS = [1, 7, 14, 30, 90] as const;

let cached: Date | null | undefined;

export function previousVisit(now: Date = new Date()): Date | null {
  if (cached !== undefined) return cached;
  cached = null;
  try {
    const session = window.sessionStorage.getItem(PREVIOUS_KEY);
    if (session !== null) {
      cached = session ? new Date(session) : null;
    } else {
      const last = window.localStorage.getItem(LAST_SEEN_KEY);
      window.sessionStorage.setItem(PREVIOUS_KEY, last ?? "");
      window.localStorage.setItem(LAST_SEEN_KEY, now.toISOString());
      cached = last ? new Date(last) : null;
    }
  } catch {
    cached = null;
  }
  if (cached && Number.isNaN(cached.getTime())) cached = null;
  return cached;
}

/** Whole days since the previous visit, at least 1. */
export function daysSince(previous: Date, now: Date = new Date()): number {
  return Math.max(1, Math.ceil((now.getTime() - previous.getTime()) / 86_400_000));
}

/** The smallest page window that covers `days`, or 0 (all retained history). */
export function windowCovering(days: number): number {
  return WINDOW_OPTIONS.find((option) => option >= days) ?? 0;
}

/** A windowDays value from the URL, if it is one the pages offer. */
export function windowFromParam(value: string | null, fallback: number): number {
  if (value === null) return fallback;
  const parsed = Number(value);
  return parsed === 0 || (WINDOW_OPTIONS as readonly number[]).includes(parsed) ? parsed : fallback;
}

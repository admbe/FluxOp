/**
 * VM Watchlist: semi-live charts for pinned VMs.
 *
 * The watchlist itself lives in localStorage (like the active board id):
 * no backend storage, no account sync — pins are per browser. Live-ish
 * series come from GET /api/vm-watch (PT5M platform metrics, 5-minute
 * server cache); guest memory has no platform series and arrives as aged
 * context, so every metric renders its own age chip.
 */

export const WATCHLIST_STORAGE_KEY = "flux-vm-watchlist";
export const WATCH_REFRESH_MS = 5 * 60 * 1000;
export const WATCH_WINDOWS = [6, 24] as const;

export type WatchEntry = { id: string; name: string };

export type WatchSeries = {
  metric: string;
  unit: string;
  points: [string, number][];
};

export type WatchVm = {
  resourceId: string;
  name: string;
  series: WatchSeries[];
  seriesCount: number;
  memory: {
    metric: string;
    source: string;
    average: number | null;
    p95: number | null;
    maximum: number | null;
    lastValue: number | null;
    lastObservedAt: string;
    windowEnd: string;
    unit: string;
  } | null;
};

export type WatchTag = { key: string; value: string };

export type WatchTagCatalogue = {
  keys: { key: string; vms: number; values: { value: string; vms: number }[] }[];
  vms: number;
  virtualTags: boolean;
  maxVms: number;
};

export const WATCH_TAG_STORAGE_KEY = "flux-vm-watch-tag";

export function loadWatchTag(): WatchTag | null {
  try {
    const raw = window.localStorage.getItem(WATCH_TAG_STORAGE_KEY);
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") return null;
    const { key, value } = parsed as WatchTag;
    return typeof key === "string" && typeof value === "string" && key && value ? { key, value } : null;
  } catch {
    return null;
  }
}

export function saveWatchTag(tag: WatchTag | null): void {
  try {
    if (tag) window.localStorage.setItem(WATCH_TAG_STORAGE_KEY, JSON.stringify(tag));
    else window.localStorage.removeItem(WATCH_TAG_STORAGE_KEY);
  } catch {
    // Private browsing or disabled storage: the choice lasts for the session.
  }
}

export type WatchData = {
  vms: WatchVm[];
  unknownIds: string[];
  tag: (WatchTag & { matched: number; truncated: boolean }) | null;
  windowHours: number;
  fetchedAt: string;
  /** Azure Monitor batch failures, one per region; empty when every batch answered. */
  errors?: string[];
  cacheHit: boolean;
  cacheTtlSeconds: number;
  maxVms: number;
  methodVersion: string;
};

export function loadWatchlist(): WatchEntry[] {
  try {
    const raw = window.localStorage.getItem(WATCHLIST_STORAGE_KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed
      .filter(
        (item): item is WatchEntry =>
          !!item && typeof item === "object" &&
          typeof (item as WatchEntry).id === "string" && !!(item as WatchEntry).id,
      )
      .map((item) => ({ id: item.id.toLowerCase(), name: item.name || item.id }));
  } catch {
    return [];
  }
}

function saveWatchlist(entries: WatchEntry[]): void {
  try {
    window.localStorage.setItem(WATCHLIST_STORAGE_KEY, JSON.stringify(entries));
  } catch {
    // Private browsing or disabled storage: pins last for the session.
  }
}

export function isWatched(vmId: string): boolean {
  const key = vmId.toLowerCase();
  return loadWatchlist().some((item) => item.id === key);
}

export function toggleWatch(vmId: string, name: string): WatchEntry[] {
  const key = vmId.toLowerCase();
  const current = loadWatchlist();
  const next = current.some((item) => item.id === key)
    ? current.filter((item) => item.id !== key)
    : [...current, { id: key, name: name || vmId }];
  saveWatchlist(next);
  return next;
}

export function removeFromWatch(vmId: string): WatchEntry[] {
  const key = vmId.toLowerCase();
  const next = loadWatchlist().filter((item) => item.id !== key);
  saveWatchlist(next);
  return next;
}

/** Human age ("3 min", "4 h") between two instants; "—" when unparseable. */
export function ageText(fromIso: string, toMs: number = Date.now()): string {
  const from = Date.parse(fromIso);
  if (Number.isNaN(from)) return "—";
  const minutes = Math.max(0, Math.round((toMs - from) / 60000));
  if (minutes < 1) return "<1 min";
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return `${hours} h`;
  return `${Math.floor(hours / 24)} d`;
}

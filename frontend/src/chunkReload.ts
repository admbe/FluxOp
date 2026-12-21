import { lazy, type ComponentType, type LazyExoticComponent } from "react";

/**
 * After a deploy, an open tab still runs the previous build and asks for
 * hashed page chunks that no longer exist ("Failed to fetch dynamically
 * imported module", 2026-09-23). The fix is a reload, so do it once,
 * automatically. A timestamp in sessionStorage stops a reload loop when the
 * chunk is missing for another reason (server down, bad build).
 */
const RELOAD_KEY = "flux.chunkReloadAt";
const RELOAD_WINDOW_MS = 60_000;
const CHUNK_ERROR = /Failed to fetch dynamically imported module|Importing a module script failed|error loading dynamically imported module|Unable to preload CSS/i;

export function isChunkLoadError(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error ?? "");
  return CHUNK_ERROR.test(message);
}

/** Reloads once per minute at most; returns whether a reload was started. */
export function reloadForNewBuild(): boolean {
  let last = 0;
  try {
    last = Number(window.sessionStorage.getItem(RELOAD_KEY) || 0);
  } catch {
    // Storage blocked: fall through and still reload once for this page view.
  }
  if (Date.now() - last < RELOAD_WINDOW_MS) return false;
  try {
    window.sessionStorage.setItem(RELOAD_KEY, String(Date.now()));
  } catch {
    // Without storage the loop guard is the error boundary after a reload.
  }
  window.location.reload();
  return true;
}

/** React.lazy that reloads the page once when the chunk belongs to an old build. */
// eslint-disable-next-line @typescript-eslint/no-explicit-any -- mirrors React.lazy<T extends ComponentType<any>>; page props vary
export function lazyPage<T extends ComponentType<any>>(load: () => Promise<{ default: T }>): LazyExoticComponent<T> {
  return lazy(() =>
    load().catch((error: unknown) => {
      if (isChunkLoadError(error) && reloadForNewBuild()) {
        // Keep Suspense showing its fallback while the page reloads.
        return new Promise<{ default: T }>(() => undefined);
      }
      throw error;
    }),
  );
}

/** Vite reports failed preloads of a chunk's dependencies with this event. */
export function installPreloadErrorReload(): void {
  window.addEventListener("vite:preloadError", (event) => {
    if (reloadForNewBuild()) event.preventDefault();
  });
}

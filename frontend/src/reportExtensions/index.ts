import type { ComponentType } from "react";

/** A report section supplied by an optional feature.
 *
 * Every module in this folder (other than this one) exports `reportTab`. The
 * Reports page and the command palette pick them up here, so deleting a
 * feature's module and the files it loads removes its tab with no other
 * edit. `load` is called on the first visit, so the feature stays in its own
 * chunk; once opened the panel stays mounted (hidden) so its data and filters
 * survive a switch to another tab and back. */
export type ReportExtension = {
  id: string;
  label: string;
  load: () => Promise<{ default: ComponentType<{ canManage: boolean }> }>;
};

const modules = import.meta.glob<{ reportTab?: ReportExtension }>(["./*.ts", "!./index.ts"], { eager: true });

export const REPORT_EXTENSIONS: readonly ReportExtension[] = Object.keys(modules)
  .sort()
  .map((path) => modules[path].reportTab)
  .filter((tab): tab is ReportExtension => Boolean(tab));

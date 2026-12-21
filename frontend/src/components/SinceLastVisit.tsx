import { History } from "lucide-react";
import { useEffect, useState } from "react";

import { api, isAbortError } from "../api";
import { relativeTime } from "../format";
import { daysSince, previousVisit, windowCovering } from "../lastVisit";
import { navigateWithParams } from "../viewState";

type Count = number | "error" | null;

function countLabel(count: Count, singular: string, plural: string): string {
  if (count === null) return `… ${plural}`;
  if (count === "error") return `${plural}: not available`;
  return `${count.toLocaleString()} ${count === 1 ? singular : plural}`;
}

/**
 * "Since your last visit" line on the Overview: inventory changes and cost
 * anomalies over the smallest page window that covers the time since this
 * browser's previous Flux session. The window is stated, so a 3-day gap
 * that reads the 7-day window never claims day-level precision. Hidden on a
 * first visit or when browser storage is unavailable.
 */
export function SinceLastVisit() {
  const [previous] = useState(() => previousVisit());
  const days = previous ? daysSince(previous) : 0;
  const windowDays = windowCovering(days);
  const [changes, setChanges] = useState<Count>(null);
  const [anomalies, setAnomalies] = useState<Count>(null);

  useEffect(() => {
    if (!previous) return;
    const controller = new AbortController();
    const window = String(windowDays);
    api.changes(new URLSearchParams({ windowDays: window, limit: "1" }), { signal: controller.signal })
      .then((result) => setChanges(result.total))
      .catch((reason) => { if (!isAbortError(reason)) setChanges("error"); });
    api.costAnomalies(
      new URLSearchParams({ windowDays: window, limit: "1", costType: "AmortizedCost", status: "anomalous" }),
      { signal: controller.signal },
    )
      .then((result) => setAnomalies(result.total))
      .catch((reason) => { if (!isAbortError(reason)) setAnomalies("error"); });
    return () => controller.abort();
  }, [previous, windowDays]);

  if (!previous) return null;
  const windowText = windowDays === 0 ? "in all retained history" : windowDays === 1 ? "in the last 24 hours" : `in the last ${windowDays} days`;
  return (
    <div className="since-last-visit" role="status">
      <History size={15} aria-hidden="true" />
      <span>
        You were last here {relativeTime(previous.toISOString())}. {windowText[0].toUpperCase() + windowText.slice(1)}:
      </span>
      <button type="button" className="since-last-visit__link" onClick={() => navigateWithParams("changes", { windowDays: String(windowDays) })}>
        {countLabel(changes, "inventory change", "inventory changes")}
      </button>
      <span aria-hidden="true">·</span>
      <button type="button" className="since-last-visit__link" onClick={() => navigateWithParams("cost-anomalies", { windowDays: String(windowDays) })}>
        {countLabel(anomalies, "cost anomaly", "cost anomalies")}
      </button>
    </div>
  );
}

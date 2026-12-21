import { useEffect, useState } from "react";
import {
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { api } from "../api";
import { Card, EmptyState, ErrorPanel, Loading, PageHeader } from "../components/Ui";
import { useRequest } from "../hooks/useRequest";
import { useChartColors } from "../theme";
import {
  WATCH_REFRESH_MS,
  WATCH_WINDOWS,
  ageText,
  loadWatchTag,
  loadWatchlist,
  removeFromWatch,
  saveWatchTag,
  type WatchData,
  type WatchEntry,
  type WatchTag,
  type WatchTagCatalogue,
  type WatchVm,
} from "../watch";

function seriesPoints(vm: WatchVm, metric: string): { t: string; value: number }[] {
  const found = vm.series.find((item) => item.metric === metric);
  return (found?.points ?? []).map(([t, value]) => ({ t: t.slice(5, 16).replace("T", " "), value }));
}

function VmCard({ vm, fetchedAt }: { vm: WatchVm; fetchedAt: string }) {
  const chart = useChartColors();
  const cpu = seriesPoints(vm, "Percentage CPU");
  const readOps = seriesPoints(vm, "Disk Read Operations/Sec");
  const writeOps = seriesPoints(vm, "Disk Write Operations/Sec");
  const iops = readOps.map((point, index) => ({
    t: point.t,
    value: Math.round((point.value + (writeOps[index]?.value ?? 0)) * 10) / 10,
  }));
  const memory = vm.memory;
  const tooltipStyle = {
    background: chart.surface,
    border: `1px solid ${chart.border}`,
    borderRadius: 8,
    color: chart.text,
    fontSize: 11,
  };
  return (
    <Card className="chart-card chart-card--wide">
      <div className="chart-title">
        <div>
          <h2>{vm.name}</h2>
          <p>
            CPU {ageText(fetchedAt)} old
            {memory?.lastObservedAt ? ` · memory ${ageText(memory.lastObservedAt)} old (${memory.source})` : " · no memory evidence"}
          </p>
        </div>
      </div>
      {cpu.length === 0 && iops.length === 0 && (
        <p className="chart-method-note">
          Azure Monitor returned no platform series for this VM in the window: it may be deallocated, or the metrics call failed (see the note above the cards).
        </p>
      )}
      <div className="chart-area">
        <ResponsiveContainer width="100%" height="100%">
          <LineChart>
            <CartesianGrid vertical={false} stroke="rgb(var(--border))" />
            <XAxis dataKey="t" allowDuplicatedCategory={false} tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 11 }} minTickGap={48} />
            <YAxis yAxisId="cpu" tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 11 }} domain={[0, 100]} />
            <YAxis yAxisId="iops" orientation="right" tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--text-muted))", fontSize: 11 }} />
            <Tooltip contentStyle={tooltipStyle} />
            <Legend />
            <Line yAxisId="cpu" name="CPU %" data={cpu} dataKey="value" stroke={chart.primary} dot={false} strokeWidth={1.8} />
            <Line yAxisId="iops" name="Disk IOPS" data={iops} dataKey="value" stroke={chart.info} dot={false} strokeWidth={1.6} />
          </LineChart>
        </ResponsiveContainer>
      </div>
      {memory?.p95 !== null && memory?.p95 !== undefined && (
        <p className="chart-method-note">
          Guest memory P95 {memory.p95.toFixed(1)}% ({memory.metric}, {memory.source}) — reference only, not live.
        </p>
      )}
    </Card>
  );
}

function TagPicker({
  catalogue,
  tag,
  onChange,
}: {
  catalogue: WatchTagCatalogue | null;
  tag: WatchTag | null;
  onChange: (tag: WatchTag | null) => void;
}) {
  const keys = catalogue?.keys ?? [];
  const values = keys.find((item) => item.key === tag?.key)?.values ?? [];
  return (
    <>
      <label className="select-field">
        <span className="field-label">Watch by tag</span>
        <select
          value={tag?.key ?? ""}
          onChange={(event) => {
            const key = event.target.value;
            const first = keys.find((item) => item.key === key)?.values[0]?.value ?? "";
            onChange(key && first ? { key, value: first } : null);
          }}
        >
          <option value="">Pinned VMs</option>
          {keys.map((item) => (
            <option key={item.key} value={item.key}>{`${item.key} (${item.vms} VMs)`}</option>
          ))}
        </select>
      </label>
      {tag ? (
        <label className="select-field">
          <span className="field-label">Value</span>
          <select value={tag.value} onChange={(event) => onChange({ key: tag.key, value: event.target.value })}>
            {values.map((item) => (
              <option key={item.value} value={item.value}>{`${item.value} (${item.vms})`}</option>
            ))}
          </select>
        </label>
      ) : null}
    </>
  );
}

export function WatchPage({ onOpenInventory }: { onOpenInventory: () => void }) {
  const [entries, setEntries] = useState<WatchEntry[]>(() => loadWatchlist());
  const [tag, setTag] = useState<WatchTag | null>(() => loadWatchTag());
  const [windowHours, setWindowHours] = useState<(typeof WATCH_WINDOWS)[number]>(6);
  const idsKey = entries.map((item) => item.id).join(",");
  const tagKey = tag ? `${tag.key}=${tag.value}` : "";
  const catalogue = useRequest<WatchTagCatalogue>((signal) => api.vmWatchTags({ signal }));
  const active = tag !== null || entries.length > 0;
  const watch = useRequest<WatchData>(
    (signal) => api.vmWatch(entries.map((item) => item.id), windowHours, { signal, tag }),
    { enabled: active, keepPreviousData: true, deps: [idsKey, tagKey, windowHours] },
  );

  useEffect(() => saveWatchTag(tag), [tag]);
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") void watch.refetch();
    }, WATCH_REFRESH_MS);
    return () => window.clearInterval(timer);
    // active gates the timer; refetch is stable.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, idsKey, tagKey, windowHours]);

  const watched = watch.data?.tag;
  return (
    <>
      <PageHeader
        eyebrow="Cloud operations"
        title="VM watchlist"
        description="Semi-live charts: 5-minute platform metrics refreshed every 5 minutes, for every VM carrying a tag or for VMs pinned from Inventory. Guest memory has no live series and always shows its age. The tag choice and the pins live in this browser."
      />
      <div className="filters filters--wrap">
        <TagPicker catalogue={catalogue.data ?? null} tag={tag} onChange={setTag} />
        <div className="rz-tabswitch" role="tablist" aria-label="Watch window">
          {WATCH_WINDOWS.map((hours) => (
            <button
              key={hours}
              role="tab"
              aria-selected={windowHours === hours}
              className={windowHours === hours ? "active" : ""}
              onClick={() => setWindowHours(hours)}
            >
              {hours}h
            </button>
          ))}
        </div>
        <button className="button button--secondary" onClick={() => void watch.refetch()} disabled={watch.isFetching || !active}>
          {watch.isFetching ? "Refreshing…" : "Refresh now"}
        </button>
        <span className="result-count" role="status" aria-live="polite">
          {watch.data ? `Updated ${ageText(watch.data.fetchedAt)} ago${watch.data.cacheHit ? " (cached)" : ""}` : "—"}
        </span>
      </div>

      {watch.error && (
        <ErrorPanel
          message={watch.error.message}
          requestId={watch.error.requestId}
          onRetry={watch.retry}
          retrying={watch.isFetching}
        />
      )}
      {!active ? (
        <Card>
          <EmptyState
            title="Nothing to watch yet"
            description="Choose a tag above to watch every VM that carries it, or pin VMs from Inventory, a rightsizing plan, or a cost anomaly."
          />
        </Card>
      ) : !watch.data ? (
        <Loading label="Loading watch series…" />
      ) : (
        <>
          {watched ? (
            <p className="result-count" role="status">
              {watched.matched} VM{watched.matched === 1 ? "" : "s"} carry {watched.key}={watched.value}
              {watched.truncated ? `; the first ${watch.data.vms.length} by name are shown (at most ${watch.data.maxVms} per watch)` : ""}.
            </p>
          ) : null}
          {(watch.data.errors ?? []).length > 0 && (
            <p className="muted">
              Azure Monitor could not be read for some VMs: {(watch.data.errors ?? []).join(" · ")}
            </p>
          )}
          {watch.data.unknownIds.length > 0 && (
            <div className="inline-alert inline-alert--error">
              Unknown to inventory (not fetched): {watch.data.unknownIds.join(", ")}
            </div>
          )}
          <div className="report-grid">
            {watch.data.vms.map((vm) => (
              <div key={vm.resourceId}>
                <VmCard vm={vm} fetchedAt={watch.data!.fetchedAt} />
                {!tag ? (
                  <button className="button button--ghost" onClick={() => setEntries(removeFromWatch(vm.resourceId))}>
                    Unpin {vm.name}
                  </button>
                ) : null}
              </div>
            ))}
          </div>
          {!tag ? (
            <button className="button button--ghost" onClick={onOpenInventory}>
              Find more VMs in Inventory
            </button>
          ) : null}
        </>
      )}
    </>
  );
}

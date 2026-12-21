import { AlertTriangle, Download, RefreshCw } from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";

import type { AvdFilters, AvdTab } from "../avd";
import { AVD_DAY_OPTIONS, AVD_EXPORT_DATASETS, AVD_TABS, avdApi, avdExportUrl, avdReportUrl, count, filtersFromHash, tabFromHash } from "../avd";
import { InlineError } from "../components/RequestState";
import { Card, PageHeader, Tabs } from "../components/Ui";
import { AvdClientsTab } from "../components/avd/AvdClientsTab";
import { AvdCostTab } from "../components/avd/AvdCostTab";
import { AvdCoverageTab } from "../components/avd/AvdCoverageTab";
import { AvdErrorsTab } from "../components/avd/AvdErrorsTab";
import { AvdEstateTab } from "../components/avd/AvdEstateTab";
import { AvdHostsTab } from "../components/avd/AvdHostsTab";
import { AvdOverviewTab } from "../components/avd/AvdOverviewTab";
import { AvdPerformanceTab } from "../components/avd/AvdPerformanceTab";
import { AvdReliabilityTab } from "../components/avd/AvdReliabilityTab";
import { AvdUsersTab } from "../components/avd/AvdUsersTab";
import { AvdUtilizationTab } from "../components/avd/AvdUtilizationTab";
import "../components/avd/Avd.css";
import { absoluteTime, relativeTime } from "../format";
import { useRequest } from "../hooks/useRequest";
import { hashParams } from "../viewState";

const DAY_LABELS: Record<number, string> = {
  1: "Last 24 hours",
  2: "Last 48 hours",
  7: "Last 7 days",
  14: "Last 14 days",
  30: "Last 30 days",
  90: "Last 90 days",
  180: "Last 180 days",
  365: "Last 365 days",
};

function writeHash(tab: AvdTab, filters: AvdFilters, user: string) {
  const params = new URLSearchParams();
  if (tab !== "overview") params.set("tab", tab);
  if (filters.days !== 7) params.set("days", String(filters.days));
  if (filters.hostPools.length) params.set("hostPools", filters.hostPools.join(","));
  if (filters.subscriptions.length) params.set("subscriptions", filters.subscriptions.join(","));
  if (user) params.set("user", user);
  const query = params.toString();
  // replaceState: the filters are view state, not navigation, and must not
  // fire hashchange (App re-reads the page from it).
  window.history.replaceState(null, "", `#/avd${query ? `?${query}` : ""}`);
}

export function VirtualDesktopPage() {
  const [tab, setTab] = useState<AvdTab>(() => tabFromHash(hashParams()));
  const [filters, setFilters] = useState<AvdFilters>(() => filtersFromHash(hashParams()));
  const [user, setUser] = useState<string>(() => hashParams().get("user") ?? "");
  const meta = useRequest((signal) => avdApi.meta(signal));

  useEffect(() => writeHash(tab, filters, user), [tab, filters, user]);

  const pools = useMemo(() => {
    const all = meta.data?.hostPools ?? [];
    return filters.subscriptions.length ? all.filter((pool) => filters.subscriptions.includes(pool.subscriptionId)) : all;
  }, [meta.data, filters.subscriptions]);

  const openPool = useCallback((id: string) => {
    setFilters((current) => ({ ...current, hostPools: [id] }));
    setTab("overview");
  }, []);
  const openUser = useCallback((value: string) => {
    setUser(value);
    if (value) setTab("users");
  }, []);

  // The active tab's table, exported under the filters on screen.
  const exportDataset = AVD_EXPORT_DATASETS[tab];

  const collection = meta.data?.collection;
  const lastRun = collection?.lastRun;
  return (
    <div className="avd-page">
      <PageHeader
        eyebrow="Operations"
        title="Virtual Desktop"
        description="Azure Virtual Desktop connections, sign-in, session hosts and capacity across every host pool, with 13 months of history."
        action={
          <span className="export-actions">
            <a className="button button--secondary" href={avdReportUrl(filters)} title="Every sheet: summary, host pools, profile storage, shared resources, daily cost, demand, users, session hosts">
              <Download size={16} aria-hidden="true" />Workbook
            </a>
            {exportDataset ? (
              <>
                <a className="button button--ghost" href={avdExportUrl(exportDataset, filters, "csv")}>
                  <Download size={16} aria-hidden="true" />CSV
                </a>
                <a className="button button--ghost" href={avdExportUrl(exportDataset, filters, "xlsx")}>
                  <Download size={16} aria-hidden="true" />Excel
                </a>
                {tab === "cost" ? (
                  <a className="button button--ghost" href={avdExportUrl("cost-users", filters, "xlsx")}>
                    <Download size={16} aria-hidden="true" />Per user
                  </a>
                ) : null}
                {tab === "estate" ? (
                  <>
                    <a className="button button--ghost" href={avdExportUrl("estate-pools", filters, "xlsx")}>
                      <Download size={16} aria-hidden="true" />Pools
                    </a>
                    <a className="button button--ghost" href={avdExportUrl("profile-storage", filters, "xlsx")}>
                      <Download size={16} aria-hidden="true" />Profile storage
                    </a>
                    <a className="button button--ghost" href={avdExportUrl("estate-shared", filters, "xlsx")}>
                      <Download size={16} aria-hidden="true" />Shared
                    </a>
                  </>
                ) : null}
              </>
            ) : null}
            <button type="button" className="button button--ghost" onClick={() => meta.retry()} disabled={meta.isFetching}>
              <RefreshCw size={14} className={meta.isFetching ? "spin" : undefined} aria-hidden="true" />
              Refresh
            </button>
          </span>
        }
      />

      {meta.error ? <InlineError error={meta.error} onRetry={meta.retry} retrying={meta.isFetching} /> : null}

      <Card className="report-filter-card avd-filter-card">
        <div className="filters filters--wrap">
          <label className="select-field">
            <span className="field-label">Time range</span>
            <select value={filters.days} onChange={(event) => setFilters((current) => ({ ...current, days: Number(event.target.value) }))}>
              {AVD_DAY_OPTIONS.map((days) => <option key={days} value={days}>{DAY_LABELS[days]}</option>)}
            </select>
          </label>
          <label className="select-field">
            <span className="field-label">Subscription</span>
            <select
              value={filters.subscriptions[0] ?? ""}
              onChange={(event) => setFilters((current) => ({ ...current, subscriptions: event.target.value ? [event.target.value] : [], hostPools: [] }))}
            >
              <option value="">All subscriptions</option>
              {(meta.data?.subscriptions ?? []).map((id) => <option key={id} value={id}>{id}</option>)}
            </select>
          </label>
          <label className="select-field">
            <span className="field-label">Host pool</span>
            <select
              value={filters.hostPools.length === 1 ? filters.hostPools[0] : ""}
              onChange={(event) => setFilters((current) => ({ ...current, hostPools: event.target.value ? [event.target.value] : [] }))}
            >
              <option value="">{filters.hostPools.length > 1 ? `${filters.hostPools.length} host pools` : "All host pools"}</option>
              {pools.map((pool) => <option key={pool.id} value={pool.id}>{`${pool.name} (${pool.hostPoolType}, ${pool.sessionHosts} hosts)`}</option>)}
            </select>
          </label>
          <div className="avd-collection" aria-live="polite">
            {lastRun ? (
              <span title={lastRun.message}>
                Collected {relativeTime(lastRun.completedAt ?? lastRun.startedAt)}
                {lastRun.status !== "succeeded" ? ` (${lastRun.status})` : ""}
                {collection?.dataRange?.first ? ` · history from ${absoluteTime(collection.dataRange.first)}` : ""}
              </span>
            ) : collection?.dataRange?.first ? (
              <span>History from {absoluteTime(collection.dataRange.first)} · {count(collection.dataRange.connections)} connections</span>
            ) : meta.data ? <span>Not collected yet · {collection?.schedule}</span> : null}
          </div>
        </div>
      </Card>

      {collection?.forbiddenWorkspaces.length ? (
        <div className="inline-alert avd-alert" role="status">
          <AlertTriangle size={15} aria-hidden="true" />
          <span>
            Flux cannot read {collection.forbiddenWorkspaces.join(", ")}: grant the Flux managed identity the Log Analytics Reader role on
            {collection.forbiddenWorkspaces.length === 1 ? " that workspace" : " those workspaces"}. Their data is missing from every tab until then.
          </span>
        </div>
      ) : null}

      <div className="avd-tabs">
        <Tabs tabs={AVD_TABS} active={tab} onChange={setTab} label="Virtual Desktop sections" />
      </div>

      <div role="tabpanel" id={`tabpanel-${tab}`} aria-labelledby={`tab-${tab}`} className="avd-panel">
        {tab === "overview" && <AvdOverviewTab filters={filters} onOpenPool={openPool} />}
        {tab === "reliability" && <AvdReliabilityTab filters={filters} onOpenUser={openUser} />}
        {tab === "errors" && <AvdErrorsTab filters={filters} onOpenUser={openUser} />}
        {tab === "performance" && <AvdPerformanceTab filters={filters} />}
        {tab === "hosts" && <AvdHostsTab filters={filters} />}
        {tab === "users" && <AvdUsersTab filters={filters} selectedUser={user} onOpenUser={openUser} />}
        {tab === "utilization" && <AvdUtilizationTab filters={filters} />}
        {tab === "clients" && <AvdClientsTab filters={filters} />}
        {tab === "cost" && <AvdCostTab filters={filters} onOpenUser={openUser} />}
        {tab === "estate" && <AvdEstateTab filters={filters} />}
        {tab === "coverage" && <AvdCoverageTab filters={filters} />}
      </div>
    </div>
  );
}

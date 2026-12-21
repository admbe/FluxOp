import { AlertTriangle, ArrowLeft, ArrowRight, Download, GitCompareArrows, Search, SlidersHorizontal } from "lucide-react";
import { useEffect, useMemo, useState } from "react";

import { api } from "../api";
import { RequestState } from "../components/RequestState";
import { Card, EmptyState, PageHeader } from "../components/Ui";
import { relativeTime, shortType, titleCase } from "../format";
import { useRequest } from "../hooks/useRequest";
import { windowFromParam } from "../lastVisit";
import type { ChangeAnomalies, InventoryChanges } from "../types";
import { hashParams, useHashSync } from "../viewState";

function detailValue(value: unknown): string {
  if (value === null || value === undefined || value === "") return "none";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

export function ChangesPage() {
  const [initial] = useState(hashParams);
  const [search, setSearch] = useState(initial.get("search") ?? "");
  const [changeType, setChangeType] = useState(initial.get("changeType") ?? "");
  const [subscription, setSubscription] = useState(initial.get("subscriptionId") ?? "");
  const [resourceGroup, setResourceGroup] = useState(initial.get("resourceGroup") ?? "");
  const [windowDays, setWindowDays] = useState(() => windowFromParam(initial.get("windowDays"), 7));
  // The URL follows the filters (defaults stay out), so a view can be shared.
  useHashSync("changes", {
    search: search || null,
    changeType: changeType || null,
    subscriptionId: subscription || null,
    resourceGroup: resourceGroup || null,
    windowDays: windowDays === 7 ? null : String(windowDays),
  });
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(50);

  const params = useMemo(() => {
    const value = new URLSearchParams();
    if (search) value.set("search", search);
    if (changeType) value.set("changeType", changeType);
    if (subscription) value.set("subscriptionId", subscription);
    if (resourceGroup) value.set("resourceGroup", resourceGroup);
    value.set("windowDays", String(windowDays));
    value.set("limit", String(pageSize));
    value.set("offset", String(page * pageSize));
    return value;
  }, [search, changeType, subscription, resourceGroup, windowDays, page, pageSize]);

  useEffect(() => {
    setPage(0);
  }, [search, changeType, subscription, resourceGroup, windowDays, pageSize]);

  const changesRequest = useRequest<InventoryChanges>(
    (signal) => api.changes(params, { signal }),
    { deps: [params], keepPreviousData: true, debounceMs: search ? 220 : 0 },
  );
  const anomaliesRequest = useRequest<ChangeAnomalies>(
    (signal) => api.changeAnomalies({ signal }),
    { deps: [], keepPreviousData: true },
  );
  const data = changesRequest.data ?? null;
  const anomalies = anomaliesRequest.data ?? null;
  // A failing anomalies call must not blank the changes list (and paging the
  // list must not refetch the static baselines).
  const request = {
    error: changesRequest.error,
    isFetching: changesRequest.isFetching,
    retry: changesRequest.retry,
  };

  const maxPage = data ? Math.max(Math.ceil(data.total / pageSize) - 1, 0) : 0;

  return (
    <>
      <PageHeader
        eyebrow="Operational evidence"
        title="Inventory changes"
        description="Exact differences between consecutive complete Azure inventory snapshots observed in the selected window. Change-volume baselines use median and MAD."
      />
      {data && (
        <div className="opportunity-summary-grid change-summary-grid">
          <Card><small>Changes in window</small><strong>{data.summary.total.toLocaleString()}</strong></Card>
          <Card><small>Created</small><strong>{data.summary.created.toLocaleString()}</strong></Card>
          <Card><small>Deleted</small><strong>{data.summary.deleted.toLocaleString()}</strong></Card>
          <Card><small>Configuration</small><strong>{data.summary.configuration.toLocaleString()}</strong></Card>
        </div>
      )}
      {anomalies?.warmingUp && (
        <div className="inline-alert change-baseline-note">
          <GitCompareArrows size={16} />
          Change anomaly baseline is warming up. Flux will require the configured number of completed drift intervals before flagging unusual volume.
        </div>
      )}
      {!!anomalies?.anomalyCount && (
        <div className="inline-alert inline-alert--error change-baseline-note">
          <AlertTriangle size={16} />
          {anomalies.anomalyCount.toLocaleString()} unusual change scope{anomalies.anomalyCount === 1 ? "" : "s"} detected in the latest interval.
        </div>
      )}
      <Card className="opportunity-filter-card" aria-busy={request.isFetching}>
        <div className="filters filters--wrap">
          <label className="search-field"><Search size={17} /><input value={search} onChange={(event) => setSearch(event.target.value)} placeholder="Search resource, group, type…" aria-label="Search inventory changes" /></label>
          <label className="select-field"><SlidersHorizontal size={16} /><select aria-label="Change type" value={changeType} onChange={(event) => setChangeType(event.target.value)}><option value="">All changes</option>{data?.facets.changeTypes.map((value) => <option key={value} value={value}>{titleCase(value)}</option>)}</select></label>
          <label className="select-field"><select value={windowDays} onChange={(event) => setWindowDays(Number(event.target.value))} aria-label="Change window"><option value={1}>Last 24 hours</option><option value={7}>Last 7 days</option><option value={14}>Last 14 days</option><option value={30}>Last 30 days</option><option value={90}>Last 90 days</option><option value={0}>All retained history</option></select></label>
          <label className="select-field"><select aria-label="Subscription" value={subscription} onChange={(event) => setSubscription(event.target.value)}><option value="">All subscriptions</option>{data?.facets.subscriptions.map((value) => <option key={value.id} value={value.id}>{value.name}</option>)}</select></label>
          <label className="select-field"><select aria-label="Resource group" value={resourceGroup} onChange={(event) => setResourceGroup(event.target.value)}><option value="">All resource groups</option>{data?.facets.resourceGroups.map((value) => <option key={value} value={value}>{value}</option>)}</select></label>
          <span className="result-count" role="status" aria-live="polite">{data?.total.toLocaleString() || 0} changes</span>
          <a className="button button--ghost" href={api.changesExportUrl(params)}>
            <Download size={15} />
            Export CSV
          </a>
        </div>
      </Card>
      <RequestState
        data={data}
        error={request.error}
        isFetching={request.isFetching}
        retry={request.retry}
        loadingLabel="Loading inventory changes…"
        isEmpty={(value) => (value.items ?? []).length === 0}
        empty={data && (
          <Card className="content-module"><EmptyState title={(data.historicalTotal ?? 0) > 0 ? "No changes in this window" : "No inventory changes"} description={(data.historicalTotal ?? 0) > 0 ? `No inventory snapshot observed in this window recorded a matching change, but ${data.historicalTotal!.toLocaleString()} retained changes exist. Widen the window, or clear the search and change-type filters.` : "Synchronize Azure again to compare two complete inventory snapshots, or change the active filters."} /></Card>
        )}
      >
        {(data) => (
        <>
          <div className="change-list" aria-busy={request.isFetching}>
            {data.items.map((change, index) => (
              <Card className="change-card" key={`${change.resourceId}-${change.changeType}-${index}`}>
                <span className={`pill change-pill change-pill--${change.changeType}`}>{titleCase(change.changeType)}</span>
                <div className="change-card__identity">
                  <h2>{change.resourceName || change.resourceId}</h2>
                  <p>{shortType(change.resourceType)} · {change.subscriptionName || change.subscriptionId} · {change.resourceGroup || "subscription scope"}</p>
                </div>
                <div className="change-card__details">
                  {Object.entries(change.details).map(([field, value]) => (
                    <span key={field}><small>{titleCase(field)}</small>{detailValue(value.from)} <ArrowRight size={11} /> {detailValue(value.to)}</span>
                  ))}
                  {!Object.keys(change.details).length && <span><small>Observation</small>{titleCase(change.changeType)} between consecutive snapshots</span>}
                </div>
                <time>{relativeTime(change.observedAt ?? change.computedAt)}</time>
              </Card>
            ))}
          </div>
          <div className="pagination">
            <button type="button" className="button button--ghost" disabled={page === 0 || request.isFetching} onClick={() => setPage((value) => value - 1)}><ArrowLeft size={15} />Previous</button>
            <span>Page {page + 1} of {maxPage + 1}</span>
            <select value={pageSize} onChange={(event) => setPageSize(Number(event.target.value))} aria-label="Results per page"><option value={25}>25 per page</option><option value={50}>50 per page</option><option value={100}>100 per page</option></select>
            <button type="button" className="button button--ghost" disabled={page >= maxPage || request.isFetching} onClick={() => setPage((value) => value + 1)}>Next<ArrowRight size={15} /></button>
          </div>
        </>
        )}
      </RequestState>
    </>
  );
}

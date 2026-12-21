import {
  Activity,
  CircleDollarSign,
  Database,
  Download,
  Globe,
  HardDrive,
  KeyRound,
  Lightbulb,
  Lock,
  Server,
  ShieldAlert,
  ShieldCheck,
  Tags,
  UserCog,
} from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import type { ReactNode } from "react";

import { isAbortError } from "../api";
import { absoluteTime } from "../format";
import {
  ADVISOR_CATEGORY_LABELS,
  KIND_LABELS,
  SQL_WORKLOADS_EXPORT_URL,
  fetchSqlWorkloads,
  sqlMoney,
  type ArcSqlItem,
  type AzureSqlItem,
  type SqlGuestData,
  type SqlLicenseData,
  type SqlOpportunity,
  type SqlPoolCandidate,
  type SqlPostureData,
  type SqlPostureServer,
  type SqlProtectionData,
  type SqlStorageRunway,
  type SqlUtilizationData,
  type SqlUtilizationDatabase,
  type SqlVmDiskFinding,
  type SqlVmItem,
  type SqlWorkloadReportData,
} from "../sqlWorkloads";

import { SqlWorkloadSeedCard } from "./SqlWorkloadSeedCard";
import { Card, EmptyState, ErrorPanel, Loading, Tabs } from "./Ui";
import "./SqlWorkloadReport.css";

type SqlView = "workloads" | "posture" | "efficiency";

function statusPill(status: string): string {
  if (status === "hot") return "pill pill--warning";
  if (status === "idle") return "pill";
  if (status === "unknown") return "pill pill--muted";
  return "pill";
}

function MetricCard({ icon, label, value, detail }: { icon: ReactNode; label: string; value: string; detail: string }) {
  return (
    <Card className="report-metric">
      {icon}
      <span>{label}</span>
      <strong>{value}</strong>
      <small>{detail}</small>
    </Card>
  );
}

function powerPill(state: string): string {
  if (state === "running") return "pill";
  if (state === "deallocated" || state === "stopped") return "pill pill--muted";
  return "pill pill--warning";
}

function licencePill(licence: string): string {
  if (licence === "AHUB" || licence === "Paid") return "pill";
  if (licence === "PAYG") return "pill pill--warning";
  return "pill pill--muted";
}

function mixText(mix: Record<string, number>): string {
  return Object.entries(mix)
    .filter(([, count]) => count > 0)
    .map(([key, count]) => `${key} ${count}`)
    .join(" · ") || "none";
}

function hours(value: number | null | undefined): string {
  return value === null || value === undefined ? "n/a" : `${Math.round(value)} h`;
}

export function SqlWorkloadReport({ active, canManage = false }: { active: boolean; canManage?: boolean }) {
  const [data, setData] = useState<SqlWorkloadReportData | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [reloadToken, setReloadToken] = useState(0);
  const [view, setView] = useState<SqlView>("workloads");

  useEffect(() => {
    if (!active) return;
    const ac = new AbortController();
    setLoading(true);
    fetchSqlWorkloads(ac.signal)
      .then((value) => {
        if (ac.signal.aborted) return;
        setData(value);
        setError("");
      })
      .catch((reason) => {
        if (isAbortError(reason)) return;
        setError(reason instanceof Error ? reason.message : "The SQL workload report could not be loaded.");
      })
      .finally(() => {
        if (!ac.signal.aborted) setLoading(false);
      });
    return () => ac.abort();
  }, [active, reloadToken]);

  const reload = useCallback(() => setReloadToken((value) => value + 1), []);

  if (error) return <ErrorPanel title="SQL workloads unavailable" message={error} />;
  if (!data) return loading ? <Loading label="Classifying SQL workloads…" /> : null;

  const { counts, cost, licence, virtualTag } = data;
  const currency = data.currency;
  const charges = licence.sqlLicenceCharges.monthToDate;
  const azureSqlCount = counts.azureSqlServers + counts.azureSqlDatabases + counts.azureSqlManagedInstances;

  return (
    <div className="sqlw">
      <div className="report-section-heading">
        <div>
          <span>Workload lens</span>
          <h2>SQL workloads</h2>
          <p>
            Every SQL Server VM, SQL IaaS registration, Azure SQL and Arc-enabled SQL resource in current inventory, classified
            directly from Resource Graph (registration, image or <code>*sql*</code> name) with cost, licence, right-sizing, disk
            tiering, on-hours and opportunities joined on, and a Posture view (server exposure, identity, Advisor beyond cost,
            activity log). As of {data.asOf}; generated {absoluteTime(data.generatedAt)}.
          </p>
        </div>
        <div className="sqlw__toolbar">
          {loading && <span className="muted">Refreshing…</span>}
          <a className="button button--secondary" href={SQL_WORKLOADS_EXPORT_URL}>
            <Download size={16} /> Export workbook
          </a>
        </div>
      </div>

      <Tabs<SqlView>
        label="SQL report views"
        panels={[]}
        active={view}
        onChange={setView}
        tabs={[
          { id: "workloads", label: "Workloads" },
          { id: "posture", label: "Posture", badge: data.posture.summary.flagged || undefined },
          {
            id: "efficiency",
            label: "Efficiency",
            badge: (data.utilization.counts.idle || 0) + (data.utilization.counts.hot || 0) + data.guest.vetoes + data.guest.sick || undefined,
          },
        ]}
      />

      {view === "posture" && <PostureView posture={data.posture} />}

      {view === "efficiency" && (
        <EfficiencyView
          utilization={data.utilization}
          license={data.license}
          protection={data.protection}
          vmDisks={data.vmDisks}
          guest={data.guest}
        />
      )}

      {view === "workloads" && (<>
      <div className="sqlw__metrics">
        <MetricCard
          icon={<Server size={18} />}
          label="SQL virtual machines"
          value={counts.sqlVms.toLocaleString("en-US")}
          detail={`${counts.vmSignals.registration} registered · ${counts.vmSignals.image} SQL image · ${counts.vmSignals.name} by name · ${counts.dependencies} attached disks/NICs`}
        />
        <MetricCard
          icon={<Database size={18} />}
          label="Azure SQL"
          value={azureSqlCount.toLocaleString("en-US")}
          detail={`${counts.azureSqlServers} servers · ${counts.azureSqlDatabases} databases · ${counts.azureSqlManagedInstances} managed instances`}
        />
        <MetricCard
          icon={<HardDrive size={18} />}
          label="Arc-enabled SQL"
          value={counts.arcSqlInstances.toLocaleString("en-US")}
          detail={`${counts.arcSqlDatabases} databases on-premises`}
        />
        <MetricCard
          icon={<CircleDollarSign size={18} />}
          label="Actual cost, month to date"
          value={sqlMoney(cost.allInM2DCost ?? cost.actualM2DCost, currency)}
          detail={
            `SQL resources ${sqlMoney(cost.actualM2DCost, currency)} + attached disks/NICs ` +
            `${sqlMoney(cost.dependenciesM2DCost, currency)} · last month ` +
            `${sqlMoney(cost.actualLastMonthCost, currency)} · run rate ${sqlMoney(cost.actualMonthlyCostRunRate, currency)}`
          }
        />
        <MetricCard
          icon={<ShieldCheck size={18} />}
          label="SQL licence mix (VMs)"
          value={mixText(licence.mix)}
          detail={
            charges
              ? `PAYG SQL licence charges on the bill: ${sqlMoney(charges.total, charges.currency || currency)} month to date on ${charges.vmsCharged} VMs`
              : "SQL licence charges need FOCUS cost data"
          }
        />
        <MetricCard
          icon={<Tags size={18} />}
          label="Editions (VMs)"
          value={mixText(data.editions)}
          detail={`Windows AHB enabled on ${licence.windowsAhb.enabled} of ${licence.windowsAhb.enabled + licence.windowsAhb.notEnabled} Windows VMs`}
        />
      </div>

      <Card className={virtualTag.configured ? "sqlw__tag" : "sqlw__tag sqlw__tag--missing"}>
        <div className="sqlw__tag-status">
          <Tags size={16} />
          <div>
            <strong>
              Virtual tag <code>{virtualTag.dimension} = {virtualTag.value}</code>{" "}
              {virtualTag.configured ? "is configured" : "is not configured"}
            </strong>
            <p className="muted">
              {virtualTag.configured
                ? `${virtualTag.taggedCount} of ${virtualTag.taggedCount + virtualTag.untaggedCount} SQL resources carry it (${mixText(virtualTag.bySource)}); ${virtualTag.untaggedCount} do not yet.`
                : "This report classifies inventory directly; the tag makes SQL a showback and allocation dimension too."}
            </p>
          </div>
        </div>
        {canManage && (!virtualTag.configured || virtualTag.untaggedCount > 0) && (
          <SqlWorkloadSeedCard compact onApplied={reload} />
        )}
      </Card>

      <VmTable items={data.vms} currency={currency} />
      <AzureSqlTable items={data.azureSql} currency={currency} />
      <ArcSqlTable items={data.arcSql} />
      <OpportunityTable items={data.opportunities} summary={data.opportunitySummary} currency={currency} />
      </>)}

      {data.limitations.length > 0 && (
        <Card className="sqlw__limitations">
          <h3>Limitations</h3>
          <ul>{data.limitations.map((line) => <li key={line}>{line}</li>)}</ul>
        </Card>
      )}
    </div>
  );
}

function VmTable({ items, currency }: { items: SqlVmItem[]; currency: string }) {
  return (
    <Card className="report-table-card report-wide-card">
      <div className="section-heading">
        <div>
          <h3>SQL virtual machines</h3>
          <p className="muted">{items.length} VMs · cost fields are actual cost (month to date / last month / run rate).</p>
        </div>
      </div>
      {items.length === 0 ? (
        <EmptyState title="No SQL virtual machines" description="No VM has a SqlVirtualMachine registration, a MicrosoftSQLServer image or a *sql* name." />
      ) : (
        <div className="report-table-wrap sqlw__table">
          <table>
            <thead>
              <tr>
                <th>VM</th><th>Size</th><th>Region</th><th>Subscription</th><th>Edition</th><th>SQL licence</th>
                <th>Version / image</th><th>Power</th><th>Month to date</th><th>Last month</th><th>Run rate</th>
                <th>SQL licence charges</th><th>Right-sizing</th><th>Disk tiering</th><th>AutoSchedule</th><th>On hours (7 d)</th>
              </tr>
            </thead>
            <tbody>
              {items.map((item) => (
                <tr key={item.resourceId}>
                  <td title={item.resourceId}>
                    {item.name}
                    <small className="muted"> {item.signals.join(", ")}</small>
                  </td>
                  <td>{item.vmSize}</td>
                  <td>{item.region}</td>
                  <td>{item.subscriptionName}</td>
                  <td>{item.edition}</td>
                  <td><span className={licencePill(item.licence)}>{item.licence}</span></td>
                  <td title={item.image}>{item.version || item.image || "n/a"}</td>
                  <td><span className={powerPill(item.powerState)}>{item.powerState}</span></td>
                  <td>{sqlMoney(item.actualM2DCost, currency)}</td>
                  <td>{sqlMoney(item.actualLastMonthCost, currency)}</td>
                  <td>{sqlMoney(item.actualMonthlyCostRunRate, currency)}</td>
                  <td>{sqlMoney(item.sqlLicenceM2DCost, currency)}</td>
                  <td>
                    {item.rightsizing
                      ? `${item.rightsizing.status}${item.rightsizing.targetSku ? ` → ${item.rightsizing.targetSku}` : ""}${item.rightsizing.estimatedMonthlySaving ? ` (${sqlMoney(item.rightsizing.estimatedMonthlySaving, currency)}/mo)` : ""}`
                      : "n/a"}
                  </td>
                  <td>
                    {item.diskTiering && item.diskTiering.monthlySavings > 0
                      ? `${sqlMoney(item.diskTiering.monthlySavings, currency)}/mo on ${item.diskTiering.candidates} of ${item.diskTiering.disks} disks`
                      : item.diskTiering ? "none" : "n/a"}
                  </td>
                  <td>{item.autoSchedule || "—"}</td>
                  <td>{item.onHours7d ? `${hours(item.onHours7d.onHours)} of ${hours(item.onHours7d.coverageHours)}` : "n/a"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

function AzureSqlTable({ items, currency }: { items: AzureSqlItem[]; currency: string }) {
  return (
    <Card className="report-table-card report-wide-card">
      <div className="section-heading">
        <div>
          <h3>Azure SQL</h3>
          <p className="muted">{items.length} servers, databases and managed instances.</p>
        </div>
      </div>
      {items.length === 0 ? (
        <EmptyState title="No Azure SQL resources" description="No microsoft.sql resources are in current inventory." />
      ) : (
        <div className="report-table-wrap sqlw__table">
          <table>
            <thead>
              <tr>
                <th>Server</th><th>Resource</th><th>Kind</th><th>Tier / SKU</th><th>Region</th><th>Subscription</th>
                <th>Month to date</th><th>Last month</th><th>Run rate</th>
              </tr>
            </thead>
            <tbody>
              {items.map((item) => (
                <tr key={item.resourceId}>
                  <td>{item.serverName || "—"}</td>
                  <td title={item.resourceId}>{item.name}{item.databases !== null ? <small className="muted"> {item.databases} databases</small> : null}</td>
                  <td>{KIND_LABELS[item.kind] ?? item.kind}</td>
                  <td>{[item.tier, item.sku].filter(Boolean).join(" / ") || "—"}</td>
                  <td>{item.region}</td>
                  <td>{item.subscriptionName}</td>
                  <td>{sqlMoney(item.actualM2DCost, currency)}</td>
                  <td>{sqlMoney(item.actualLastMonthCost, currency)}</td>
                  <td>{sqlMoney(item.actualMonthlyCostRunRate, currency)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

function ArcSqlTable({ items }: { items: ArcSqlItem[] }) {
  return (
    <Card className="report-table-card report-wide-card">
      <div className="section-heading">
        <div>
          <h3>Arc-enabled SQL</h3>
          <p className="muted">{items.length} on-premises instances registered through Azure Arc.</p>
        </div>
      </div>
      {items.length === 0 ? (
        <EmptyState title="No Arc-enabled SQL instances" description="No microsoft.azurearcdata/sqlserverinstances are in current inventory." />
      ) : (
        <div className="report-table-wrap sqlw__table">
          <table>
            <thead>
              <tr><th>Instance</th><th>Host</th><th>Edition</th><th>Version</th><th>Licence</th><th>Databases</th><th>Status</th><th>Subscription</th></tr>
            </thead>
            <tbody>
              {items.map((item) => (
                <tr key={item.resourceId}>
                  <td title={item.resourceId}>{item.instanceName}</td>
                  <td>{item.hostName || "—"}</td>
                  <td>{item.edition}</td>
                  <td>{item.version || "—"}</td>
                  <td><span className={licencePill(item.licence)}>{item.licence}</span></td>
                  <td>{item.databases}</td>
                  <td>{item.status || "—"}</td>
                  <td>{item.subscriptionName}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

function OpportunityTable({
  items,
  summary,
  currency,
}: {
  items: SqlOpportunity[];
  summary: SqlWorkloadReportData["opportunitySummary"];
  currency: string;
}) {
  return (
    <Card className="report-table-card report-wide-card">
      <div className="section-heading">
        <div>
          <h3><Lightbulb size={16} /> Opportunities on SQL resources</h3>
          <p className="muted">
            {summary.count} opportunities ({summary.open} open, {summary.acknowledged} acknowledged) · estimated{" "}
            {sqlMoney(summary.estimatedMonthlySavings, currency)}/month. AHB eligibility reviews, right-sizing, disk tiering and idle findings.
          </p>
        </div>
      </div>
      {items.length === 0 ? (
        <EmptyState title="No opportunities on SQL resources" description="Nothing in the opportunity queue targets a SQL resource." />
      ) : (
        <div className="report-table-wrap sqlw__table">
          <table>
            <thead>
              <tr><th>Opportunity</th><th>Resource</th><th>Source</th><th>Category</th><th>Impact</th><th>Confidence</th><th>Monthly savings</th><th>Acknowledgement</th></tr>
            </thead>
            <tbody>
              {items.map((item) => (
                <tr key={item.id}>
                  <td>{item.title}</td>
                  <td title={item.resourceId}>{item.resourceName || item.resourceId}</td>
                  <td>{item.source}</td>
                  <td>{item.category}</td>
                  <td>{item.impact}</td>
                  <td>{item.confidence}</td>
                  <td>{sqlMoney(item.estimatedMonthlySavings, item.savingsCurrency || currency)}</td>
                  <td>
                    {item.acknowledgementStatus ? (
                      <span className="pill pill--muted" title={item.acknowledgedBy}>{item.acknowledgementStatus}</span>
                    ) : (
                      <span className="pill">open</span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

/* --- Posture view (api/sql_posture.py) ------------------------------------- */

function yesNo(value: boolean | null | undefined): string {
  if (value === null || value === undefined) return "n/a";
  return value ? "Yes" : "No";
}

function accessPill(server: SqlPostureServer): string {
  return server.publicNetworkAccess.toLowerCase() === "enabled" ? "pill pill--warning" : "pill";
}

function impactPill(impact: string): string {
  const key = impact.toLowerCase();
  if (key === "high") return "pill pill--warning";
  if (key === "medium") return "pill";
  return "pill pill--muted";
}

function PostureView({ posture }: { posture: SqlPostureData }) {
  const { summary } = posture;
  const collected = posture.status !== "not_collected";
  return (
    <>
      <Card className={collected ? "sqlw__posture-status" : "sqlw__posture-status sqlw__tag--missing"}>
        <ShieldAlert size={16} />
        <div>
          <strong>
            {collected
              ? `Posture collected ${posture.collectedAt ? absoluteTime(posture.collectedAt) : "n/a"}; activity log ${posture.activityCollectedAt ? absoluteTime(posture.activityCollectedAt) : "not yet"}`
              : "Posture has not been collected yet"}
          </strong>
          <p className="muted">
            {collected
              ? `Read-only, with the Flux managed identity: Resource Graph and ARM per server, Advisor (all categories), the Azure Monitor activity log over ${summary.activity.days} days. Status ${posture.status}.`
              : "The flux-daily WebJob collects server exposure, identity and the activity log after the inventory sync; Advisor recommendations already show below."}
          </p>
        </div>
      </Card>

      <div className="sqlw__metrics">
        <MetricCard
          icon={<Globe size={18} />}
          label="Servers with public access"
          value={`${summary.publicAccess} of ${summary.servers}`}
          detail={`${summary.withPrivateEndpoint} with a private endpoint · ${summary.allowAzureServices} allow all Azure services · ${summary.openInternet} open to the internet`}
        />
        <MetricCard
          icon={<Lock size={18} />}
          label="Servers without a TLS minimum"
          value={summary.noTlsMinimum.toLocaleString("en-US")}
          detail={`${summary.outboundUnrestricted} with unrestricted outbound access`}
        />
        <MetricCard
          icon={<KeyRound size={18} />}
          label="Servers with SQL authentication enabled"
          value={summary.sqlAuthEnabled.toLocaleString("en-US")}
          detail={`${Math.max(0, summary.servers - summary.sqlAuthEnabled - summary.noEntraAdmin)} Entra-only · ${summary.noEntraAdmin} without an Entra administrator`}
        />
        <MetricCard
          icon={<UserCog size={18} />}
          label="External Entra administrators"
          value={summary.externalAdmins.toLocaleString("en-US")}
          detail="Logins starting with ext. or guest (#EXT#) accounts"
        />
        <MetricCard
          icon={<ShieldAlert size={18} />}
          label="Advisor: Security / HA, high impact"
          value={`${summary.advisor.securityHigh} / ${summary.advisor.highAvailabilityHigh}`}
          detail={
            Object.entries(summary.advisor.byCategory)
              .map(([category, count]) => `${ADVISOR_CATEGORY_LABELS[category] ?? category} ${count}`)
              .join(" · ") || "no Advisor recommendations on SQL resources"
          }
        />
        <MetricCard
          icon={<Activity size={18} />}
          label={`Activity events, ${summary.activity.days} days`}
          value={summary.activity.events.toLocaleString("en-US")}
          detail={`${summary.activity.callers} distinct callers on ${summary.activity.resources} resources`}
        />
      </div>

      <PostureServerTable items={posture.servers} />
      <PostureAdvisorTable posture={posture} />
      <PostureActivity posture={posture} />
    </>
  );
}

function PostureServerTable({ items }: { items: SqlPostureServer[] }) {
  return (
    <Card className="report-table-card report-wide-card">
      <div className="section-heading">
        <div>
          <h3><Server size={16} /> Azure SQL servers: exposure and identity</h3>
          <p className="muted">
            {items.length} servers · publicNetworkAccess, minimalTlsVersion, restrictOutboundNetworkAccess, firewall rules, private
            endpoints, Entra administrator (display name and type only) and Entra-only authentication.
          </p>
        </div>
      </div>
      {items.length === 0 ? (
        <EmptyState title="No server posture" description="No Azure SQL server posture has been collected yet." />
      ) : (
        <div className="report-table-wrap sqlw__table">
          <table>
            <thead>
              <tr>
                <th>Server</th><th>Subscription</th><th>Public access</th><th>TLS minimum</th><th>Outbound</th>
                <th>Private endpoints</th><th>Firewall rules</th><th>Entra administrator</th><th>Entra-only auth</th><th>Flags</th><th>Sources</th>
              </tr>
            </thead>
            <tbody>
              {items.map((item) => (
                <tr key={item.resourceId}>
                  <td title={item.resourceId}>
                    {item.name}
                    <small className="muted">{item.resourceGroup} · {item.region}</small>
                  </td>
                  <td>{item.subscriptionName}</td>
                  <td><span className={accessPill(item)}>{item.publicNetworkAccess || "n/a"}</span></td>
                  <td>{item.minimalTlsVersion ? item.minimalTlsVersion : <span className="pill pill--warning">not set</span>}</td>
                  <td>{item.restrictOutboundNetworkAccess || "n/a"}</td>
                  <td>{item.privateEndpoints}</td>
                  <td title={item.firewallRules.map((rule) => `${rule.name}: ${rule.startIpAddress}-${rule.endIpAddress}`).join("\n")}>
                    {item.firewallRuleCount === null ? "n/a" : item.firewallRuleCount}
                    {item.allowAzureServicesRule && <small className="muted">allows Azure services</small>}
                    {item.openInternetRules > 0 && <small className="muted">{item.openInternetRules} open to the internet</small>}
                  </td>
                  <td>
                    {item.entraAdmin ? item.entraAdmin.login : "none"}
                    {item.entraAdmin && <small className="muted">{item.entraAdmin.principalType}{item.externalAdmin ? " · external" : ""}</small>}
                  </td>
                  <td>
                    <span className={item.azureADOnlyAuthentication === false ? "pill pill--warning" : item.azureADOnlyAuthentication ? "pill" : "pill pill--muted"}>
                      {yesNo(item.azureADOnlyAuthentication)}
                    </span>
                  </td>
                  <td>
                    {item.flagLabels.length === 0 ? <span className="pill">clean</span> : (
                      <ul className="sqlw__flags">{item.flagLabels.map((label) => <li key={label}>{label}</li>)}</ul>
                    )}
                    {item.errors.length > 0 && <small className="muted">{item.errors.join("; ")}</small>}
                  </td>
                  <td>
                    <small className="muted">
                      {Object.entries(item.sources).map(([key, value]) => `${key.replace("microsoft.sql/servers/", "")}: ${value}`).join(", ")}
                    </small>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

function PostureAdvisorTable({ posture }: { posture: SqlPostureData }) {
  const categories = Object.keys(posture.advisor);
  return (
    <Card className="report-table-card report-wide-card">
      <div className="section-heading">
        <div>
          <h3><Lightbulb size={16} /> Advisor recommendations on SQL resources</h3>
          <p className="muted">
            {posture.summary.advisor.total} recommendations across every category (Opportunities keeps its FinOps-only default);
            the classifier&apos;s SQL resources and their children, including the VMs behind SQL IaaS registrations.
          </p>
        </div>
      </div>
      {categories.length === 0 ? (
        <EmptyState title="No Advisor recommendations on SQL resources" description="Advisor has nothing open on the SQL estate, or the Advisor sync has not run since every category was enabled." />
      ) : (
        <div className="report-table-wrap sqlw__table">
          <table>
            <thead>
              <tr><th>Category</th><th>Impact</th><th>Resource</th><th>Problem</th><th>Solution</th><th>Subscription</th><th>Updated</th></tr>
            </thead>
            <tbody>
              {categories.flatMap((category) =>
                posture.advisor[category].map((item) => (
                  <tr key={item.recommendationId || `${category}-${item.resourceId}-${item.problem}`}>
                    <td>{ADVISOR_CATEGORY_LABELS[category] ?? category}</td>
                    <td><span className={impactPill(item.impact)}>{item.impact || "n/a"}</span></td>
                    <td title={item.resourceId}>{item.resourceName}<small className="muted">{item.resourceType}</small></td>
                    <td>{item.problem}</td>
                    <td>
                      {item.solution}
                      {item.learnMoreLink && (
                        <small><a href={item.learnMoreLink} target="_blank" rel="noreferrer">Learn more</a></small>
                      )}
                    </td>
                    <td>{item.subscriptionName}</td>
                    <td>{item.lastUpdated ? absoluteTime(item.lastUpdated) : "—"}</td>
                  </tr>
                )),
              )}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

function PostureActivity({ posture }: { posture: SqlPostureData }) {
  const { activity } = posture;
  const shown = activity.events.slice(0, 200);
  return (
    <Card className="report-table-card report-wide-card">
      <div className="section-heading">
        <div>
          <h3><Activity size={16} /> Activity log, last {posture.summary.activity.days} days</h3>
          <p className="muted">
            {activity.eventCount} management events on SQL resources from {activity.callers} callers (UPN or application id, as Azure
            reports it) · {Object.entries(activity.byStatus).map(([status, count]) => `${status || "unknown"} ${count}`).join(" · ") || "no events"}.
          </p>
        </div>
      </div>
      {activity.eventCount === 0 ? (
        <EmptyState title="No activity" description="No management operation on a SQL resource in the window, or the activity log has not been collected yet." />
      ) : (
        <>
          <div className="sqlw__activity-summary">
            <div>
              <h4>Operations</h4>
              <ul>{activity.operations.slice(0, 12).map((item) => <li key={item.operation}><span>{item.operation}</span><strong>{item.count}</strong></li>)}</ul>
            </div>
            <div>
              <h4>Callers</h4>
              <ul>{activity.byCaller.slice(0, 12).map((item) => <li key={item.caller}><span>{item.caller}</span><strong>{item.count}</strong></li>)}</ul>
            </div>
          </div>
          <div className="report-table-wrap sqlw__table">
            <table>
              <thead>
                <tr><th>Timestamp</th><th>Operation</th><th>Status</th><th>Caller</th><th>Resource</th><th>Correlation ID</th></tr>
              </thead>
              <tbody>
                {shown.map((item) => (
                  <tr key={item.eventId}>
                    <td>{item.timestamp ? absoluteTime(item.timestamp) : "—"}</td>
                    <td title={item.operationLabel}>{item.operation}</td>
                    <td><span className={item.status.toLowerCase() === "failed" ? "pill pill--warning" : "pill pill--muted"}>{item.status || "n/a"}</span></td>
                    <td>{item.caller || "—"}</td>
                    <td title={item.resourceId}>{item.resourceId.split("/").pop()}</td>
                    <td><code>{item.correlationId}</code></td>
                  </tr>
                ))}
              </tbody>
            </table>
            {activity.events.length > shown.length && (
              <p className="muted">Showing the newest {shown.length} of {activity.events.length} events; the workbook carries up to 500.</p>
            )}
          </div>
        </>
      )}
    </Card>
  );
}

/* --- Efficiency view (PaaS utilization, licence, protection, guest) -------- */

function EfficiencyView({
  utilization,
  license,
  protection,
  vmDisks,
  guest,
}: {
  utilization: SqlUtilizationData;
  license: SqlLicenseData;
  protection: SqlProtectionData;
  vmDisks: SqlVmDiskFinding[];
  guest: SqlGuestData;
}) {
  const idle = utilization.counts.idle || 0;
  const hot = utilization.counts.hot || 0;
  const unknown = utilization.counts.unknown || 0;
  return (
    <>
      <div className="sqlw__metrics">
        <MetricCard
          icon={<Database size={18} />}
          label="Idle PaaS databases"
          value={idle.toLocaleString("en-US")}
          detail={`${utilization.counts.low || 0} low · ${utilization.counts.balanced || 0} balanced · ${unknown} unknown evidence`}
        />
        <MetricCard
          icon={<ShieldAlert size={18} />}
          label="Hot PaaS databases"
          value={hot.toLocaleString("en-US")}
          detail="CPU, worker or log-write P95 in the hot band"
        />
        <MetricCard
          icon={<KeyRound size={18} />}
          label="PAYG licences to review"
          value={license.paygCount.toLocaleString("en-US")}
          detail={`${license.unregisteredCount} SQL VMs without a registration (no AHUB path)`}
        />
        <MetricCard
          icon={<HardDrive size={18} />}
          label="Guest-signal vetoes"
          value={(guest.vetoes + guest.sick).toLocaleString("en-US")}
          detail={`${guest.vetoes} OOM vetoes · ${guest.sick} sick ERRORLOG hosts · ${guest.hostCount} hosts observed`}
        />
      </div>

      <Card className="report-table-card report-wide-card">
        <div className="section-heading">
          <div>
            <h3><Database size={16} /> PaaS utilization</h3>
            <p className="muted">
              {utilization.databases.length} databases and managed instances from the azure_sql metrics collection.
              Thin evidence classifies unknown, never idle. Run <code>python -m api.jobs sql-paas</code> to refresh.
            </p>
          </div>
        </div>
        {utilization.databases.length === 0 ? (
          <EmptyState title="No PaaS metrics" description="No azure_sql telemetry has been collected yet." />
        ) : (
          <div className="report-table-wrap sqlw__table">
            <table>
              <thead>
                <tr><th scope="col">Database</th><th scope="col">Server</th><th scope="col">Status</th><th scope="col">CPU P95</th><th scope="col">DTU P95</th><th scope="col">Storage</th><th scope="col">Coverage</th><th scope="col">Reason</th></tr>
              </thead>
              <tbody>
                {utilization.databases.map((item: SqlUtilizationDatabase) => (
                  <tr key={item.resourceId}>
                    <td title={item.resourceId}>{item.name}<small className="muted">{item.sku || item.edition}{item.inPool ? " · pooled" : ""}</small></td>
                    <td>{item.serverName}</td>
                    <td><span className={statusPill(item.status)}>{item.status}</span></td>
                    <td>{item.cpuP95 === null || item.cpuP95 === undefined ? "—" : `${item.cpuP95.toFixed(1)}%`}</td>
                    <td>{item.dtuP95 === null || item.dtuP95 === undefined ? "—" : `${item.dtuP95.toFixed(1)}%`}</td>
                    <td>{item.storagePct === null || item.storagePct === undefined ? "—" : `${item.storagePct.toFixed(1)}%`}</td>
                    <td>{item.coveragePercent.toFixed(0)}%</td>
                    <td title={item.reasons.join(" ")}>{item.reasons[0] || "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      {utilization.poolCandidates.length > 0 && (
        <Card className="report-table-card report-wide-card">
          <div className="section-heading">
            <div>
              <h3><Lightbulb size={16} /> Elastic-pool candidates</h3>
              <p className="muted">Idle or low General Purpose databases sharing a server — price one pool against the single-database bills.</p>
            </div>
          </div>
          <div className="report-table-wrap sqlw__table">
            <table>
              <thead>
                <tr><th scope="col">Server</th><th scope="col">Databases</th><th scope="col">Combined DTU P95</th><th scope="col">Rationale</th></tr>
              </thead>
              <tbody>
                {utilization.poolCandidates.map((item: SqlPoolCandidate) => (
                  <tr key={item.serverId}>
                    <td title={item.serverId}>{item.serverName}</td>
                    <td>{item.databases.join(", ")}</td>
                    <td>{item.combinedDtuP95}</td>
                    <td>{item.rationale}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>
      )}

      {utilization.storageRunway.length > 0 && (
        <Card className="report-table-card report-wide-card">
          <div className="section-heading">
            <div>
              <h3><HardDrive size={16} /> Storage runway</h3>
              <p className="muted">Least-squares trend on storage percent; breaching means full within 90 days.</p>
            </div>
          </div>
          <div className="report-table-wrap sqlw__table">
            <table>
              <thead>
                <tr><th scope="col">Database</th><th scope="col">Now</th><th scope="col">Growth</th><th scope="col">Days to full</th><th scope="col">Band</th></tr>
              </thead>
              <tbody>
                {utilization.storageRunway.map((item: SqlStorageRunway) => (
                  <tr key={item.resourceId}>
                    <td title={item.resourceId}>{item.name}</td>
                    <td>{item.currentPct === null || item.currentPct === undefined ? "—" : `${item.currentPct.toFixed(1)}%`}</td>
                    <td>{item.slopePctPerDay === null || item.slopePctPerDay === undefined ? "—" : `${item.slopePctPerDay.toFixed(2)}%/d`}</td>
                    <td>{item.daysToFull === null || item.daysToFull === undefined ? "—" : Math.round(item.daysToFull)}</td>
                    <td><span className={item.label === "breaching" ? "pill pill--warning" : "pill pill--muted"}>{item.label}</span></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>
      )}

      <Card className="report-table-card report-wide-card">
        <div className="section-heading">
          <div>
            <h3><KeyRound size={16} /> Licence posture</h3>
            <p className="muted">
              {license.registrations.length} SqlVirtualMachine registrations · {license.arc.length} Arc instances · PAYG means
              review AHUB eligibility (needs Software Assurance — a review, not a verdict).
            </p>
          </div>
        </div>
        {license.payg.length > 0 && (
          <p><strong>PAYG registrations:</strong> {license.payg.map((item) => item.name || item.resourceId).join(", ")}</p>
        )}
        {license.unregisteredVms.length > 0 && (
          <p><strong>SQL VMs without a registration:</strong> {license.unregisteredVms.map((id) => id.split("/").pop()).join(", ")}</p>
        )}
        {license.payg.length === 0 && license.unregisteredVms.length === 0 && (
          <EmptyState title="Licence posture clean" description="No PAYG registrations and every SQL VM is registered." />
        )}
      </Card>

      <Card className="report-table-card report-wide-card">
        <div className="section-heading">
          <div>
            <h3><Lock size={16} /> Data protection and resilience</h3>
            <p className="muted">
              {protection.summary.servers} servers assessed · TDE off {protection.summary.tdeOff} · Defender off{" "}
              {protection.summary.defenderOff} · VA scans off {protection.summary.vaScansOff} · PITR short{" "}
              {protection.summary.pitrShort} · no LTR {protection.summary.noLtr} · no DR {protection.summary.noDr} ·{" "}
              {protection.summary.notCollected} not yet collected.
            </p>
          </div>
        </div>
        {protection.servers.length === 0 ? (
          <EmptyState title="No protection detail" description="Database-level collection has not run yet." />
        ) : (
          <div className="report-table-wrap sqlw__table">
            <table>
              <thead>
                <tr><th scope="col">Server</th><th scope="col">Databases</th><th scope="col">Defender</th><th scope="col">VA scans</th><th scope="col">Failover</th><th scope="col">Flags</th></tr>
              </thead>
              <tbody>
                {protection.servers.map((item) => (
                  <tr key={item.resourceId}>
                    <td title={item.resourceId || undefined}>{item.name}</td>
                    <td>
                      {item.databases.map((db) => (
                        <span key={db.name} title={`TDE ${db.tdeStatus || "?"} · PITR ${db.pitrDays === null || db.pitrDays === undefined ? "?" : `${db.pitrDays}d`} · LTR ${db.longTermRetention || "none"} · ${db.backupStorageRedundancy || "?"}`}>
                          {db.name}{" "}
                        </span>
                      ))}
                    </td>
                    <td>{item.defenderState || "—"}</td>
                    <td>{item.vaScansEnabled === null || item.vaScansEnabled === undefined ? "—" : item.vaScansEnabled ? "On" : "Off"}</td>
                    <td>{item.failoverGroups.length ? item.failoverGroups.join(", ") : "—"}</td>
                    <td>{item.flags.length ? item.flags.join(", ") : "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      {vmDisks.length > 0 && (
        <Card className="report-table-card report-wide-card">
          <div className="section-heading">
            <div>
              <h3><HardDrive size={16} /> SQL VM disk caching</h3>
              <p className="muted">Data disks want ReadOnly host caching, OS disks ReadWrite. Misconfigured caching both hurts performance and confuses tiering.</p>
            </div>
          </div>
          <div className="report-table-wrap sqlw__table">
            <table>
              <thead>
                <tr><th scope="col">VM</th><th scope="col">Disk</th><th scope="col">Setting</th><th scope="col">Expected</th></tr>
              </thead>
              <tbody>
                {vmDisks.map((item: SqlVmDiskFinding, index: number) => (
                  <tr key={`${item.vmId}-${item.disk}-${index}`}>
                    <td title={item.vmId}>{item.vmId.split("/").pop()}</td>
                    <td>{item.disk}{item.lun ? ` (LUN ${item.lun})` : ""}</td>
                    <td>{item.setting}</td>
                    <td>{item.expected}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>
      )}

      {guest.hostCount > 0 && (
        <Card className="report-table-card report-wide-card">
          <div className="section-heading">
            <div>
              <h3><Activity size={16} /> Guest signals</h3>
              <p className="muted">
                Log Analytics evidence per SQL host{guest.collectedAt ? ` as of ${absoluteTime(guest.collectedAt)}` : ""}.
                OOM hits veto downsizing; sick ERRORLOG hosts need stabilising before any change.
              </p>
            </div>
          </div>
          <div className="report-table-wrap sqlw__table">
            <table>
              <thead>
                <tr><th scope="col">Host</th><th scope="col">Heartbeat</th><th scope="col">SQL counters</th><th scope="col">OOM</th><th scope="col">ERRORLOG</th></tr>
              </thead>
              <tbody>
                {guest.hosts.map((host) => (
                  <tr key={host.resourceId}>
                    <td title={host.resourceId}>{host.resourceId.split("/").pop()}</td>
                    <td><span className={host.heartbeat.status === "reporting" ? "pill" : "pill pill--muted"}>{host.heartbeat.status}</span></td>
                    <td title={host.guestCounters.counters.join(", ") || host.guestCounters.missing.join(", ")}>
                      {host.guestCounters.status}{host.guestCounters.status === "covered" ? ` (${host.guestCounters.samples})` : ""}
                    </td>
                    <td>{host.oom.vetoDownsize ? <span className="pill pill--warning">veto · {host.oom.hits} hits</span> : "—"}</td>
                    <td>
                      {host.errorlog.status === "unavailable" ? "—" : (
                        <span className={host.errorlog.status === "sick" ? "pill pill--warning" : "pill pill--muted"} title={Object.entries(host.errorlog.counts).filter(([, n]) => n > 0).map(([k, n]) => `${k} ${n}`).join(" · ")}>
                          {host.errorlog.status}
                        </span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>
      )}
    </>
  );
}

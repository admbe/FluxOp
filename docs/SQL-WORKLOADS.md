# SQL workloads: virtual tag and report

Last reviewed: 2026-09-18
Implementation: `api/sql_workloads.py` (classifier), `api/sql_workload_seed.py` (tag seed), `api/sql_workload_report.py` (report), `api/sql_workload_export.py` (workbook), `api/sql_workload_routes.py` (routes), `config/virtual-tags/sql-workload.json` (shipped configuration), `frontend/src/components/SqlWorkloadReport.tsx`, `frontend/src/components/SqlWorkloadSeedCard.tsx`; posture: `api/sql_posture.py` (rules and the section), `api/sql_posture_collector.py` (Resource Graph, ARM, activity log), `api/sql_posture_store.py` (DuckDB tables), `api/sql_posture_job.py` (collection run, called by `App_Data/jobs/triggered/flux-daily/run.py`); PaaS utilization: `api/sql_paas_metrics.py` (Azure Monitor metrics, pure evaluate), `api/sql_paas_job.py` (`python -m api.jobs sql-paas`); guest signals: `api/sql_guest_signals.py` (LAW read side, `python -m api.jobs sql-guest`), DCR specs in `docs/SQL-DCR-SIGNALS.md`

## Purpose

The estate runs SQL Server in four shapes: SQL Server on Azure VMs (with or without the SQL IaaS extension registration), Azure SQL (servers, databases, managed instances), Arc-enabled SQL Server on premises, and the disks and NICs those VMs own. Nothing in Azure ties them together. Flux gives them one governed identity, the `workload = SQL` virtual tag, and one report, **Reports → SQL**, so licence posture (AHUB versus PAYG), cost, right-sizing, disk tiering and schedules can be read for SQL as a whole.

## Classifier

`api/sql_workloads.py` is pure: it takes inventory rows (`resources_current`: type, name, tags, `managed_by`, the Resource Graph `raw_json`) and returns a classification or `None`.

| Kind | What it is | How it is recognised |
|---|---|---|
| `sql_vm` | A SQL Server virtual machine | A VM with a SqlVirtualMachine registration pointing at it, a `MicrosoftSQLServer` marketplace image, a name matching the glob `*sql*` (`SQL_NAME_PATTERN`), or a **person's** `workload = SQL` virtual tag (signal `tag`). SQL Server installed inside the guest with none of the first three is invisible to Azure, so the tag is the only evidence there is; `imported` overrides are ignored here because the seed derives them from this same classifier. Six such servers were tagged from the SQL Savings Master workbook on 2026-09-19 |
| `sql_vm_registration` | `microsoft.sqlvirtualmachine/sqlvirtualmachines` | Resource type; links to its VM through `properties.virtualMachineResourceId`, compared case-insensitively |
| `azure_sql_server`, `azure_sql_database`, `azure_sql_managed_instance` | `microsoft.sql/servers`, `.../databases`, `microsoft.sql/managedinstances` (and their databases) | Resource type; other `microsoft.sql/` children count as databases |
| `arc_sql_instance`, `arc_sql_database` | `microsoft.azurearcdata/sqlserverinstances` and their databases | Resource type; the host is `properties.containerResourceId` |
| `sql_vm_dependency` | A disk or NIC attached to a `sql_vm` | Disk `managedBy` or NIC `properties.virtualMachine.id` equals a SQL VM id |

Each classification carries `edition` (Enterprise, Standard, Express, Developer, Web, Unknown: from the registration's `sqlImageSku`, else the image SKU, else the Arc instance's `edition`), `licence` (`AHUB`, `PAYG`, `DR` or `NotSet` from the registration's `sqlServerLicenseType`; Arc instances keep their own labels `Paid`, `Free`, `HADR`, `LicenseOnly`), `version` (`SQL 2019` from the image offer, or the Arc version string), `image` (publisher/offer/sku) and, for VMs, `signals` (which of registration, image, name and tag matched) and `osLicence` (the VM's `licenseType`, `Windows_Server` when Windows Hybrid Benefit is on). Constants: `SQL_RESOURCE_TYPES`, `SQL_RESOURCE_TYPE_PREFIXES`, `SQL_NAME_PATTERN`, `SQL_IMAGE_PUBLISHER`.

**Resource Graph projection.** Flux stores only the columns `ARG_QUERY` projects, so `api/azure.py` now also projects the image reference (`imagePublisher`, `imageOffer`, `imageSku`), the registration fields (`sqlVmResourceId`, `sqlLicenseType`, `sqlImageSku`, `sqlImageOffer`, `sqlManagementMode`), the NIC attachment (`attachedVmId`), the Arc SQL fields (`sqlEdition`, `sqlVersion`, `hostResourceId`, `sqlInstanceName`) and the Azure SQL SKU tier and objective. The classifier reads those flat keys and, for rows passed through unprojected, the full `properties` paths. Rows synced before this change carry neither, so until the next inventory sync VMs classify by registration link and name only and the report says so in its limitations.

## The virtual tag

`config/virtual-tags/sql-workload.json` is a configuration export in the import format (`flux.virtual-tags.config`, schema 1) and ships three dimensions and two rules:

| Dimension | Values | Filled by |
|---|---|---|
| `workload` | `SQL` | Two rules plus the seed's overrides |
| `sql-edition` | Enterprise, Standard, Express, Developer, Web, Unknown | The seed, per SQL VM, registration and Arc instance |
| `sql-licence` | AHUB, PAYG, DR, NotSet, Paid, Free, HADR, LicenseOnly | The seed, per SQL VM, registration and Arc instance |

The rules express what the rule engine can (its condition fields are subscription, resource group, type, region, name, native tag; not `raw_json`):

1. **SQL resource types** (priority 100): `resourceType` starts with `microsoft.sql/`, `microsoft.sqlvirtualmachine/` or `microsoft.azurearcdata/sqlserverinstances`.
2. **SQL-named virtual machines** (priority 110): `resourceType` equals `microsoft.compute/virtualmachines` and `name` matches `*sql*`.

The rules have fixed `ruleId`s, so importing the file again updates them instead of adding copies.

**What rules cannot reach** is written as `imported` overrides by the seed: VMs known to be SQL only through a registration or a marketplace image (in the 2026-09-16 estate, 31 of 39 SQL VMs have custom images and most lack "sql" in the name), and the disks and NICs attached to any SQL VM. Manual overrides outrank imported ones, and the seed never touches a resource/dimension pair that already has a manual override (counted as `manualKept`).

### Seed endpoint

`POST /api/admin/virtual-tags/seed/sql-workload` (Flux.Admin). Without `apply` it is a dry run: it classifies current inventory, builds the document (shipped config plus overrides) and runs it through `POST /api/virtual-tags/config/import/dry-run` logic in merge mode, returning the classification counts (`classified`: totals by kind, how many SQL VMs the name rule catches versus the seed's overrides, override counts) and the dry run's verdict (`valid`, `hasChanges`, per-section `summary`, `impact`, errors and warnings). With `?apply=true` the same document goes through the atomic, audited apply (`apply_virtual_tag_config`) using the dry run's fingerprints, so it lands as one change set that **Import & export → History** can roll back. Running it again finds nothing to change; after an inventory sync it adds overrides for new SQL resources and updates editions and licences that changed.

The button **Create the SQL workload tag** is on **Administration → Configuration → Virtual tags → Import & export** (under *Shipped configurations*) and on **Reports → SQL** while the tag is missing or incomplete. It always shows the dry-run counts before **Apply** asks for confirmation.

## The report

`GET /api/reports/sql-workloads` (readers) builds from the classifier over current inventory; it does not need the virtual tag but reports whether it is configured and how many SQL resources carry it (`virtualTag`).

- **Summary**: counts per kind, VM signals (registration / image / name / tag, and how many the name rule reaches), actual cost month to date, last month and run rate. The headline is `allInM2DCost`: the SQL resources **plus** the disks and NICs attached to the SQL VMs (`dependenciesM2DCost`), which is what a SQL server costs on the bill -- on 2026-09-19 the estate read $12,702 while the disks added another $9,668 that appeared nowhere. Both windows sum what is known and count what is not (`m2dCostUnknownResources`, `lastMonthCostUnknownResources`); until then last month went `None` whenever any single resource had no figure, which hid a $25k August behind three unknown resources (the `cost_fields` contract: `*M2DCost`, `*LastMonthCost`, `actualMonthlyCostRunRate`), cost by kind, licence mix (AHUB / PAYG / DR / NotSet), Windows Hybrid Benefit on Windows SQL VMs, editions, and **SQL licence charges on the bill**: FOCUS charges whose meter category is `Virtual Machines Licenses` and whose meter names SQL Server (`SQL_LICENCE_METER_CATEGORY`, `SQL_LICENCE_METER_PATTERN`), month to date and last month, split between charges attributed to classified SQL VMs and charges on resources outside the set (a classification gap to check). PAYG SQL VMs carry these meters; AHUB VMs do not.
- **SQL VMs**: name, size, region, subscription, edition, SQL licence, OS licence, version / image, signals, power state (`api/power_state.py`), cost fields, per-VM SQL licence charges, right-sizing status and target (`rightsizing_recommendations`), disk-tiering monthly saving over the VM's disks (`disk_tiering_store.build_report`), `AutoSchedule` tag and powered-on hours over the last seven complete days (`vm_power_on_hours_daily`), attached disks and NICs.
- **Azure SQL**: server, resource, kind, tier / SKU, service objective, status, cost fields.
- **Arc SQL**: instance, host machine, edition, version, licence, database count, status.
- **Opportunities**: every opportunity (open and acknowledged) whose resource or related resource is a SQL resource: the toolkit's SQL VM and Windows AHB eligibility reviews, right-sizing, disk tiering, idle findings, with acknowledgement state and lifecycle.
- **Posture** (`posture`, the page's Posture tab): see [Posture](#posture) below.
- **Efficiency** (the page's Efficiency tab): PaaS utilization, pool candidates, storage runway, licence posture, data protection and resilience, VM disk caching, and LAW guest signals — see [Efficiency](#efficiency) below.
- **Limitations**: which optional joins were unavailable (no right-sizing run, no disk-tiering assessment, no power sampling, no FOCUS data), a mixed-currency label, the pre-projection inventory note, and the posture collection state (not collected yet, last run failed or partial, servers in inventory without a posture row).

Every join is optional: a missing table or an empty store adds a limitation line, never an error.

**Export**: `GET /api/reports/sql-workloads/export` returns `flux-sql-workloads-<date>.xlsx` in the executive workbook style (`api/executive_export.py` helpers) with the sheets Summary, SQL VMs, Azure SQL, Arc SQL, Opportunities, Posture, Utilization, Protection, Guest Signals and Method.

## Posture

A cloud engineer's independent SQL inventory (2026-09-17) covered posture the report lacked. The Posture section adds four read-only blocks; the Flux managed identity's Reader role is enough for all of them. Rules live in `api/sql_posture.py` (pure, `METHOD_VERSION = sql-posture.2026-09.1`), flags are codes with labels in `FLAG_LABELS`.

| Block | Source | What is shown and flagged |
|---|---|---|
| **Azure SQL server exposure** (`microsoft.sql/servers`) | Resource Graph `SQL_SERVER_POSTURE_QUERY` (`properties.publicNetworkAccess`, `minimalTlsVersion`, `restrictOutboundNetworkAccess`, `privateEndpointConnections`, the embedded `administrators`); firewall rules from the Resource Graph child type `microsoft.sql/servers/firewallrules` when Graph returns rows for the server, else ARM `GET {server}/firewallRules?api-version=2021-11-01` | `public_network_access` (Enabled), `no_tls_minimum` (unset or `None`), `outbound_unrestricted`, `allow_azure_services_rule` (`0.0.0.0`–`0.0.0.0`), `open_internet_rule` (`0.0.0.0`–`255.255.255.255`); rule count and private endpoint count |
| **Identity** | ARM `GET {server}/administrators` and `{server}/azureADOnlyAuthentications` (2021-11-01), or the Graph child types when returned, falling back to the server's embedded `properties.administrators` | Entra administrator display name (`login`) and principal type only; `sql_authentication_enabled` when `azureADOnlyAuthentication` is false, `no_entra_admin`, `external_admin` when the login starts with `ext.` or contains `#EXT#` |
| **Advisor beyond cost** | `advisor_recommendations_current`; `ADVISOR_QUERY` in `api/azure.py` no longer drops categories at ingest (Security, HighAvailability, OperationalExcellence join Cost and Performance). Opportunities keeps its FinOps-only default at read time (`test_default_opportunities_hide_non_finops_advisor_categories`) | Recommendations whose resource is a classifier SQL id or a child of one (databases, and the VMs behind SQL IaaS registrations), grouped by category with impact, problem and solution; counts per category, Security-High and HA-High in the summary |
| **Activity log, last 30 days** | Azure Monitor `GET /subscriptions/{sub}/providers/Microsoft.Insights/eventtypes/management/values?api-version=2015-04-01` with `$filter=eventTimestamp ge … and eventTimestamp le … and resourceProvider eq 'Microsoft.Sql'` and again for `Microsoft.SqlVirtualMachine` (the filter grammar allows one of `resourceProvider`/`resourceId`/`resourceGroupName` per call, so per subscription and provider is the smallest call count), plus `resourceId eq '{vm}'` per SQL VM (bounded); `$select` keeps the payload to the fields shown | Operation name, status, caller (UPN or application id as Azure gives it), timestamp, correlation id; newest 100 events per resource; summary by operation, by caller and by status |

**Collection** (`api/sql_posture_job.py: run_sql_posture`) runs from `App_Data/jobs/triggered/flux-daily/run.py` after the inventory sync is queued (daily 10:00 UTC, wrapped in `_with_publication` so a snapshot follows), or by hand with `python -m api.jobs sql-posture`. The two sources are independent: a failure records a `failed` source row and leaves the previous good rows in place, and the report says so in its limitations. Bounds, all environment-tunable: `FLUX_SQL_POSTURE_MAX_SERVERS` (50 servers get ARM child reads per run), `FLUX_SQL_POSTURE_MAX_VM_CALLS` (100 per-VM calls; raised from 50 on 2026-09-19, when the estate reached about 61 SQL VMs and 11 were skipped every run), `FLUX_SQL_POSTURE_MAX_PAGES` (20 pages per activity call), `FLUX_SQL_POSTURE_EVENTS_PER_RESOURCE` (100), `FLUX_SQL_POSTURE_ACTIVITY_DAYS` (30, at most 90), `FLUX_SQL_POSTURE_RETENTION_DAYS` (35 minimum). Today's estate (5 servers, 39 SQL VMs, a handful of subscriptions) is 2 Resource Graph queries, 15 ARM GETs and roughly 2 × subscriptions + 39 activity-log calls plus paging.

**Storage** (`api/sql_posture_store.py`) is DuckDB rather than PostgreSQL: the report reads inventory, costs and Advisor from the analytical store in one read-only connection, published snapshots carry the tables to every web instance without a second data path, and Ask Flux and the workbook read the same payload. Three tables, none with a primary key or ART index, every write under `database.writer_lease()` as a windowed delete + insert, no ALTER: `sql_posture_source_runs` (one row per source per run: status, counts, calls, message, detail, `method_version`), `sql_server_posture` (one row per server per run, `collected_at`, the record as JSON), `sql_activity_events` (replaced per subscription and window, pruned past 35 days). The report shows the newest succeeded or partial run of each source.

**Summary cards**: servers with public access, servers without a TLS minimum, servers with SQL authentication enabled, external Entra administrators, open Security-High and HA-High recommendations, activity events and distinct callers in 30 days. The Posture workbook sheet carries the summary, the server table with flags and sources, the firewall rules, the Advisor list and the activity operations, callers and events (newest 500).

**Catalog and Ask Flux**: the report is registered in `api/report_catalog.py` as `sql-workloads`, and Ask Flux has the governed tool `get_sql_workloads` (no arguments) returning the same payload.

## Efficiency

The **Efficiency** tab answers the three questions posture cannot: is the
SQL actually used, is the licence money right, and is the data safe.
Every block is optional — a missing collection adds a limitation line,
never an error — and every verdict carries its evidence floor.

| Block | Source | What is shown |
|---|---|---|
| **PaaS utilization** (`utilization`) | `api/sql_paas_metrics.py` via `python -m api.jobs sql-paas`: Azure Monitor hourly metrics per database, elastic pool and managed instance, stored with source `azure_sql` in the shared telemetry summaries | Per-database status `idle` / `low` / `balanced` / `hot` / `unknown` (coverage under 50% is `unknown`, never idle), CPU/DTU P95, storage percent, reason line; idle = CPU P95 < 5% with IO < 2%, hot = CPU/workers/log-write P95 ≥ 80% |
| **Elastic-pool candidates** | Same, pure `pool_candidates` | Two or more idle/low General Purpose single databases on one server, with combined DTU P95 to size the pool conversation; Hyperscale and already-pooled databases never group |
| **Storage runway** | Same, least-squares slope on the storage series recorded in the summary `lineage` | `breaching` (full ≤ 90 d), `watching` (≤ 365 d), `ample`, `falling`, `stable`, `unknown` — a trend, not a forecast |
| **Licence posture** (`license`) | `sql_extended_signals` kind `license`: `microsoft.sqlvirtualmachine/sqlvirtualmachines` and `microsoft.azurearcdata/sqlserverinstances` rows from Resource Graph | PAYG registrations (AHUB review — needs Software Assurance, a review not a verdict), SQL VMs with no registration (no AHUB/patching path), Arc rows |
| **Data protection and resilience** (`protection`) | Server records: per-database TDE/LTR via the DB child query + bounded ARM, Defender alert policy, VA recurring scans, failover groups, PITR from `earliestRestoreDate` | `tde_not_enabled`, `defender_for_sql_off`, `vulnerability_scans_off`, `backup_pitr_short` (< 7 d), `backup_no_long_term_retention`, `ha_no_disaster_recovery` (production-like tags only, and only when databases were actually collected) |
| **SQL VM disk caching** (`vmDisks`) | ARM VM model per SQL VM (bounded by `FLUX_SQL_POSTURE_MAX_VM_CALLS`) | Data disks not `ReadOnly` and OS disks not `ReadWrite` (SQL best practice); tiering reads these to discount confidence |
| **Guest signals** (`guest`) | `python -m api.jobs sql-guest`: Heartbeat, `kern` OOM rows, Perf SQL counters and `SQL_ErrorLog_CL` from the LAW; DCR specs in `docs/SQL-DCR-SIGNALS.md` | Per-host heartbeat, SQL-counter coverage, OOM downsize vetoes, ERRORLOG verdicts (`sick`/`review`/`quiet`/`unavailable`) |

New bound: `FLUX_SQL_POSTURE_MAX_DB_CALLS` (200 database-level ARM calls per
posture run). New store: `sql_extended_signals` (one generic kind/resource/record
table, newest run per kind wins) alongside the unchanged posture tables.

## Production validation

After deploying, on **Reports → SQL** and the seed's dry run:

1. Compare the counts with Resource Graph (2026-09-16: 55 registrations, 39 VMs by name or image, 24 Arc SQL instances with 151 databases, 5 Azure SQL servers with 14 databases). Registrations whose VM is not in inventory (`sqlVmId` outside the estate) show as registrations without a VM.
2. Check the `vmSignals` split: how many of the 39 VMs the `*sql*` name rule reaches versus how many need the seed's overrides; the dry run's `classified.sqlVms.byRule` / `byOverride` say the same.
3. Inventory synced before this build lacks the image fields: expect image-only VMs to appear only after the next Resource Graph sync, and the limitation line to disappear then.
4. Confirm the licence mix against the registrations (AHUB 29, PAYG 18, NotSet 8) and that `sqlLicenceCharges.outsideSqlVms` is near zero; a large figure means the bill carries SQL licence meters on VMs the classifier missed.
5. Apply the seed, then check the showback report lists `workload = SQL` and that **History** shows one change set.

Posture, after the first `flux-daily` run (or `python -m api.jobs sql-posture` from Kudu):

6. **Which shape Resource Graph returns for the child types.** The source row's `detail.argChildRows` (in `sql_posture_source_runs`, also on each server's `sources`) says how many `firewallrules`, `administrators` and `azureadonlyauthentications` rows Graph returned. Expected: zero for all three (they are not tracked Graph resources), so every server reads `firewallRules: arm`, `administrators: arm`, `azureADOnlyAuthentications: arm`. If Graph does return them, the ARM calls drop away by themselves; check that a Graph-sourced server's rule count matches the portal.
7. **Administrator shape.** Compare each server's Entra administrator and Entra-only flag with the portal (Settings → Microsoft Entra ID). A server with no administrator shows `none` and `no_entra_admin`; a server whose ARM `administrators` list is empty but whose Graph row embeds one reads from the embedded copy (`sources.administrators` stays `arm`; the record still fills). Confirm the 2026-09-17 inventory's `ext.` administrators are flagged.
8. **Activity-log call volume and latency.** `sql_posture_source_runs.detail` for `activity` records `calls`, `truncatedCalls` and `skippedVms`. Expected for today's estate: 2 provider calls per subscription plus one per SQL VM (39), so about 50 calls before paging; the WebJob log prints the totals. If a call pages past 20 (`truncatedCalls > 0`) or VMs are skipped, raise `FLUX_SQL_POSTURE_MAX_PAGES` / `FLUX_SQL_POSTURE_MAX_VM_CALLS`, or narrow `FLUX_SQL_POSTURE_ACTIVITY_DAYS`.
9. **Advisor volume.** The first Advisor sync after this change stores every category; check `advisor_recommendations_current` row counts before and after (Security recommendations from Defender for Cloud can be numerous) and that Opportunities' default view is unchanged.

## Limitations

- Editions and licences come from the registration or image; a SQL Server installed by hand on a custom image with no registration classifies by name only, with `Unknown` edition and `NotSet` licence.
- The `*sql*` name glob can match non-SQL resources (an app server named `mysql-proxy`); exclude those with a manual override or an exclusion rule.
- Disk-tiering and right-sizing figures are those reports' current runs; the SQL page does not recompute them.
- Historical cost keeps the current classification (the virtual-tag limitation applies).

- Posture is as of the last `flux-daily` run (daily), not live; a server created after the last run has no posture row until the next one, and the report lists how many inventory servers lack one. Managed instances and Arc SQL have no exposure block yet (only `microsoft.sql/servers` is read).
- Activity-log events on SQL resources that are not in inventory still count when their provider is `Microsoft.Sql` or `Microsoft.SqlVirtualMachine`; SQL VM operations (`Microsoft.Compute`) are read only for the VMs the classifier knows, within the per-VM call bound.
- The flags are structural (properties and rules), not a vulnerability assessment: a server with public access but a tight firewall is still flagged for public access.

## Seeding without the admin action

Set `FLUX_SQL_WORKLOAD_SEED=true` and the embedded sync worker applies the shipped configuration after every completed synchronization, through the same audited import the **Create the SQL workload tag** action uses. The import is idempotent: once the tag matches the inventory a run finds nothing to change. The outcome is logged as `SQL workload tag seed: classified=… changes=… changeSet=…`; a failure is logged and never fails the synchronization. Leave the setting on so newly synchronized SQL resources are tagged the next day, or turn it off once the tag is owned by rules and manual overrides.

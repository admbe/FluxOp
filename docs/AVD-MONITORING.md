# Azure Virtual Desktop monitoring

Status: **in build** (2026-09-18). Delivery is five pull requests:

| PR | Scope | State |
|---|---|---|
| 1 | Collection: inventory, diagnostics discovery, Log Analytics streams, DuckDB storage, WebJob `flux-avd` | #58 |
| 2 | Reader API and the **Virtual Desktop** page with the AVD Insights tabs (Overview, Connection Reliability, Diagnostics, Performance, Session Hosts, Users, Utilization, Clients) plus Health & coverage | #59 |
| 3 | Cost & efficiency: cost per host pool / user / session-hour, excess host-hours and their compute cost, peak hosts on vs needed, scaling-plan gaps, user showback | #60 |
| 4 | Intelligence: plain-English error guidance, AVD findings on Opportunities, the Ask Flux `get_virtual_desktop` tool, semantic models for the SQL console | #61 |
| 5 | Session host performance from the baseline Azure Monitor Agent rule's workspace, with no new data collection rule | this change |

AVD Insights is the Azure portal workbook over the same Log Analytics data. Flux reads that data, joins it to inventory,
cost and VM telemetry, and keeps 13 months of history. Log Analytics keeps 30 days in this estate. Flux is a
report and trend tool, not a real-time console: data is collected every 2 hours and becomes visible after the next snapshot
publication (at most about 6 hours). Real-time alerting stays with Azure Monitor alerts.

## Decisions (2026-09-18)

| Topic | Decision |
|---|---|
| Storage | DuckDB (analytical plane), so the report, semantic layer and Ask Flux read it from the published snapshot. |
| User names | Stored as UPNs for per-user drill-down; visible to every Flux reader, as AVD Insights' Users tab is to anyone with Log Analytics Reader. |
| Host performance | Flux's existing VM telemetry **and** the AVD Insights performance counters (requires the data collection rule below). |
| Delivery | Five PRs, collection first. |

## What is collected

Every 2 hours at :30 (`App_Data/jobs/triggered/flux-avd`), under the singleton lease `avd`, as telemetry run source `avd`
(freshness label "Azure Virtual Desktop"; hidden until the first run).

**Inventory (Resource Graph + ARM).** Host pools, session hosts (`DesktopVirtualizationResources`), application
groups, AVD workspaces and scaling plans. Then one ARM `GET` of the diagnostic settings for each host pool, scaling plan,
AVD workspace and application group. The destinations are the Log Analytics workspaces to read, so there is no workspace
setting to maintain. The same read reports gaps: host pools that send no diagnostics, and required categories that are
not enabled. `FLUX_AVD_LOG_WORKSPACE_IDS` adds workspace ARM ids to the discovered set.

**Log Analytics streams**, per discovered workspace, aggregated in KQL (`api/avd.py`):

| Stream | Source tables | Stored as | Grain |
|---|---|---|---|
| `connections` | WVDConnections + WVDErrors + WVDConnectionNetworkData + WVDCheckpoints | `avd_connections` | one row per connection (CorrelationId), keyed by its Started event |
| `errors` | WVDErrors | `avd_errors` | one row per error event |
| `host_health` | WVDAgentHealthStatus | `avd_host_health_hourly` | one row per session host per hour |
| `autoscale` | WVDAutoscaleEvaluationPooled | `avd_autoscale_evaluations` | one row per scaling plan evaluation |
| `host_perf` | Perf (AVD Insights or baseline AMA rule counters) | `avd_host_perf_hourly` | one row per session host per hour |

Per connection: outcome (`succeeded` reached Connected; `failed` errored or ended without connecting; `in_progress`
under 30 minutes old with no error), time to connect (Started → Connected), time to first frame, session length, sign-in
(`LogonDelay` WinLogon_Total for a full sign-in, `LogonType` DirectSession; the TemporarySession reconnect handshake
is excluded) with its Group Policy share and a new-session flag, shell ready, FSLogix profile load, credential prompt, client type/version/OS, transport
and UDP/Shortpath type, gateway region, first error and disconnect reason, p50/p95 round-trip time and p50 bandwidth.

**Windows and idempotency.** Each stream keeps a checkpoint per workspace in `telemetry_collection_checkpoints`
(source `avd`). The first run backfills 30 days in 24-hour chunks. Later runs re-read from the checkpoint minus an
overlap, 48 hours for connections (a connection can move to Connected or Completed long after it started) and 2
hours for the rest. Each window is a delete and insert over that workspace's rows in the window, in the same
transaction that advances the checkpoint. A failed window is retried, never skipped. There is no primary key on the fact
tables (they grow past a million rows).

**Failure isolation.** A workspace the identity cannot read is recorded as `forbidden` with the grant needed, and the
job exits partial (2). A table that does not exist because the category was never enabled is `not_collected`. A
failed Resource Graph read keeps the last good inventory, and collection continues from it. Retention: 395 days for fact
rows, 35 days for inventory runs.

## Prerequisites (one-time, outside Flux)

1. **Log Analytics Reader (granted 2026-09-18)** for the Flux App Service identity (`FluxFinOps` system-assigned,
   principal `0b0fe63c-4e58-4ea9-a3d3-ca89058b2c50`) on each AVD workspace. A workspace discovered later without
   the grant reports `forbidden` on Health & coverage, with the command below. The workspaces discovered that day:

   | Workspace | Resource group | Subscription |
   |---|---|---|
   | prod-avd-westus3-logs | prod-avdds-westus3-rg | d338c41c-e62b-4742-a3fc-134b099c68a3 |
   | prod-vdi-uksouth | prod-vdi-uksouth-rg | 1a46d78a-4891-4e05-a99e-1edf6c49cd85 |
   | dev-avd-westus3-logs | dev-avdds-westus3-rg | 1931954b-1cd6-4470-ac03-f5fc5c900c70 |
   | LZ-LAW-LZ-CORP | LZ-RG-LANDINGZONE | 9c6b6f9d-3ee5-4c5c-ae25-a17027f58b7c |
   | AVDWS | VDI | 84dcb38d-6eef-4abd-a8e4-6c33727073a5 |

   ```bash
   az role assignment create --assignee-object-id 0b0fe63c-4e58-4ea9-a3d3-ca89058b2c50 --assignee-principal-type ServicePrincipal --role "Log Analytics Reader" --scope <workspace ARM id>
   ```

2. **Diagnostic settings (done 2026-09-18).** A pooled host pool with a scaling plan also needs the host pool
   category `AutoscaleEvaluationPooled`; the scaling plan's own `Autoscale` category feeds a different table.
   - `prod-fast-westus3`, `Prod-PV-WestUS3` and `prod-rst-westus3` sent none. They now send to `prod-avd-westus3-logs`
     with the westus3 pools' categories plus `AutoscaleEvaluationPooled`.
   - `AutoscaleEvaluationPooled` was added on `ek-hp-02`, `prod-wfh-westus3` and `CorpAVD-Pool1`, plus `NetworkData` on
     `CorpAVD-Pool1`.
   - Every other pool already sends `allLogs`.
   - Health & coverage lists any pool that drifts from this.

3. **Performance counters: no new rule needed.** On 2026-09-18, 107 of the 110 session hosts already ran the
   baseline Azure Monitor Agent rule `prod-ama-windows-baseline-dcr`. It sends `Processor(_Total)`, `Available MBytes` and
   `PhysicalDisk(_Total)` queue length every 60 s to `prod-monitoring-westus3-law`, about 4 MB per VM per day.
   - `host_perf` reads that workspace for the session hosts only (`FLUX_AVD_PERF_WORKSPACE_IDS`, default the AMA
     workspace in `FLUX_LOG_ANALYTICS_WORKSPACE_ID`). The Flux identity already has Log Analytics Reader there for
     right-sizing.
   - Only **user input delay** needs the AVD Insights rule. That rule sends about 150 MB per VM per day (measured), or
     roughly 1,100–1,200 USD a month across all session hosts, so it was not deployed.
   - The existing UK South AVD Insights rule, `microsoft-avdi-uksouth`, is associated with 55 hosts, but only
     `prod-infsys-0` has sent data, and not since 2026-09-16.
   - See [Estimate AVD Insights costs](https://learn.microsoft.com/en-us/azure/virtual-desktop/insights-costs).

## Settings

All optional; the defaults are what production uses, so none is in the deploy workflows' settings lists.

| Setting | Default | Meaning |
|---|---|---|
| `FLUX_AVD_ENABLED` | `true` | Off skips the job. An estate with no host pools collects nothing either way. |
| `FLUX_AVD_LOG_WORKSPACE_IDS` | empty | Comma-separated workspace ARM ids read in addition to the discovered ones. |
| `FLUX_AVD_PERF_WORKSPACE_IDS` | `FLUX_LOG_ANALYTICS_WORKSPACE_ID` | Comma-separated workspace customer ids (GUIDs) read for session host performance counters only. |
| `FLUX_AVD_BACKFILL_DAYS` | `30` | First-run backfill and the oldest window any run reads. |
| `FLUX_AVD_CONNECTION_RECOMPUTE_HOURS` | `48` | Connection rows re-read each run. |
| `FLUX_AVD_RETENTION_DAYS` | `395` | Fact-row retention. |

## Running it

```bash
python -m api.jobs avd
```

By hand the job publishes a snapshot afterwards. The WebJob does not: the sync worker and `flux-disk-tiering` publish at
least every 6 hours, and a full copy of the analytical database every 2 hours for this source alone is not worth it.
The first production run backfills 30 days for every workspace, which is several hundred queries and roughly 20–40
minutes. It prints progress per window, so the Kudu idle watchdog is not tripped.

Dry run against production on 2026-09-18 (read-only in Azure, local database, 2-day backfill): 21 host pools, 110 session
hosts, 30 application groups, 23 AVD workspaces, 10 scaling plans, 5 Log Analytics workspaces. Stored: 3,527
connections, 1,493 errors, 2,450 host-hours and 2,592 autoscale evaluations. A second run changed no counts and created
no duplicates.

## The Virtual Desktop page

Workspace → **Virtual Desktop** (`#/avd`). Filters: time range (24 hours to 365 days; hourly buckets up to 48 hours,
daily beyond), subscription and host pool. The tab, filters and selected user live in the URL, so a view can be
linked. Times on charts are UTC. A banner names any Log Analytics workspace Flux cannot read.

| Tab | AVD Insights equivalent | What it shows |
|---|---|---|
| Overview | Overview | Success rate, users, time to connect, sign-in, sessions now and peak, host states, RTT and UDP share, errors; trends; every host pool (select one to filter the page); top errors |
| Connection reliability | Connection Reliability | Success over time, why connections failed (first error, service vs client/host), by host pool / client / gateway region, users with the most failures, how sessions ended |
| Diagnostics | Connection Diagnostics | Errors by code with users, pools, side and latest message; errors over time; the 200 most recent errors, filterable |
| Connection performance | Connection Performance | Time to connect (all and new sessions) and its distribution, where sign-in time goes (credential prompt, FSLogix profile load, Group Policy, Windows sign-in, shell ready, first frame), transport (UDP Shortpath, TURN, TCP) with RTT, by host pool and gateway region |
| Session hosts | Host Diagnostics / Host Performance | Every host: status, drain, sessions vs limit, peak, availability from the heartbeat, connections, sign-in, CPU and memory (AVD Insights counters, else Flux VM telemetry), VM size, agent; health-check detail; agent versions |
| Users | Users | Busiest 500 users (searchable) with success, pools, clients, timings; a user's full connection and error timeline (new session vs reconnect) |
| Utilization | Utilization | Concurrent sessions vs hosts available, weekday × hour heatmap, peak occupancy and idle pool-hours per pool, scaling plan evaluations and their last decision |
| Clients | Clients | Client families and versions with success rates, users not on the newest build seen, client OS |
| Health & coverage | (configuration workbook) | Pools without diagnostics or missing categories, workspaces Flux cannot read, per-stream checkpoints, pooled pools without a scaling plan, perf-counter coverage, unhealthy hosts, agent and OS versions |

API (all `Flux.Reader`, `GET`): `/api/avd/meta` (filter options, collection status) and `/api/avd/{overview,
reliability, errors, performance, session-hosts, users, utilization, clients, coverage}` taking `days` (1–395),
`hostPools` and `subscriptions` (comma separated), plus `/api/avd/users?search=` and `/api/avd/users/detail?user=`.
Logic in `api/avd_report.py`; a tab whose tables are missing or empty answers `status: not_collected`, never zeros.

Against the 7-day production dry run each payload builds in under a second (the largest, Overview, ~0.8 s).

## Cost & efficiency

The **Cost & efficiency** tab (`GET /api/avd/cost`, `api/avd_cost.py`, method `avd_cost_v1`) answers what AVD costs,
per what, and how much of it carried no work.

- **Cost** is `daily_cost_history` for each session host VM plus the managed disks (`resources_current.managed_by`)
  and NICs (`raw_json.attachedVmId`) attached to it. The window is the last `days` complete billed days, ending at the
  newest day **every** one of those subscriptions has cost history for, capped at the latest finalized day
  `costs_current` reports. Sources differ in freshness -- a FOCUS-export subscription trails the Query API by about a
  day -- and coverage below is all-or-nothing, so ending on the fastest subscription's newest day left a slower one
  uncovered in every window and its pools permanently unpriced (2026-09-19, `CorpAVD-Pool1`). A subscription more than
  `avd_cost.LAG_TOLERANCE_DAYS` (7) behind does not drag the window back; it is reported uncovered instead.
  Amortized cost (reservations spread over their term) is the headline, with billed cost beside it, split into
  compute, storage and network.
- **Coverage** follows `cost_fields.LastMonthCosts`: a subscription and cost type count only when history has a row
  for every day of the window. A pool with hosts in an uncovered subscription has no cost (`None`, with the
  subscription named in the limitations), never 0. More than one currency hides every total.
- **Unit cost** is cost per active user and per session-hour, from connections over the same days. When connection
  history starts inside the window (the first weeks after `flux-avd` is enabled), unit costs and showback use only
  the cost from that day on, and the tab says so. In the same way, cost per host-hour and the annualized excess use
  only the days a pool's heartbeats cover.
- **Excess host-hours**: per pool-hour, hosts on (heartbeat with an available sample) minus hosts needed. Needed is
  `ceil((active + disconnected sessions) / max sessions per host)` for pooled pools and hosts with a session for
  personal ones. Each host's hourly maximum is summed, so the need is over-stated and the excess under-stated.
  **Excess compute cost** = excess host-hours × the pool's compute cost per host-hour on. It counts compute only,
  because disks bill whether a host runs or not. Where reservations cover the hosts, deallocating them saves nothing
  unless the reservation is used elsewhere, and the tab says so. A pool with no session host heartbeat in the window
  (no diagnostics, or every host deallocated) is unmeasured: its excess figures are blank, the totals leave it out,
  and the limitations name it.
- **Peak on / needed** is the hosts on and needed in the pool's busiest hour: a direct read of consolidation headroom.
- **User showback** splits each pool's amortized cost by the user's share of its session hours (top 100).
- **Hosts the register does not list** (`avd_cost_v2`, 2026-09-20). Autoscale that creates and deletes hosts leaves
  the session host register showing only what exists at collection time: a weekend snapshot showed the UK South
  full-desktop pool's always-on base (`prod-erpfd-0..29`) and none of the thirty hosts (`prod-erpfd-30..60`) that had
  run all week, so the pool read $134 for a month that cost $3,900. Each pool's hosts are now the union of the
  register, every host that sent a heartbeat in the window (its VM id from the heartbeat, or built from the pool's
  resource group and the host's short name), and every VM billed in the pool's resource groups whose name carries the
  same stem as its hosts (`prod-erpfd-` + a number). Disks and NICs of hosts that no longer exist are matched by name
  (`<vm>_osdisk_…`, `<vm>-nic`; the longest VM name wins, a bare digit suffix of at most three characters is the
  portal's NIC naming). The pool row reports `hostsSeen`, `hostsUnregistered` and `unregisteredCost`, the limitations
  name the pools, and `monthlyCost` / `annualCost` scale the window to 365 days.

## Estate cost

The **Estate cost** tab (`GET /api/avd/estate?days=&hostPools=&subscriptions=&headroom=`, `api/avd_estate.py`,
method `avd_estate_v1`) answers what the whole estate costs, per pool and shared, per month and per year. The pool
view is a third of the bill (2026-09-20: $12,131 of $27,926 per 30 days); the rest is profile storage, diagnostics
accounts, images, vaults and workspaces that no host carries.

- **Scope.** The pools from `avd_cost.build_cost_detail`; every resource billed in the resource groups their hosts
  live in that no pool claimed, bucketed by type (`BUCKETS`: unregistered hosts, profile storage, other storage,
  unattached disks and snapshots, images, network, backup, monitoring, control plane, other compute, other); profile
  storage accounts anywhere; and the Log Analytics workspaces the pools' diagnostics settings send to (those outside
  the groups may carry other data, and the line says so). Backup vaults outside the groups protect other estates and
  are not counted. A subscription without complete cost history for the window is skipped and named.
- **Profile storage** (`api/avd_profile.py`). `flux-avd` reads every file share's quota and usage through ARM
  (`fileServices/default/shares?$expand=stats`, one call per account with a file endpoint, bounded by
  `MAX_ACCOUNTS`) into `avd_profile_shares`. An account is profile storage when a share or the account is named for
  it (`fslogix`, `profile`, `remoteapp`, `avd`, `vdi`, …). It is attributed to pools by, in order: a hand-set
  virtual tag `avd-pool` (pool names or ids, `;`-separated); the resource group holding a pool's hosts; a share or
  account name carrying a pool's distinguishing token (`fslogix-infosys` → `prod-infosys-eastus`), preferring pools in
  the account's region. Its cost splits across those pools by their users. An unattributed account is counted in the
  estate, left out of every pool, and listed as a tag waiting to be set.
- **Right-sizing.** Premium shares bill on provisioned capacity. The saving for an account is provisioned less
  `max(100 GiB, used × 1.3)` at the account's own cost per provisioned GiB, capped at the premium list rate
  ($0.20/GiB/month) so an account whose bill is mostly transactions is not credited with a capacity saving.
- **Reductions** are the ones measured, not targets: excess host-hours at the billed rate (from the pool view),
  right-sizing, and pools with no users in the window. **Optimised** = today less those; the **planning figure**
  adds `headroom` percent (default 10, the page remembers the last value) for growth, estimate error and hosts still
  being built.
- **Per pool**: direct cost (hosts, disks, NICs, including unregistered hosts), attributed profile storage, total,
  per month, per year, per user per month, excess. **Summary**: total, pools, shared, reductions, optimised and
  planning, each as window / monthly / annual.
- The **Utilization** tab gained a **demand profile** (`report.demand_profile`): peak, p99, p95, p90, median and mean
  of active, disconnected and occupied (active + disconnected) sessions over the window's hours, weekday and weekend
  daily peaks, and a licence curve -- for each candidate licence count, the hours per 30 days the cap would have been
  exceeded on active sessions and on occupied desktops. A disconnected session holds its desktop until sign-out, so a
  product licensed per occupied desktop is sized on the larger figure (2026-09-20: 391 active against 497 occupied).
- **Three-year scenarios** on the tab are planning assumptions kept in the browser (Windows 10 ESU per device less the
  AVD allowance, a hardware refresh, months at today's rate before optimisation, an annual decline once endpoints are
  refreshed); they are computed from the measured run rate and the planning figure and never stored server-side.

## Exports

`GET /api/avd/export?dataset=<name>&format=csv|xlsx`, Flux.Reader, taking the page's filters (`days`, `hostPools`,
`subscriptions`). Datasets (`api/avd_export.py`): `cost`, `cost-users`, `host-pools`, `session-hosts`, `users`,
`utilization`, `coverage`, `estate` (the component stack), `estate-pools`, `profile-storage`, `estate-shared`. Each
comes from the builder the tab itself calls, so an export and the screen it was taken from cannot disagree. Rows go
through api.main's `_tabular_export`, the same governed export Inventory and the cost report use, so an `.xlsx`
carries the Metadata sheet (generation time, snapshot version, applied filters and the dataset's name). The page
header shows **CSV** and **Excel** for the active tab, plus **Per user** on Cost & efficiency (the `cost-users`
showback) and **Pools**, **Profile storage** and **Shared** on Estate cost.

**The estate workbook** (`GET /api/avd/report?days=&hostPools=&subscriptions=&headroom=`, `api/avd_workbook.py`, the
**Workbook** button in the page header) is the one-file report: eight sheets in the house style of the executive
(financial planning) and disk-tiering workbooks (`executive_export._sheet_title`, `_header_row`, fills and number
formats). *Summary* (headline: today, pools, shared, reductions, optimised, planning; the component stack; reductions;
demand; method and assumptions; limitations), *Host pools*, *Profile storage* (used-% colour scale, unattributed
accounts flagged), *Shared resources*, *Daily cost* (stacked bar by pool and a session-hours line, with axes forced on),
*Demand & licensing*, *Users* (showback) and *Session hosts*. Every figure comes from the same builders the tabs call
under the page's filters (at least 30 days; the Estate cost tab's headroom), so the workbook and the screen cannot
disagree; it writes values, not formulas.

## Error guidance

The Diagnostics tab explains every error code instead of showing only the logged message (`api/avd_guidance.py`).
Each code has a category, an owner, what it means and what to check first, plus a Microsoft Learn link:

| Category | Owner | Typical codes |
| --- | --- | --- |
| Network drop | User's network / connectivity path | `MultipathTransportNetworkDrop`, `ClientNetworkLost`, `ConnectionFailedClientDisconnect`, `ShortpathNetworkDrop` |
| Sign-in / account | User and identity team | `PasswordExpired`, `AuthenticationLogonFailed`, `AccountLockedOut`, `ConnectionInitiationSequenceTimeout` |
| FSLogix profile | AVD platform team (profile storage) | `ERROR_SHARING_VIOLATION`, `ERROR_ACCESS_DENIED` |
| Session host / pool configuration | AVD platform team | `ResourceNotFound` (a deleted VM still registered), `ConnectionFailedAdErrorNoSuchMember`, `ConnectionFailedNoHealthyRdshAvailable` |
| Azure Virtual Desktop service | Microsoft | `ServiceError = TRUE`, `ConnectionFailedIncorrectGatewayInstance` |

The codes seen in production have their own entries. Any other code falls back to its family, decided by source
(FSLogix), ServiceError, then its name, and is labelled "No specific guidance yet" rather than presented as understood.
The category cards at the top of the tab show where the errors come from and filter the tables. The same
categorisation is available in SQL as `semantic_avd_errors.error_category`, generated from the same table, so the two
cannot drift.

## Opportunities: excess AVD capacity

Once a day after collection, the `flux-avd` job assesses every host pool over the last 14 complete billed days
(`api/avd_assessment.py`, method `avd_assessment_v1`). A pool becomes an opportunity (kind `avd_excess_capacity`,
source Flux Signals) when all of these hold:

- its hosts sent heartbeats, so capacity is measured;
- its cost is covered;
- the **billed** compute cost of its excess host-hours comes to at least 25 a month.

The saving is priced at the billed (ActualCost) rate, not amortized, because that is what deallocating takes off the
bill: usage covered by a reservation or savings plan bills at zero. A reserved pool therefore shows no saving
instead of a false one. The Cost & efficiency tab shows both figures, "Excess compute cost" (amortized, the economic
cost of idle capacity) and "Excess billed compute" (the cash saving).

The finding has two confidence levels:

- **Medium** for a pooled pool with no scaling plan. The fix is to assign one.
- **Review** where a scaling plan exists but leaves hosts on. The fix is to tune its ramp-down, minimum hosts and
  capacity threshold.

Personal pools are told to add a personal scaling plan with Start VM on Connect. The valuation row (`valued_no_confidence`,
value source `avd_excess_billed_compute`) enters the governed opportunity totals and is replaced wholesale on every
run, so a pool that stops qualifying leaves them.

## Ask Flux and the SQL console

- **`get_virtual_desktop`** (`api/avd_assistant.py`) answers from the same builders as the page.
  - It takes `view`: overview, reliability, errors, performance, session_hosts, utilization, clients, coverage, cost,
    users or user.
  - It filters by `days` and `hostPools`, given by name or ARM id; an unknown name is refused with the list of real
    names.
  - Lists are cut to 25 rows and series to 62 points, and every cut is reported under `truncated`.
  - Each answer links to the same view of the page.
- **Semantic models** for the SQL console and Rill:
  - `avd_connections`: connections, success rate, users, session hours, time to connect, sign-in, Group Policy,
    round-trip time and UDP share.
  - `avd_errors`: errors, users and connections by `error_category`, code, source and pool.
  - `avd_host_hours`: host-hours on, idle and unavailable, and peak sessions by pool, host, agent and OS version.

## Files

- `api/avd.py`: queries (ARG, KQL), parsing, windows, rules. Pure functions.
- `api/avd_store.py`: DuckDB schema (created by `FluxDatabase.init()`), windowed replace, checkpoints, reads,
  `avd_profile_shares`.
- `api/avd_job.py`: collection orchestration, the Log Analytics client, the profile-share read, and the `avd_sync`
  entry point.
- `api/avd_profile.py`: file share collection and the pool attribution and right-sizing rules. Pure apart from the
  collector.
- `api/avd_estate.py`: the estate view: buckets, per-pool totals, reductions, monthly and annual run rates.
- `App_Data/jobs/triggered/flux-avd/`: the WebJob.
- `tests/test_avd.py`: windows, parsing, diagnostics, store idempotency, the job with fake transports, wiring.
- `api/avd_report.py`, `api/avd_routes.py`: the tab payloads and `/api/avd/*` routes.
- `frontend/src/avd.ts`, `frontend/src/pages/VirtualDesktopPage.tsx`, `frontend/src/components/avd/`: the page.
- `tests/test_avd_report.py`: every payload over a synthetic estate, filters, not-collected handling, routes and reader gating.
- `api/avd_cost.py`, `frontend/src/components/avd/AvdCostTab.tsx`, `tests/test_avd_cost.py`: cost and efficiency.
- `api/avd_guidance.py`, `api/avd_assessment.py`, `api/avd_assistant.py`, the `avd_*` models in `api/semantic_layer.py`, `tests/test_avd_intelligence.py`: error guidance, opportunities, Ask Flux and semantic models.

# Architecture

Flux v2 is intentionally narrow: collect Azure inventory, persist it as an analytical history, and turn available signals into a useful dashboard and explainable opportunities.

> **Version 2.0.0.** Every deploy (`.gitea/workflows/deploy.yml`) stamps `frontend/dist/version.json` and root `version.json` from `GITHUB_SHA`; `api/config.py: _resolve_build_commit()` resolves `settings.build_commit` from the stamped file, then env fallback, then `git rev-parse`; `api/main.py` exposes `commit` on `GET /api/health` and `build: {version, commit}` plus `dataCurrency` on `GET /api/session`. The React `Shell` renders the short commit as a header chip (`app-version-chip`, click-to-copy) and a footer `v2.0.0 · <shortCommit>` badge.

```mermaid
flowchart TB
    subgraph Build["Version / build contract — 60d6a54 · 2.0.0"]
        Pipeline[".gitea/workflows/deploy.yml<br/>Stamp version.json from GITHUB_SHA"] --> Dist["frontend/dist/version.json + version.json<br/>{version, commit, shortCommit, buildTime}"]
        Dist --> Cfg["api/config.py _resolve_build_commit()<br/>settings.build_commit / build_version"]
        Cfg --> Health["api/main.py<br/>GET /api/health commit<br/>GET /api/session build + dataCurrency"]
        Health --> Shell["Shell header chip + footer<br/>v2.0.0 · 60d6a54 click-to-copy"]
    end

    User["Microsoft Entra user"] --> EasyAuth["App Service Easy Auth"]
    EasyAuth -->|"X-MS-CLIENT-PRINCIPAL"| Browser["React application"]
    Browser --> Health

    subgraph Operational["PostgreSQL operational plane<br/>mixins: virtual_tags / cost_history / rightsizing / telemetry"]
        Health <--> PG[("PostgreSQL<br/>OperationalStore<br/>pool 8 · advisory locks")]
        PG --- Sync["sync_runs<br/>sync_source_runs<br/>throttle_state"]
        PG --- PubMeta["analytics_publications<br/>analytics_apply_jobs<br/>staged payloads"]
        PG --- Obs["observability.py<br/>FluxJsonFormatter + traceId"]
    end

    subgraph Analytical["DuckDB analytical plane"]
        Writer["Singleton DuckDB analytics writer<br/>OperationalStore.duckdb_writer_lease()<br/>+ analytics_writer registry"] --> Mutable[("Mutable DuckDB<br/>/home/data/flux.duckdb<br/>duckdb==1.4.5 exact-pinned")]
        Mutable -->|"checkpoint → candidate<br/>validate → checksum → manifest"| Publisher["SnapshotPublisher<br/>Blob or local snapshot storage"]
        Publisher --> Blob[("Private Blob storage<br/>versioned immutable snapshots")]
        Blob -->|"download · checksum · smoke-test<br/>AnalyticsSnapshotManager swap"| SnapA[("API instance A<br/>local read-only snapshot")]
        Blob -->|"download · checksum · smoke-test<br/>AnalyticsSnapshotManager swap"| SnapB[("API instance B<br/>local read-only snapshot")]
        Health --> SnapA
        Health --> SnapB
        SnapA -.-> Rill["Rill dev 8786<br/>rill/rill.yaml duckdb — dev-only lab<br/>no prod path"]
        SnapB -.-> Rill
        Mutable -.->|"direct mode fallback<br/>(FLUX_ANALYTICS_SNAPSHOT_MODE=direct)"| Health
    end

    subgraph Azure["Azure data plane"]
        MI["App Service managed identity"] --> Provider["Azure provider"]
        Provider --> ARG["Azure Resource Graph<br/>Resources + AdvisorResources"]
        ARG --> Intel["Flux Intelligence<br/>versioned evidence rules"]
        Intel --> Writer
        Provider --> Cost["Cost Management APIs<br/>Query + Cost Details fallback"]
        Cost --> Anomaly["Cost anomaly evaluator<br/>seasonal median/MAD"]
        Anomaly --> Writer
        Toolkit["Microsoft FinOps Toolkit v14<br/>pinned data + adapted rules"] --> Writer
        LM["LogicMonitor + AMA<br/>incremental telemetry"] --> Writer
        Price["Azure Retail Prices API<br/>governed VM target rates"] --> Writer
    end

    style Build fill:#0f172a,stroke:#334155,color:#e2e8f0
    style Operational fill:#1e1b4b,stroke:#4f46e5,color:#e0e7ff
    style Analytical fill:#042f2e,stroke:#0f766e,color:#ccfbf1
    style Azure fill:#1c1917,stroke:#78716c,color:#e7e5e4
```

## Design principles

1. **One job:** create a trustworthy, queryable picture of the Azure estate.
2. **Snapshot, do not overwrite:** every successful collection appends to `resource_snapshots`; `resources_current` presents the newest record per Azure resource ID.
3. **Enrichment is additive:** cost, utilization, opportunity, source, and savings fields are nullable. Providers can populate them independently without changing resource identity.
4. **Explain findings:** Advisor and Flux Intelligence findings carry source, type, evidence, confidence, and a human-readable reason. A resource may have multiple findings.
5. **Keep the UI modular:** Overview, Inventory, Opportunities, and Integrations are lazy-loaded React pages.
6. **Keep planes explicit:** PostgreSQL owns the **operational plane** — configuration, synchronization queues, worker leases, checkpoint/retry/throttle state, publication metadata, transcripts, and reviews — factored into domain mixins `api/virtual_tags_store.py`, `api/cost_history_store.py`, `api/rightsizing_store.py`, `api/telemetry_store.py` behind the `FluxDatabase` facade. DuckDB owns the **analytical plane** — append-only snapshots, current-state projections, cost/FOCUS/telemetry evidence, anomaly/valuation/drift, and governed reports. Blob-distributed **immutable snapshots** bridge the planes (`SnapshotPublisher` → `AnalyticsSnapshotManager`); `FLUX_ANALYTICS_SNAPSHOT_MODE=snapshot` makes the web lock-free, `direct` is the legacy lease-guarded fallback. **Two-plane invariant (enforced in code, #34):** the mutable DuckDB file (`/home/data/flux.duckdb` in prod) is **never opened for writing without the OperationalStore advisory lease** (`pg_try_advisory_lock(hashtext('flux-duckdb-writer'))` via `FluxDatabase.writer_lease()` / `OperationalStore.duckdb_writer_lease()`). The web in `snapshot` mode never opens the mutable file at all — it serves analytical reads from an immutable local copy. In `direct` mode (dev) every open still takes the file lock plus the advisory lock. `FluxDatabase.connect(read_only=False)` and any future mutable path must be wrapped in `writer_lease()`; `api/database.py: connect()` takes the lease itself when a prod mutable open lacks it and reports the call site once per process at INFO (`... from api/<file>:<line> <function>`; it was a WARNING on every open until 2026-10-17, ~15,000 lines a week); a future hard assert will fail the request. See `FluxDatabase._writer_lease_depth` and `docs/FLUXFINOPS-POSTGRES-DUCKDB-INTERIM-MIGRATION-PLAN.md` §12-13.
7. **Make version identity explicit:** every artifact is stamped, resolvable, and surfaceable (`version.json` → `settings.build_commit`/`build_version` → `/api/health` + `/api/session` → Shell chip + footer). No invisible deploys.

## Active components

### React client

The Vite/TypeScript client is in `frontend/`. It owns presentation and calls the same-origin `/api` contract. Recharts renders dashboard visualizations; **Explore Native** (`frontend/src/explore/ExploreNativePage.tsx`, `CanvasPage.tsx`, `SqlConsolePage.tsx`, `registry.ts` 60 dashboards, `useSemanticQuery` + `FluxBot` + `chartTheme.ts`) is native over `POST /api/semantic/query` (no iframes, Rill stays dev-only on `8786`). There is no browser persistence or business logic. Deployed version identity is always visible: the header `app-version-chip` (`session.build.commit`, click-to-copy) and footer `v2.0.0 · 60d6a54` badge are sourced from `settings.build_commit` (`GET /api/session` `build` + `GET /api/health` `commit`).

### FastAPI

The Python API is in `api/`. It exposes session, health, overview, inventory, opportunity, and Azure integration routes. App Service validates the end-user token; Flux decodes the injected principal claims and applies reader/admin authorization. The API persists interactive sync requests and returns immediately; it does not own the production collection process. In the two-plane architecture the API's **operational reads** (integration config, sync state, health, publication pointer) hit **PostgreSQL** (`OperationalStore`, pooled `pg8000`, `FLUX_OPERATIONAL_DATABASE_ENABLED=true` in prod), while **analytical reads** (overview, inventory, opportunities, reports) hit a **local immutable DuckDB snapshot** via `AnalyticsSnapshotManager` (`FLUX_ANALYTICS_SNAPSHOT_MODE=snapshot`). The snapshot path is lock-free; the legacy `direct` mode keeps the cross-process `writer.lock` lease for dev/local.

**Local dev port is `8765`** (`FLUX_PORT` default, `frontend/vite.config.ts` proxy, `playwright.config.ts` baseURL, `start-flux.ps1 -Port 8765`, `app.py` via `settings.port`). Production binds `0.0.0.0:8000` (`.gitea/workflows/deploy.yml` safety-net: `FLUX_HOST=0.0.0.0 FLUX_PORT=8000`). The optional **Rill** semantic layer (`rill/` project, `rill/rill.yaml`, connector `duckdb`) runs separately on **`8786`** in dev; it is a read-only analytical explore, not a production dependency.

### Durable synchronization worker

A singleton continuous App Service WebJob claims persisted `sync_runs` requests
under the sync execution lease. Scheduled and interactive requests use the same
queue and orchestration path. A worker replacement recovers a request left in
`running` once it acquires the released execution lease. Local development runs
the identical consumer loop in embedded mode.

Source schedules enqueue focused requests instead of launching competing writers:
inventory runs daily at 10:00 UTC, Flux Intelligence at 10:30 UTC, Cost Management
at 11:00 UTC, and Advisor every six hours. `sync_source_runs` checkpoints every
source and subscription/cost-type scope. Recovery skips successful child scopes,
while a later scope can fail without rolling back data already committed by its
siblings. The worker serializes DuckDB persistence; the collection lifecycles and
freshness policies remain independent.

A separate singleton cost-history WebJob runs daily at 12:30 UTC. Its first
successful scope fetches 90 days; later runs replace only a 14-day rolling window.
The collector groups daily Cost Management Query results by Resource ID and
Service Name—the API's two-grouping limit—and checkpoints each subscription and
cost type independently. Persistent throttling delays only that source and the
last complete daily rows remain queryable. A shared file-backed request gate
paces all cost processes by the estimated query-processing units for the date
range and persists Azure's throttle-until time across workers. Retry handling
honors the Cost Management QPU, entity, client-type, and standard retry headers.
Missing and failed scopes run first, with never-collected commitment scopes
ahead of healthy cost refreshes. An ad-hoc Azure metadata synchronization
deliberately does not launch a competing cost sweep.

When a daily Query API scope still fails after governed retries, the same WebJob
queues a bounded Generate Cost Details fallback. Each request stays within one
calendar month, follows Azure's asynchronous `Location` and `Retry-After`
contract, aggregates the downloaded CSP charge rows to Flux's daily
resource/service grain, and commits that month independently. Current-month
checkpoints refresh every seven days; at most four reports run per daily job.
Signed report URLs are consumed transiently and are never stored or logged.

After collection, the evaluator ignores the newest two billed days by default,
compares each subscription, service, and resource with up to eight prior matching
weekdays, and scores increases using median absolute deviation. A scope stays
`warming_up` until it has at least 28 days of history and four comparable weekday
points. Normal results are not materialized; anomaly evidence and compact
subscription/service warm-up states retain the method version and evaluation date.

### DuckDB

DuckDB stores:

- Azure integration configuration;
- synchronization history;
- append-only resource, cost, Advisor recommendation, and Flux Intelligence finding snapshots;
- checkpointed daily actual and amortized cost plus method-versioned anomaly runs and findings;
- durable Cost Management request attempts, retry delays, per-scope completion,
  and failed-first recovery ordering;
- current inventory, cost, and recommendation **materialized tables** (not views)
  refreshed after each snapshot write and on startup; the four hottest projections
  (`resources_current`, `costs_current`, `commitment_costs_current`,
  `policy_posture_current`) are `CREATE OR REPLACE TABLE` for O(1) lookup
  instead of recomputing `arg_max` window functions on every read. Schema
  initialization creates every `*_current` table, the empty virtual tag
  tables, and the semantic views only where they are missing
  (`CREATE ... IF NOT EXISTS`), so a database that has never synchronized
  still answers the overview and the semantic catalog; it never issues
  `CREATE OR REPLACE TABLE` over the snapshot history, which segfaults DuckDB
  1.4.5 on close against the multi-gigabyte production file;
- versioned multi-finding rule observations rather than one opportunity column per resource;
- persisted, method-versioned opportunity confidence derived from finding history, source corroboration, freshness, and coverage-aware telemetry evidence;
- persisted, method-versioned opportunity valuation using Advisor estimates or explicitly eligible full-retirement findings projected from resource-level amortized cost;
- consecutive-snapshot inventory drift with governed fingerprints and scope-level median/MAD change-volume baselines;
- multi-source VM classification recomputed after telemetry runs, with no-data/warming-up/partial/conflicting states retained alongside actionable results;
- raw ARG, Advisor, and rule-evidence JSON for later investigation or agent queries.
- assignment-level and resource-level Azure Policy states for read-only
  compliance and exemption drilldown.
- checksum-pinned Microsoft FinOps Toolkit reference mappings, import provenance,
  and upstream attribution for adapted rules.

The DuckDB version is **exact-pinned** (`duckdb==1.4.5` in `requirements.txt`)
to prevent consecutive deploys from resolving to different patch builds.
A floating range (`>=1.3,<1.5`) caused five corruption incidents in five days
when different engine builds wrote and checkpointed the same on-disk file.

**Dev vs prod databases and file contention:**

| Scope | Path / host | Size (observed 2026-08-08) | Notes |
|---|---|---|---|
| Dev (dev host host) | `data/flux.duckdb` on dev host (`192.0.2.10`) | ~22 MB | Local analytical store; `data/flux.duckdb.writer.lock` guards the singleton write lease; `*.wal` appears transiently and must be `CHECKPOINT`'d before copy/backup |
| Prod snapshot exported to dev host | `~/flux-prod-20260808.duckdb` (symlinked from `data/flux-prod.duckdb`) | ~9.4 GB on prod host 185 (`flux.example.com` maps to `192.0.2.10` only inside the Contoso VPN/prod subnet; no public `flux.example.com` in this workspace) | Full estate; copied under writer lease + `CHECKPOINT`; do not `cp` while WAL is dirty |

DuckDB is **single-writer**: any concurrent `Rill` (port `8786`) or second Flux process that opens the same file read-only will block on `writer.lock` / WAL. In dev this surfaces as 22 MB vs an expected 9.4 GB mismatch after an interrupted Rill import — recovery is `CHECKPOINT` then copy, or discard the truncated file. Production persistence lives at `/home/data/flux.duckdb` on App Service (`FLUX_DUCKDB_PATH`), not inside `wwwroot`; `WEBSITE_RUN_FROM_PACKAGE=1` avoids rsync contention.

Dev systemd (dev host): the desktop dev instance is managed by `flux.service` on `185` only when the developer runs it there; typical dev host dev is `python app.py` or `start-flux.ps1` foreground, not systemd. Production runners are **Azure App Service WebJobs** (continuous `flux-sync-worker`, triggered `flux-cost-history`, etc.), not `flux.service`.

### Scheduled-job operations (2026-09-13 hardening)

Production on 2026-09-13: the mutable database is 23.6 GB on the 500 GB `/home` share; the container's own filesystem (`/tmp`, 108 GB) also holds the web's snapshot cache (`FLUX_SNAPSHOT_CACHE_DIRECTORY=/tmp/flux-snapshots`). Five behaviours follow from that.

- **Snapshot staging chooses a volume with room.** `SnapshotPublisher.publish` (`api/analytics_snapshot.py: choose_staging_directory`) stages the checkpointed candidate copy in the first directory with free space >= 1.2 x (database + WAL) by `shutil.disk_usage`: `FLUX_SNAPSHOT_STAGING_DIRECTORY` when set, else the system temp directory (`/tmp`), else `.snapshot-staging` next to the database file (the `/home` share). Stale `flux-snapshot-*` directories left by crashed runs (no live `owner.pid`) are removed from each candidate first. The chosen directory and its free space are logged at WARNING (visible in the WebJob log); no candidate with room raises `SnapshotStagingError`, which `_with_publication` reports as exit 3. Before this, `tempfile.TemporaryDirectory()` always used `/tmp` and the disk tiering job's publication died with ENOSPC mid-copy.
- **The web's snapshot cache holds at most two files.** `AnalyticsSnapshotManager` prunes every cached `flux-analytics-*.duckdb` except the active one before it starts a download and again after a swap, and a download that fails validation is deleted and its version skipped until a newer one is approved (rather than kept on disk and re-validated every refresh tick).
- **One bad publication never empties the read path.** On 2026-09-13 version 431 failed its sha256 check on every web instance; the web kept serving its cached 430 until a deploy started containers with an empty cache, and those served nothing for 35 minutes although 430 was still in storage. `AnalyticsSnapshotManager.refresh_once` now walks `database.approved_analytics_publications(limit=5)` newest-first and adopts the newest version that downloads, matches its recorded size and checksum, and validates. A copy whose size differs from `file_size_bytes` (truncated download) or whose checksum differs is deleted and downloaded once more; a second failure, or a validation failure, marks the version unservable for the life of the instance (ERROR log naming version and reason, then the next older approved version is tried) and calls `database.record_analytics_publication_observation(version, "unservable", reason)`, which increments `analytics_publications.unservable_count` and writes the reason into `message` while the row stays `approved` for the audit trail. A superseded unservable version is never retried. `prune_analytics_publications` always retains the newest version with `unservable_count = 0` (what every instance is serving while newer ones are flagged) in addition to the retention window. The `flux-alerts` SLO `unservable_snapshot` breaches (value 1) while the newest approved publication carries an unservable flag, so the fallback is loud, not silent.
- **Uploads are verified before they are approved.** `SnapshotPublisher.publish` uploads the candidate with `sha256` and `size` metadata on the object, reads the object's properties back (`BlobSnapshotStorage.get_properties` / `LocalSnapshotStorage.get_properties`, which mirrors metadata in a `.<name>.metadata.json` sidecar), and compares size and sha256 with the local candidate. On a mismatch the object is deleted, the publication is recorded as `rejected` with the reason under the allocated version number, and no approved row is written, so readers never see it.
- **One publication at a time.** `SnapshotPublisher.publish` holds the cross-process singleton lease `analytics-snapshot-publish` (`database.singleton_lease`: a PostgreSQL session advisory lock in production, so it spans processes and App Service instances and dies with a crashed holder) across allocate-version → stage → upload → verify → record → prune; the writer lease is still taken only for checkpoint + copy. The likely cause of the 431 mismatch: three publishers exist (snapshot job, sync worker after each synchronization, disk tiering job), `next_analytics_publication_version()` was `max+1` outside any lock, and `upload_blob(overwrite=False)` only enforces `If-None-Match` at the final commit while the SDK's block ids derive from the chunk offset — two uploaders to the same name write into one uncommitted block list and the first commit publishes a mixed blob under its own checksum. A publisher that cannot get the lease within `lease_wait_seconds` (120 s; polled every 5 s) returns `{"status": "coalesced", "message": "publication lease held elsewhere"}` and logs at WARNING; the job exits 0 because the publication in progress supersedes it.
- **Jobs wait for the writer lease.** `FluxDatabase.writer_lease()` defaults to `writer_lease_wait_seconds` (constructor argument): 0 for the web (fail fast, 503) and `FLUX_WRITER_LEASE_WAIT_SECONDS` (default 300) for `api/jobs.py` and every WebJob built on its `database`. A job that still cannot get the lease exits with `EXIT_RETRY_NEXT_RUN` (= `EXIT_PARTIAL`, 2 -- the an optional feature "ran, stored nothing, figures left unchanged" class), publishes no snapshot, and prints the real wait plus the holder: `OperationalStore` names each session `FluxFinOps/<WEBJOBS_NAME>` and, on timeout, looks up the advisory lock's holder in `pg_locks` / `pg_stat_activity` (`WriterLeaseTimeout.holder`). The FOCUS import records such a run as `skipped`, not `failed`. Before this every `writer_lease()` call used the 0 s default and the FOCUS import failed with "held elsewhere for 0.0s". The holder side is logged too: a hold longer than 60 s logs `advisory lock held for <s> by FluxFinOps/<job> in api/<file>:<line> <function>` on release (customDimensions `held`, `holder`, `frame` in Application Insights), so a lease-busy exit can be traced to the code that held the lease. Large writes made while the lease is held go through `_bulk_insert` (`api/database.py`): all rows as one JSON parameter unpacked by `from_json` against the table's column types, instead of `executemany`, which runs the INSERT once per row (~26 ms a row on production: the 7,644-row opportunity valuation held the lease for 201 s on 2026-10-17; the same write takes about 2 s now). Values JSON cannot carry exactly fall back to `executemany`.
- **Disk tiering writes take the lease.** See `docs/DISK-TIERING.md` "Writes": lease per store call, never across metric HTTP calls.
- **Dropped idle PostgreSQL connections are counted, not warned.** Azure PostgreSQL drops idle pooled sessions between job runs; `OperationalStore` now logs the first such drop per pool at DEBUG without a traceback, counts the rest (`pool_metrics()["droppedIdle"]`, in `/api/operations/health`), keeps WARNING for unexpected exception types only, and skips the `SELECT 1` ping for connections that went idle less than 30 s ago.
- **`retail_price_snapshots` has retention.** `api/retail_price_retention.py` runs inside the writer lease after each successful retail-prices import: rows older than `FLUX_RETAIL_PRICE_RETENTION_DAYS` (default 90) are deleted unless they are their key's newest attempt (what `retail_price_attempts_current` and the refresh planner read) or newest `matched` price (what `retail_prices_current`, the optimizer and right-sizing read). The key is `(arm_region_name, arm_sku_name, price_profile, currency)`; the table keeps its ART index and is never altered. The job log states rows deleted and remaining.

### Azure provider

The Azure provider has two identity implementations:

- local development uses the signed-in Azure PowerShell context;
- Azure hosting uses `ManagedIdentityCredential`.

One synchronization collects:

1. paginated Azure resources from the ARG `Resources` table;
2. active, untracked Advisor recommendations of every category from the ARG
   `AdvisorResources` table (Cost and Performance feed Opportunities;
   Security, HighAvailability and OperationalExcellence feed the SQL
   report's Posture section, docs/SQL-WORKLOADS.md);
3. branded Flux Intelligence findings from read-only ARG rule packs;
4. subscription-scoped `ActualCost` and `AmortizedCost` month-to-date resource results from the Cost Management Query API;
5. actual month-to-date usage cost grouped by the supported `ResourceGuid` and
   `PricingModel` dimensions. `ResourceGuid` is normalized to Flux's internal
   meter identifier before it is joined to the pinned FinOps Toolkit eligibility
   reference;
6. checkpointed Actual and Amortized Cost Details reports used only to fill
   daily-history scopes that the Query API could not complete.

Inventory, Advisor, Flux Intelligence, and cost are independent sources. A failure is recorded against its exact scope and does not discard a successful prior snapshot. `source_sync_state` advances only a scope that completed, so a failed rule pack retains the previous complete Flux Intelligence set and a throttled subscription retains its previous good cost view. Cost Management honors Azure retry guidance with QPU-aware pacing and exponential fallback, retries unfinished scopes first, and continues collecting later scopes after a persistent failure.

Advisor recommendations are semantically de-duplicated before storage using
scope, resource, recommendation type, action, and target context. The
Opportunities projection applies a second defensive semantic de-duplication
while preserving distinct subscription-level commitment variants. Flux
stores active Advisor recommendations of every category (since the SQL
Posture section, 2026-09), but the Opportunities projection hides Security,
Reliability, and Operational Excellence by default so they do not inflate the
FinOps opportunity portfolio; they remain authoritative in their Azure
services and are shown only where a report asks for them.

The commitment dashboard is intentionally a directional cost mix. It compares
non-negative actual usage cost on eligible meters across On-demand, Reservation,
and Savings Plan pricing models. Discounted billed cost is not equivalent to
benefit utilization, so Flux does not label this result as utilization. True used
and unused commitment reporting remains gated on charge-level cost details.

The API projects source health using **schedule-aware staleness**: a source is
only stale when the last expected scheduled run has been missed plus a grace
window (4h for daily, 2h for interval sources), not merely because a fixed
age threshold was exceeded. A hard backstop (`stale_after_hours`) still applies
to sources without a schedule. Unprovisioned sources (never synced) do not
trigger the warning banner. Dashboard and Opportunities warn when evidence is
stale or degraded, while the Administration page shows the schedule, current
row count, completed/expected scopes, last attempt, and whether last-good data
is being served.

System-assigned identity requires no client ID. Set `FLUX_MANAGED_IDENTITY_CLIENT_ID` when the App Service has multiple identities and Flux should select a user-assigned identity.

### Optional features

A feature that only some deployments need lives outside the core. Each one is a module in `api/extensions/` that
declares a `FEATURE` (`api/extensions/__init__.py`): its routes, a `FluxDatabase` mixin, operational tables,
Administration → Jobs entries and "Run now" triggers, and a hook after each inventory sync. Its Reports tab, if any, is
a module in `frontend/src/reportExtensions/`, loaded on first visit. The core reaches features only through those two
registries, so deleting a feature's files removes it with no other edit, and a feature can also be switched off at
runtime by its own setting.

## Identity boundaries

Flux keeps the two identities separate:

- **Easy Auth / Entra user identity** controls who can view inventory and who can change or synchronize integrations.
- **Managed identity** controls what subscriptions the application itself can query.

The `Flux.Reader` app role can read dashboards, inventory, and opportunities. `Flux.Admin` includes read access and can manage or synchronize the Azure integration. Role or group claim values can be remapped with environment settings.

The application trusts `X-MS-CLIENT-PRINCIPAL` only because App Service removes external copies and injects its validated value. Do not expose an Entra-configured Flux process through a route that bypasses App Service Authentication.

All DuckDB connections, including read-only API queries, acquire one
cross-process lease because DuckDB does not allow a process writer while another
process holds the file read-only. Independent WebJobs retain separate execution
locks, while transient external lock holders receive bounded connection retries.
The lease gate is `data/flux.duckdb.writer.lock` (dev) / `/home/data/flux.duckdb.writer.lock` (prod); uncheckpointed WAL (`*.wal`) must be flushed via `CHECKPOINT` before any file copy.
The PostgreSQL operational store (`OperationalStore`) uses a bounded connection
pool (default 8, configurable via `FLUX_OPERATIONAL_POOL_SIZE`) with checkout
ping and clean read-only release; idle connections are reused instead of
re-handshaking TLS on every call.

**Pipeline build stamping:** `.gitea/workflows/deploy.yml` step "Stamp build version" writes `version.json` `{commit, shortCommit, buildId, buildTime, ref, version: "2.0.0"}` from `GITHUB_SHA` into both `frontend/dist/version.json` and `version.json`, truncates `shortCommit` to 7 chars, and stages both into the zip (the retired `azure-pipelines.yml` did the same until 2026-09-11). The additive settings step then reapplies the safety-net keys (`FLUX_HOST`, `FLUX_PORT`, `WEBSITE_SKIP_RUNNING_KUDUAGENT`, `FLUX_AUTH_MODE`) so a settings wipe self-heals on the next deploy.

Valuation never infers a missing SKU price. For VM right-sizing, Flux requires an
explicit Azure Advisor target SKU and an unambiguous primary hourly consumption
meter from the Azure Retail Prices API. Spot, Low Priority, non-VM, tiered, and
multiple-distinct-rate matches are rejected. Windows license-included and Azure
Hybrid Benefit profiles are selected independently. The current resource side is
the normalized amortized (or actual fallback) Cost Management run rate; the target
side is a separately labeled Microsoft retail rate projected at 730 hours/month.
Azure Advisor estimates remain the fallback and retain Advisor lineage. Flux
Intelligence values only full-retirement findings with resource-level Cost
Management evidence. Risk-adjusted value is gross value multiplied by persisted
evidence confidence.

**Monthly cost basis.** Resource-level cost is collected with the Cost Management
Query API `MonthToDate` timeframe, so a resource's raw amount covers the 1st of
the month through the collection day. Every field or export column named
monthly is on a full-month basis produced by one normalization
(`api/valuation.py: monthly_run_rate`, with a DuckDB equivalent for queries):
amount × days in that calendar month ÷ days observed. That covers
`actualMonthlyCostRunRate` (Opportunities API, fleet telemetry and both
exports), `monthlyGrossSavings`, `currentMonthlyCostRunRate`, the remediation
package's `currentMonthlyCost` and annual savings, the opportunity
`costExposure` summary, and the governance report's monthly cost exposure. The
raw figure is exposed only under a month-to-date name (`actualM2DCost` with
`mtdPeriodStart`/`mtdPeriodEnd`; `estimatedM2DCost`/`amortizedM2DCost` in the
inventory), and the previous complete calendar month under `*LastMonthCost`
(see "Field renames 2026-09" below).

Previously the Opportunities export's `actualMonthlyCost` column (and the same
API field) held the raw month-to-date sum. On day *d* of a 30-day month it showed
about *d*/30 of the month — roughly 40% on the 12th — and remediation savings
derived from it were understated by the same factor.

The run rate was chosen over the last complete calendar month or a trailing 30
days, both of which `daily_cost_history` could supply at resource grain, because
it is the basis governed savings are already valued on: a resource's monthly cost
and the savings computed from it reconcile by construction. The daily history is
also filled by the separate `flux-cost-history` job, whose per-scope coverage is
incomplete. The run rate's known weakness is the first days of a month, when one
or two days of charges are extrapolated; the observed window is exported next to
every value so an early-month figure can be discounted.

Right-sizing similarly refuses to infer a VM SKU. A shutdown candidate requires a
complete CPU, memory, and bidirectional network window, including CPU-maximum and
memory guardrails. A resize candidate additionally requires Azure Advisor to
supply the target SKU. Historical LogicMonitor and Azure Monitor summaries are
imported independently with their original collection windows and aggregation
lineage. Flux uses the more conservative observed values and routes material CPU
disagreement to review rather than averaging unlike metric semantics.

LogicMonitor discovery remains separate from metric collection. The metric job
selects the least-recently-checkpointed matched devices, reads only a bounded
incremental window, deduplicates raw observations, and advances a device
checkpoint only after every requested datasource completes. Rolling 14-day
summaries use distinct observed hour buckets for coverage and retain 16 days of
raw samples: the 14-day right-sizing evidence window plus a 2-day margin
(`FLUX_LOGICMONITOR_METRIC_RETENTION_DAYS` and
`FLUX_TELEMETRY_SAMPLE_RETENTION_DAYS`, both 16; the shorter of the two is the
real retention). Nothing reads raw samples older than the summary window, and a
30-day retention doubled the samples table under the DuckDB memory cap. The
imported baseline remains preferred until an incremental window has matured,
preventing a short first run from replacing governed history.

Guest memory has a third, memory-only source. The Azure Monitor Agent writes
memory counters to the central Log Analytics workspace's `Perf` table, and
`api/telemetry_log_analytics.py` (WebJob `flux-telemetry-log-analytics`, every
6 hours at :35, setting `FLUX_LOG_ANALYTICS_WORKSPACE_ID`; empty turns it off)
reads them under the same discipline as the LogicMonitor collector: one KQL
query per run over the incremental window since the workspace checkpoint (capped
at 26 hours; the first run backfills 14 days in 24-hour chunks), 5-minute
averages per `_ResourceId` stored as raw `telemetry_metric_samples` with source
`log_analytics`, and rolling 14-day summaries with hour-bucket coverage. Memory
used percent is Linux `% Used Memory` directly; on Windows it is
`100 x (1 - Available MBytes / SKU memory)` where the physical size comes from
the VM size's `MemoryGB` capability in the Azure Resource SKUs catalog, because
`Perf` carries no total and `% Committed Bytes In Use` measures the commit limit
(RAM plus page file) rather than physical memory. That committed counter is used
only when the SKU size is unknown, and every sample and summary records which
formula produced it. Reconciliation treats `log_analytics` as memory only: it
never joins the CPU sources, so the CPU disagreement rule is unchanged, and its
guest memory counts once its own coverage clears the governed threshold, so a
VM with Azure Monitor CPU and Log Analytics memory reaches a full classification
and the recommendation names the memory source in its reason. The older
`ama_log_analytics` hourly summary inside `azure_monitor_sync` remains in place
but is not read by right-sizing; retire `FLUX_AMA_LOG_ANALYTICS_WORKSPACE_ID`
once the checkpointed source is validated.

## Field renames 2026-09

A consumer reading `actualMonthlyCost` assumed a month's cost; it was a
month-to-date sum until PR #23 turned it into a run rate, and the other
"monthly" names still held plain month-to-date amounts. Every consumer-facing
cost name (API JSON, CSV/XLSX exports, semantic views, Ask Flux tool output,
TypeScript types, UI labels) now says which of three figures it carries
(`api/cost_fields.py`):

| Figure | Meaning | Source |
|---|---|---|
| `*M2DCost` | Actual (or amortized) cost for the current calendar month, from the 1st to the latest finalized billed day (`mtdPeriodStart`/`mtdPeriodEnd`). Not a monthly cost. | `costs_current` (Cost Management `MonthToDate`) |
| `*LastMonthCost` | Cost for the previous complete calendar month, relative to the latest billed day. `null` unless `daily_cost_history` holds a row-bearing day for every day of that month for the resource's subscription and cost type; a partially covered month would read as a cheap month. A resource in a covered scope with no rows is `0.00`. | `daily_cost_history` (`flux-cost-history` job / FOCUS) |
| `actualMonthlyCostRunRate` | Projection: M2D × days in month ÷ days observed. `actualMonthlyCostBasis` explains it. | `api/valuation.py` |

Renames (the value is unchanged; only the name says what it is):

| Old key | New key | Where |
|---|---|---|
| `actualMonthlyCost` | `actualMonthlyCostRunRate` | opportunities, fleet telemetry |
| `mtdActualCost` | `actualM2DCost` (+ new `actualLastMonthCost`) | opportunities, fleet telemetry, remediation financials |
| `estimatedMonthlyCost` | `estimatedM2DCost` (+ new `estimatedLastMonthCost`) | inventory items, overview summary, telemetry coverage |
| `amortizedMonthlyCost` | `amortizedM2DCost` (+ new `amortizedLastMonthCost`) | inventory items |
| `monthlyCost` | `m2dCost` (+ new `lastMonthCost` in unit economics) | unit economics units, tag hygiene top untagged |
| `totalMonthlyCost` | `totalM2DCost` (+ new `totalLastMonthCost` in unit economics) | unit economics, allocation, tag hygiene, telemetry coverage |
| `untaggedMonthlyCost`, `uncoveredMonthlyCost`, `coveredMonthlyCost` | `untaggedM2DCost`, `uncoveredM2DCost`, `coveredM2DCost` | tag hygiene, telemetry coverage |
| `estimated_monthly_cost` | `estimated_m2d_cost` | `semantic_inventory` column and measure, Rill `flux_inventory_metrics` |

**Compatibility.** The old JSON keys are kept for one release as deprecated
aliases carrying the same values, placed after the new keys (Ask Flux bounds
tool output to an item's first 80 keys, so the meaningful names come first).
They are marked in the OpenAPI route descriptions
(`api/cost_fields.py: COST_FIELDS_OPENAPI_NOTE`) and in the TypeScript types
with `@deprecated`; **remove them in the release after 2026-09**. Exports and
the semantic views switched to the new names with no alias: the Opportunities
and Inventory CSV/XLSX columns carry plain headers ("Actual cost (month to
date)", "Actual cost (last month)", "Actual monthly run rate", "Amortized cost
(month to date)", "Amortized cost (last month)"; `EXPORT_LABELS`), and
`semantic_inventory.estimated_monthly_cost` no longer exists. Ask Flux's system
prompt (the "Cost field names" paragraph after the numbered rules, which stay
1–23) and the `search_inventory`, `search_opportunities` and
`get_fleet_telemetry` tool descriptions define the three figures so the model
never calls a month-to-date amount "monthly".

Names kept because the value really is a monthly figure: `monthlyGrossSavings`,
`monthlyRiskAdjustedSavings`, `currentMonthlyCostRunRate`,
`targetMonthlyRetailCost`, `estimatedMonthlySavings`, the remediation
`currentMonthlyCost`, and the right-sizing plan's `estimatedMonthlyCost`
(the FOCUS-window monthly list cost when FOCUS covers the VM; it falls back to
the month-to-date enrichment amount only without FOCUS).

Savings totals count Advisor commitment recommendations once. Advisor emits a
reservation recommendation per SKU, region, term and lookback window and a
savings-plan recommendation per term and lookback; they are alternatives for
the same on-demand spend, and summing them counted each subscription's
commitment saving up to six times ($147k of a $181k monthly total on
2026-09-22). The `opportunity_actionable` CTE keeps one variant per
`commitment_group` (`ri:<sub>:<sku>:<region>` or `sp:<sub>`) and, per
subscription, the larger of the reservations sum or the best savings plan;
every row stays listed with `savingsCounted` and `savingsOverlapNote`, and the
summary reports `commitmentAlternatives` and
`commitmentAlternativeMonthlySavings`. `workload_report` and the assistant's
`get_workload_optimization` inherit the same totals.

## Next adapters

- **Contracted price:** add agreement-specific rates without relabeling them as retail or actual billed cost.
- **Rill runtime:** the read-only models, measures, explores, and parity tests
  are implemented; hosting the optional runtime remains an operator choice and
  is not an application dependency.
- **Flux Intelligence:** authenticated users can query the governed catalog,
  reports, inventory, opportunities, and documentation through bounded,
  read-only Flux tools. Responses request enforced JSON, receive one
  formatting-only repair when necessary, and fall back to safely rendered
  plain text rather than failing the user request. Prompts, validated replies,
  raw final responses, response mode, tool timing, and end-to-end performance
  remain available for administrator quality review.

## Observability

`api/observability.py` is the one logging setup for the API and the WebJobs. `api/main.py` calls
`configure_logging()` at import; so does `api/jobs.py`, which every `App_Data/jobs/*/run.py` imports, so the
sync worker and the triggered jobs log the same way as the web process. The call is idempotent.

- **Structured stdout.** Every record is one JSON line (`FluxJsonFormatter`): `timestamp`, `level`, `logger`,
  `message`, `traceId`, and whichever correlation fields the caller attached (`subscriptionId`, `costType`,
  `window`, `qpuEstimated`/`qpuConsumed`/`qpuRemaining`, `retryAfter`, `runId`, `scopeId`, `statusCode`).
  App Service captures stdout into its log stream and Log Analytics.
- **Trace ids.** The `add_trace_id` middleware in `api/main.py` takes `X-Request-Id` or `X-Correlation-Id` from
  the caller or mints a 16-hex id, holds it in a `ContextVar` for the request, and returns it as `X-Request-Id`
  and `X-Trace-Id`. The global 500 handler logs the exception with that id and returns it as `requestId`.
- **Application Insights.** When `APPLICATIONINSIGHTS_CONNECTION_STRING` is set (`deploy.yml` re-applies it on
  every deploy since 2026-09-13; the FluxFinOps resource in westus3), `configure_logging()` adds an OpenTelemetry
  `LoggingHandler` to the root logger, backed by a private `LoggerProvider` and `azure-monitor-opentelemetry-exporter`'s
  `AzureMonitorLogExporter`. Records at or above `FLUX_APPINSIGHTS_LOG_LEVEL` (default `INFO`) arrive as traces
  with `traceId`, `logger` and the correlation fields (plus any other `extra={...}` field) as `customDimensions`;
  records logged with `exc_info` (the 500 handler, `logger.exception`) arrive as exception telemetry with the
  stack. `operation_Id` is the active OpenTelemetry trace, which in the web process is the App Service agent's
  request span, so a request's log records join its `requests` row; our own `traceId` stays in
  `customDimensions.traceId`. `cloud_RoleName` is `WEBSITE_SITE_NAME` (or `OTEL_SERVICE_NAME` when set) for the
  web process and the WebJobs alike. If the package is missing or the connection string is invalid the handler
  is skipped with a warning and stdout logging carries on.
- **Logs only, no second instrumentation.** App Service Linux auto-instrumentation
  (`ApplicationInsightsAgent_EXTENSION_VERSION=~3`, set out of band) already sends `requests` and `dependencies`
  for the web process. The `azure-monitor-opentelemetry` distro's `configure_azure_monitor()` would instrument
  FastAPI, requests and urllib3 again and try to replace the agent's global providers, so Flux uses the bare log
  exporter and sets no OpenTelemetry globals. `configure_logging()` replaces the root handlers, so the agent's own
  log handler (if it attached one) is removed and each record is exported once. The agent's packages can shadow
  the app's on `sys.path`; the code sticks to OpenTelemetry APIs present in both, and any import failure fails open.
- **Bounded and non-blocking.** The handler enqueues (8192 records; drops with a warning when full) and a
  daemon thread posts batches every 5 s with a 10 s network timeout, retrying failed batches from local temp
  storage, so an unreachable ingestion endpoint cannot stall a request or a job. The provider flushes at exit.
- **Kept quiet.** `azure.core.pipeline.policies.http_logging_policy` (request and response headers of every SDK
  call), `azure.identity`, `urllib3`, `azure.monitor.opentelemetry` and `opentelemetry` are raised to `WARNING`
  on both sinks. The exporter's and OpenTelemetry's own loggers, anything logged on an OpenTelemetry export thread
  (`Otel*`, e.g. an `azure.core` retry while posting a batch), and `uvicorn.access` never reach Application
  Insights, whatever their level: the first two would loop through the pipeline that failed to send them, the
  last is one line per request that stdout already has.

Kusto starting points: `traces | where customDimensions.traceId == "<X-Trace-Id>"` for one request, and
`exceptions | summarize count() by problemId, bin(timestamp, 1h)` for the 500s.

## Current operational boundary

The user authorization, managed-identity ARG path, durable synchronization worker,
Key Vault-backed external credentials, backup retention, and deployment automation
are implemented. **Version `2.0.0` + commit `60d6a54` is baked into the artifact (`version.json`) and surfaced at runtime (`/api/health` `commit`, `/api/session` `build`, Shell header chip + footer) — see `api/config.py: _resolve_build_commit` and `api/main.py: health/session`. Pipeline stamping is the source of truth; `git rev-parse` is the last-resort fallback.**
Centralized observability is in place (structured stdout plus Application Insights, above). Before broader cloud
production, regularly test database restoration, and introduce an appropriate shared operational
store before enabling multiple active application instances.

**Ports and hosts:** dev Flux `8765` on `192.0.2.10` (`flux.example.com` inside Contoso VPN), Rill `8786`, production `8000` inside App Service. **DB sizes:** dev host dev `data/flux.duckdb` ~22 MB (single-writer; WAL/`writer.lock` contention with Rill; `CHECKPOINT` before copy), prod snapshot `~/flux-prod-20260808.duckdb` ~9.4 GB. Dev `flux.service` (systemd on `185`) is optional; prod uses WebJobs.

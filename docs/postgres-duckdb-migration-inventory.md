# PostgreSQL and DuckDB storage split

Flux keeps two kinds of state in two stores. PostgreSQL holds the **operational plane**: configuration, coordination, claims, retries, throttling, user and administrator mutations, and publication metadata. DuckDB holds the **analytical plane**: append-only history, derived evidence and the current-state projections that reports read. Immutable DuckDB snapshots, distributed through Blob (or local) storage, connect the two so the web process never opens the mutable analytical file.

This document lists which data lives where and why, how the planes coordinate, and how a deployment moves operational state from a DuckDB-only installation to PostgreSQL. For the overall design see `docs/architecture.md`, "Design principles" (item 6) and "DuckDB".

## 0. Storage model

- **On PostgreSQL:** sync runs, source runs and claims; `throttle_state`; cost-history attempts and scope runs;
  `focus_import_runs`; cost anomaly reviews; Flux Intelligence usage; virtual tags; budget groups; VM power hours;
  optional features' operational tables; `analytics_publications` and `analytics_apply_jobs`; the DuckDB writer
  lease (advisory lock).
- **Stays in DuckDB by design:** analytical history and current views, and `source_sync_state`, whose lineage is
  committed in the same DuckDB transaction as the data it describes.
- **Telemetry collection state also stays in DuckDB:** `telemetry_runs`, `telemetry_collection_checkpoints`,
  `telemetry_resource_attempts` (`api/telemetry_store.py`). It is analytical lineage, not control-plane state: the
  `telemetry_metric_summaries_current`, `resource_source_matches_current` and `telemetry_resource_attempts_current`
  views keep only rows whose `telemetry_runs.status = 'succeeded'`, and the attempts and checkpoints are joined into
  inventory and telemetry queries (`api/database.py`, `api/telemetry_store.py`). Snapshot readers open only the
  published DuckDB file, so moving these tables to PostgreSQL would break those views unless they were copied back
  into every snapshot. They are written only by the collectors, which already hold the DuckDB writer lease, so they
  need no cross-instance coordination of their own.
- **The analytics file carries no operational tables:** `FluxDatabase.init()` does not create the legacy
  operational tables or an `azure_integration` seed in the analytics file.
- **Staged applies are opt-in per collector:** only `flux-retail-prices` stages through the `analytics_apply_jobs`
  registry. The other collectors write DuckDB directly under the writer lease (§1.3).
- **Scale-out:** PostgreSQL-backed tests run in CI against a throwaway PostgreSQL 16 (`scripts/ci_postgres.py`),
  including multi-instance claim and advisory-lock concurrency tests. Running several active application instances
  under load, and failure injection, are not yet validated.

## 1. Configuration

| Setting | Default | Effect |
|---|---|---|
| `FLUX_OPERATIONAL_DATABASE_ENABLED` | `false` | `true` puts operational state in PostgreSQL. |
| `FLUX_OPERATIONAL_DATABASE_URL` | empty | PostgreSQL connection URL for the operational store. |
| `FLUX_OPERATIONAL_POOL_SIZE` | `8` | Bounded connection pool size (§9). |
| `FLUX_OPERATIONAL_DUCKDB_PATH` | `FLUX_DUCKDB_PATH` | Where operational state lives when PostgreSQL is off. |
| `FLUX_ALLOW_DUCKDB_OPERATIONAL_FALLBACK` | `false` | Lets App Service start without PostgreSQL (deliberate rollback only). |
| `FLUX_DUCKDB_PATH` | `data/flux.duckdb` | The mutable analytical database. |
| `FLUX_WRITER_LEASE_WAIT_SECONDS` | `300` | How long jobs wait for the writer lease; the web waits 0 s. |
| `FLUX_SYNC_CLAIM_LEASE_SECONDS` | `900` | Expiry of a sync claim, extended by stage updates (§1.3). |

Without PostgreSQL (`FLUX_OPERATIONAL_DATABASE_ENABLED` unset), operational state falls back to DuckDB at
`FLUX_OPERATIONAL_DUCKDB_PATH`, which defaults to the same file as `FLUX_DUCKDB_PATH` (`api/config.py`). Set it
explicitly to keep operational state in a separate file. This mode is for development and single-process use.

On App Service (`WEBSITE_SITE_NAME` set), `Settings.require_operational_database()` refuses to start the web
process or any job unless `FLUX_OPERATIONAL_DATABASE_ENABLED=true` and `FLUX_OPERATIONAL_DATABASE_URL` is set.
`FLUX_ALLOW_DUCKDB_OPERATIONAL_FALLBACK=1` overrides that for a deliberate return to DuckDB operational state and
logs a warning.

At startup the web process always runs `init_operational()` (idempotent `CREATE TABLE IF NOT EXISTS`, so tables
added between releases appear on deploy). It runs the DuckDB `init()` only when PostgreSQL is off, and it rebuilds
the materialized `*_current` tables (`refresh_current_views()`, best-effort) only outside snapshot mode; in snapshot
mode the published snapshot already contains them. Startup never depends on the mutable analytical store.

## 1.1 Migrating operational state to PostgreSQL

An installation that started with DuckDB-only operational state moves it with `api/operational_migration.py`:

- `python scripts/migrate_operational_state.py --replace [--duckdb-path <file>]` (reads
  `FLUX_OPERATIONAL_DATABASE_URL`; `--duckdb-path` defaults to `FLUX_DUCKDB_PATH`), or the triggered WebJob
  `flux-operational-migration`, which migrates `/home/data/flux.duckdb`.
- It copies `azure_integration`, `sync_runs`, `sync_source_runs`, `focus_import_runs`,
  `intelligence_usage_events`, `intelligence_transcript_events`, `cost_anomaly_reviews`, `cost_history_runs`,
  `cost_history_scope_runs`, `cost_history_request_attempts` and `cost_details_backfill_scopes` where they exist.
- `--replace` is required: the target tables are truncated first. The DuckDB source is opened read-only and is left
  unchanged, so it remains the rollback artifact.
- Each table's PostgreSQL row count must equal the source count or the run fails. The output lists each table's row
  count and a sha256 checksum of its rows, and a `schema_migrations` row records the migration version.

Order of operations for a deployment:

1. Provision PostgreSQL and set `FLUX_OPERATIONAL_DATABASE_URL`.
2. Stop scheduled jobs and the sync worker (or quiesce the deployment) so the DuckDB operational tables stop changing.
3. Run the migration and keep its JSON output.
4. Set `FLUX_OPERATIONAL_DATABASE_ENABLED=true` and restart.
5. Enable snapshot publication and reads (§1.2) once PostgreSQL is serving.

Rollback: set `FLUX_OPERATIONAL_DATABASE_ENABLED=false` together with `FLUX_ALLOW_DUCKDB_OPERATIONAL_FALLBACK=1`;
the untouched DuckDB operational tables are used again (anything written to PostgreSQL since the cutover is not
copied back).

## 1.2 Snapshot publication and consumption (plan sections 12-13)

Implemented in `api/analytics_snapshot.py`:

- `SnapshotPublisher` checkpoints the mutable database under the writer
  lease, validates an independent read-only candidate (critical tables,
  current-view smoke queries, row counts), checksums it, uploads it to
  snapshot storage, and records an approved row in `analytics_publications`
  (operational store). Rejected candidates are recorded and never approved;
  the previous version stays current. Retention pruning is applied on both
  the ledger and storage (`FLUX_ANALYTICS_SNAPSHOT_RETENTION`, default 5
  versions, plus the newest version per UTC day for
  `FLUX_ANALYTICS_SNAPSHOT_DAILY_RETENTION_DAYS`, default 14).
- `AnalyticsSnapshotManager` (web) adopts the newest approved publication:
  download, checksum verification, read-only smoke validation, then an atomic
  swap of `FluxDatabase.attach_read_snapshot()`. In-flight requests keep
  their open handles to the previous file. It polls every
  `FLUX_ANALYTICS_SNAPSHOT_REFRESH_SECONDS` (default 60) and caches copies in
  `FLUX_SNAPSHOT_CACHE_DIRECTORY` (instance-local storage preferred).
- `FluxDatabase.connect(read_only=True)` routes to the attached immutable
  snapshot with **no cross-process lease and no in-process serialization**;
  writes keep the historical lease.
- Storage backends: private Blob (`FLUX_SNAPSHOT_STORAGE_ACCOUNT_URL`,
  container `FLUX_SNAPSHOT_CONTAINER`, default `flux-analytics-snapshots`) or a
  local directory for development (`FLUX_SNAPSHOT_LOCAL_DIRECTORY`).
- Worker publishes after each completed synchronization and after each
  data-writing scheduled job (`_with_publication`); manual
  `python -m api.jobs publish-analytics-snapshot` also exists. Bursts are
  coalesced: no publication when the newest approved one is younger than
  `FLUX_ANALYTICS_SNAPSHOT_MIN_INTERVAL_SECONDS` (default 600; 0 disables).
- Rollout is config-gated: `FLUX_ANALYTICS_SNAPSHOT_MODE=snapshot` plus
  `FLUX_ANALYTICS_SNAPSHOT_PUBLISH=true`. When `FLUX_ANALYTICS_SNAPSHOT_MODE`
  is unset it defaults to `snapshot` on App Service (or `FLUX_ENV=prod`) and to
  `direct` otherwise. Web falls back to direct reads until the first approved
  publication exists.

Staging, cache, verification and publication-lease rules are in
`docs/architecture.md`, "Scheduled-job operations".

## 1.3 PostgreSQL coordination and staged applies (plan Phases 4-5)

- `OperationalStore.singleton_lease(name)`: session-scoped advisory locks
  replace the per-job file locks (sync worker, cost-history, focus,
  telemetry collectors, finops-toolkit, retail-prices); a crashed holder
  releases automatically. The DuckDB development backend falls back to the
  historical file lock.
- Sync claims carry expiring ownership (`claimed_by`, `claim_expires_at`,
  `FLUX_SYNC_CLAIM_LEASE_SECONDS`) heartbeat-extended by stage updates,
  claimed with `FOR UPDATE SKIP LOCKED` on PostgreSQL; `finish_sync`
  validates ownership. Live claims cannot be stolen; expired claims
  recover.
- The Cost Management request gate lives in the shared `throttle_state`
  table (atomic slot claims, monotonic 429 cooldowns), not a local file.
- Staged-apply framework in `api/analytics_writer.py`: durable
  `analytics_apply_jobs` with idempotency keys and payload checksums,
  gzip-staged payloads (`FLUX_ANALYTICS_STAGING_DIRECTORY`), a registry of
  per-source appliers, and `apply_pending` under the singleton
  analytics-writer lease. Duplicate delivery is a no-op; a checksum conflict
  fails closed; failures retry to a bounded terminal state; payloads survive
  crashes between staging and apply. The retail-prices collector is the only
  applier registered. The other collectors (inventory/advisor snapshot, cost
  history, telemetry, FOCUS, toolkit open data) write DuckDB directly under
  the writer lease (the PostgreSQL advisory lock). That is the intended
  design; a collector moves to the registry only when it needs staged,
  idempotent delivery.
- The deployment quiesce marker deliberately stays file-based: it is a
  pipeline-written deploy-time signal, not database coordination.

## 2. Table ownership

DuckDB tables are defined in `api/database.py`; PostgreSQL tables in `api/operational_store.py`.

### 2.1 Operational / mutable state

Owned by PostgreSQL (DuckDB only in the fallback mode of §1):

- `azure_integration`
- `sync_runs`
- `sync_source_runs`
- `throttle_state`, `cost_management_quota_state`
- `cost_history_runs`
- `cost_history_scope_runs`
- `cost_history_request_attempts`
- `cost_details_backfill_scopes`
- `focus_import_runs`
- `intelligence_usage_events`
- `intelligence_transcript_events`
- `cost_anomaly_reviews`
- `analytics_publications`, `analytics_apply_jobs`
- configuration, review and planning state: budgets, opportunity lifecycle and acknowledgements, allocation, AI,
  fiscal outlook and planning configuration, virtual tag dimensions/rules/overrides/change sets, remediation tasks,
  right-sizing boards and plans, commitment optimizer runs and scenarios, VM power state, alert and SLO state.

`source_sync_state` is the exception among coordination tables: it stays DuckDB-owned because its lineage commits
with the data.

These tables represent configuration, claims, attempts, throttling, or user/admin mutation state. Keeping them out
of the analytics file is what lets the API and the workers stop competing for one mutable DuckDB file.

### 2.2 Analytical / append-only state

Owned by DuckDB:

- `resource_snapshots`
- `cost_snapshots`
- `commitment_cost_snapshots`
- `daily_cost_history`
- `focus_export_manifests`
- `focus_cost_charges`
- `cost_anomaly_runs`
- `cost_anomaly_snapshots`
- `policy_posture_snapshots`
- `policy_resource_snapshots`
- `retail_price_snapshots`
- `advisor_recommendation_snapshots`
- `rule_opportunity_snapshots`
- `finops_toolkit_dataset_versions`
- `finops_toolkit_resource_types`
- `finops_toolkit_regions`
- `finops_toolkit_services`
- `finops_toolkit_pricing_units`
- `finops_toolkit_commitment_eligibility`
- `telemetry_runs`
- `telemetry_metric_summaries`
- `telemetry_metric_samples`
- `telemetry_collection_checkpoints`
- `resource_source_matches`
- `telemetry_resource_attempts`
- `opportunity_confidence_snapshots`
- `opportunity_valuation_snapshots_v2`
- `inventory_drift_runs`
- `inventory_changes`
- `inventory_change_anomalies`
- `rightsizing_recommendation_snapshots`
- `source_sync_state`

These tables are analytical history, derived evidence, or governed reporting inputs.

### 2.3 Schema ledger / migration bookkeeping

- `schema_migrations`

Both stores keep a `schema_migrations` table. It is not product state; it records which schema and data migrations
(including the §1.1 operational migration) have been applied.

## 3. Ownership summary

- **PostgreSQL:** execution state, claim/retry/throttle state, configuration and review state, publication metadata.
- **DuckDB:** append-only inventory, cost, commitment and FOCUS history; recommendation and anomaly evidence;
  telemetry summaries and samples; inventory drift and right-sizing results; governed report views and analytical
  joins; toolkit reference data used in report semantics.
- **Blob (or local) storage:** immutable snapshot files and staged export artifacts.

## 4. Access paths

| Module | Responsibility | Store |
|---|---|---|
| `api/database.py` | `FluxDatabase` facade: DuckDB schema, connections, writer lease, persistence helpers, `operational_connect()` | Both |
| `api/operational_store.py` | `OperationalStore`: PostgreSQL schema, pool, advisory-lock leases | PostgreSQL |
| `api/operational_migration.py` | One-way copy of operational tables from DuckDB (§1.1) | Both |
| `api/analytics_snapshot.py` | `SnapshotPublisher`, `AnalyticsSnapshotManager` (§1.2) | DuckDB + Blob, metadata in PostgreSQL |
| `api/analytics_writer.py` | Staged-apply registry (§1.3) | PostgreSQL jobs, DuckDB applies |
| `api/jobs.py` | Worker execution, source collection, analytics writes | PostgreSQL coordination, DuckDB writes |
| `api/cost.py` | Cost request gating, throttling, retry timing | PostgreSQL `throttle_state` |
| `api/synchronization.py` | Sync run orchestration and claim handling | PostgreSQL claims |
| `api/focus.py` | FOCUS import lifecycle | Run state in PostgreSQL, charges in DuckDB |
| `api/intelligence.py` | Flux Intelligence storage, response shaping, usage metadata | Transcripts/usage in PostgreSQL, analytical views in DuckDB |
| `api/telemetry.py` / `api/telemetry_import.py` / `api/telemetry_store.py` | Telemetry collection, staging and lineage | DuckDB |
| `api/backup.py` / `api/recovery.py` | Backup and restore | Approved snapshots double as the analytical backup tier |
| `api/report_catalog.py` | Governed reporting catalog | DuckDB (read-mostly) |

## 8. Verifying a deployment

- `GET /api/health` reports `operationalDatabase: postgres`, `database: duckdb` and, in snapshot mode,
  `analyticsReadMode: snapshot`.
- `analytics_publications` has at least one `approved` row, and `/api/health` reports the adopted version as `analyticsSnapshotVersion`.
- `/api/operations/health` shows pool metrics (`pool_metrics()`, including `droppedIdle`) and no queue backlog.
- After the §1.1 migration, the JSON output lists every expected table with matching row counts.
- The test suite runs PostgreSQL-backed tests when `FLUX_TEST_POSTGRES_URL` is set (`scripts/ci_postgres.py` in CI);
  without it they are skipped.

## 9. Operational connection pool

Opening a new `pg8000` connection per call costs a full TLS handshake and authentication round trip, and the hot
read paths fan out into several helpers. Two measures keep operational reads cheap.

1. **Connection pool.** `OperationalStore` maintains a bounded pool (default
   8, configurable via `FLUX_OPERATIONAL_POOL_SIZE`) backed by a LIFO queue and
   a capacity semaphore. Connections are validated on checkout with a `SELECT 1`
   ping (skipped for connections idle less than 30 s) and discarded/recreated
   when stale; read-only transactions are rolled back before release so the
   next caller receives a clean connection. Idle connections are reused instead
   of re-handshaking. (`api/operational_store.py`)

2. **Batched operational reads.** `latest_sync()` fetches the latest sync run
   and its source runs in a single query (LEFT JOIN). `overview()`,
   `operational_health()`, `cost_reconciliation()`, `source_freshness()`,
   `latest_sync()` and `integration()` accept an optional shared
   `_operational_db` connection; the two dashboard endpoints
   (`GET /api/overview`, `GET /api/operations/health`) open **one**
   operational connection and thread it through every helper instead of each
   helper opening its own. (`api/database.py`) Threading one connection also
   avoids a helper opening a second connection while the caller already holds
   one, which deadlocks when both wait on the same lock.

Standalone callers (jobs, sync, individual endpoints) use the pool
transparently. The administration overview polls `operationalHealth` every
2.5 s during a sync, so per-request connection cost matters there.

## 10. DuckDB analytical query materialization

The current-state projections are computed with `arg_max(snapshot_id, observed_at)` over `source_sync_state` and
the snapshot tables. As views, they recompute on every reference, and the report and overview queries reference
`resources_current` many times per request (`cost_report` 8+, `overview` 10+), so read time grows with snapshot
history. The four hottest projections are therefore materialized.

1. **Materialized tables.** `resources_current`, `costs_current`,
   `commitment_costs_current` and `policy_posture_current` are tables, not
   views. The remaining `*_current` projections stay as views (cold/compute-side
   paths). (`api/database.py`)

2. **Automatic refresh.** `store_snapshot` calls `_refresh_after_snapshot()`
   after commit, rebuilding only the affected tables (inventory →
   `resources_current`, costs → `costs_current`, commitment →
   `commitment_costs_current`). `store_policy_posture` rebuilds
   `policy_posture_current` after commit. `init()` calls
   `_refresh_materialized_tables_internal()` to populate on startup, and the
   web lifespan calls `refresh_current_views()` outside snapshot mode (§1).
   Published snapshots carry the materialized tables built by the writer.

3. **Migration-safe.** A database that still has the old VIEWs is migrated
   automatically: `init()` checks `information_schema.tables.table_type` and
   drops any VIEW before creating the TABLE. Schema initialization creates
   missing `*_current` tables with `CREATE ... IF NOT EXISTS` and never issues
   `CREATE OR REPLACE TABLE` over the snapshot history at init.

4. **Sargable indexes.**
   - `idx_daily_cost_history_type_sub_date` on
     `daily_cost_history(cost_type, subscription_id, usage_date)` — the
     `cost_report` filter pattern.
   - `idx_cost_snapshots_type_sub` on
     `cost_snapshots(cost_type, subscription_id)`.
   - `idx_resource_snapshots_snapshot` on `resource_snapshots(snapshot_id)`.
   - `idx_policy_posture_snapshots_snapshot` on
     `policy_posture_snapshots(snapshot_id)`.

The PostgreSQL pool (§9) does not affect these endpoints; the reports read only DuckDB analytical tables.

### Deployment requirements for the DuckDB file

- **Keep the database outside the deployed package.** On App Service the file lives at `/home/data/flux.duckdb`
  (`FLUX_DUCKDB_PATH`), not under `/home/site/wwwroot`, and `WEBSITE_RUN_FROM_PACKAGE=1` mounts the package
  read-only. ZIP Deploy's rsync cannot overwrite files the running process holds open.
- **Exact-pin DuckDB.** `requirements.txt` pins `duckdb==1.4.5`. A version range lets consecutive deploys resolve
  different patch builds, and different engine builds writing and checkpointing the same file corrupt it.
- **Checkpoint before copying.** Copy or back up the file only after `CHECKPOINT` under the writer lease; a copy
  taken with a dirty WAL is unusable. Rill or any second process opening the live file contends for
  `writer.lock` / WAL; point it at a published snapshot instead.
